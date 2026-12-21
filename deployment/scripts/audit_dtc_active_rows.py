#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Read-only population audit for ACTIVE dtc-history rows.

Spec: .kiro/specs/2026-09-29-dtc-clear-and-injection-truth-model/ (Group 6, task 6.1)

Classifies every ACTIVE dtc-history row and emits one TSV line per row, plus
summary totals. Re-running produces identical output: this script is READ-ONLY
and makes no writes to any table.

Each output line carries:
  verdict          REINJECT / CLEAR_STALE / ORPHAN / KEEP  (see below)
  vehicleId
  code             OBD-II or proprietary fault code
  age_days         (now_ms - firstSeenAt_ms) / ms_per_day,  or "?" if absent
  source           DTC row's source attribute, or "(none)"
  veh_data_source  vehicle-telemetry / cloud-telemetry / unknown / (missing)
  veh_exists       YES / NO
  fault_state_match YES / NO  (does vehicle faultState carry this code?)
  catalog_match    YES / NO  (does event-catalog have an entry for this code?)
  timestamp_ms     row range-key value
  firstSeenAt_ms   raw value, or "?"

Verdict logic
-------------
  ORPHAN       — vehicle not found in storage-vehicles
  KEEP         — vehicle has a live faultState entry carrying this code.
                 Must go through the vehicle path; do not bulk-clear.
  REINJECT     — vehicle exists, vehicle-telemetry (FWE-class), no faultState
                 match.  Candidate for re-injection via /faults (task 6.3).
  CLEAR_STALE  — everything else:
                   - cloud-telemetry / OEM1 vehicles (Flink owns their status)
                   - rows on vehicles with unknown/missing data-source
                   - directly-written rows (no source, flink-maintenance-processor)
                     on vehicles that are not REINJECT-eligible

Totals section reconciles to the ACTIVE row count.

EXECUTION PENDING — do NOT run against live data until reviewed.  When ready:
  ./.venv/bin/python deployment/scripts/audit_dtc_active_rows.py \\
      --stage staging --region us-west-2
Paste the totals section into decisions.md.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

import boto3

# Ensure the shared services package is importable when this script is run directly
# (e.g. `./.venv/bin/python deployment/scripts/audit_dtc_active_rows.py ...`).
# When run via pytest the conftest already inserts services/ on sys.path, so the
# insert is a no-op.
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
_SERVICES = os.path.join(_REPO_ROOT, "services")
if _SERVICES not in sys.path:
    sys.path.insert(0, _SERVICES)

from _shared.vehicle_data_source import classify_vehicle_data_source  # noqa: E402

_NOW_MS: int = int(time.time() * 1000)
_MS_PER_DAY: int = 86_400_000

# Source values that identify OEM1 / cloud-telemetry rows.  Status on these
# rows is owned by MaintenanceProcessor's Flink state machine.
_OEM1_SOURCES: frozenset[str] = frozenset({"oem1-uds-dtc"})

_HEADER = (
    "verdict\tvehicleId\tcode\tage_days\tsource\tveh_data_source"
    "\tveh_exists\tfault_state_match\tcatalog_match\ttimestamp_ms\tfirstSeenAt_ms"
)


# ── DDB helpers ──────────────────────────────────────────────────────────────

def _scan_all(table: Any) -> list[dict]:
    """Paginate-scan; return all items (boto3 resource Table or compatible mock)."""
    items: list[dict] = []
    resp = table.scan()
    items.extend(resp.get("Items", []))
    while "LastEvaluatedKey" in resp:
        resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
        items.extend(resp.get("Items", []))
    return items


def _get_vehicle(vehicles_table: Any, vehicle_id: str) -> dict | None:
    """Single GetItem for a vehicle record (cache in caller if needed)."""
    resp = vehicles_table.get_item(Key={"vehicleId": vehicle_id})
    return resp.get("Item")


# ── Classifiers ──────────────────────────────────────────────────────────────

def _vehicle_data_source(vehicle_item: dict) -> str:
    """Return a display string for the TSV report's ``veh_data_source`` column.

    Delegates to ``classify_vehicle_data_source`` (the single source of truth
    in ``services/_shared/vehicle_data_source.py``) and maps its abstract
    return values to the concrete labels used in the TSV output:

      'cloud'   → 'cloud-telemetry'  (OEM-feed vehicles; Flink owns their state)
      'vehicle' → 'vehicle-telemetry' (FWE-class vehicles; attested clear valid)
      None      → 'unknown({ds})' if a dataSource value is present but
                  unrecognised, or '(missing)' if the attribute is absent

    The verdict logic below (``_verdict``) and the ``_is_cloud_classified``
    guard in ``clear_stale_dtc_rows.py`` both depend on these strings, so
    the mapping must remain stable.
    """
    result = classify_vehicle_data_source(vehicle_item)
    if result == "cloud":
        return "cloud-telemetry"
    if result == "vehicle":
        return "vehicle-telemetry"
    # classify_vehicle_data_source returned None: absent/unrecognised
    ds = vehicle_item.get("dataSource")
    if ds:
        return f"unknown({ds})"
    return "(missing)"


def _has_fault_state_match(vehicle_item: dict, code: str) -> bool:
    """Return True if the vehicle's faultState carries this code in any ECU.

    The faultState.ecus map may be keyed by stringified ECU number ('2') or by
    a label like 'ECU2' — both spellings are valid (see decisions.md § FG8.1).
    We iterate all entries rather than assuming a specific key shape.
    """
    fault_state = vehicle_item.get("faultState") or {}
    ecus = fault_state.get("ecus") or {}
    for ecu_data in ecus.values():
        if isinstance(ecu_data, dict):
            if code in (ecu_data.get("dtcs") or []):
                return True
    return False


def _age_str(first_seen_at_ms: int | None) -> str:
    if first_seen_at_ms is None:
        return "?"
    elapsed = _NOW_MS - int(first_seen_at_ms)
    return f"{elapsed / _MS_PER_DAY:.1f}"


def _verdict(
    veh_exists: bool,
    veh_data_source: str,
    fault_state_match: bool,
) -> str:
    """Assign REINJECT / CLEAR_STALE / ORPHAN / KEEP verdict."""
    if not veh_exists:
        return "ORPHAN"
    if fault_state_match:
        return "KEEP"
    if veh_data_source == "vehicle-telemetry":
        return "REINJECT"
    return "CLEAR_STALE"


# ── Core logic ────────────────────────────────────────────────────────────────

def run(
    dtc_table: Any,
    vehicles_table: Any,
    catalog_table: Any,
    *,
    out: Any | None = None,
    _now_ms: int | None = None,
) -> dict[str, int]:
    """Audit all ACTIVE dtc-history rows and emit a TSV report.

    Parameters
    ----------
    dtc_table:       boto3 resource Table for cms-{stage}-storage-dtc-history
    vehicles_table:  boto3 resource Table for cms-{stage}-storage-vehicles
    catalog_table:   boto3 resource Table for cms-{stage}-event-catalog
    out:             file-like output (default: sys.stdout)
    _now_ms:         override current time in ms (testing only)

    Returns a counts dict with keys:
      total_active, KEEP, REINJECT, CLEAR_STALE, ORPHAN
    """
    if out is None:
        out = sys.stdout

    now_ms = _now_ms if _now_ms is not None else _NOW_MS

    print(_HEADER, file=out)

    # Pre-load event catalog dtc_codes for O(1) lookup
    catalog_codes: frozenset[str] = frozenset(
        str(item["dtc_code"])
        for item in _scan_all(catalog_table)
        if item.get("dtc_code")
    )

    # Scan dtc-history for ACTIVE rows
    active_rows = [
        r for r in _scan_all(dtc_table) if r.get("status") == "ACTIVE"
    ]

    # Cache vehicle lookups to avoid repeated GetItem calls
    vehicle_cache: dict[str, dict | None] = {}

    counts: dict[str, int] = defaultdict(int)
    counts["total_active"] = len(active_rows)

    for row in active_rows:
        vehicle_id = row.get("vehicleId", "")
        code = row.get("code", "")
        ts_ms = int(row.get("timestamp", 0))

        first_seen_raw = row.get("firstSeenAt")
        first_seen_ms: int | None = int(first_seen_raw) if first_seen_raw is not None else None

        source = row.get("source") or "(none)"

        # Vehicle lookup (cached)
        if vehicle_id not in vehicle_cache:
            vehicle_cache[vehicle_id] = _get_vehicle(vehicles_table, vehicle_id)
        vehicle_item = vehicle_cache[vehicle_id]
        veh_exists = vehicle_item is not None

        if veh_exists:
            veh_data_source = _vehicle_data_source(vehicle_item)
            fault_state_match = _has_fault_state_match(vehicle_item, code)
        else:
            veh_data_source = "n/a"
            fault_state_match = False

        catalog_match = code in catalog_codes

        # Age relative to passed-in now_ms for test reproducibility
        if first_seen_ms is not None:
            age = f"{(now_ms - first_seen_ms) / _MS_PER_DAY:.1f}"
        else:
            age = "?"

        v = _verdict(veh_exists, veh_data_source, fault_state_match)
        counts[v] += 1

        print(
            f"{v}\t{vehicle_id}\t{code}\t{age}\t{source}\t{veh_data_source}"
            f"\t{'YES' if veh_exists else 'NO'}"
            f"\t{'YES' if fault_state_match else 'NO'}"
            f"\t{'YES' if catalog_match else 'NO'}"
            f"\t{ts_ms}\t{first_seen_ms if first_seen_ms is not None else '?'}",
            file=out,
        )

    print(f"\n--- TOTALS (ACTIVE rows: {counts['total_active']}) ---", file=out)
    for v in ("KEEP", "REINJECT", "CLEAR_STALE", "ORPHAN"):
        print(f"  {v:<15} {counts[v]}", file=out)
    check = sum(counts[v] for v in ("KEEP", "REINJECT", "CLEAR_STALE", "ORPHAN"))
    ok = (
        "✓ reconciles"
        if check == counts["total_active"]
        else f"✗ mismatch ({check} != {counts['total_active']})"
    )
    print(f"  {'TOTAL':<15} {check}  {ok}", file=out)

    return dict(counts)


# ── Entry point ───────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only audit: classify every ACTIVE dtc-history row."
    )
    parser.add_argument("--stage", required=True, choices=["staging", "prod"])
    parser.add_argument("--region", required=True, metavar="<region>")
    parser.add_argument("--profile", default=None)
    args = parser.parse_args(argv)

    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    ddb = session.resource("dynamodb")
    prefix = f"cms-{args.stage}"

    dtc_table = ddb.Table(f"{prefix}-storage-dtc-history")
    vehicles_table = ddb.Table(f"{prefix}-storage-vehicles")
    catalog_table = ddb.Table(f"{prefix}-event-catalog")

    print(
        f"# audit_dtc_active_rows  stage={args.stage}  region={args.region}  "
        f"ts={datetime.now(timezone.utc).isoformat()}"
    )

    run(dtc_table, vehicles_table, catalog_table)
    return 0


if __name__ == "__main__":
    sys.exit(main())
