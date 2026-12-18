"""Parse ``smartctl --json -a`` output (smartmontools >= 7.0) into a Drive.

BMCs rarely expose raw SMART counters, so ReRack's wipe agent captures them
with smartctl right before sanitization. The keys produced here match the
Backblaze Drive Stats column names (``smart_5_raw`` ...) that the risk model
was trained on, so a field reading and a training row look the same.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import Asset, Drive, MediaType, Protocol

# SMART attribute IDs used by the risk model (raw values).
ATA_IDS = (1, 4, 5, 7, 9, 10, 12, 187, 188, 193, 194, 197, 198, 199)


def parse_smartctl(doc: dict[str, Any]) -> Drive:
    dev = doc.get("device") or {}
    proto_txt = (dev.get("protocol") or dev.get("type") or "").upper()
    if "NVME" in proto_txt:
        protocol = Protocol.NVME
    elif "SCSI" in proto_txt or "SAS" in proto_txt:
        protocol = Protocol.SAS
    elif "ATA" in proto_txt or "SAT" in proto_txt:
        protocol = Protocol.SATA
    else:
        protocol = Protocol.UNKNOWN

    rotation = doc.get("rotation_rate")
    if protocol is Protocol.NVME or rotation == 0 or doc.get("solid_state") is True:
        media = MediaType.SSD
    else:
        media = MediaType.HDD

    capacity = (doc.get("user_capacity") or {}).get("bytes") or doc.get("nvme_total_capacity") or 0
    poh = (doc.get("power_on_time") or {}).get("hours")
    smart: dict[str, float] = {}
    nvme: dict[str, float] = {}

    table = (doc.get("ata_smart_attributes") or {}).get("table") or []
    for attr in table:
        aid = attr.get("id")
        if aid in ATA_IDS:
            raw = (attr.get("raw") or {}).get("value")
            if raw is not None:
                smart[f"smart_{aid}_raw"] = float(raw)

    if protocol is Protocol.SAS:
        # Map SCSI log pages onto their closest ATA equivalents.
        grown = doc.get("scsi_grown_defect_list")
        if grown is not None:
            smart["smart_5_raw"] = float(grown)
        ecl = doc.get("scsi_error_counter_log") or {}
        unc = sum(
            float((ecl.get(k) or {}).get("total_uncorrected_errors", 0) or 0) for k in ("read", "write", "verify")
        )
        if ecl:
            smart["smart_187_raw"] = unc
        temp = (doc.get("temperature") or {}).get("current")
        if temp is not None:
            smart["smart_194_raw"] = float(temp)

    nlog = doc.get("nvme_smart_health_information_log")
    if nlog:
        nvme = {
            "percentage_used": float(nlog.get("percentage_used", 0)),
            "media_errors": float(nlog.get("media_errors", 0)),
            "available_spare": float(nlog.get("available_spare", 100)),
            "critical_warning": float(nlog.get("critical_warning", 0)),
        }
        poh = poh if poh is not None else nlog.get("power_on_hours")

    if poh is not None:
        smart.setdefault("smart_9_raw", float(poh))

    passed = (doc.get("smart_status") or {}).get("passed")
    return Drive(
        serial=str(doc.get("serial_number", "")).strip() or "unknown",
        model=str(doc.get("model_name") or doc.get("scsi_model_name") or "").strip(),
        manufacturer=str(doc.get("scsi_vendor") or "").strip(),
        media=media,
        protocol=protocol,
        capacity_bytes=int(capacity),
        health="OK" if passed in (True, None) else "Critical",
        failure_predicted=passed is False,
        power_on_hours=float(poh) if poh is not None else None,
        smart=smart,
        nvme=nvme,
    )


def load_smartctl_file(path: str | Path) -> Drive:
    return parse_smartctl(json.loads(Path(path).read_text()))


def attach(assets: list[Asset], readings: list[Drive]) -> int:
    """Merge smartctl readings into the drives of ``assets`` by serial number.

    Readings whose serial matches no known drive are ignored. Returns how
    many drives were enriched.
    """
    by_serial = {r.serial: r for r in readings}
    enriched = 0
    for a in assets:
        for d in a.drives:
            r = by_serial.get(d.serial)
            if not r:
                continue
            d.smart.update(r.smart)
            d.nvme.update(r.nvme)
            d.power_on_hours = r.power_on_hours if r.power_on_hours is not None else d.power_on_hours
            d.failure_predicted = d.failure_predicted or r.failure_predicted
            if r.health != "OK":
                d.health = r.health
            if d.protocol is Protocol.UNKNOWN:
                d.protocol = r.protocol
            d.media = r.media
            enriched += 1
    return enriched
