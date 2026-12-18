<p align="center">
  <img src="docs/images/thumbnail.png" alt="ReRack: stop shredding hardware that still works" width="760">
</p>

<p align="center">
  <a href="https://github.com/brandosabatini/rerack/actions/workflows/ci.yml"><img src="https://github.com/brandosabatini/rerack/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-0f766e" alt="Python">
  <img src="https://img.shields.io/badge/tests-77%20passing-22a06b" alt="Tests">
  <img src="https://img.shields.io/badge/coverage-96%25-22a06b" alt="Coverage">
  <img src="https://img.shields.io/badge/license-MIT-0f766e" alt="License">
</p>

# ReRack

**Give retired data-centre hardware a second life.** ReRack crawls retiring servers over
**Redfish**, grades every drive with a machine-learning model trained on **real Backblaze
fleet data**, decides what to redeploy, harvest, recycle or destroy, and only releases a
drive after a **NIST SP 800-88** sanitization that is verified, **Ed25519-signed** and
recorded in a tamper-evident ledger.

> Built for **Arbiter Hacks V1, Theme Track: Rethinking Waste**.

![Dashboard](docs/images/dashboard-overview.png)

**Demo video (2:46, captioned):** [docs/rerack-demo.mp4](docs/rerack-demo.mp4)

## The waste problem

Hyperscalers and research centres refresh servers every 4 to 5 years. Because a single
leaked drive can cost millions (the SEC fined Morgan Stanley $35M over un-wiped drives),
the default policy is **"shred every drive, recycle everything else"**. The result is
*tens of millions* of working storage devices destroyed each year
([Financial Times via TechSpot](https://www.techspot.com/news/96233-tech-companies-destroy-millions-reusable-storage-devices-every.html)),
plus DIMMs, CPUs and PSUs that go to the smelter with the chassis.

I work on computing infrastructure for a particle-physics experiment. At the end of a
run we wiped the disks of more than 100 retired machines by hand. Every one of those decisions
(is this drive healthy? is this wipe provable? where does this DIMM go?) was made with
spreadsheets. ReRack is the tool I wanted: **reuse by default, destroy only with
evidence, and prove every wipe.**

## What it does

| Step | How |
|---|---|
| **1. Inventory** | Read-only Redfish crawl of every BMC (iDRAC, iLO, XClarity, OpenBMC): CPUs, DIMMs with ECC counters, drives (`Storage` and legacy `SimpleStorage`), PSUs, power draw, weight, production date. Raw SMART comes from `smartctl --json` (ATA, SAS log pages and NVMe health log all supported). |
| **2. Grade drives (ML)** | Monotone logistic regression on SMART counters, trained on Backblaze Drive Stats. Each drive gets **A** (production reuse), **B** (non-critical reuse: labs, cold storage, donation) or **C** (destroy), plus a per-feature explanation. Flash is graded on wear and spare capacity. |
| **3. Decide** | Policy-as-code: young, healthy servers are **redeployed** whole; others are **harvested** (DDR4/DDR5 DIMMs, CPUs, PSUs, A/B drives); chassis and mainboard go to a **certified recycler**; only grade-C media is **destroyed**. |
| **4. Sanitize and prove it** | Purge commands per interface (ATA/SCSI/NVMe Sanitize, per IEEE 2883-2022), then a random-sample read-back proves no block of the original content survived. A signed certificate goes into a hash-chained ledger that a buyer can verify offline. |
| **5. Report** | Dashboard, JSON API, Prometheus `/metrics`, CSV for the ITAD vendor: kg kept in use, drives saved from the shredder, embodied CO₂e avoided (from published LCAs). |

![Architecture](docs/images/architecture.png)

## Results on the demo batch

`rerack demo` builds a 48-server decommissioning batch (typical 2013 to 2021 Dell, HPE and Supermicro
configurations). It serves them from 48 simulated BMCs and crawls them over real HTTP with
the same Redfish client used in production. **Every HDD's SMART counters are a real
drive-day record from Backblaze's held-out test split**, so the risk model runs on real
telemetry.

| | Shred-all policy | **ReRack** |
|---|---:|---:|
| Drives destroyed | 374 | **11** |
| Drives back in use (after a verified wipe) | 0 | **363** |
| Whole servers redeployed | 0 | **12** |
| Hardware mass kept in use | 0 kg | **572 kg** |
| Embodied CO₂e avoided | 0 | **32.9 t** (drives 14.7 t, DRAM 13.7 t, PSUs 2.4 t, chassis 2.1 t) |

## The model

Trained by [`ml/train.py`](ml/train.py) on **Backblaze Drive Stats, 2026-04-01 to 2026-06-30**
(91 daily snapshots of roughly 300k drives, **1,522 real failures**).

* **Target:** will this drive fail within the next 30 days? Snapshots are taken every 7 days, healthy ones are subsampled and re-weighted so the probabilities stay calibrated to the real base rate.
* **No leakage:** train/test split **by drive serial**; thresholds are chosen on the training split only.
* **Features:** log-scaled reallocated, pending and offline-uncorrectable sectors, uncorrectable errors, command timeouts, CRC errors, power-on hours, temperature, capacity. Vendor-specific counters are left out on purpose, so the model learns *health* and not *brand*.
* **Domain constraint:** weights on error counters are bounded at ≥ 0 (L-BFGS-B), so more errors can never make a drive look safer. The constraint *improved* held-out AUC (0.862 vs 0.854 unconstrained).
* **Explainable and dependency-free at runtime:** the model ships as a 2 KB JSON file; every grade decomposes into per-feature log-odds, shown on the dashboard.

| Held-out drives (30% of serials) | |
|---|---:|
| ROC AUC, shipped model | **0.862** |
| ROC AUC, monotone gradient boosting (reference) | 0.880 |
| 30-day failure rate, all drives | 0.133% |
| 30-day failure rate, **grade A** (96% of drives) | **0.049%**, 2.7× safer than average |
| 30-day failure rate, **grade C** (0.09% of drives) | **17.7%**, 133× the base rate |
| Failures kept out of production (graded B or C) | **65%** |

The boosted-tree reference gains only 0.018 AUC, so I ship the model a technician can read.

![Model evaluation](docs/images/model-evaluation.png)

## Trust: sanitization you can verify

* Categories follow **NIST SP 800-88 Rev. 2** (Clear / Purge / Destroy). Techniques follow **IEEE 2883-2022**: `hdparm` ATA Security Erase or Sanitize Block Erase, `sg_sanitize` for SAS, `nvme sanitize` for NVMe.
* **Verification:** before the wipe, ReRack hashes a random sample of blocks (always including the first and last). After the wipe, it re-reads them. If any block still holds its old content, or an overwrite left a block that is not uniform, the drive fails and its destination becomes *destroy*.
* **Certificates** carry the NIST sample-certificate fields (media identity, category, technique, tool, verification, destination, operator). Each one is signed with the site's Ed25519 key and chained by SHA-256 to the previous one. Editing, deleting, reordering or re-signing any entry with another key is detected (all covered by tests).

![Certificate](docs/images/certificate.png)

## Quick start

```bash
git clone https://github.com/brandosabatini/rerack && cd rerack
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"

rerack demo                       # crawl 48 simulated BMCs, build a batch
rerack plan                       # per-server plan + totals
rerack serve --demo               # dashboard on http://127.0.0.1:8000
```

Or with Docker: `docker compose up --build`, then open http://localhost:8000.

### On real hardware

```bash
# 1. inventory (read-only); password from $RERACK_BMC_PASSWORD or a prompt
rerack scan --bmc-file bmcs.txt --user root --insecure --smart ./smartctl-json/

# 2. review
rerack plan --csv itad-manifest.csv
rerack drive ZA1ABCDE             # why did this drive get its grade?

# 3. on the wipe station: dry run first, then --yes
rerack wipe --device /dev/sdb --serial ZA1ABCDE
rerack wipe --device /dev/sdb --serial ZA1ABCDE --yes --operator "J. Doe"

# 4. anyone can verify the ledger with the public key
rerack ledger pubkey > site.pub
rerack ledger verify --pubkey site.pub
```

Collect SMART with `smartctl --json -a /dev/sdX > serial.json`. The dashboard exports
Prometheus metrics at `/metrics` (`rerack_avoided_co2e_kg`, `rerack_drives{grade}`,
`rerack_release_status{status}`, `rerack_ledger_ok`), so a decommissioning campaign can
sit on the same Grafana as the rest of the data centre.

## Measuring success

ReRack targets one specific waste stream: **working drives and components shredded at
server end-of-life because nobody can prove they are healthy and clean.** It works if,
for each decommissioning batch, (1) the **share of drives destroyed** falls from ~100% to
the share the model grades C, (2) the **kg of hardware re-entering service** and
**embodied CO₂e avoided** rise, both reported per batch on `/metrics`, and (3) the field
failure rate of reused grade-A drives over their first 30 days stays at or below the fleet
base rate. That last metric is the model's own held-out claim (0.049% vs 0.133%), and
anyone can audit it against the signed ledger.

## Engineering

* **77 tests, 96% line coverage** (`pytest --cov=rerack`), run in CI on Python 3.11, 3.12 and 3.13 with `ruff` lint and format checks and a Docker smoke test.
* The Redfish crawler is tested against the **official DMTF `public-rackmount1` mockup** (vendored under BSD-3), served over real HTTP with Basic auth, including absent CPU sockets and DIMM slots, FPGAs that are not CPUs, and the `SimpleStorage` fallback.
* End-to-end CLI tests: demo → plan → CSV → dry-run → wipe a disk image → verify the ledger with a trusted public key; failed firmware sanitize is recorded as a failed certificate.
* Runtime dependencies: FastAPI, Jinja2, httpx, cryptography. No JavaScript framework, no CDN. Charts are server-side SVG.

```
src/rerack/
  redfish.py    read-only Redfish crawler          smart.py     smartctl JSON (ATA/SAS/NVMe)
  risk.py       model scoring + explanations      triage.py    disposition engine + summary
  sanitize.py   NIST/IEEE plans, overwrite, verify ledger.py   Ed25519 certificates, hash chain
  impact.py     LCA factors with sources           workspace.py batch on disk, release gating
  mockbmc.py    multi-BMC Redfish mock server      fleet.py     demo batch (real Backblaze SMART rows)
  web/          FastAPI dashboard, API, /metrics   cli.py       `rerack` command
ml/train.py     training pipeline on Backblaze Drive Stats
```

## Impact factors and sources

| Part | Embodied (manufacturing) | Source |
|---|---|---|
| HDD | 29.7 kg CO₂e per drive | Seagate, *Understanding Life Cycle Assessment and Embodied Carbon* |
| SSD | 109.8 kg CO₂e per TB | Dell, *Life Cycle Assessment of PowerEdge R740*, Table 4-2 |
| DRAM | 1.39 kg CO₂e per GB | same, DIMMs > 90% of 591.8 kg for 12 × 32 GB |
| PSU / chassis + mainboard + fans | 31.3 / 220.5 kg CO₂e | same |

Only manufacturing emissions are counted, multiplied by a 0.8 displacement factor
(not every reused part replaces a new purchase). Masses are typical spec-sheet values.

## What's next

* Run against a live iDRAC/iLO fleet and publish the field failure rate of reused grade-A drives.
* Push wipe jobs to an iPXE-booted wipe image so a whole rack sanitizes itself.
* A public verification page per certificate (QR code on the drive caddy) for second-hand buyers.
* Retrain quarterly as Backblaze publishes new data; add SAS and NVMe failure data as it becomes available.

## Credits

* Drive data: [Backblaze Drive Stats](https://www.backblaze.com/cloud-storage/resources/hard-drive-test-data). Backblaze is the source; the data is free and not sold.
* Redfish mockup: [DMTF Redfish-Mockup-Server](https://github.com/DMTF/Redfish-Mockup-Server) (BSD-3).
* Standards: NIST SP 800-88 Rev. 2, IEEE 2883-2022, DMTF DSP0266.

MIT © 2026 Brando Marzio Sabatini
