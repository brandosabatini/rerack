"""Drive reuse-risk scoring.

HDDs (and SATA SSDs that expose classic SMART counters) are scored by a
logistic-regression model trained on the public Backblaze Drive Stats data
set (see ``ml/train.py``). The model ships as a small JSON file, so scoring
needs no ML libraries at runtime and every prediction can be explained as a
sum of per-feature contributions.

NVMe drives are graded by the NVMe health log (wear and spare capacity), with
rules that follow the NVMe specification's own warning semantics.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any

from .models import Drive, Grade, MediaType, Protocol

FEATURE_LABELS = {
    "smart_5_raw": "Reallocated sectors",
    "smart_187_raw": "Reported uncorrectable errors",
    "smart_188_raw": "Command timeouts",
    "smart_197_raw": "Pending sectors",
    "smart_198_raw": "Offline uncorrectable sectors",
    "smart_199_raw": "Interface CRC errors",
    "smart_9_raw": "Power-on hours",
    "smart_12_raw": "Power cycles",
    "smart_193_raw": "Head load cycles",
    "smart_194_raw": "Temperature (C)",
    "smart_4_raw": "Start/stop count",
    "smart_10_raw": "Spin retries",
    "capacity_tb": "Capacity (TB)",
}


@dataclass
class RiskResult:
    probability: float  # P(failure within the model horizon)
    grade: Grade
    method: str  # "model" | "ssd-rules" | "override"
    reasons: list[str] = field(default_factory=list)
    contributions: dict[str, float] = field(default_factory=dict)  # log-odds per feature

    def to_dict(self) -> dict[str, Any]:
        return {
            "probability": round(self.probability, 5),
            "grade": self.grade.value,
            "method": self.method,
            "reasons": self.reasons,
            "contributions": {k: round(v, 4) for k, v in self.contributions.items()},
        }


class RiskModel:
    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.features: list[str] = spec["features"]
        self.mean: list[float] = spec["mean"]
        self.scale: list[float] = spec["scale"]
        self.coef: list[float] = spec["coef"]
        self.intercept: float = spec["intercept"]
        self.clip: list[float] = spec.get("clip", [math.inf] * len(self.features))
        self.threshold_a: float = spec["thresholds"]["A"]
        self.threshold_b: float = spec["thresholds"]["B"]
        self.horizon_days: int = spec.get("horizon_days", 30)
        if not (len(self.features) == len(self.mean) == len(self.scale) == len(self.coef)):
            raise ValueError("model spec arrays have inconsistent lengths")
        if not 0 < self.threshold_a <= self.threshold_b < 1:
            raise ValueError("thresholds must satisfy 0 < A <= B < 1")

    @classmethod
    def load(cls, path: str | Path | None = None) -> RiskModel:
        if path is None:
            text = resources.files("rerack.data").joinpath("risk_model.json").read_text()
        else:
            text = Path(path).read_text()
        return cls(json.loads(text))

    def vector(self, drive: Drive) -> list[float]:
        values = []
        for name, cap in zip(self.features, self.clip, strict=True):
            if name == "capacity_tb":
                v = drive.capacity_tb
            elif name == "smart_9_raw" and name not in drive.smart and drive.power_on_hours is not None:
                v = drive.power_on_hours
            else:
                v = drive.smart.get(name, 0.0)
            v = max(0.0, min(float(v), cap))
            values.append(math.log1p(v))
        return values

    def predict(self, drive: Drive) -> tuple[float, dict[str, float]]:
        x = self.vector(drive)
        contrib = {}
        z = self.intercept
        for name, xi, mu, sd, w in zip(self.features, x, self.mean, self.scale, self.coef, strict=True):
            c = w * (xi - mu) / (sd or 1.0)
            contrib[name] = c
            z += c
        p = 1.0 / (1.0 + math.exp(-max(min(z, 50.0), -50.0)))
        return p, contrib

    def grade_for(self, p: float) -> Grade:
        if p < self.threshold_a:
            return Grade.A
        if p < self.threshold_b:
            return Grade.B
        return Grade.C


@lru_cache(maxsize=1)
def default_model() -> RiskModel:
    return RiskModel.load()


def _ssd_rules(drive: Drive) -> RiskResult:
    """Wear/spare rules for flash, from the NVMe health log or the BMC's life-left %."""
    n = drive.nvme
    used = n.get("percentage_used", 100 - (drive.life_left_pct if drive.life_left_pct is not None else 100))
    spare = n.get("available_spare", 100.0)
    errors = n.get("media_errors", 0.0) + drive.smart.get("smart_187_raw", 0.0)
    warning = n.get("critical_warning", 0.0)
    reasons = []
    if warning:
        reasons.append("NVMe critical warning flag set")
    if errors > 0:
        reasons.append(f"{int(errors)} media/data-integrity errors")
    if spare < 10:
        reasons.append(f"available spare {spare:.0f}% (< 10%)")
    if used >= 90:
        reasons.append(f"endurance {used:.0f}% used")
    if reasons:
        return RiskResult(0.9, Grade.C, "ssd-rules", reasons)
    if used >= 60 or spare < 50:
        return RiskResult(
            0.2, Grade.B, "ssd-rules", [f"endurance {used:.0f}% used, spare {spare:.0f}%: fine for light duty"]
        )
    return RiskResult(0.02, Grade.A, "ssd-rules", [f"endurance {used:.0f}% used, spare {spare:.0f}%"])


def assess(drive: Drive, model: RiskModel | None = None) -> RiskResult:
    """Grade one drive for reuse."""
    if drive.failure_predicted or drive.health == "Critical":
        return RiskResult(1.0, Grade.C, "override", ["drive itself predicts failure (SMART/BMC status)"])

    if drive.protocol is Protocol.NVME or drive.media is MediaType.SSD:
        # Flash wears out by writes, not by the mechanical failure modes the HDD model learned.
        if not drive.nvme and drive.life_left_pct is None:
            return RiskResult(0.5, Grade.B, "ssd-rules", ["no wear telemetry: limited to non-critical reuse"])
        return _ssd_rules(drive)

    model = model or default_model()
    if not drive.smart and drive.power_on_hours is None:
        result = RiskResult(0.5, Grade.B, "model", ["no SMART telemetry captured: limited to non-critical reuse"])
        if drive.health == "Warning":
            result.grade = Grade.C
            result.reasons.append("BMC reports Warning health")
        return result

    p, contrib = model.predict(drive)
    grade = model.grade_for(p)
    top = sorted(contrib.items(), key=lambda kv: kv[1], reverse=True)
    reasons = []
    for name, c in top[:3] if grade is not Grade.A else []:
        if c > 0.15:
            raw = drive.smart.get(name, drive.power_on_hours if name == "smart_9_raw" else None)
            label = FEATURE_LABELS.get(name, name)
            reasons.append(f"{label} = {raw:g} raises risk" if raw is not None else f"{label} raises risk")
    if drive.health == "Warning" and grade is Grade.A:
        grade = Grade.B
        reasons.append("BMC reports Warning health: capped at grade B")
    if not reasons:
        reasons.append("no SMART warning signs")
    return RiskResult(p, grade, "model", reasons, contrib)
