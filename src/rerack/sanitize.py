"""Media sanitization planning, execution and verification.

Terminology follows NIST SP 800-88 Rev. 2 (Sept 2025): **Clear**, **Purge**
and **Destroy**. Rev. 2 points to IEEE 2883-2022 for the media-specific
techniques, which are what ``plan_for`` returns:

=========  ========  =============================================  ==============
Protocol   Media     Technique (IEEE 2883 Purge)                    Tool
=========  ========  =============================================  ==============
SATA       HDD       ATA SANITIZE OVERWRITE / SECURITY ERASE UNIT   hdparm
SATA       SSD       ATA SANITIZE BLOCK ERASE                       hdparm
SAS        HDD       SCSI SANITIZE OVERWRITE                        sg_sanitize
SAS        SSD       SCSI SANITIZE BLOCK ERASE                      sg_sanitize
NVMe       SSD       NVMe Sanitize (Block Erase)                    nvme-cli
=========  ========  =============================================  ==============

Firmware commands are only *planned* here, never executed implicitly. The
one technique this module executes itself is a software overwrite (NIST
**Clear**) of a file or block device, used for media without a working
firmware sanitize and for the end-to-end demo and tests. Verification reads
a random sample of blocks before and after and proves none survived.
"""

from __future__ import annotations

import hashlib
import os
import random
import secrets
import stat
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .models import Drive, MediaType, Protocol

BLOCK = 4096


@dataclass
class SanitizePlan:
    category: str  # Clear | Purge | Destroy
    technique: str
    tool: str
    commands: list[str]
    reference: str = "NIST SP 800-88r2; IEEE 2883-2022"

    def to_dict(self) -> dict:
        return asdict(self)


def plan_for(drive: Drive, device: str = "/dev/sdX", destroy: bool = False) -> SanitizePlan:
    """Return the firmware sanitize commands for ``drive`` on ``device``."""
    if destroy:
        return SanitizePlan(
            "Destroy",
            "Shred / disintegrate (after a Purge attempt)",
            "certified destruction vendor",
            [f"# attempt purge first, then hand {drive.serial} to the destruction vendor"],
        )
    if drive.protocol is Protocol.NVME:
        dev = device if "nvme" in device else "/dev/nvme0n1"
        return SanitizePlan(
            "Purge",
            "NVMe Sanitize, Block Erase",
            "nvme-cli",
            [f"nvme sanitize {dev} --sanact=2", f"nvme sanitize-log {dev}"],
        )
    if drive.protocol is Protocol.SAS:
        if drive.media is MediaType.SSD:
            return SanitizePlan("Purge", "SCSI SANITIZE, Block Erase", "sg3_utils", [f"sg_sanitize --block {device}"])
        return SanitizePlan(
            "Purge", "SCSI SANITIZE, Overwrite", "sg3_utils", [f"sg_sanitize --overwrite --zero {device}"]
        )
    if drive.media is MediaType.SSD:
        return SanitizePlan(
            "Purge",
            "ATA SANITIZE, Block Erase",
            "hdparm",
            [
                f"hdparm --yes-i-know-what-i-am-doing --sanitize-block-erase {device}",
                f"hdparm --sanitize-status {device}",
            ],
        )
    return SanitizePlan(
        "Purge",
        "ATA SECURITY ERASE UNIT",
        "hdparm",
        [
            f"hdparm --user-master u --security-set-pass rerack {device}",
            f"hdparm --user-master u --security-erase rerack {device}",
        ],
    )


# --- verification ------------------------------------------------------------


@dataclass
class Fingerprint:
    """Hashes of randomly sampled blocks, taken before sanitization."""

    size: int
    offsets: list[int]
    digests: list[str]

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Verification:
    passed: bool
    samples: int
    unchanged: int  # sampled blocks still identical to pre-wipe content
    nonuniform: int  # sampled blocks that are not a single repeated byte
    method: str
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _size(path: str | Path) -> int:
    st = os.stat(path)
    if stat.S_ISBLK(st.st_mode):
        with open(path, "rb") as f:
            return f.seek(0, os.SEEK_END)
    return st.st_size


def _read_block(f, offset: int) -> bytes:
    f.seek(offset)
    return f.read(BLOCK)


def fingerprint(path: str | Path, samples: int = 256, seed: int | None = None) -> Fingerprint:
    size = _size(path)
    nblocks = max(size // BLOCK, 1)
    rng = secrets.SystemRandom() if seed is None else random.Random(seed)
    k = min(samples, nblocks)
    # always include first and last block (partition tables, backup GPT)
    chosen = sorted({0, nblocks - 1, *rng.sample(range(nblocks), k)})
    offsets = [b * BLOCK for b in chosen]
    with open(path, "rb") as f:
        digests = [hashlib.sha256(_read_block(f, o)).hexdigest() for o in offsets]
    return Fingerprint(size, offsets, digests)


def verify(path: str | Path, before: Fingerprint, expect_uniform: bool) -> Verification:
    """Re-read the sampled blocks and check none of the old content remains.

    ``expect_uniform`` is True for overwrite techniques (every block must be a
    single repeated byte, e.g. all 0x00); False for block-erase / crypto
    erase, whose post-state is vendor-defined.
    """
    unchanged = nonuniform = 0
    notes = []
    with open(path, "rb") as f:
        for off, old in zip(before.offsets, before.digests, strict=True):
            blk = _read_block(f, off)
            if hashlib.sha256(blk).hexdigest() == old and blk.count(blk[:1]) != len(blk):
                unchanged += 1
            if blk and blk.count(blk[:1]) != len(blk):
                nonuniform += 1
    if unchanged:
        notes.append(f"{unchanged} sampled block(s) still hold pre-sanitization data")
    if expect_uniform and nonuniform:
        notes.append(f"{nonuniform} sampled block(s) are not uniform after overwrite")
    passed = unchanged == 0 and (not expect_uniform or nonuniform == 0)
    method = (
        f"random-sample read-back of {len(before.offsets)} x {BLOCK} B blocks "
        f"({'uniform-pattern + ' if expect_uniform else ''}pre/post SHA-256 comparison)"
    )
    return Verification(passed, len(before.offsets), unchanged, nonuniform, method, notes)


# --- software Clear ------------------------------------------------------------


def overwrite(
    path: str | Path,
    pattern: int = 0x00,
    chunk: int = 4 * 1024 * 1024,
    progress: Callable[[int, int], None] | None = None,
) -> int:
    """Overwrite every byte of ``path`` with ``pattern`` (NIST Clear). Returns bytes written."""
    size = _size(path)
    buf = bytes([pattern]) * chunk
    written = 0
    with open(path, "r+b", buffering=0) as f:
        while written < size:
            n = min(chunk, size - written)
            f.write(buf[:n])
            written += n
            if progress:
                progress(written, size)
        f.flush()
        os.fsync(f.fileno())
    return written


def clear_and_verify(path: str | Path, samples: int = 256) -> tuple[Fingerprint, Verification]:
    """Fingerprint, software-overwrite with zeros, then verify. For files/block devices."""
    fp = fingerprint(path, samples)
    overwrite(path)
    return fp, verify(path, fp, expect_uniform=True)
