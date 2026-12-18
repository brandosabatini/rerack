"""Deterministic demo decommissioning batch.

The hardware configurations are typical of real server generations
(2013-2021). Every HDD's SMART counters are a *real* drive-day record drawn
from the Backblaze Drive Stats data set (bundled sample, see
``data/smart_samples.json``), so the risk model is exercised on real
telemetry, not on numbers invented to look good.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from typing import Any

from .models import Asset, Cpu, Dimm, Drive, MediaType, Protocol, Psu


@dataclass(frozen=True)
class Config:
    manufacturer: str
    model: str
    year_range: tuple[int, int]
    weight_kg: float
    avg_power_w: float
    cpu: str
    cores: int
    sockets: int
    dimm_type: str
    dimm_gb: int
    dimm_count: int
    drive_spec: tuple[tuple[str, str, float, int], ...]  # (media, protocol, TB, count)
    psu_w: int
    weight: float  # sampling weight in the fleet


CATALOG = (
    Config(
        "Dell Inc.",
        "PowerEdge R620",
        (2013, 2014),
        17.9,
        210,
        "Intel Xeon E5-2650 v2",
        8,
        2,
        "DDR3",
        8,
        16,
        (("HDD", "SAS", 0.6, 6),),
        750,
        1.0,
    ),
    Config(
        "Dell Inc.",
        "PowerEdge R630",
        (2015, 2016),
        19.9,
        230,
        "Intel Xeon E5-2680 v3",
        12,
        2,
        "DDR4",
        16,
        16,
        (("HDD", "SAS", 1.2, 4),),
        750,
        2.0,
    ),
    Config(
        "Dell Inc.",
        "PowerEdge R730xd",
        (2016, 2017),
        32.5,
        310,
        "Intel Xeon E5-2650 v4",
        12,
        2,
        "DDR4",
        32,
        8,
        (("HDD", "SATA", 8.0, 12),),
        1100,
        2.5,
    ),
    Config(
        "Supermicro",
        "SYS-6029P-TR",
        (2018, 2018),
        25.0,
        280,
        "Intel Xeon Silver 4114",
        10,
        2,
        "DDR4",
        16,
        12,
        (("HDD", "SATA", 4.0, 8),),
        1000,
        1.0,
    ),
    Config(
        "Dell Inc.",
        "PowerEdge R640",
        (2019, 2019),
        21.9,
        260,
        "Intel Xeon Gold 6130",
        16,
        2,
        "DDR4",
        32,
        12,
        (("SSD", "SATA", 0.96, 2), ("SSD", "NVMe", 1.6, 2)),
        750,
        1.5,
    ),
    Config(
        "Dell Inc.",
        "PowerEdge R740",
        (2020, 2021),
        26.3,
        330,
        "Intel Xeon Gold 6248",
        20,
        2,
        "DDR4",
        32,
        12,
        (("HDD", "SAS", 4.0, 8),),
        1100,
        1.5,
    ),
    Config(
        "HPE",
        "ProLiant DL380 Gen10",
        (2021, 2021),
        24.0,
        350,
        "Intel Xeon Gold 6230",
        20,
        2,
        "DDR4",
        32,
        16,
        (("SSD", "NVMe", 3.84, 4),),
        800,
        1.0,
    ),
)

HDD_MODELS = {
    ("SAS", 0.6): "ST600MM0088",
    ("SAS", 1.2): "ST1200MM0088",
    ("SAS", 4.0): "ST4000NM0025",
    ("SATA", 4.0): "HGST HMS5C4040BLE640",
    ("SATA", 8.0): "ST8000NM0055",
}
SSD_MODELS = {
    ("SATA", 0.96): "SAMSUNG MZ7LH960HAJR",
    ("NVMe", 1.6): "Dell Ent NVMe P4610 1.6TB",
    ("NVMe", 3.84): "SAMSUNG MZWLJ3T8HBLS",
}


@lru_cache(maxsize=1)
def smart_samples() -> dict[str, list[dict[str, Any]]]:
    text = resources.files("rerack.data").joinpath("smart_samples.json").read_text()
    return json.loads(text)


def generate(
    n: int = 48, seed: int = 2026, current_year: int = 2026, failing_rate: float = 0.06
) -> tuple[list[Asset], list[dict]]:
    """Return (assets as a BMC sees them, smartctl --json documents for their drives)."""
    rng = random.Random(seed)
    samples = smart_samples()
    healthy, failing = samples["healthy"], samples["failing"]
    weights = [c.weight for c in CATALOG]
    assets: list[Asset] = []
    smart_docs: list[dict] = []
    for i in range(n):
        cfg = rng.choices(CATALOG, weights)[0]
        year = rng.randint(*cfg.year_range)
        tag = f"DC1-{1000 + i}"
        serial = f"{''.join(rng.choices('ABCDEFGHJKLMNPQRSTUVWXYZ', k=2))}{rng.randint(10000, 99999)}"
        server_health = "OK" if rng.random() > 0.04 else "Critical"
        a = Asset(
            asset_id=tag,
            serial=serial,
            manufacturer=cfg.manufacturer,
            model=cfg.model,
            hostname=f"node{i:03d}.daq.example",
            bios_version=f"2.{rng.randint(1, 19)}.{rng.randint(0, 9)}",
            health=server_health,
            year=year,
            weight_kg=cfg.weight_kg,
            avg_power_w=round(cfg.avg_power_w * rng.uniform(0.85, 1.15)),
            location=f"R{rng.randint(1, 6)}/RK{rng.randint(10, 40)}/{rng.randint(1, 40)}",
        )
        for s in range(cfg.sockets):
            a.cpus.append(
                Cpu(f"CPU {s + 1}", cfg.cpu, cfg.cores, 3000, "OK" if server_health == "OK" or s else "Critical")
            )
        for m in range(cfg.dimm_count):
            corr = 0 if rng.random() > 0.08 else rng.choice([3, 12, 250, 4000])
            unc = 1 if rng.random() < 0.01 else 0
            a.dimms.append(
                Dimm(
                    f"A{m + 1}",
                    cfg.dimm_gb,
                    cfg.dimm_type,
                    "RDIMM",
                    2400 if cfg.dimm_type == "DDR4" else 1600,
                    "OK" if not unc else "Critical",
                    corr,
                    unc,
                    f"M{serial}{m:02d}",
                )
            )
        bay = 0
        for media, proto, tb, count in cfg.drive_spec:
            for _ in range(count):
                dserial = f"{'Z' if media == 'HDD' else 'S'}{rng.randint(10**7, 10**8 - 1)}"
                d = Drive(
                    serial=dserial,
                    model=(HDD_MODELS if media == "HDD" else SSD_MODELS)[(proto, tb)],
                    manufacturer="",
                    media=MediaType(media),
                    protocol=Protocol(proto),
                    capacity_bytes=int(tb * 1e12),
                    slot=f"Disk.Bay.{bay}",
                )
                bay += 1
                age_h = (current_year - year) * 8760
                if media == "HDD":
                    row = rng.choice(failing) if rng.random() < failing_rate else rng.choice(healthy)
                    doc = _ata_doc(d, row)
                else:
                    doc = _nvme_or_sata_ssd_doc(d, rng, age_h)
                smart_docs.append(doc)
                a.drives.append(d)
        for p in range(2):
            a.psus.append(
                Psu(f"PSU.Slot.{p + 1}", cfg.psu_w, "OK" if rng.random() > 0.03 else "Critical", f"P{serial}{p}")
            )
        assets.append(a)
    return assets, smart_docs


def _ata_doc(d: Drive, row: dict[str, Any]) -> dict[str, Any]:
    proto = "SCSI" if d.protocol is Protocol.SAS else "ATA"
    doc: dict[str, Any] = {
        "smartctl": {"version": [7, 4]},
        "device": {"protocol": proto},
        "model_name": d.model,
        "serial_number": d.serial,
        "user_capacity": {"bytes": d.capacity_bytes},
        "rotation_rate": 7200,
        "smart_status": {"passed": True},
        "power_on_time": {"hours": int(row.get("smart_9_raw", 0))},
        "_source": row.get("_source", "Backblaze Drive Stats"),
    }
    if proto == "ATA":
        doc["ata_smart_attributes"] = {
            "table": [
                {"id": int(k.split("_")[1]), "raw": {"value": int(v)}}
                for k, v in row.items()
                if k.startswith("smart_") and v is not None
            ]
        }
    else:  # SAS drives report SCSI log pages instead of ATA attributes
        doc["scsi_grown_defect_list"] = int(row.get("smart_5_raw", 0) or 0)
        doc["scsi_error_counter_log"] = {"read": {"total_uncorrected_errors": int(row.get("smart_187_raw", 0) or 0)}}
        doc["temperature"] = {"current": int(row.get("smart_194_raw", 35) or 35)}
    return doc


def _nvme_or_sata_ssd_doc(d: Drive, rng: random.Random, age_h: int) -> dict[str, Any]:
    used = min(int(rng.betavariate(2, 6) * 100 * age_h / 50000), 100)
    worn = rng.random() < 0.05
    used = 95 if worn else used
    poh = int(age_h * rng.uniform(0.6, 1.0))
    errors = rng.choice([0] * 9 + [3])
    doc: dict[str, Any] = {
        "smartctl": {"version": [7, 4]},
        "model_name": d.model,
        "serial_number": d.serial,
        "user_capacity": {"bytes": d.capacity_bytes},
        "rotation_rate": 0,
        "smart_status": {"passed": not worn},
        "power_on_time": {"hours": poh},
    }
    if d.protocol is Protocol.NVME:
        doc["device"] = {"protocol": "NVMe"}
        doc["nvme_smart_health_information_log"] = {
            "percentage_used": used,
            "available_spare": 8 if worn else rng.randint(90, 100),
            "media_errors": errors,
            "critical_warning": 0,
            "power_on_hours": poh,
        }
    else:
        # SATA SSD: the BMC reports remaining endurance; smartctl gives error counters.
        d.life_left_pct = float(100 - used)
        doc["device"] = {"protocol": "ATA"}
        doc["ata_smart_attributes"] = {
            "table": [
                {"id": 5, "raw": {"value": 0}},
                {"id": 9, "raw": {"value": poh}},
                {"id": 187, "raw": {"value": errors}},
            ]
        }
    return doc
