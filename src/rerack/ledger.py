"""Signed, hash-chained sanitization certificates.

Each certificate carries the fields of the NIST SP 800-88 sample
"Certificate of Sanitization" (media identity, category, technique, tool,
verification, destination, operator) and is

1. signed with an Ed25519 key held by the operator's site, and
2. appended to an append-only JSON-lines ledger in which every entry commits
   to the SHA-256 of the previous one.

Editing, deleting or reordering any past entry breaks the chain, and forging
a certificate requires the private key. A buyer of a reused drive can check
its certificate with only the public key.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

GENESIS = "0" * 64


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class Signer:
    def __init__(self, key: Ed25519PrivateKey) -> None:
        self._key = key
        self.public_key = key.public_key()
        raw = self.public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.key_id = sha256(raw)[:16]

    @classmethod
    def load_or_create(cls, path: str | Path) -> Signer:
        path = Path(path)
        if path.exists():
            key = serialization.load_pem_private_key(path.read_bytes(), password=None)
            if not isinstance(key, Ed25519PrivateKey):
                raise ValueError(f"{path} is not an Ed25519 private key")
            return cls(key)
        key = Ed25519PrivateKey.generate()
        path.parent.mkdir(parents=True, exist_ok=True)
        pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
        return cls(key)

    def public_pem(self) -> str:
        return self.public_key.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode()

    def sign(self, payload: bytes) -> str:
        return base64.b64encode(self._key.sign(payload)).decode()


def verify_signature(public_pem: str, payload: bytes, signature_b64: str) -> bool:
    key = serialization.load_pem_public_key(public_pem.encode())
    if not isinstance(key, Ed25519PublicKey):
        return False
    try:
        key.verify(base64.b64decode(signature_b64), payload)
        return True
    except (InvalidSignature, ValueError):
        return False


def make_certificate(
    *,
    asset_id: str,
    drive: dict[str, Any],
    plan: dict[str, Any],
    verification: dict[str, Any],
    destination: str,
    grade: str | None,
    operator: dict[str, str],
    location: str = "",
) -> dict[str, Any]:
    return {
        "certificate_id": str(uuid.uuid4()),
        "issued_at": dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat(),
        "standard": "NIST SP 800-88 Rev. 2 / IEEE 2883-2022",
        "operator": operator,
        "location": location,
        "asset_id": asset_id,
        "media": {
            "manufacturer": drive.get("manufacturer", ""),
            "model": drive.get("model", ""),
            "serial": drive["serial"],
            "media_type": drive.get("media", ""),
            "protocol": drive.get("protocol", ""),
            "capacity_bytes": drive.get("capacity_bytes", 0),
        },
        "sanitization": {
            "category": plan["category"],
            "technique": plan["technique"],
            "tool": plan["tool"],
        },
        "verification": verification,
        "reuse_grade": grade,
        "destination": destination,
    }


@dataclass
class ChainReport:
    ok: bool
    entries: int
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "entries": self.entries, "errors": self.errors}


class Ledger:
    def __init__(self, path: str | Path, signer: Signer | None = None) -> None:
        self.path = Path(path)
        self.signer = signer

    def entries(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out = []
        for i, line in enumerate(self.path.read_text().splitlines(), 1):
            if line.strip():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError as e:
                    raise ValueError(f"ledger line {i} is not valid JSON") from e
        return out

    def head(self) -> str:
        e = self.entries()
        return e[-1]["hash"] if e else GENESIS

    def append(self, certificate: dict[str, Any]) -> dict[str, Any]:
        if self.signer is None:
            raise RuntimeError("ledger opened read-only (no signer)")
        existing = self.entries()
        prev = existing[-1]["hash"] if existing else GENESIS
        body = {
            "seq": len(existing),
            "prev_hash": prev,
            "certificate": certificate,
            "key_id": self.signer.key_id,
            "public_key": self.signer.public_pem(),
        }
        body["signature"] = self.signer.sign(canonical(certificate))
        body["hash"] = sha256(canonical({k: body[k] for k in ("seq", "prev_hash", "certificate", "signature")}))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as f:
            f.write(json.dumps(body, sort_keys=True) + "\n")
        return body

    def find(self, serial: str) -> dict[str, Any] | None:
        hit = None
        for e in self.entries():
            if e["certificate"]["media"]["serial"] == serial:
                hit = e
        return hit

    def verify(self, trusted_public_pem: str | None = None) -> ChainReport:
        try:
            entries = self.entries()
        except ValueError as e:
            return ChainReport(False, 0, [str(e)])
        errors: list[str] = []
        prev = GENESIS
        for i, e in enumerate(entries):
            tag = f"entry {i}"
            try:
                if e["seq"] != i:
                    errors.append(f"{tag}: sequence number {e['seq']} out of order")
                if e["prev_hash"] != prev:
                    errors.append(f"{tag}: prev_hash does not match previous entry (chain broken)")
                expect = sha256(canonical({k: e[k] for k in ("seq", "prev_hash", "certificate", "signature")}))
                if e["hash"] != expect:
                    errors.append(f"{tag}: content hash mismatch (entry modified)")
                pem = trusted_public_pem or e["public_key"]
                if trusted_public_pem and e["public_key"].strip() != trusted_public_pem.strip():
                    errors.append(f"{tag}: signed by an untrusted key")
                if not verify_signature(pem, canonical(e["certificate"]), e["signature"]):
                    errors.append(f"{tag}: invalid signature")
                prev = e["hash"]
            except (KeyError, TypeError) as ex:
                errors.append(f"{tag}: malformed entry ({ex})")
        return ChainReport(not errors, len(entries), errors)
