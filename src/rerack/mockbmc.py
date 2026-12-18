"""A tiny multi-BMC Redfish mock server.

Serves either

* DMTF-format mockup directories (``<dir>/redfish/v1/.../index.json`` or the
  ``public-rackmount1`` layout without the ``redfish/v1`` prefix), or
* Redfish trees rendered from :class:`~rerack.models.Asset` objects,

each under its own prefix ``/bmc/<name>``, so one process can stand in for a
whole rack of iDRACs. Used by ``rerack demo`` and the integration tests; it
is read-only and binds to localhost by default.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .models import Asset, MediaType

Tree = dict[str, dict[str, Any]]  # "/redfish/v1/..." -> JSON document


def load_mockup_dir(root: str | Path) -> Tree:
    root = Path(root)
    base = root / "redfish" / "v1" if (root / "redfish" / "v1").is_dir() else root
    tree: Tree = {}
    for f in base.rglob("index.json"):
        rel = f.parent.relative_to(base).as_posix()
        path = "/redfish/v1" + ("" if rel == "." else "/" + rel)
        tree[path] = json.loads(f.read_text())
    if "/redfish/v1" not in tree:
        raise ValueError(f"{root} does not look like a Redfish mockup (no service root)")
    return tree


def _ref(path: str) -> dict[str, str]:
    return {"@odata.id": path}


def _coll(path: str, members: list[str], name: str) -> dict[str, Any]:
    return {"@odata.id": path, "Name": name, "Members": [_ref(m) for m in members], "Members@odata.count": len(members)}


def asset_to_tree(a: Asset) -> Tree:
    """Render an Asset as the Redfish resources a real BMC would expose."""
    sid, cid = "System.Embedded.1", "System.Embedded.1"
    sp, cp = f"/redfish/v1/Systems/{sid}", f"/redfish/v1/Chassis/{cid}"
    t: Tree = {
        "/redfish/v1": {
            "@odata.id": "/redfish/v1",
            "RedfishVersion": "1.17.0",
            "Systems": _ref("/redfish/v1/Systems"),
            "Chassis": _ref("/redfish/v1/Chassis"),
        },
        "/redfish/v1/Systems": _coll("/redfish/v1/Systems", [sp], "Computer System Collection"),
        "/redfish/v1/Chassis": _coll("/redfish/v1/Chassis", [cp], "Chassis Collection"),
    }
    t[sp] = {
        "@odata.id": sp,
        "Id": sid,
        "AssetTag": a.asset_id,
        "SerialNumber": a.serial,
        "Manufacturer": a.manufacturer,
        "Model": a.model,
        "HostName": a.hostname,
        "BiosVersion": a.bios_version,
        "Status": {"State": "Enabled", "Health": a.health},
        "Processors": _ref(f"{sp}/Processors"),
        "Memory": _ref(f"{sp}/Memory"),
        "Storage": _ref(f"{sp}/Storage"),
        "Links": {"Chassis": [_ref(cp)]},
    }
    cpus = [f"{sp}/Processors/CPU.Socket.{i + 1}" for i in range(len(a.cpus))]
    t[f"{sp}/Processors"] = _coll(f"{sp}/Processors", cpus, "Processors")
    for p, c in zip(cpus, a.cpus, strict=True):
        t[p] = {
            "@odata.id": p,
            "Id": p.rsplit("/", 1)[1],
            "Socket": c.socket,
            "ProcessorType": "CPU",
            "Model": c.model,
            "TotalCores": c.cores,
            "MaxSpeedMHz": c.max_mhz,
            "Status": {"State": "Enabled", "Health": c.health},
        }
    dimms = [f"{sp}/Memory/DIMM.{i + 1}" for i in range(len(a.dimms))]
    t[f"{sp}/Memory"] = _coll(f"{sp}/Memory", dimms, "Memory")
    for p, m in zip(dimms, a.dimms, strict=True):
        t[p] = {
            "@odata.id": p,
            "Id": p.rsplit("/", 1)[1],
            "DeviceLocator": m.slot,
            "CapacityMiB": int(m.capacity_gb * 1024),
            "MemoryDeviceType": m.device_type,
            "BaseModuleType": m.module_type,
            "OperatingSpeedMhz": m.speed_mhz,
            "SerialNumber": m.serial,
            "Status": {"State": "Enabled", "Health": m.health},
            "Metrics": _ref(f"{p}/MemoryMetrics"),
        }
        t[f"{p}/MemoryMetrics"] = {
            "@odata.id": f"{p}/MemoryMetrics",
            "LifeTime": {
                "CorrectableECCErrorCount": m.correctable_errors,
                "UncorrectableECCErrorCount": m.uncorrectable_errors,
            },
        }
    stp = f"{sp}/Storage/RAID.Integrated.1-1"
    t[f"{sp}/Storage"] = _coll(f"{sp}/Storage", [stp], "Storage")
    drive_paths = [f"{stp}/Drives/Disk.Bay.{i}" for i in range(len(a.drives))]
    t[stp] = {"@odata.id": stp, "Id": "RAID.Integrated.1-1", "Drives": [_ref(p) for p in drive_paths]}
    for p, d in zip(drive_paths, a.drives, strict=True):
        t[p] = {
            "@odata.id": p,
            "Id": p.rsplit("/", 1)[1],
            "SerialNumber": d.serial,
            "Model": d.model,
            "Manufacturer": d.manufacturer,
            "MediaType": "SSD" if d.media is MediaType.SSD else "HDD",
            "Protocol": d.protocol.value,
            "CapacityBytes": d.capacity_bytes,
            "FailurePredicted": d.failure_predicted,
            "PredictedMediaLifeLeftPercent": d.life_left_pct,
            "PhysicalLocation": {"PartLocation": {"ServiceLabel": d.slot}},
            "Status": {"State": "Enabled", "Health": d.health},
        }
    row, rack, ru = (a.location.split("/") + ["", "", ""])[:3]
    t[cp] = {
        "@odata.id": cp,
        "Id": cid,
        "ChassisType": "RackMount",
        "SerialNumber": a.serial,
        "WeightKg": a.weight_kg,
        "Location": {"Placement": {"Row": row, "Rack": rack, "RackOffset": int(ru) if ru.isdigit() else 0}},
        "Power": _ref(f"{cp}/Power"),
        "Assembly": _ref(f"{cp}/Assembly"),
        "Status": {"State": "Enabled", "Health": "OK"},
    }
    t[f"{cp}/Power"] = {
        "@odata.id": f"{cp}/Power",
        "PowerControl": [{"PowerMetrics": {"AverageConsumedWatts": a.avg_power_w}}],
        "PowerSupplies": [
            {
                "Name": p.name,
                "PowerCapacityWatts": p.capacity_w,
                "SerialNumber": p.serial,
                "Status": {"State": "Enabled", "Health": p.health},
            }
            for p in a.psus
        ],
    }
    t[f"{cp}/Assembly"] = {
        "@odata.id": f"{cp}/Assembly",
        "Assemblies": [{"Name": "System Board", "ProductionDate": f"{a.year}-03-01T00:00:00Z" if a.year else None}],
    }
    return t


class MockBMCServer:
    """Serve several Redfish trees on one localhost port: /bmc/<name>/redfish/v1/..."""

    def __init__(self, trees: dict[str, Tree], host: str = "127.0.0.1", port: int = 0, password: str | None = None):
        self.trees = trees
        self.password = password
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:  # silence
                pass

            def do_GET(self) -> None:  # noqa: N802
                if outer.password is not None and not outer._authorized(self.headers.get("Authorization")):
                    return self._send(401, {"error": "unauthorized"})
                parts = self.path.split("?", 1)[0].rstrip("/").split("/")
                # ['', 'bmc', '<name>', 'redfish', 'v1', ...]
                if len(parts) < 5 or parts[1] != "bmc" or parts[2] not in outer.trees:
                    return self._send(404, {"error": "unknown BMC"})
                doc = outer.trees[parts[2]].get("/" + "/".join(parts[3:]))
                if doc is None:
                    return self._send(404, {"error": "not found"})
                self._send(200, _rebase(doc, f"/bmc/{parts[2]}"))

            def _send(self, code: int, body: dict[str, Any]) -> None:
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer((host, port), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def _authorized(self, header: str | None) -> bool:
        import base64

        if not header or not header.startswith("Basic "):
            return False
        try:
            _, pw = base64.b64decode(header[6:]).decode().split(":", 1)
        except Exception:
            return False
        return pw == self.password

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def bmc_url(self, name: str) -> str:
        return f"{self.url}/bmc/{name}"

    def start(self) -> MockBMCServer:
        self.thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def __enter__(self) -> MockBMCServer:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


def _rebase(doc: Any, prefix: str) -> Any:
    """Prefix every @odata.id so links resolve under /bmc/<name>."""
    if isinstance(doc, dict):
        return {
            k: (prefix + v if k == "@odata.id" and isinstance(v, str) else _rebase(v, prefix)) for k, v in doc.items()
        }
    if isinstance(doc, list):
        return [_rebase(x, prefix) for x in doc]
    return doc
