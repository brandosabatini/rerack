"""Environmental accounting factors, with their sources.

All factors are conservative, published, cradle-to-gate (manufacturing)
figures: reusing a part avoids manufacturing a new one, not the use phase.

Sources
-------
[DELL-R740]  Dell Technologies, "Life Cycle Assessment of Dell R740",
             Table 4-2 (EU baseline, GWP100, part production):
             mainboard 175.3, 8x 3.84 TB SSD 3373.5, PWB mixed incl.
             12x 32 GB DIMM 591.8 (DIMMs > 90 %), PSU 31.3, chassis 34.1,
             fans 11.1 kg CO2e. Product weight 26.3 kg.
[SEAGATE]    Seagate, "Understanding Life Cycle Assessment and Embodied
             Carbon" white paper: 29.7 kg CO2e embodied per hard drive
             (30 TB Mozaic 3+).
Masses are typical spec-sheet weights (3.5" HDD ~0.65 kg, 2.5"/U.2 SSD
~0.15 kg, DIMM ~0.03 kg, server PSU ~1 kg, CPU ~0.05 kg).
"""

from __future__ import annotations

from dataclasses import dataclass

from .models import Drive, MediaType

# kg CO2e (manufacturing) ---------------------------------------------------
CO2E_HDD_PER_DRIVE = 29.7  # [SEAGATE]
CO2E_SSD_PER_TB = 3373.5 / (8 * 3.84)  # [DELL-R740] = 109.8 kg/TB
CO2E_DRAM_PER_GB = 0.90 * 591.8 / (12 * 32)  # [DELL-R740] = 1.39 kg/GB
CO2E_PSU = 31.3  # [DELL-R740]
CO2E_PLATFORM = 175.3 + 34.1 + 11.1  # mainboard + chassis + fans [DELL-R740]
CO2E_CPU = 0.0  # included in the mainboard figure of [DELL-R740]; not double counted

# kg (mass) ----------------------------------------------------------------
KG_HDD = 0.65
KG_SSD = 0.15
KG_DIMM = 0.03
KG_PSU = 1.0
KG_CPU = 0.05
KG_SERVER_DEFAULT = 26.3  # [DELL-R740] product weight, used when the BMC reports none


@dataclass(frozen=True)
class Footprint:
    kg: float
    co2e: float

    def __add__(self, other: Footprint) -> Footprint:
        return Footprint(self.kg + other.kg, self.co2e + other.co2e)


ZERO = Footprint(0.0, 0.0)


def drive(d: Drive) -> Footprint:
    if d.media is MediaType.SSD:
        return Footprint(KG_SSD, CO2E_SSD_PER_TB * max(d.capacity_tb, 0.12))
    return Footprint(KG_HDD, CO2E_HDD_PER_DRIVE)


def dimm(capacity_gb: float) -> Footprint:
    return Footprint(KG_DIMM, CO2E_DRAM_PER_GB * capacity_gb)


def psu() -> Footprint:
    return Footprint(KG_PSU, CO2E_PSU)


def cpu() -> Footprint:
    return Footprint(KG_CPU, CO2E_CPU)


def platform(weight_kg: float | None, parts_kg: float) -> Footprint:
    """The chassis + mainboard remainder once the listed parts are removed."""
    total = weight_kg or KG_SERVER_DEFAULT
    return Footprint(max(total - parts_kg, 0.0), CO2E_PLATFORM)
