from __future__ import annotations

import json
import os

from rerack import fleet
from rerack.cli import main
from rerack.mockbmc import MockBMCServer, asset_to_tree


def run(capsys, *argv):
    code = main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_end_to_end_demo_plan_wipe_verify(tmp_path, capsys):
    ws = str(tmp_path / "ws")
    code, out, _ = run(capsys, "-w", ws, "demo", "--servers", "10", "--seed", "3")
    assert code == 0 and "Crawled 10 simulated BMCs" in out

    code, out, _ = run(capsys, "-w", ws, "plan")
    assert code == 0 and "10 servers" in out

    code, out, _ = run(capsys, "-w", ws, "plan", "--json")
    plan = json.loads(out)
    serial = next(p["ref"] for a in plan["assets"] for p in a["parts"] if p["kind"] == "drive")

    code, out, _ = run(capsys, "-w", ws, "drive", serial)
    assert code == 0 and "grade" in out

    csv_path = tmp_path / "plan.csv"
    assert run(capsys, "-w", ws, "plan", "--csv", str(csv_path))[0] == 0
    assert csv_path.read_text().startswith("asset_id,kind,ref")

    img = tmp_path / "drive.img"
    img.write_bytes(b"customer data " * 4096 + os.urandom(512 * 1024))
    code, out, _ = run(capsys, "-w", ws, "wipe", "--device", str(img), "--serial", serial, "--method", "clear")
    assert code == 0 and "Dry run" in out and b"customer data" in img.read_bytes()

    code, out, _ = run(
        capsys,
        "-w",
        ws,
        "wipe",
        "--device",
        str(img),
        "--serial",
        serial,
        "--method",
        "clear",
        "--yes",
        "--operator",
        "tester",
    )
    assert code == 0 and "verification PASSED" in out
    assert img.read_bytes().count(0) == img.stat().st_size

    pub = tmp_path / "site.pub"
    code, out, _ = run(capsys, "-w", ws, "ledger", "pubkey")
    pub.write_text(out)
    code, out, _ = run(capsys, "-w", ws, "ledger", "verify", "--pubkey", str(pub))
    assert code == 0 and out.startswith("OK: 1 entries")


def test_purge_failure_is_recorded_as_failed(tmp_path, capsys, monkeypatch):
    ws = str(tmp_path / "ws")
    run(capsys, "-w", ws, "demo", "--servers", "3", "--seed", "5")
    plan = json.loads(run(capsys, "-w", ws, "plan", "--json")[1])
    serial = next(p["ref"] for a in plan["assets"] for p in a["parts"] if p["kind"] == "drive")
    img = tmp_path / "d.img"
    img.write_bytes(os.urandom(256 * 1024))

    class Res:
        returncode, stderr = 1, "hdparm: not supported"

    monkeypatch.setattr("rerack.cli.subprocess.run", lambda *a, **k: Res())
    code, out, err = run(capsys, "-w", ws, "wipe", "--device", str(img), "--serial", serial, "--yes")
    assert code == 3 and "verification FAILED" in out and "firmware sanitize failed" in err
    rep = json.loads(run(capsys, "-w", ws, "ledger", "verify", "--json")[1])
    assert rep["ok"] and rep["entries"] == 1  # the failure itself is on record


def test_scan_real_http_bmcs_with_auth_and_smart(tmp_path, capsys):
    assets, docs = fleet.generate(n=3, seed=9)
    smart_dir = tmp_path / "smart"
    smart_dir.mkdir()
    for i, d in enumerate(docs):
        (smart_dir / f"{i}.json").write_text(json.dumps(d))
    trees = {a.asset_id: asset_to_tree(a) for a in assets}
    ws = str(tmp_path / "ws")
    with MockBMCServer(trees, password="s3cret") as srv:
        urls = [srv.bmc_url(a.asset_id) for a in assets]
        listing = tmp_path / "bmcs.txt"
        listing.write_text("# rack 12\n" + "\n".join(urls[1:]) + "\n")
        code, out, err = run(
            capsys,
            "-w",
            ws,
            "scan",
            "--bmc",
            urls[0],
            "--bmc-file",
            str(listing),
            "--user",
            "root",
            "--password",
            "s3cret",
            "--smart",
            str(smart_dir),
        )
    assert code == 0, err
    assert out.count("ok   ") == 3
    assert f"{len(docs)} drives enriched" in out


def test_scan_reports_bad_bmc(tmp_path, capsys):
    code, _, err = run(capsys, "-w", str(tmp_path / "ws"), "scan", "--bmc", "http://127.0.0.1:9")
    assert code == 1 and "FAIL" in err


def test_wipe_refuses_unknown_device_and_serial(tmp_path, capsys):
    ws = str(tmp_path / "ws")
    run(capsys, "-w", ws, "demo", "--servers", "2")
    assert run(capsys, "-w", ws, "wipe", "--device", "/nonexistent", "--serial", "X")[0] == 1
    plan = json.loads(run(capsys, "-w", ws, "plan", "--json")[1])
    serial = plan["assets"][0]["parts"][0]["ref"]
    assert run(capsys, "-w", ws, "wipe", "--device", "/nonexistent", "--serial", serial)[0] == 2


def test_commands_without_batch(tmp_path, capsys):
    code, _, err = run(capsys, "-w", str(tmp_path / "none"), "plan")
    assert code == 1 and "no batch" in err
