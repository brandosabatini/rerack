"""Minimal, dependency-light Redfish (DMTF DSP0266) inventory crawler.

Point it at a BMC (iDRAC, iLO, XClarity, OpenBMC, ...) and it walks
``/redfish/v1/Systems`` collecting exactly what a decommissioning decision
needs: CPUs, DIMMs, drives (``Storage`` *and* legacy ``SimpleStorage``),
power draw, chassis weight and production date.

It only ever issues HTTP GETs. It never changes BMC state.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from typing import Any

import httpx

from .models import Asset, Cpu, Dimm, Drive, MediaType, Protocol, Psu

log = logging.getLogger(__name__)

ROOT = "/redfish/v1"


class RedfishError(RuntimeError):
    pass


class RedfishClient:
    def __init__(
        self,
        base_url: str,
        username: str | None = None,
        password: str | None = None,
        verify_tls: bool = True,
        timeout: float = 15.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        url = httpx.URL(self.base_url)
        if url.scheme not in ("http", "https") or not url.host:
            raise ValueError(f"not an http(s) URL: {base_url!r}")
        # Redfish links (@odata.id) are absolute paths from the origin; the
        # base URL may carry a path prefix (e.g. behind a reverse proxy).
        self.origin = f"{url.scheme}://{url.netloc.decode()}"
        self.prefix = url.path.rstrip("/")
        auth = (username, password) if username is not None else None
        self._http = httpx.Client(
            base_url=self.origin,
            auth=auth,
            verify=verify_tls,
            timeout=timeout,
            transport=transport,
            headers={"Accept": "application/json", "OData-Version": "4.0"},
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> RedfishClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- low level -------------------------------------------------------
    def get(self, path: str) -> dict[str, Any]:
        path = path.split("#", 1)[0]
        try:
            r = self._http.get(path)
        except httpx.HTTPError as e:  # network, TLS, timeout
            raise RedfishError(f"GET {path} failed: {e}") from e
        if r.status_code == 401:
            raise RedfishError(f"GET {path}: authentication failed (401)")
        if r.status_code >= 400:
            raise RedfishError(f"GET {path}: HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError as e:
            raise RedfishError(f"GET {path}: response is not JSON") from e

    def try_get(self, path: str | None) -> dict[str, Any] | None:
        if not path:
            return None
        try:
            return self.get(path)
        except RedfishError as e:
            log.debug("optional resource skipped: %s", e)
            return None

    def members(self, collection_path: str | None) -> Iterator[dict[str, Any]]:
        coll = self.try_get(collection_path)
        if not coll:
            return
        for m in coll.get("Members", []):
            if "@odata.id" in m:
                doc = self.try_get(m["@odata.id"])
                if doc:
                    yield doc

    # -- inventory -------------------------------------------------------
    def service_root(self) -> dict[str, Any]:
        return self.get(self.prefix + ROOT)

    def collect(self) -> list[Asset]:
        root = self.service_root()
        systems_link = _link(root, "Systems") or f"{self.prefix}{ROOT}/Systems"
        return [self._system_to_asset(sysdoc) for sysdoc in self.members(systems_link)]

    def _system_to_asset(self, s: dict[str, Any]) -> Asset:
        serial = s.get("SerialNumber") or s.get("Id", "unknown")
        asset = Asset(
            asset_id=s.get("AssetTag") or serial,
            serial=serial,
            manufacturer=s.get("Manufacturer", ""),
            model=" ".join(x for x in [s.get("Model", ""), s.get("SubModel", "")] if x),
            hostname=s.get("HostName", ""),
            bios_version=s.get("BiosVersion", ""),
            health=_health(s),
            source=f"redfish:{self.origin}{s.get('@odata.id', '')}",
        )
        asset.year = _year_from_text(s.get("BiosVersion", ""))

        for p in self.members(_link(s, "Processors")):
            if p.get("ProcessorType", "CPU") != "CPU" or _absent(p):
                continue
            asset.cpus.append(
                Cpu(
                    socket=p.get("Socket", p.get("Id", "")),
                    model=p.get("Model", ""),
                    cores=int(p.get("TotalCores") or 0),
                    max_mhz=p.get("MaxSpeedMHz"),
                    health=_health(p),
                )
            )

        for m in self.members(_link(s, "Memory")):
            if _absent(m) or not m.get("CapacityMiB"):
                continue
            metrics = self.try_get(_link(m, "Metrics")) or {}
            ecc = (metrics.get("CurrentPeriod") or {}) | (metrics.get("LifeTime") or {})
            asset.dimms.append(
                Dimm(
                    slot=m.get("DeviceLocator") or m.get("Name", m.get("Id", "")),
                    capacity_gb=round(m["CapacityMiB"] / 1024, 2),
                    device_type=m.get("MemoryDeviceType", "DDR4"),
                    module_type=m.get("BaseModuleType", ""),
                    speed_mhz=m.get("OperatingSpeedMhz"),
                    health=_health(m),
                    correctable_errors=int(ecc.get("CorrectableECCErrorCount") or 0),
                    uncorrectable_errors=int(ecc.get("UncorrectableECCErrorCount") or 0),
                    serial=m.get("SerialNumber", ""),
                )
            )

        for st in self.members(_link(s, "Storage")):
            for dref in st.get("Drives", []):
                d = self.try_get(dref.get("@odata.id"))
                if d and not _absent(d):
                    asset.drives.append(self._drive(d))
        if not asset.drives:  # legacy / minimal BMCs only expose SimpleStorage
            for ss in self.members(_link(s, "SimpleStorage")):
                for i, dev in enumerate(ss.get("Devices", [])):
                    if _absent(dev):
                        continue
                    asset.drives.append(
                        Drive(
                            serial=dev.get("SerialNumber") or f"{serial}-{ss.get('Id', 'ss')}-{i}",
                            model=dev.get("Model", ""),
                            manufacturer=dev.get("Manufacturer", ""),
                            media=MediaType.HDD,
                            protocol=_protocol(ss.get("Description", "")),
                            capacity_bytes=int(dev.get("CapacityBytes") or 0),
                            health=_health(dev),
                            slot=dev.get("Name", ""),
                        )
                    )

        for ch_ref in (s.get("Links") or {}).get("Chassis", []):
            ch = self.try_get(ch_ref.get("@odata.id"))
            if not ch:
                continue
            asset.weight_kg = asset.weight_kg or ch.get("WeightKg")
            pl = (ch.get("Location") or {}).get("Placement") or {}
            if pl and not asset.location:
                asset.location = "/".join(str(pl[k]) for k in ("Row", "Rack", "RackOffset") if k in pl)
            self._power(ch, asset)
            for asm in (self.try_get(_link(ch, "Assembly")) or {}).get("Assemblies", []):
                year = _year_from_text(asm.get("ProductionDate", ""))
                if year:
                    asset.year = year
                    break
        return asset

    def _drive(self, d: dict[str, Any]) -> Drive:
        metrics = self.try_get(_link(d, "Metrics")) or {}
        nvme_smart = metrics.get("NVMeSMART") or {}
        nvme: dict[str, float] = {}
        if nvme_smart:
            nvme = {
                "percentage_used": float(nvme_smart.get("PercentageUsed", 0) or 0),
                "media_errors": float(nvme_smart.get("MediaAndDataIntegrityErrorCount", 0) or 0),
                "available_spare": float(nvme_smart.get("AvailableSparePercent", 100) or 100),
                "critical_warning": float(bool(nvme_smart.get("CriticalWarnings"))),
            }
        return Drive(
            serial=d.get("SerialNumber") or d.get("Id", "unknown"),
            model=d.get("Model", ""),
            manufacturer=d.get("Manufacturer", ""),
            media=MediaType.SSD if d.get("MediaType") == "SSD" else MediaType.HDD,
            protocol=_protocol(d.get("Protocol", "")),
            capacity_bytes=int(d.get("CapacityBytes") or 0),
            health=_health(d),
            failure_predicted=bool(d.get("FailurePredicted", False)),
            life_left_pct=d.get("PredictedMediaLifeLeftPercent"),
            power_on_hours=metrics.get("PowerOnHours"),
            nvme=nvme,
            slot=((d.get("PhysicalLocation") or {}).get("PartLocation") or {}).get("ServiceLabel", d.get("Id", "")),
        )

    def _power(self, ch: dict[str, Any], asset: Asset) -> None:
        power = self.try_get(_link(ch, "Power"))
        if power:
            for pc in power.get("PowerControl", []):
                avg = (pc.get("PowerMetrics") or {}).get("AverageConsumedWatts") or pc.get("PowerConsumedWatts")
                if avg and not asset.avg_power_w:
                    asset.avg_power_w = float(avg)
            for ps in power.get("PowerSupplies", []):
                if _absent(ps):
                    continue
                asset.psus.append(
                    Psu(
                        name=ps.get("Name", ps.get("MemberId", "")),
                        capacity_w=ps.get("PowerCapacityWatts"),
                        health=_health(ps),
                        serial=ps.get("SerialNumber", ""),
                    )
                )
        if not asset.psus:
            sub = self.try_get(_link(ch, "PowerSubsystem"))
            if sub:
                for ps in self.members(_link(sub, "PowerSupplies")):
                    if _absent(ps):
                        continue
                    asset.psus.append(
                        Psu(
                            name=ps.get("Name", ps.get("Id", "")),
                            capacity_w=ps.get("PowerCapacityWatts"),
                            health=_health(ps),
                            serial=ps.get("SerialNumber", ""),
                        )
                    )


def _link(doc: dict[str, Any], key: str) -> str | None:
    v = doc.get(key)
    if isinstance(v, dict):
        return v.get("@odata.id")
    return None


def _health(doc: dict[str, Any]) -> str:
    return (doc.get("Status") or {}).get("Health") or "OK"


def _absent(doc: dict[str, Any]) -> bool:
    return (doc.get("Status") or {}).get("State") == "Absent"


def _protocol(text: str) -> Protocol:
    t = (text or "").upper()
    if "NVME" in t:
        return Protocol.NVME
    if "SAS" in t:
        return Protocol.SAS
    if "SATA" in t or "ATA" in t:
        return Protocol.SATA
    return Protocol.UNKNOWN


_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")


def _year_from_text(text: str) -> int | None:
    """Best-effort year from a BIOS date string or ISO ProductionDate."""
    m = _YEAR.search(text or "")
    return int(m.group(1)) if m else None
