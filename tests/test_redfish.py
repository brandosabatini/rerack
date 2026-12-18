from __future__ import annotations

import pytest

from rerack.mockbmc import MockBMCServer, asset_to_tree, load_mockup_dir
from rerack.models import MediaType, Protocol
from rerack.redfish import RedfishClient, RedfishError

from .conftest import FIXTURES, make_asset


@pytest.fixture(scope="module")
def dmtf():
    tree = load_mockup_dir(FIXTURES / "dmtf-public-rackmount1")
    with MockBMCServer({"rack1": tree}, password="calvin") as srv:
        yield srv


def test_crawls_official_dmtf_mockup(dmtf):
    with RedfishClient(dmtf.bmc_url("rack1"), "root", "calvin") as c:
        assets = c.collect()
    assert len(assets) == 1
    a = assets[0]
    assert a.serial == "437XR1138R2"
    assert a.asset_id == "Chicago-45Z-2381"
    assert a.manufacturer == "Contoso"
    assert a.hostname == "web483"
    assert a.year == 2017  # from BiosVersion "P79 v1.45 (12/06/2017)"
    # the mockup has CPU1 (enabled), CPU2 (socket empty: State=Absent) and an FPGA: only CPU1 counts
    assert [c.socket for c in a.cpus] == ["CPU 1"]
    assert a.cpus[0].cores == 8 and a.cpus[0].max_mhz == 3700
    # DIMM4 slot is empty (State=Absent)
    assert len(a.dimms) == 3 and a.memory_gb == 96
    assert all(d.device_type == "DDR4" for d in a.dimms)
    # SimpleStorage fallback: 2 present devices, 2 absent bays skipped
    assert len(a.drives) == 2
    assert {d.capacity_bytes for d in a.drives} == {8 * 10**12, 4 * 10**12}
    assert {d.health for d in a.drives} == {"OK", "Warning"}
    assert all(d.protocol is Protocol.SATA for d in a.drives)
    assert a.weight_kg == 15.31
    assert a.avg_power_w == 319
    assert a.location == "North/WEB43/12"
    assert [(p.capacity_w, p.health) for p in a.psus] == [(800, "Warning")]
    assert a.source.startswith("redfish:http://127.0.0.1")


def test_bad_password_is_reported(dmtf):
    with RedfishClient(dmtf.bmc_url("rack1"), "root", "wrong") as c, pytest.raises(RedfishError, match="401"):
        c.collect()


def test_unknown_bmc_and_unreachable_host(dmtf):
    with RedfishClient(dmtf.bmc_url("nope"), "root", "calvin") as c, pytest.raises(RedfishError, match="404"):
        c.collect()
    with RedfishClient("http://127.0.0.1:9", timeout=1) as c, pytest.raises(RedfishError):
        c.collect()


def test_rejects_non_http_url():
    with pytest.raises(ValueError):
        RedfishClient("ftp://bmc")


def test_round_trip_through_rendered_redfish_tree():
    src = make_asset(year=2019)
    src.dimms[0].correctable_errors = 42
    with MockBMCServer({"n1": asset_to_tree(src)}) as srv, RedfishClient(srv.bmc_url("n1")) as c:
        (got,) = c.collect()
    assert got.serial == src.serial and got.asset_id == src.asset_id
    assert got.year == 2019
    assert got.weight_kg == src.weight_kg and got.avg_power_w == src.avg_power_w
    assert got.location == src.location
    assert [c.cores for c in got.cpus] == [20, 20]
    assert got.memory_gb == src.memory_gb
    assert got.dimms[0].correctable_errors == 42
    assert len(got.psus) == 2 and got.psus[0].capacity_w == 1100
    (d,) = got.drives
    assert d.serial == "HDD-GOOD" and d.media is MediaType.HDD and d.protocol is Protocol.SATA
    assert d.capacity_bytes == 4 * 10**12


def test_mockup_dir_validation(tmp_path):
    with pytest.raises(ValueError):
        load_mockup_dir(tmp_path)
