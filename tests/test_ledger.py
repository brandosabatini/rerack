from __future__ import annotations

import json

import pytest

from rerack.ledger import Ledger, Signer, make_certificate


def cert(serial: str) -> dict:
    return make_certificate(
        asset_id="A1",
        drive={"serial": serial, "model": "M", "media": "HDD", "protocol": "SATA", "capacity_bytes": 1},
        plan={"category": "Purge", "technique": "ATA SECURITY ERASE UNIT", "tool": "hdparm"},
        verification={"passed": True, "samples": 10},
        destination="reuse",
        grade="A",
        operator={"name": "op"},
    )


@pytest.fixture
def ledger(tmp_path):
    lg = Ledger(tmp_path / "ledger.jsonl", Signer.load_or_create(tmp_path / "k.pem"))
    for s in ("D1", "D2", "D3"):
        lg.append(cert(s))
    return lg


def rewrite(lg: Ledger, entries: list[dict]) -> None:
    lg.path.write_text("".join(json.dumps(e) + "\n" for e in entries))


def test_valid_chain(ledger):
    rep = ledger.verify()
    assert rep.ok and rep.entries == 3
    assert ledger.find("D2")["seq"] == 1
    assert ledger.entries()[1]["prev_hash"] == ledger.entries()[0]["hash"]


def test_key_is_persisted_with_private_permissions(tmp_path):
    s1 = Signer.load_or_create(tmp_path / "k.pem")
    s2 = Signer.load_or_create(tmp_path / "k.pem")
    assert s1.key_id == s2.key_id
    assert (tmp_path / "k.pem").stat().st_mode & 0o777 == 0o600


def test_detects_modified_certificate(ledger):
    e = ledger.entries()
    e[1]["certificate"]["verification"]["passed"] = False
    rewrite(ledger, e)
    rep = ledger.verify()
    assert not rep.ok and any("invalid signature" in x for x in rep.errors)


def test_detects_deleted_entry(ledger):
    e = ledger.entries()
    rewrite(ledger, [e[0], e[2]])
    rep = ledger.verify()
    assert not rep.ok and any("chain broken" in x or "out of order" in x for x in rep.errors)


def test_detects_resigned_forgery_with_other_key(ledger, tmp_path):
    e = ledger.entries()
    trusted = ledger.signer.public_pem()
    forger = Ledger(tmp_path / "forged.jsonl", Signer.load_or_create(tmp_path / "evil.pem"))
    for x in e:
        c = x["certificate"]
        c["destination"] = "reuse"
        forger.append(c)
    assert forger.verify().ok  # self-consistent...
    rep = forger.verify(trusted_public_pem=trusted)  # ...but not signed by the site key
    assert not rep.ok and any("untrusted key" in x for x in rep.errors)


def test_garbage_line(ledger):
    ledger.path.write_text(ledger.path.read_text() + "{not json\n")
    assert not ledger.verify().ok


def test_read_only_ledger_cannot_append(tmp_path):
    with pytest.raises(RuntimeError):
        Ledger(tmp_path / "x.jsonl").append({})
