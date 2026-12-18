from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from rerack.web.app import create_app


@pytest.fixture
def client(workspace):
    return TestClient(create_app(workspace.root, demo=True))


def first_drive(client):
    plan = client.get("/api/plan").json()
    for a in plan:
        for p in a["parts"]:
            if p["kind"] == "drive":
                return a, p
    raise AssertionError("no drive")


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/assets",
        "/assets?disposition=redeploy",
        "/assets?q=dell",
        "/certificates",
        "/methodology",
        "/api/docs",
        "/healthz",
        "/static/style.css",
        "/static/logo.svg",
    ],
)
def test_pages_render(client, path):
    r = client.get(path)
    assert r.status_code == 200, r.text[:500]


def test_overview_shows_kpis(client):
    html = client.get("/").text
    assert "Drives saved from the shredder" in html and "Embodied CO₂e avoided" in html
    assert "<svg" in html


def test_asset_page_explains_drives(client):
    a, _ = first_drive(client)
    html = client.get(f"/assets/{a['asset_id']}").text
    assert a["asset_id"] in html and "Grade" in html
    assert "Purge" in html or "Destroy" in html


def test_api_summary_matches_plan(client):
    s = client.get("/api/summary").json()
    plan = client.get("/api/plan").json()
    assert s["assets"] == len(plan)
    drives = [p for a in plan for p in a["parts"] if p["kind"] == "drive"]
    assert s["drives_total"] == len(drives)
    assert s["drives_destroyed"] == sum(p["disposition"] == "destroy" for p in drives)
    assert s["certified"] == 0


def test_demo_sanitize_issues_verifiable_certificate(client):
    a, p = first_drive(client)
    r = client.post(f"/api/demo/sanitize/{p['ref']}")
    assert r.status_code == 200
    entry = r.json()
    assert entry["certificate"]["verification"]["passed"] is True
    assert entry["certificate"]["media"]["serial"] == p["ref"]
    assert client.get("/api/ledger/verify").json() == {"ok": True, "entries": 1, "errors": []}
    assert client.get(f"/api/certificates/{p['ref']}").status_code == 200
    assert p["ref"] in client.get(f"/certificates/{p['ref']}").text
    assert client.get("/api/summary").json()["certified"] == 1
    r = client.post(f"/api/demo/sanitize-asset/{a['asset_id']}")
    assert r.status_code == 200 and len(r.json()["certificates"]) >= 1
    assert client.get("/api/ledger/verify").json()["ok"] is True


def test_metrics_are_prometheus_text(client):
    body = client.get("/metrics").text
    assert "# TYPE rerack_avoided_co2e_kg gauge" in body
    assert 'rerack_drives{grade="A"}' in body
    assert "rerack_ledger_ok 1" in body
    for line in body.splitlines():
        if line and not line.startswith("#"):
            name, value = line.rsplit(" ", 1)
            float(value)


def test_errors(client, workspace):
    assert client.get("/assets/NOPE").status_code == 404
    assert "not found" in client.get("/assets/NOPE").text
    assert client.get("/api/assets/NOPE").json()["detail"].startswith("asset")
    assert client.post("/api/demo/sanitize/NOPE").status_code == 404
    assert client.get("/api/certificates/NOPE").status_code == 404
    prod = TestClient(create_app(workspace.root, demo=False))
    assert prod.post("/api/demo/sanitize/x").status_code == 403


def test_missing_batch_is_503(tmp_path):
    c = TestClient(create_app(tmp_path / "empty"))
    assert c.get("/").status_code == 503
    assert c.get("/healthz").json()["batch"] is False
