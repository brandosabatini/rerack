from __future__ import annotations

import math

from rerack.models import Dimm, Disposition, Drive, MediaType, Protocol
from rerack.triage import Policy, decide, plan

from .conftest import make_asset

POLICY = Policy(current_year=2026)


def by_kind(dec, kind):
    return [p for p in dec.parts if p.kind == kind]


def test_young_healthy_server_is_redeployed():
    dec = decide(make_asset(year=2022), POLICY)
    assert dec.disposition is Disposition.REDEPLOY
    assert all(p.disposition is Disposition.REDEPLOY for p in dec.parts)


def test_old_server_is_harvested_and_platform_recycled():
    dec = decide(make_asset(year=2016), POLICY)
    assert dec.disposition is Disposition.REUSE
    assert "10 years old" in dec.reasons[0]
    assert all(p.disposition is Disposition.REUSE for p in by_kind(dec, "dimm"))
    assert by_kind(dec, "platform")[0].disposition is Disposition.RECYCLE
    assert all(p.disposition is Disposition.RECYCLE for p in by_kind(dec, "cpu"))  # 10 > 9 years


def test_ddr3_and_small_or_faulty_dimms_are_recycled():
    a = make_asset(year=2014, dimm_type="DDR3")
    assert all(p.disposition is Disposition.RECYCLE for p in by_kind(decide(a, POLICY), "dimm"))
    a = make_asset(year=2018)
    a.dimms = [Dimm("A1", 4, "DDR4"), Dimm("A2", 32, "DDR4", correctable_errors=5000), Dimm("A3", 32, "DDR4")]
    dims = by_kind(decide(a, POLICY), "dimm")
    assert [p.disposition for p in dims] == [Disposition.RECYCLE, Disposition.RECYCLE, Disposition.REUSE]


def test_uncorrectable_memory_blocks_redeploy():
    a = make_asset(year=2023)
    a.dimms[0].uncorrectable_errors = 1
    assert decide(a, POLICY).disposition is Disposition.REUSE


def test_failing_drive_is_destroyed_even_in_redeployed_server(healthy_drive, failing_drive):
    dec = decide(make_asset(year=2023, drives=[healthy_drive, failing_drive]), POLICY)
    assert dec.disposition is Disposition.REDEPLOY
    d = {p.ref: p for p in by_kind(dec, "drive")}
    assert d["HDD-GOOD"].disposition is Disposition.REDEPLOY
    assert d["HDD-BAD"].disposition is Disposition.DESTROY
    assert all(p.data_bearing for p in d.values())


def test_policy_can_forbid_grade_b(healthy_drive):
    healthy_drive.health = "Warning"  # -> grade B
    strict = Policy(current_year=2026, allow_grade_b=False)
    (p,) = by_kind(decide(make_asset(year=2016, drives=[healthy_drive]), strict), "drive")
    assert p.disposition is Disposition.DESTROY


def test_unknown_age_is_not_redeployed():
    assert decide(make_asset(year=None), POLICY).disposition is Disposition.REUSE


def test_mass_is_conserved():
    a = make_asset(year=2016)
    dec = decide(a, POLICY)
    assert math.isclose(sum(p.footprint.kg for p in dec.parts), a.weight_kg, rel_tol=1e-9)


def test_summary_accounting(healthy_drive, failing_drive):
    ssd = Drive(
        "NV1",
        media=MediaType.SSD,
        protocol=Protocol.NVME,
        capacity_bytes=3_840_000_000_000,
        nvme={"percentage_used": 3, "available_spare": 100},
    )
    assets = [
        make_asset(asset_id="A", serial="S1", year=2023, drives=[healthy_drive, failing_drive]),
        make_asset(asset_id="B", serial="S2", year=2015, drives=[ssd]),
    ]
    decisions, s = plan(assets, POLICY)
    assert s.assets == 2 and s.redeployed == 1 and s.harvested == 1
    assert s.drives_total == 3 and s.drives_reused == 2 and s.drives_destroyed == 1
    assert s.baseline_drives_destroyed == 3
    assert s.grade_counts == {"A": 2, "B": 0, "C": 1}
    total_mass = sum(a.weight_kg for a in assets)
    assert math.isclose(s.reused_kg + s.recycled_kg + s.destroyed_kg, total_mass, abs_tol=0.2)
    reused_co2 = sum(d.reused.co2e for d in decisions)
    assert math.isclose(s.avoided_co2e, round(reused_co2 * POLICY.displacement, 1), abs_tol=0.1)
    # a reused 3.84 TB SSD alone avoids > 300 kg CO2e of manufacturing
    assert reused_co2 > 300
