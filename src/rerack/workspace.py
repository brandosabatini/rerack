"""A decommissioning batch on disk.

<workspace>/
    batch.json        assets as collected (Redfish + smartctl)
    policy.json       triage policy overrides (optional)
    ledger.jsonl      signed, hash-chained sanitization certificates
    keys/signing.pem  Ed25519 site key (created on first use, mode 0600)
    media/            demo disk images (demo mode only)
"""

from __future__ import annotations

import datetime as dt
import json
import os
import secrets
from dataclasses import fields
from pathlib import Path
from typing import Any

from . import sanitize
from .ledger import Ledger, Signer, make_certificate
from .models import Asset, Disposition, Drive
from .risk import RiskModel
from .triage import AssetDecision, PartDecision, PlanSummary, Policy, plan

DEMO_IMAGE_BYTES = 256 * 1024


class WorkspaceError(RuntimeError):
    pass


class Workspace:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    # -- files ------------------------------------------------------------
    @property
    def batch_path(self) -> Path:
        return self.root / "batch.json"

    @property
    def ledger_path(self) -> Path:
        return self.root / "ledger.jsonl"

    @property
    def key_path(self) -> Path:
        return self.root / "keys" / "signing.pem"

    def exists(self) -> bool:
        return self.batch_path.exists()

    def init(self, name: str, assets: list[Asset], meta: dict[str, Any] | None = None) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        doc = {
            "name": name,
            "created": dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat(),
            "meta": meta or {},
            "assets": [a.to_dict() for a in assets],
        }
        _atomic_write(self.batch_path, json.dumps(doc, indent=1))

    def load(self) -> tuple[dict[str, Any], list[Asset]]:
        if not self.exists():
            raise WorkspaceError(f"no batch at {self.batch_path} (run `rerack scan` or `rerack demo` first)")
        doc = json.loads(self.batch_path.read_text())
        return doc, [Asset.from_dict(a) for a in doc["assets"]]

    def policy(self) -> Policy:
        p = self.root / "policy.json"
        if not p.exists():
            return Policy()
        raw = json.loads(p.read_text())
        known = {f.name for f in fields(Policy)}
        unknown = set(raw) - known
        if unknown:
            raise WorkspaceError(f"unknown policy keys: {sorted(unknown)}")
        return Policy(**raw)

    def signer(self) -> Signer:
        return Signer.load_or_create(self.key_path)

    def ledger(self, writable: bool = False) -> Ledger:
        return Ledger(self.ledger_path, self.signer() if writable else None)

    # -- planning ---------------------------------------------------------
    def plan(self, model: RiskModel | None = None) -> tuple[list[AssetDecision], PlanSummary]:
        _, assets = self.load()
        return plan(assets, self.policy(), model)

    def certificates(self) -> dict[str, dict[str, Any]]:
        """Latest ledger entry per drive serial."""
        out: dict[str, dict[str, Any]] = {}
        for e in self.ledger().entries():
            out[e["certificate"]["media"]["serial"]] = e
        return out

    def release_status(self, decisions: list[AssetDecision]) -> dict[str, str]:
        """For each data-bearing part: certified | pending | failed."""
        certs = self.certificates()
        status = {}
        for dec in decisions:
            for p in dec.parts:
                if not p.data_bearing:
                    continue
                e = certs.get(p.ref)
                if e is None:
                    status[p.ref] = "pending"
                elif e["certificate"]["verification"].get("passed"):
                    status[p.ref] = "certified"
                else:
                    status[p.ref] = "failed"
        return status

    # -- sanitization -------------------------------------------------------
    def record(
        self,
        asset: Asset,
        drive: Drive,
        part: PartDecision,
        plan_: sanitize.SanitizePlan,
        verification: sanitize.Verification,
        operator: dict[str, str],
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cert = make_certificate(
            asset_id=asset.asset_id,
            drive={**drive.__dict__, "media": drive.media.value, "protocol": drive.protocol.value},
            plan=plan_.to_dict(),
            verification=verification.to_dict(),
            destination=part.disposition.value if verification.passed else Disposition.DESTROY.value,
            grade=part.grade.value if part.grade else None,
            operator=operator,
            location=asset.location,
        )
        if extra:
            cert["notes"] = extra
        return self.ledger(writable=True).append(cert)

    def demo_sanitize(self, serial: str, operator: dict[str, str] | None = None) -> dict[str, Any]:
        """Sanitize the demo disk image standing in for drive ``serial``.

        Runs a real software overwrite + sampled read-back verification on a
        disk image file, then signs and records the certificate. The
        certificate states that the medium was a demo image.
        """
        decisions, _ = self.plan()
        for dec in decisions:
            for part in dec.parts:
                if part.kind == "drive" and part.ref == serial:
                    drive = next(d for d in dec.asset.drives if d.serial == serial)
                    img = self._demo_image(serial)
                    fp, ver = sanitize.clear_and_verify(img, samples=32)
                    plan_ = sanitize.SanitizePlan(
                        "Clear", "Software overwrite, single pass 0x00", "rerack.sanitize.overwrite", []
                    )
                    return self.record(
                        dec.asset,
                        drive,
                        part,
                        plan_,
                        ver,
                        operator or {"name": "demo operator", "organization": "ReRack demo"},
                        {"demo": True, "medium": f"disk image {img.name} ({fp.size} bytes) standing in for the drive"},
                    )
        raise WorkspaceError(f"no drive with serial {serial!r} in this batch")

    def _demo_image(self, serial: str) -> Path:
        media = self.root / "media"
        media.mkdir(parents=True, exist_ok=True)
        img = media / f"{_safe(serial)}.img"
        # fill with random "user data" + a recognisable header, like a real disk
        header = f"REALDATA serial={serial} customer-records.db ".encode() * 32
        img.write_bytes(header[:4096] + secrets.token_bytes(DEMO_IMAGE_BYTES - 4096))
        return img


def _safe(s: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in s)


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)
