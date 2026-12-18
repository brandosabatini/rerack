"""Disposition engine: decide where every part of a retired server goes.

The default decommissioning practice in many data centres is "shred every
drive, recycle everything else". ReRack replaces it with an evidence-based
plan:

* whole servers that are young and healthy are **redeployed**;
* otherwise healthy DIMMs, CPUs, PSUs and drives are **harvested for reuse**;
* drives the risk model grades C are **destroyed** (after a sanitize attempt);
* the remaining chassis/mainboard goes to **certified recycling**.

No data-bearing device leaves with a reuse disposition until it has a signed,
verified sanitization certificate (see ``sanitize.py`` / ``ledger.py``).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import asdict, dataclass, field
from typing import Any

from . import impact
from .impact import Footprint
from .models import Asset, Disposition, Grade
from .risk import RiskModel, RiskResult, assess

REUSABLE_DRAM = {"DDR4", "DDR5"}


@dataclass
class Policy:
    current_year: int = field(default_factory=lambda: dt.date.today().year)
    redeploy_max_age: int = 6  # years; older servers are harvested instead
    cpu_reuse_max_age: int = 9
    min_dimm_gb: float = 8.0
    max_correctable_errors: int = 100
    allow_grade_b: bool = True  # reuse grade-B drives for non-critical tiers
    displacement: float = 0.8  # share of reused parts that displace a new purchase

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PartDecision:
    kind: str  # drive | dimm | cpu | psu | platform
    ref: str  # serial or slot
    label: str
    disposition: Disposition
    reasons: list[str]
    footprint: Footprint
    grade: Grade | None = None
    risk: RiskResult | None = None
    data_bearing: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "ref": self.ref,
            "label": self.label,
            "disposition": self.disposition.value,
            "reasons": self.reasons,
            "kg": round(self.footprint.kg, 3),
            "co2e": round(self.footprint.co2e, 2),
            "grade": self.grade.value if self.grade else None,
            "risk": self.risk.to_dict() if self.risk else None,
            "data_bearing": self.data_bearing,
        }


@dataclass
class AssetDecision:
    asset: Asset
    disposition: Disposition
    reasons: list[str]
    parts: list[PartDecision]

    @property
    def reused(self) -> Footprint:
        out = impact.ZERO
        for p in self.parts:
            if p.disposition in (Disposition.REDEPLOY, Disposition.REUSE):
                out = out + p.footprint
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset.asset_id,
            "serial": self.asset.serial,
            "model": f"{self.asset.manufacturer} {self.asset.model}".strip(),
            "year": self.asset.year,
            "disposition": self.disposition.value,
            "reasons": self.reasons,
            "parts": [p.to_dict() for p in self.parts],
            "reused_kg": round(self.reused.kg, 2),
            "reused_co2e": round(self.reused.co2e, 1),
        }


def _age(asset: Asset, policy: Policy) -> int | None:
    return None if asset.year is None else max(policy.current_year - asset.year, 0)


def decide(asset: Asset, policy: Policy | None = None, model: RiskModel | None = None) -> AssetDecision:
    policy = policy or Policy()
    age = _age(asset, policy)
    parts: list[PartDecision] = []

    # Drives first: their grades gate everything else.
    drive_results = [(d, assess(d, model)) for d in asset.drives]

    cpu_ok = all(c.health == "OK" for c in asset.cpus) and bool(asset.cpus)
    server_ok = asset.health in ("OK", "Warning") and cpu_ok
    redeploy_reasons: list[str] = []
    if age is None:
        redeploy_reasons.append("age unknown")
    elif age > policy.redeploy_max_age:
        redeploy_reasons.append(f"{age} years old (> {policy.redeploy_max_age})")
    if not server_ok:
        redeploy_reasons.append("server or CPU health not OK")
    if any(dm.uncorrectable_errors for dm in asset.dimms):
        redeploy_reasons.append("uncorrectable memory errors")
    redeploy = not redeploy_reasons

    if redeploy:
        whole = Disposition.REDEPLOY
        reasons = [f"{age} years old, healthy: redeploy as a complete server"]
        bad = [d for d, r in drive_results if r.grade is Grade.C]
        if bad:
            reasons.append(f"{len(bad)} drive(s) graded C are swapped out and destroyed")
    else:
        whole = Disposition.REUSE
        reasons = ["harvest components: " + "; ".join(redeploy_reasons)]

    def keep(dispo_ok: bool) -> Disposition:
        if not dispo_ok:
            return Disposition.RECYCLE
        return Disposition.REDEPLOY if redeploy else Disposition.REUSE

    # Drives
    for d, r in drive_results:
        label = f"{d.media.value} {d.protocol.value} {d.capacity_tb:.2f} TB {d.model}".strip()
        if r.grade is Grade.C:
            dispo = Disposition.DESTROY
            why = ["grade C: " + "; ".join(r.reasons)]
        elif r.grade is Grade.B and not policy.allow_grade_b:
            dispo = Disposition.DESTROY
            why = ["grade B and policy forbids grade-B reuse"]
        else:
            dispo = keep(True)
            tier = "production" if r.grade is Grade.A else "non-critical tiers (lab, cold storage, donation)"
            why = [
                f"grade {r.grade.value}: fit for {tier}",
                *r.reasons,
                "release requires a verified Purge certificate",
            ]
        parts.append(PartDecision("drive", d.serial, label, dispo, why, impact.drive(d), r.grade, r, data_bearing=True))

    # DIMMs
    for m in asset.dimms:
        problems = []
        if m.device_type not in REUSABLE_DRAM:
            problems.append(f"{m.device_type} has little reuse demand")
        if m.capacity_gb < policy.min_dimm_gb:
            problems.append(f"{m.capacity_gb:g} GB below {policy.min_dimm_gb:g} GB minimum")
        if m.health != "OK" or m.uncorrectable_errors:
            problems.append("health not OK / uncorrectable errors")
        if m.correctable_errors > policy.max_correctable_errors:
            problems.append(f"{m.correctable_errors} correctable ECC errors")
        dispo = keep(not problems)
        why = problems or [f"{m.capacity_gb:g} GB {m.device_type} {m.module_type}, no ECC faults"]
        parts.append(
            PartDecision(
                "dimm",
                m.serial or m.slot,
                f"{m.capacity_gb:g} GB {m.device_type}",
                dispo,
                why,
                impact.dimm(m.capacity_gb),
            )
        )

    # CPUs
    for c in asset.cpus:
        ok = c.health == "OK" and (age is None or age <= policy.cpu_reuse_max_age)
        why = [f"{c.cores} cores, healthy"] if ok else ["too old or unhealthy for resale"]
        parts.append(PartDecision("cpu", c.socket, c.model, keep(ok), why, impact.cpu()))

    # PSUs
    for p in asset.psus:
        ok = p.health == "OK"
        why = ["healthy, standard form factor spare"] if ok else ["PSU health not OK"]
        parts.append(PartDecision("psu", p.serial or p.name, p.name, keep(ok), why, impact.psu()))

    # Platform (chassis + mainboard)
    parts_kg = sum(p.footprint.kg for p in parts)
    plat = impact.platform(asset.weight_kg, parts_kg)
    if redeploy:
        parts.append(
            PartDecision("platform", asset.serial, "Chassis + mainboard", Disposition.REDEPLOY, ["redeployed"], plat)
        )
    else:
        parts.append(
            PartDecision(
                "platform",
                asset.serial,
                "Chassis + mainboard",
                Disposition.RECYCLE,
                ["certified e-waste recycler (WEEE / R2 / e-Stewards)"],
                plat,
            )
        )

    return AssetDecision(asset, whole, reasons, parts)


@dataclass
class PlanSummary:
    assets: int
    redeployed: int
    harvested: int
    drives_total: int
    drives_reused: int
    drives_destroyed: int
    parts_reused: int
    reused_kg: float
    recycled_kg: float
    destroyed_kg: float
    avoided_co2e: float
    baseline_drives_destroyed: int
    grade_counts: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def summarize(decisions: list[AssetDecision], policy: Policy | None = None) -> PlanSummary:
    policy = policy or Policy()
    reused = recycled = destroyed = impact.ZERO
    parts_reused = drives_total = drives_reused = drives_destroyed = 0
    grades = {"A": 0, "B": 0, "C": 0}
    for dec in decisions:
        for p in dec.parts:
            if p.kind == "drive":
                drives_total += 1
                if p.grade:
                    grades[p.grade.value] += 1
            if p.disposition in (Disposition.REDEPLOY, Disposition.REUSE):
                reused = reused + p.footprint
                parts_reused += 1
                drives_reused += p.kind == "drive"
            elif p.disposition is Disposition.RECYCLE:
                recycled = recycled + p.footprint
            else:
                destroyed = destroyed + p.footprint
                drives_destroyed += p.kind == "drive"
    return PlanSummary(
        assets=len(decisions),
        redeployed=sum(d.disposition is Disposition.REDEPLOY for d in decisions),
        harvested=sum(d.disposition is not Disposition.REDEPLOY for d in decisions),
        drives_total=drives_total,
        drives_reused=drives_reused,
        drives_destroyed=drives_destroyed,
        parts_reused=parts_reused,
        reused_kg=round(reused.kg, 1),
        recycled_kg=round(recycled.kg, 1),
        destroyed_kg=round(destroyed.kg, 1),
        avoided_co2e=round(reused.co2e * policy.displacement, 1),
        baseline_drives_destroyed=drives_total,
        grade_counts=grades,
    )


def plan(assets: list[Asset], policy: Policy | None = None, model: RiskModel | None = None):
    policy = policy or Policy()
    decisions = [decide(a, policy, model) for a in assets]
    return decisions, summarize(decisions, policy)
