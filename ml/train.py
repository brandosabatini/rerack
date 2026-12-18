"""Train ReRack's drive reuse-risk model on Backblaze Drive Stats.

Data: https://www.backblaze.com/cloud-storage/resources/hard-drive-test-data
(quarterly zips of daily CSVs, one row per drive per day). Backblaze asks
that the data be cited and not sold; the trained model is a derivative work.

Method
------
1. Scan every day of the quarter for ``failure == 1`` to get each failed
   drive's failure date.
2. Take snapshots of the whole fleet on anchor days (every ``--step`` days,
   leaving ``--horizon`` days of look-ahead inside the quarter). Label a
   snapshot positive if that drive fails within the next ``--horizon`` days.
   Healthy snapshots are subsampled and re-weighted so probabilities stay
   calibrated to the real base rate.
3. Split by drive serial (no drive appears in both train and test).
4. Fit a logistic regression on log1p(SMART raw) features, standardised.
   A gradient-boosted tree model is fitted too, as a reference for how much
   accuracy the interpretable model gives up.
5. Pick grade thresholds on the training split: A = below the fleet base
   rate, C = the F1-optimal cut-off. Report per-grade failure rates on the
   held-out test split.

Outputs: ``src/rerack/data/risk_model.json``, ``src/rerack/data/smart_samples.json``
(real held-out rows for the demo fleet), ``ml/metrics.json`` and plots in
``docs/images``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, f1_score, precision_recall_curve, roc_auc_score, roc_curve
from sklearn.model_selection import GroupShuffleSplit

# Counters every interface can report (ATA attributes, or SCSI log pages
# mapped onto them) plus age, temperature and size. Vendor-specific counters
# such as load/start-stop cycles are left out on purpose: whole drive models
# do not report them, so a model would learn "which vendor" instead of
# "how healthy".
FEATURES = [
    "smart_5_raw",
    "smart_187_raw",
    "smart_188_raw",
    "smart_197_raw",
    "smart_198_raw",
    "smart_199_raw",
    "smart_9_raw",
    "smart_194_raw",
    "capacity_tb",
]
SMART_COLS = [f for f in FEATURES if f.startswith("smart_")]
# Domain constraint: more media/interface errors can never make a drive safer.
MONOTONE_UP = {
    "smart_5_raw",
    "smart_187_raw",
    "smart_188_raw",
    "smart_197_raw",
    "smart_198_raw",
    "smart_199_raw",
}
ROOT = Path(__file__).resolve().parents[1]
# Backblaze also logs its SSD boot drives; flash fails by wear, not by these
# mechanical counters, so the HDD model is trained on HDDs only.
SSD_MODEL = r"SSD|^CT\d|MTFD|^ZA\d|SSDSC|DELLBOSS|Micron|MZ7|SA400|WDS\d|SN\d{3}"


def day_files(zips: list[Path]) -> list[tuple[Path, str]]:
    out = []
    for z in zips:
        with zipfile.ZipFile(z) as zf:
            for name in zf.namelist():
                base = name.rsplit("/", 1)[-1]
                if base.endswith(".csv") and not base.startswith("._") and base[:4].isdigit():
                    out.append((z, name))
    return sorted(out, key=lambda t: t[1].rsplit("/", 1)[-1])


def read_day(zpath: Path, name: str, cols: list[str]) -> pd.DataFrame:
    with zipfile.ZipFile(zpath) as zf, zf.open(name) as f:
        head = f.readline().decode()
        present = [c for c in cols if c in head.strip().split(",")]
        data = io.BytesIO(head.encode() + f.read())
    df = pd.read_csv(data, usecols=present, engine="pyarrow")
    for c in cols:
        if c not in df.columns:
            df[c] = np.nan
    return df


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("zips", nargs="+", type=Path, help="Backblaze data_Qx_YYYY.zip files")
    ap.add_argument("--horizon", type=int, default=30)
    ap.add_argument("--step", type=int, default=7)
    ap.add_argument("--healthy-rate", type=float, default=0.05, help="subsampling rate for healthy snapshots")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    rng = np.random.default_rng(args.seed)

    files = day_files(args.zips)
    dates = [dt.date.fromisoformat(n.rsplit("/", 1)[-1][:10]) for _, n in files]
    print(f"{len(files)} daily files {dates[0]} .. {dates[-1]}")

    # 1. failure dates
    fail_date: dict[str, dt.date] = {}
    for (z, n), d in zip(files, dates, strict=True):
        df = read_day(z, n, ["serial_number", "failure"])
        for s in df.loc[df["failure"] == 1, "serial_number"]:
            fail_date.setdefault(s, d)
    print(f"{len(fail_date)} failures in window")

    # 2. anchor snapshots
    last = dates[-1]
    anchors = [d for i, d in enumerate(dates) if i % args.step == 0 and (last - d).days >= args.horizon]
    parts = []
    for (z, n), d in zip(files, dates, strict=True):
        if d not in anchors:
            continue
        df = read_day(z, n, ["date", "serial_number", "model", "capacity_bytes", "failure", *SMART_COLS])
        df = df[(df["failure"] == 0) & ~df["model"].astype(str).str.contains(SSD_MODEL, regex=True)]
        fd = df["serial_number"].map(fail_date)
        days_to_fail = fd.map(lambda x, d=d: (x - d).days if isinstance(x, dt.date) else np.nan)
        df["y"] = ((days_to_fail > 0) & (days_to_fail <= args.horizon)).astype(int)
        keep = (df["y"] == 1) | (rng.random(len(df)) < args.healthy_rate)
        df = df[keep].copy()
        df["w"] = np.where(df["y"] == 1, 1.0, 1.0 / args.healthy_rate)
        parts.append(df)
        print(f"  anchor {d}: {int(df['y'].sum())} positives, {len(df)} rows kept")
    data = pd.concat(parts, ignore_index=True)
    data["capacity_tb"] = data["capacity_bytes"].clip(lower=0) / 1e12
    data[FEATURES] = data[FEATURES].fillna(0).clip(lower=0)

    # 3. split by serial
    gss = GroupShuffleSplit(n_splits=1, test_size=0.3, random_state=args.seed)
    tr_idx, te_idx = next(gss.split(data, data["y"], groups=data["serial_number"]))
    tr, te = data.iloc[tr_idx], data.iloc[te_idx]

    clip = tr[FEATURES].quantile(0.999).to_numpy()
    clip = np.maximum(clip, 1.0)

    def X(df: pd.DataFrame) -> np.ndarray:
        return np.log1p(np.minimum(df[FEATURES].to_numpy(dtype=float), clip))

    Xtr, Xte = X(tr), X(te)
    mu, sd = Xtr.mean(axis=0), Xtr.std(axis=0)
    sd[sd == 0] = 1.0
    Ztr, Zte = (Xtr - mu) / sd, (Xte - mu) / sd

    coef, intercept = fit_monotone_logistic(Ztr, tr["y"].to_numpy(), tr["w"].to_numpy())
    p_tr, p_te = sigmoid(Ztr @ coef + intercept), sigmoid(Zte @ coef + intercept)

    # unconstrained sklearn fit, for the record
    lr = LogisticRegression(max_iter=2000)
    lr.fit(Ztr, tr["y"], sample_weight=tr["w"])
    p_lr_free = lr.predict_proba(Zte)[:, 1]

    gb = HistGradientBoostingClassifier(
        max_iter=300,
        learning_rate=0.05,
        random_state=args.seed,
        monotonic_cst=[1 if f in MONOTONE_UP else 0 for f in FEATURES],
    )
    gb.fit(Xtr, tr["y"], sample_weight=tr["w"])
    p_gb = gb.predict_proba(Xte)[:, 1]

    w_te = te["w"].to_numpy()
    y_te = te["y"].to_numpy()

    # 5. thresholds (training split)
    base_rate = float(np.average(tr["y"], weights=tr["w"]))
    prec, rec, thr = precision_recall_curve(tr["y"], p_tr, sample_weight=tr["w"])
    f1 = 2 * prec * rec / np.maximum(prec + rec, 1e-12)
    t_c = float(thr[int(np.nanargmax(f1[:-1]))])
    t_a = base_rate
    if t_a >= t_c:
        t_a = t_c / 2

    def grade(p: np.ndarray) -> np.ndarray:
        return np.where(p < t_a, "A", np.where(p < t_c, "B", "C"))

    g_te = grade(p_te)

    def rate(mask: np.ndarray) -> float:
        return float(np.average(y_te[mask], weights=w_te[mask])) if mask.any() else float("nan")

    def share(mask: np.ndarray) -> float:
        return float(w_te[mask].sum() / w_te.sum())

    metrics = {
        "roc_auc": float(roc_auc_score(y_te, p_te, sample_weight=w_te)),
        "unconstrained_lr_roc_auc": float(roc_auc_score(y_te, p_lr_free, sample_weight=w_te)),
        "average_precision": float(average_precision_score(y_te, p_te, sample_weight=w_te)),
        "gbm_roc_auc": float(roc_auc_score(y_te, p_gb, sample_weight=w_te)),
        "gbm_average_precision": float(average_precision_score(y_te, p_gb, sample_weight=w_te)),
        "base_rate": float(np.average(y_te, weights=w_te)),
        "fail_rate_A": rate(g_te == "A"),
        "fail_rate_B": rate(g_te == "B"),
        "fail_rate_C": rate(g_te == "C"),
        "share_A": share(g_te == "A"),
        "share_B": share(g_te == "B"),
        "share_C": share(g_te == "C"),
        "recall_C": float(w_te[(g_te == "C") & (y_te == 1)].sum() / w_te[y_te == 1].sum()),
        "recall_BC": float(w_te[(g_te != "A") & (y_te == 1)].sum() / w_te[y_te == 1].sum()),
        "f1_C": float(f1_score(y_te, g_te == "C", sample_weight=w_te)),
        "test_positives": int(y_te.sum()),
        "test_rows": len(te),
    }
    print(json.dumps(metrics, indent=1))

    window = f"{dates[0]} to {dates[-1]}"
    spec = {
        "name": "rerack-hdd-risk",
        "version": 1,
        "created": dt.date.today().isoformat(),
        "source": "Backblaze Drive Stats (https://www.backblaze.com/cloud-storage/resources/hard-drive-test-data)",
        "data_window": window,
        "horizon_days": args.horizon,
        "transform": "log1p(min(raw, clip)), then (x - mean) / scale",
        "features": FEATURES,
        "clip": [float(c) for c in clip],
        "mean": [float(m) for m in mu],
        "scale": [float(s) for s in sd],
        "coef": [float(c) for c in coef],
        "intercept": float(intercept),
        "monotone_increasing": sorted(MONOTONE_UP),
        "thresholds": {"A": round(t_a, 6), "B": round(t_c, 6)},
        "train_rows": len(tr),
        "train_rows_weighted": float(tr["w"].sum()),
        "failures_in_window": len(fail_date),
        "metrics": metrics,
    }
    out = ROOT / "src/rerack/data/risk_model.json"
    out.write_text(json.dumps(spec, indent=1))
    (ROOT / "ml/metrics.json").write_text(json.dumps(metrics, indent=1))
    print(f"wrote {out}")

    # real held-out rows for the demo fleet
    cols = ["model", *SMART_COLS]
    pos = te[te["y"] == 1].sample(min(200, int(te["y"].sum())), random_state=args.seed)
    neg = te[te["y"] == 0].sample(600, random_state=args.seed)

    def rows(df: pd.DataFrame) -> list[dict]:
        recs = []
        for r in df[cols + ["date"]].to_dict("records"):
            rec = {k: (int(v) if k.startswith("smart_") else v) for k, v in r.items() if k != "date"}
            rec["_source"] = f"Backblaze Drive Stats, {r['date']}"
            recs.append(rec)
        return recs

    samples = {"source": spec["source"], "healthy": rows(neg), "failing": rows(pos)}
    (ROOT / "src/rerack/data/smart_samples.json").write_text(json.dumps(samples, indent=0))

    plots(y_te, p_te, p_gb, w_te, spec, ROOT / "docs/images")


def sigmoid(z: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(z, -50, 50)))


def fit_monotone_logistic(Z: np.ndarray, y: np.ndarray, w: np.ndarray, l2: float = 1.0):
    """Weighted L2 logistic regression with non-negative weights on error counters (L-BFGS-B)."""
    from scipy.optimize import minimize

    n, k = Z.shape
    wn = w / w.sum()

    def loss(theta):
        b, c = theta[0], theta[1:]
        z = Z @ c + b
        # log(1 + e^z) - y z, numerically stable
        ll = np.logaddexp(0, z) - y * z
        p = sigmoid(z)
        g = wn * (p - y)
        reg = l2 / (2 * w.sum())
        return float(wn @ ll + reg * c @ c), np.concatenate([[g.sum()], Z.T @ g + 2 * reg * c])

    bounds = [(None, None)] + [(0.0, None) if f in MONOTONE_UP else (None, None) for f in FEATURES]
    theta0 = np.zeros(k + 1)
    theta0[0] = np.log(max(np.average(y, weights=w), 1e-6) / (1 - np.average(y, weights=w)))
    res = minimize(loss, theta0, jac=True, method="L-BFGS-B", bounds=bounds, options={"maxiter": 5000})
    if not res.success:
        raise RuntimeError(f"optimizer failed: {res.message}")
    return res.x[1:], float(res.x[0])


def plots(y, p_lr, p_gb, w, spec, outdir: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    outdir.mkdir(parents=True, exist_ok=True)
    fig, axes = plt.subplots(1, 3, figsize=(15, 4.6), dpi=130)
    for p, name, color in (
        (p_lr, "Monotone logistic regression (shipped)", "#0f766e"),
        (p_gb, "Gradient boosting (reference)", "#9aa5a1"),
    ):
        fpr, tpr, _ = roc_curve(y, p, sample_weight=w)
        axes[0].plot(fpr, tpr, color=color, lw=2.2, label=f"{name}  AUC {roc_auc_score(y, p, sample_weight=w):.3f}")
        pr, rc, _ = precision_recall_curve(y, p, sample_weight=w)
        axes[1].plot(
            rc, pr, color=color, lw=2.2, label=f"{name}  AP {average_precision_score(y, p, sample_weight=w):.3f}"
        )
    axes[0].plot([0, 1], [0, 1], ls="--", color="#c9c9c9")
    axes[0].set(title="ROC, held-out drives", xlabel="False positive rate", ylabel="True positive rate")
    axes[1].set(title="Precision / recall", xlabel="Recall", ylabel="Precision", yscale="log")
    for ax in axes[:2]:
        ax.legend(loc="lower right" if ax is axes[0] else "upper right", fontsize=8, frameon=False)
    labels = {
        "smart_5_raw": "Reallocated",
        "smart_187_raw": "Uncorrectable",
        "smart_188_raw": "Cmd timeout",
        "smart_197_raw": "Pending",
        "smart_198_raw": "Offline unc.",
        "smart_199_raw": "CRC errors",
        "smart_9_raw": "Power-on hrs",
        "smart_12_raw": "Power cycles",
        "smart_193_raw": "Load cycles",
        "smart_194_raw": "Temperature",
        "smart_4_raw": "Start/stop",
        "smart_10_raw": "Spin retries",
        "capacity_tb": "Capacity",
    }
    order = np.argsort(spec["coef"])
    names = [labels[spec["features"][i]] for i in order]
    vals = [spec["coef"][i] for i in order]
    axes[2].barh(names, vals, color=["#c9372c" if v > 0 else "#22a06b" for v in vals])
    axes[2].axvline(0, color="#777", lw=0.8)
    axes[2].set(title="Model coefficients (+ raises failure risk)", xlabel="log-odds per std. dev.")
    for ax in axes:
        ax.spines[["top", "right"]].set_visible(False)
    fig.suptitle(
        f"ReRack drive risk model · Backblaze Drive Stats {spec['data_window']} · {spec['horizon_days']}-day horizon",
        fontsize=11,
    )
    fig.tight_layout()
    fig.savefig(outdir / "model-evaluation.png")
    print(f"wrote {outdir / 'model-evaluation.png'}")


if __name__ == "__main__":
    main()
