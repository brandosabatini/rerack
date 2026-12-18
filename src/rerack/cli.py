"""ReRack command line.

rerack demo      build a demo batch by crawling simulated BMCs over Redfish
rerack scan      crawl real BMCs (and smartctl JSON) into a batch
rerack plan      print the disposition plan
rerack drive     explain one drive's grade
rerack wipe      sanitize a device, verify it and sign a certificate
rerack ledger    verify the certificate ledger / export the public key
rerack serve     run the dashboard
"""

from __future__ import annotations

import argparse
import csv
import getpass
import json
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path

from . import __version__, fleet, sanitize, smart
from .mockbmc import MockBMCServer, asset_to_tree
from .models import Asset
from .redfish import RedfishClient, RedfishError
from .risk import FEATURE_LABELS, assess
from .workspace import Workspace, WorkspaceError

DEFAULT_WS = os.environ.get("RERACK_WORKSPACE", "rerack-workspace")


def _ws(args) -> Workspace:
    return Workspace(args.workspace)


def cmd_demo(args) -> int:
    assets, docs = fleet.generate(n=args.servers, seed=args.seed)
    trees = {a.asset_id: asset_to_tree(a) for a in assets}
    collected: list[Asset] = []
    with MockBMCServer(trees) as srv:
        for a in assets:
            with RedfishClient(srv.bmc_url(a.asset_id)) as c:
                collected.extend(c.collect())
    readings = [smart.parse_smartctl(d) for d in docs]
    enriched = smart.attach(collected, readings)
    _ws(args).init(
        "Demo decommission batch",
        collected,
        {"demo": True, "seed": args.seed, "bmcs": len(trees), "smart_readings": enriched},
    )
    _, summary = _ws(args).plan()
    print(
        f"Crawled {len(trees)} simulated BMCs over Redfish, attached {enriched} smartctl readings.\n"
        f"Batch written to {args.workspace}/batch.json\n"
        f"  redeploy {summary.redeployed} servers, harvest {summary.harvested}\n"
        f"  drives: {summary.drives_reused} reused, {summary.drives_destroyed} destroyed "
        f"(shred-all policy: {summary.baseline_drives_destroyed})\n"
        f"  {summary.reused_kg:,.0f} kg kept in use, {summary.avoided_co2e:,.0f} kg CO2e avoided\n"
        f"Next: rerack serve --demo -w {args.workspace}"
    )
    return 0


def cmd_scan(args) -> int:
    targets = list(args.bmc or [])
    if args.bmc_file:
        targets += [
            ln.strip() for ln in Path(args.bmc_file).read_text().splitlines() if ln.strip() and not ln.startswith("#")
        ]
    if not targets:
        print("error: give at least one --bmc URL or --bmc-file", file=sys.stderr)
        return 2
    password = args.password or os.environ.get("RERACK_BMC_PASSWORD")
    if args.user and password is None:
        password = getpass.getpass(f"BMC password for {args.user}: ")
    assets: list[Asset] = []
    failures = 0
    for url in targets:
        try:
            with RedfishClient(url, args.user, password, verify_tls=not args.insecure) as c:
                got = c.collect()
            assets.extend(got)
            print(f"ok   {url}: {len(got)} system(s)")
        except (RedfishError, ValueError) as e:
            failures += 1
            print(f"FAIL {url}: {e}", file=sys.stderr)
    readings = []
    for p in args.smart or []:
        path = Path(p)
        files = sorted(path.glob("*.json")) if path.is_dir() else [path]
        for f in files:
            try:
                readings.append(smart.load_smartctl_file(f))
            except (ValueError, KeyError) as e:
                print(f"skip {f}: {e}", file=sys.stderr)
    enriched = smart.attach(assets, readings)
    if args.year:
        for a in assets:
            a.year = a.year or args.year
    _ws(args).init(args.name, assets, {"bmcs": len(targets), "failed": failures, "smart_readings": enriched})
    print(f"{len(assets)} servers, {enriched} drives enriched with SMART -> {args.workspace}/batch.json")
    return 1 if failures and not assets else 0


def cmd_plan(args) -> int:
    decisions, summary = _ws(args).plan()
    if args.json:
        print(json.dumps({"summary": summary.to_dict(), "assets": [d.to_dict() for d in decisions]}, indent=1))
        return 0
    if args.csv:
        with open(args.csv, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["asset_id", "kind", "ref", "label", "disposition", "grade", "kg", "co2e", "reasons"])
            for d in decisions:
                for p in d.parts:
                    w.writerow(
                        [
                            d.asset.asset_id,
                            p.kind,
                            p.ref,
                            p.label,
                            p.disposition.value,
                            p.grade.value if p.grade else "",
                            f"{p.footprint.kg:.3f}",
                            f"{p.footprint.co2e:.2f}",
                            "; ".join(p.reasons),
                        ]
                    )
        print(f"wrote {args.csv}")
        return 0
    print(f"{'ASSET':<12} {'MODEL':<28} {'YEAR':<5} {'PLAN':<9} {'DRIVES A/B/C':<13} REUSED")
    for d in decisions:
        g = {"A": 0, "B": 0, "C": 0}
        for p in d.parts:
            if p.grade:
                g[p.grade.value] += 1
        model = f"{d.asset.manufacturer} {d.asset.model}"[:28]
        plan_name = "harvest" if d.disposition.value == "reuse" else d.disposition.value
        print(
            f"{d.asset.asset_id:<12} {model:<28} {d.asset.year or '-':<5} {plan_name:<9} "
            f"{g['A']:>3}/{g['B']:>3}/{g['C']:>3}   {d.reused.kg:7.1f} kg"
        )
    s = summary
    print(
        f"\n{s.assets} servers: {s.redeployed} redeployed, {s.harvested} harvested. "
        f"Drives: {s.drives_reused} reused / {s.drives_destroyed} destroyed "
        f"(shred-all: {s.baseline_drives_destroyed}).\n"
        f"{s.reused_kg:,.0f} kg kept in use, {s.avoided_co2e:,.0f} kg CO2e of manufacturing avoided."
    )
    return 0


def cmd_drive(args) -> int:
    _, assets = _ws(args).load()
    for a in assets:
        for d in a.drives:
            if d.serial == args.serial:
                r = assess(d)
                kind = f"{d.media.value} {d.protocol.value} {d.capacity_tb:.2f} TB"
                print(f"{d.serial}  {kind}  {d.model}  (in {a.asset_id})")
                print(f"grade {r.grade.value}  p(fail)={r.probability:.4f}  via {r.method}")
                for reason in r.reasons:
                    print(f"  - {reason}")
                if r.contributions:
                    print("contributions (log-odds, + raises risk):")
                    for k, v in sorted(r.contributions.items(), key=lambda kv: -abs(kv[1])):
                        print(f"  {FEATURE_LABELS.get(k, k):<32} {v:+.3f}   raw={d.smart.get(k, 0):g}")
                return 0
    print(f"no drive {args.serial!r} in batch", file=sys.stderr)
    return 1


def _is_target_ok(path: str) -> bool:
    try:
        m = os.stat(path).st_mode
    except FileNotFoundError:
        return False
    return stat.S_ISBLK(m) or stat.S_ISREG(m)


def cmd_wipe(args) -> int:
    ws = _ws(args)
    decisions, _ = ws.plan()
    found = None
    for dec in decisions:
        for p in dec.parts:
            if p.kind == "drive" and p.ref == args.serial:
                found = (dec, p, next(d for d in dec.asset.drives if d.serial == args.serial))
    if not found:
        print(f"no drive {args.serial!r} in batch", file=sys.stderr)
        return 1
    dec, part, drive = found
    if not _is_target_ok(args.device):
        print(f"{args.device}: not a block device or regular file", file=sys.stderr)
        return 2
    destroy = part.disposition.value == "destroy"
    if args.method == "purge":
        plan_ = sanitize.plan_for(drive, args.device)
    else:
        plan_ = sanitize.SanitizePlan("Clear", "Software overwrite, single pass 0x00", "rerack.sanitize.overwrite", [])
    print(
        f"Drive {drive.serial} ({drive.model}) on {args.device}: plan={part.disposition.value}, "
        f"grade={part.grade.value if part.grade else '-'}"
    )
    print(f"Method: {plan_.category} / {plan_.technique}")
    for c in plan_.commands:
        print(f"  $ {c}")
    if not args.yes:
        print("\nDry run. Re-run with --yes to DESTROY ALL DATA on the device.")
        return 0
    fp = sanitize.fingerprint(args.device, samples=args.samples)
    if args.method == "purge":
        for c in plan_.commands:
            print(f"running: {c}")
            res = subprocess.run(shlex.split(c), capture_output=True, text=True)
            if res.returncode != 0:
                print(res.stderr, file=sys.stderr)
                print("firmware sanitize failed; recording a FAILED certificate", file=sys.stderr)
                break
        ver = sanitize.verify(args.device, fp, expect_uniform=False)
    else:

        def progress(done: int, total: int) -> None:
            print(f"\r  overwriting {done / total:6.1%}", end="", flush=True)

        sanitize.overwrite(args.device, progress=progress)
        print()
        ver = sanitize.verify(args.device, fp, expect_uniform=True)
    operator = {"name": args.operator or getpass.getuser(), "organization": args.organization or ""}
    entry = ws.record(dec.asset, drive, part, plan_, ver, operator, {"device": args.device, "destroy_after": destroy})
    print(f"verification {'PASSED' if ver.passed else 'FAILED'}: {ver.method}")
    for n in ver.notes:
        print(f"  ! {n}")
    print(
        f"certificate {entry['certificate']['certificate_id']} -> ledger entry #{entry['seq']} ({entry['hash'][:16]}…)"
    )
    return 0 if ver.passed else 3


def cmd_ledger(args) -> int:
    ws = _ws(args)
    if args.action == "pubkey":
        print(ws.signer().public_pem(), end="")
        return 0
    trusted = Path(args.pubkey).read_text() if args.pubkey else None
    rep = ws.ledger().verify(trusted)
    if args.json:
        print(json.dumps(rep.to_dict(), indent=1))
    else:
        print(f"{'OK' if rep.ok else 'FAILED'}: {rep.entries} entries")
        for e in rep.errors:
            print(f"  ! {e}")
    return 0 if rep.ok else 1


def cmd_serve(args) -> int:
    import uvicorn

    from .web.app import create_app

    if not _ws(args).exists():
        print(f"no batch in {args.workspace}; run `rerack demo` or `rerack scan` first", file=sys.stderr)
        return 1
    uvicorn.run(create_app(args.workspace, demo=args.demo), host=args.host, port=args.port, log_level="info")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="rerack", description="Give retired data-centre hardware a second life.")
    p.add_argument("--version", action="version", version=f"rerack {__version__}")
    p.add_argument("-w", "--workspace", default=DEFAULT_WS, help=f"batch directory (default: {DEFAULT_WS})")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("demo", help="build a demo batch from simulated BMCs")
    s.add_argument("--servers", type=int, default=48)
    s.add_argument("--seed", type=int, default=2026)
    s.set_defaults(func=cmd_demo)

    s = sub.add_parser("scan", help="crawl BMCs over Redfish into a batch")
    s.add_argument("--bmc", action="append", help="BMC base URL, e.g. https://10.0.0.21 (repeatable)")
    s.add_argument("--bmc-file", help="file with one BMC URL per line")
    s.add_argument("--user", help="BMC user (password from --password, $RERACK_BMC_PASSWORD or prompt)")
    s.add_argument("--password")
    s.add_argument("--insecure", action="store_true", help="skip TLS verification (self-signed BMC certs)")
    s.add_argument("--smart", action="append", help="smartctl --json file or directory (repeatable)")
    s.add_argument("--year", type=int, help="purchase year to assume when the BMC reports none")
    s.add_argument("--name", default="Decommission batch")
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser("plan", help="print the disposition plan")
    s.add_argument("--json", action="store_true")
    s.add_argument("--csv", help="write a per-part CSV for the ITAD vendor")
    s.set_defaults(func=cmd_plan)

    s = sub.add_parser("drive", help="explain one drive's grade")
    s.add_argument("serial")
    s.set_defaults(func=cmd_drive)

    s = sub.add_parser("wipe", help="sanitize a device, verify, and sign a certificate")
    s.add_argument("--device", required=True, help="block device or image file")
    s.add_argument("--serial", required=True, help="drive serial in the batch")
    s.add_argument(
        "--method",
        choices=["clear", "purge"],
        default="purge",
        help="purge: firmware sanitize (hdparm/sg_sanitize/nvme); clear: software overwrite",
    )
    s.add_argument("--samples", type=int, default=1024, help="blocks sampled for verification")
    s.add_argument("--operator")
    s.add_argument("--organization")
    s.add_argument("--yes", action="store_true", help="actually erase (otherwise dry run)")
    s.set_defaults(func=cmd_wipe)

    s = sub.add_parser("ledger", help="verify the certificate ledger")
    s.add_argument("action", choices=["verify", "pubkey"])
    s.add_argument("--pubkey", help="trusted site public key (PEM)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_ledger)

    s = sub.add_parser("serve", help="run the web dashboard")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--demo", action="store_true", help="enable demo sanitize buttons (disk images)")
    s.set_defaults(func=cmd_serve)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except WorkspaceError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
