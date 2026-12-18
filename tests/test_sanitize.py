from __future__ import annotations

import os

import pytest

from rerack import sanitize
from rerack.models import Drive, MediaType, Protocol


@pytest.fixture
def disk(tmp_path):
    p = tmp_path / "disk.img"
    p.write_bytes(b"SECRET" * 1000 + os.urandom(1024 * 1024))
    return p


def test_clear_and_verify_passes_and_destroys_data(disk):
    fp, ver = sanitize.clear_and_verify(disk, samples=64)
    assert ver.passed and ver.unchanged == 0 and ver.nonuniform == 0
    data = disk.read_bytes()
    assert b"SECRET" not in data and data.count(0) == len(data)
    assert fp.size == len(data)
    assert 0 in fp.offsets and (fp.size // 4096 - 1) * 4096 in fp.offsets


def test_verify_fails_when_nothing_was_erased(disk):
    fp = sanitize.fingerprint(disk, samples=64)
    ver = sanitize.verify(disk, fp, expect_uniform=True)
    assert not ver.passed and ver.unchanged > 0 and ver.notes


def test_verify_detects_partial_wipe(disk):
    fp = sanitize.fingerprint(disk, samples=128, seed=1)
    size = disk.stat().st_size
    with open(disk, "r+b") as f:  # wipe only the first half
        f.write(b"\0" * (size // 2))
    ver = sanitize.verify(disk, fp, expect_uniform=True)
    assert not ver.passed and ver.unchanged > 0


def test_block_erase_style_result_passes_without_uniformity(disk):
    fp = sanitize.fingerprint(disk, samples=64)
    disk.write_bytes(os.urandom(disk.stat().st_size))  # crypto-erase leaves random-looking data
    assert sanitize.verify(disk, fp, expect_uniform=False).passed
    assert not sanitize.verify(disk, fp, expect_uniform=True).passed


def test_overwrite_reports_progress(disk):
    seen = []
    n = sanitize.overwrite(disk, chunk=65536, progress=lambda d, t: seen.append((d, t)))
    assert n == disk.stat().st_size and seen[-1] == (n, n)


@pytest.mark.parametrize(
    ("media", "proto", "tool", "needle"),
    [
        (MediaType.HDD, Protocol.SATA, "hdparm", "--security-erase"),
        (MediaType.SSD, Protocol.SATA, "hdparm", "--sanitize-block-erase"),
        (MediaType.HDD, Protocol.SAS, "sg3_utils", "sg_sanitize --overwrite"),
        (MediaType.SSD, Protocol.SAS, "sg3_utils", "sg_sanitize --block"),
        (MediaType.SSD, Protocol.NVME, "nvme-cli", "nvme sanitize"),
    ],
)
def test_purge_plan_per_interface(media, proto, tool, needle):
    p = sanitize.plan_for(Drive("X", media=media, protocol=proto), "/dev/sdz")
    assert p.category == "Purge" and p.tool == tool
    assert any(needle in c for c in p.commands)


def test_destroy_plan():
    assert sanitize.plan_for(Drive("X"), destroy=True).category == "Destroy"
