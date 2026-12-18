"""ReRack web dashboard + JSON API + Prometheus metrics."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import __version__
from ..risk import FEATURE_LABELS, default_model
from ..sanitize import plan_for
from ..workspace import Workspace, WorkspaceError
from . import charts

HERE = Path(__file__).parent


def create_app(workspace: str | Path, demo: bool = False) -> FastAPI:
    ws = Workspace(workspace)
    app = FastAPI(title="ReRack", version=__version__, docs_url="/api/docs", redoc_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals.update(version=__version__, demo=demo, palette=charts.PALETTE)

    def state() -> dict[str, Any]:
        try:
            meta, _ = ws.load()
            decisions, summary = ws.plan()
        except WorkspaceError as e:
            raise HTTPException(503, str(e)) from e
        status = ws.release_status(decisions)
        certified_refs = {k for k, v in status.items() if v == "certified"}
        return {
            "meta": meta,
            "decisions": decisions,
            "summary": summary,
            "release": status,
            "certified_refs": certified_refs,
        }

    def find(decisions, asset_id: str):
        for d in decisions:
            if d.asset.asset_id == asset_id:
                return d
        raise HTTPException(404, f"asset {asset_id} not found")

    # -- HTML -----------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    def overview(request: Request):
        st = state()
        s = st["summary"]
        dispo = Counter()
        for d in st["decisions"]:
            for p in d.parts:
                dispo[p.disposition.value] += p.footprint.kg
        donut = charts.donut(
            [(k, round(dispo.get(k, 0), 1), charts.PALETTE[k]) for k in ("redeploy", "reuse", "recycle", "destroy")],
            f"{s.reused_kg / max(s.reused_kg + s.recycled_kg + s.destroyed_kg, 1):.0%}",
            "of mass reused",
        )
        grades = charts.donut(
            [(f"grade {g}", s.grade_counts[g], charts.PALETTE[g]) for g in "ABC"],
            str(s.drives_total),
            "drives graded",
        )
        drives_cmp = charts.compare_bars(
            [
                ("Shred-all policy", s.baseline_drives_destroyed, charts.PALETTE["destroy"]),
                ("ReRack plan", s.drives_destroyed, charts.PALETTE["reuse"]),
            ],
            "drives shredded",
        )
        certified = sum(1 for v in st["release"].values() if v == "certified")
        return templates.TemplateResponse(
            request,
            "overview.html",
            {
                **st,
                "s": s,
                "donut": donut,
                "grades": grades,
                "drives_cmp": drives_cmp,
                "certified": certified,
                "dispo_kg": dispo,
            },
        )

    @app.get("/assets", response_class=HTMLResponse)
    def assets(request: Request, disposition: str | None = None, q: str | None = None):
        st = state()
        rows = st["decisions"]
        if disposition:
            rows = [d for d in rows if d.disposition.value == disposition]
        if q:
            ql = q.lower()
            rows = [
                d
                for d in rows
                if ql in f"{d.asset.asset_id} {d.asset.serial} {d.asset.model} {d.asset.hostname}".lower()
            ]
        return templates.TemplateResponse(
            request, "assets.html", {**st, "rows": rows, "disposition": disposition or "", "q": q or ""}
        )

    @app.get("/assets/{asset_id}", response_class=HTMLResponse)
    def asset_detail(request: Request, asset_id: str):
        st = state()
        dec = find(st["decisions"], asset_id)
        drive_charts = {}
        plans = {}
        for p in dec.parts:
            if p.kind == "drive" and p.risk and p.risk.contributions:
                items = sorted(p.risk.contributions.items(), key=lambda kv: abs(kv[1]), reverse=True)[:6]
                drive_charts[p.ref] = charts.contributions([(FEATURE_LABELS.get(k, k), v) for k, v in items])
            if p.kind == "drive":
                drive = next(d for d in dec.asset.drives if d.serial == p.ref)
                plans[p.ref] = plan_for(drive, destroy=p.disposition.value == "destroy")
        return templates.TemplateResponse(
            request,
            "asset.html",
            {**st, "d": dec, "a": dec.asset, "drive_charts": drive_charts, "plans": plans, "model": default_model()},
        )

    @app.get("/certificates", response_class=HTMLResponse)
    def certificates(request: Request):
        st = state()
        entries = ws.ledger().entries()
        report = ws.ledger().verify()
        return templates.TemplateResponse(
            request,
            "certificates.html",
            {**st, "entries": list(reversed(entries)), "report": report, "key_id": ws.signer().key_id},
        )

    @app.get("/certificates/{serial}", response_class=HTMLResponse)
    def certificate(request: Request, serial: str):
        st = state()
        e = ws.ledger().find(serial)
        if not e:
            raise HTTPException(404, f"no certificate for {serial}")
        return templates.TemplateResponse(request, "certificate.html", {**st, "e": e})

    @app.get("/methodology", response_class=HTMLResponse)
    def methodology(request: Request):
        st = state()
        return templates.TemplateResponse(request, "methodology.html", {**st, "model": default_model()})

    # -- JSON API -------------------------------------------------------------
    @app.get("/api/summary")
    def api_summary():
        st = state()
        return {**st["summary"].to_dict(), "certified": sum(v == "certified" for v in st["release"].values())}

    @app.get("/api/plan")
    def api_plan():
        st = state()
        return [d.to_dict() for d in st["decisions"]]

    @app.get("/api/assets/{asset_id}")
    def api_asset(asset_id: str):
        return find(state()["decisions"], asset_id).to_dict()

    @app.get("/api/ledger/verify")
    def api_ledger_verify():
        return ws.ledger().verify().to_dict()

    @app.get("/api/certificates/{serial}")
    def api_certificate(serial: str):
        e = ws.ledger().find(serial)
        if not e:
            raise HTTPException(404, f"no certificate for {serial}")
        return e

    @app.post("/api/demo/sanitize/{serial}")
    def api_demo_sanitize(serial: str):
        if not demo:
            raise HTTPException(403, "demo sanitization is disabled; use `rerack wipe` on the wipe station")
        try:
            e = ws.demo_sanitize(serial)
        except WorkspaceError as ex:
            raise HTTPException(404, str(ex)) from ex
        return JSONResponse(e)

    @app.post("/api/demo/sanitize-asset/{asset_id}")
    def api_demo_sanitize_asset(asset_id: str):
        if not demo:
            raise HTTPException(403, "demo sanitization is disabled")
        dec = find(state()["decisions"], asset_id)
        done = [ws.demo_sanitize(p.ref)["certificate"]["certificate_id"] for p in dec.parts if p.data_bearing]
        return {"asset_id": asset_id, "certificates": done}

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "workspace": str(ws.root), "batch": ws.exists()}

    @app.get("/metrics", response_class=PlainTextResponse)
    def metrics():
        st = state()
        s = st["summary"]
        rel = Counter(st["release"].values())
        rep = ws.ledger().verify()
        lines = [
            "# HELP rerack_assets Servers in the decommissioning batch.",
            "# TYPE rerack_assets gauge",
            f"rerack_assets {s.assets}",
            "# HELP rerack_drives Drives by reuse grade.",
            "# TYPE rerack_drives gauge",
            *(f'rerack_drives{{grade="{g}"}} {n}' for g, n in s.grade_counts.items()),
            "# HELP rerack_mass_kg Mass by planned destination.",
            "# TYPE rerack_mass_kg gauge",
            f'rerack_mass_kg{{destination="reuse"}} {s.reused_kg}',
            f'rerack_mass_kg{{destination="recycle"}} {s.recycled_kg}',
            f'rerack_mass_kg{{destination="destroy"}} {s.destroyed_kg}',
            "# HELP rerack_avoided_co2e_kg Embodied emissions avoided by reuse (kg CO2e).",
            "# TYPE rerack_avoided_co2e_kg gauge",
            f"rerack_avoided_co2e_kg {s.avoided_co2e}",
            "# HELP rerack_release_status Data-bearing parts by sanitization status.",
            "# TYPE rerack_release_status gauge",
            *(f'rerack_release_status{{status="{k}"}} {rel.get(k, 0)}' for k in ("certified", "pending", "failed")),
            "# HELP rerack_ledger_ok 1 if the certificate ledger verifies.",
            "# TYPE rerack_ledger_ok gauge",
            f"rerack_ledger_ok {int(rep.ok)}",
        ]
        return "\n".join(lines) + "\n"

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if request.url.path.startswith("/api") or request.url.path in ("/metrics", "/healthz"):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        return templates.TemplateResponse(
            request, "error.html", {"code": exc.status_code, "detail": exc.detail}, status_code=exc.status_code
        )

    return app
