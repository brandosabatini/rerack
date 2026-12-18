from __future__ import annotations

from pathlib import Path

import pytest

from rerack import fleet, smart
from rerack.mockbmc import MockBMCServer, asset_to_tree
from rerack.models import Asset, Cpu, Dimm, Drive, MediaType, Protocol, Psu
from rerack.redfish import RedfishClient
from rerack.workspace import Workspace

FIXTURES = Path(__file__).parent / "fixtures"


def make_asset(year=2022, health="OK", dimm_type="DDR4", drives=None, **kw) -> Asset:
    return Asset(
        asset_id=kw.pop("asset_id", "T-1"),
        serial=kw.pop("serial", "SRV1"),
        manufacturer="Dell Inc.",
        model="PowerEdge R740",
        year=year,
        health=health,
        weight_kg=26.3,
        avg_power_w=300,
        location="R1/RK10/12",
        cpus=[Cpu("CPU 1", "Xeon Gold 6248", 20), Cpu("CPU 2", "Xeon Gold 6248", 20)],
        dimms=[Dimm(f"A{i}", 32, dimm_type, "RDIMM", 2933, serial=f"M{i}") for i in range(4)],
        drives=drives
        if drives is not None
        else [
            Drive(
                "HDD-GOOD",
                "ST4000NM0025",
                media=MediaType.HDD,
                protocol=Protocol.SATA,
                capacity_bytes=4 * 10**12,
                smart={"smart_5_raw": 0, "smart_187_raw": 0, "smart_197_raw": 0, "smart_9_raw": 20000},
            ),
        ],
        psus=[Psu("PSU1", 1100, serial="P1"), Psu("PSU2", 1100, serial="P2")],
        **kw,
    )


@pytest.fixture
def healthy_drive() -> Drive:
    return Drive(
        "HDD-GOOD",
        "ST4000NM0025",
        media=MediaType.HDD,
        protocol=Protocol.SATA,
        capacity_bytes=4 * 10**12,
        smart={
            "smart_5_raw": 0,
            "smart_187_raw": 0,
            "smart_197_raw": 0,
            "smart_198_raw": 0,
            "smart_9_raw": 20000,
            "smart_194_raw": 30,
        },
    )


@pytest.fixture
def failing_drive() -> Drive:
    return Drive(
        "HDD-BAD",
        "ST4000NM0025",
        media=MediaType.HDD,
        protocol=Protocol.SATA,
        capacity_bytes=4 * 10**12,
        smart={
            "smart_5_raw": 3000,
            "smart_187_raw": 60,
            "smart_197_raw": 400,
            "smart_198_raw": 400,
            "smart_9_raw": 40000,
            "smart_194_raw": 30,
        },
    )


@pytest.fixture(scope="session")
def demo_batch():
    """A small demo batch crawled over real HTTP from mock BMCs."""
    assets, docs = fleet.generate(n=12, seed=11)
    trees = {a.asset_id: asset_to_tree(a) for a in assets}
    collected = []
    with MockBMCServer(trees) as srv:
        for a in assets:
            with RedfishClient(srv.bmc_url(a.asset_id)) as c:
                collected.extend(c.collect())
    smart.attach(collected, [smart.parse_smartctl(d) for d in docs])
    return assets, collected


@pytest.fixture
def workspace(tmp_path, demo_batch) -> Workspace:
    _, collected = demo_batch
    ws = Workspace(tmp_path / "ws")
    ws.init("test batch", collected, {"demo": True})
    return ws
