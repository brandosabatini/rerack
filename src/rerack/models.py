"""Core data model for a decommissioning batch.

Everything ReRack knows about a retired server is captured in these
dataclasses. They are plain, JSON-serialisable containers so a batch can be
written to disk, diffed, and reloaded without any database.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any


class MediaType(StrEnum):
    HDD = "HDD"
    SSD = "SSD"


class Protocol(StrEnum):
    SATA = "SATA"
    SAS = "SAS"
    NVME = "NVMe"
    UNKNOWN = "Unknown"


class Disposition(StrEnum):
    """Where a part goes next, ordered from best to worst for the planet."""

    REDEPLOY = "redeploy"  # whole server goes back into service (internal or donated)
    REUSE = "reuse"  # component harvested and reused as a spare / resold
    RECYCLE = "recycle"  # sent to a certified e-waste recycler for material recovery
    DESTROY = "destroy"  # data-bearing media that cannot be safely reused: shred

    @property
    def rank(self) -> int:
        return [Disposition.REDEPLOY, Disposition.REUSE, Disposition.RECYCLE, Disposition.DESTROY].index(self)


class Grade(StrEnum):
    """Reuse grade for a component.

    A: fit for production reuse.
    B: fit for non-critical reuse (labs, education, donation, cold storage).
    C: not fit for reuse.
    """

    A = "A"
    B = "B"
    C = "C"


@dataclass
class Drive:
    serial: str
    model: str = ""
    manufacturer: str = ""
    media: MediaType = MediaType.HDD
    protocol: Protocol = Protocol.UNKNOWN
    capacity_bytes: int = 0
    health: str = "OK"  # Redfish Status.Health
    failure_predicted: bool = False  # Redfish Drive.FailurePredicted
    life_left_pct: float | None = None  # Redfish PredictedMediaLifeLeftPercent
    power_on_hours: float | None = None
    smart: dict[str, float] = field(default_factory=dict)  # Backblaze-style keys: smart_5_raw, ...
    nvme: dict[str, float] = field(default_factory=dict)  # NVMe health log fields
    slot: str = ""

    @property
    def capacity_tb(self) -> float:
        return self.capacity_bytes / 1e12


@dataclass
class Dimm:
    slot: str
    capacity_gb: float
    device_type: str = "DDR4"  # DDR3/DDR4/DDR5
    module_type: str = "RDIMM"
    speed_mhz: int | None = None
    health: str = "OK"
    correctable_errors: int = 0
    uncorrectable_errors: int = 0
    serial: str = ""


@dataclass
class Cpu:
    socket: str
    model: str
    cores: int = 0
    max_mhz: int | None = None
    health: str = "OK"


@dataclass
class Psu:
    name: str
    capacity_w: float | None = None
    health: str = "OK"
    serial: str = ""


@dataclass
class Asset:
    """One server being retired."""

    asset_id: str
    serial: str
    manufacturer: str = ""
    model: str = ""
    hostname: str = ""
    bios_version: str = ""
    health: str = "OK"
    year: int | None = None  # year of manufacture / purchase
    weight_kg: float | None = None
    avg_power_w: float | None = None
    location: str = ""
    source: str = ""  # where the record came from (redfish URL, csv, demo...)
    cpus: list[Cpu] = field(default_factory=list)
    dimms: list[Dimm] = field(default_factory=list)
    drives: list[Drive] = field(default_factory=list)
    psus: list[Psu] = field(default_factory=list)

    @property
    def memory_gb(self) -> float:
        return sum(d.capacity_gb for d in self.dimms)

    @property
    def cores(self) -> int:
        return sum(c.cores for c in self.cpus)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Asset:
        d = dict(d)
        d["cpus"] = [Cpu(**c) for c in d.get("cpus", [])]
        d["dimms"] = [Dimm(**m) for m in d.get("dimms", [])]
        d["psus"] = [Psu(**p) for p in d.get("psus", [])]
        drives = []
        for raw in d.get("drives", []):
            raw = dict(raw)
            raw["media"] = MediaType(raw.get("media", "HDD"))
            raw["protocol"] = Protocol(raw.get("protocol", "Unknown"))
            drives.append(Drive(**raw))
        d["drives"] = drives
        return cls(**d)
