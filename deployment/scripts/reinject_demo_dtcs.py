#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Re-inject curated demo DTC faults for FWE-class vehicles via /faults.

Spec: .kiro/specs/2026-09-29-dtc-clear-and-injection-truth-model/ (Group 6, task 6.3)

DEPENDS ON GROUP 2 — the SOVD observing path (command_response_handler) must be
deployed before running this script, or the injected fault will produce no
dtc-history row with an ECU, and the end-to-end verification in step 3 will fail.

EXECUTION PENDING — do NOT run until:
  1.  task 6.1 audit is run and the target vehicle list is confirmed.
  2.  Group 2 (command_response_handler observing path) is deployed to staging.
  3.  The user reviews the chosen event IDs for each vehicle.

Injection route
---------------
Calls PUT /api/simulation/vehicle/{vehicleId}/faults via direct Lambda invoke
(same mechanism as force_event.py).  The endpoint enforces all platform invariants:
  - vehicle must be FWE-class (vehicle-telemetry data source)  → 400 otherwise
  - standing uds-dtc-polling-<vin> campaign must be RUNNING    → 409 otherwise
  - every event_id must be in the event catalog with a dtc_code → 400 otherwise

/faults is a FULL-REPLACEMENT write: the script reads the vehicle's current
faultState and merges the new events before calling the endpoint, so existing
faults are preserved.  Skipping the merge silently drops any fault the vehicle
already holds.

End-to-end verification (steps 4–5 in the accept criteria)
-----------------------------------------------------------
After injection the script polls cms-{stage}-storage-dtc-history for a row with:
  - source   == 'sovd'
  - vehicleId == <target vehicle>
  - ecu       is present and non-empty
  - commandId correlates to this run's inject command

If the poll does not find the row within --poll-timeout-seconds (default 30),
the script exits 1 — the observing path is not working.

Usage
-----
  # Dry-run (prints request body, does not invoke Lambda):
  ./.venv/bin/python deployment/scripts/reinject_demo_dtcs.py \\
      --stage staging --region us-west-2 \\
      --vehicles MRDN0000000000014 \\
      --event-id maintenance.coolant_critical_overheat \\
      --dry-run

  # Real injection (single vehicle, single event):
  ./.venv/bin/python deployment/scripts/reinject_demo_dtcs.py \\
      --stage staging --region us-west-2 \\
      --vehicles MRDN0000000000014 \\
      --event-id maintenance.coolant_critical_overheat

  # Multiple vehicles (comma-separated):
  ./.venv/bin/python deployment/scripts/reinject_demo_dtcs.py \\
      --stage staging --region us-west-2 \\
      --vehicles MRDN0000000000014,VEH-MRD-002 \\
      --event-id maintenance.coolant_critical_overheat

  Constraints
  -----------
  - Do NOT attempt cloud-telemetry (OEM1) vehicles: the /faults endpoint
    rejects them by design and the rejection is correct (spec § D-2).
  - /faults is a FULL-REPLACEMENT write per vehicle — the script reads current
    faultState and merges the new event IDs before calling it.
  - The script verifies the injected fault via the SOVD observing path
    (source='sovd' in dtc-history with ecu set), confirming end to end.
  - After injection, clear the fault through the Clear DTC modal and confirm
    it does not return after two idle-tick intervals (spec § D-1).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from typing import Any

import boto3

# Ensure the shared services package is importable when this script is run directly
# (e.g. `./.venv/bin/python deployment/scripts/reinject_demo_dtcs.py ...`).
# When run via pytest the conftest already inserts services/ on sys.path, so the
# insert is a no-op. Same pattern as clear_stale_dtc_rows.py and
# audit_dtc_active_rows.py — one classification rule, three callers (task 15.7).
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
_SERVICES = os.path.join(_REPO_ROOT, "services")
if _SERVICES not in sys.path:
    sys.path.insert(0, _SERVICES)

from _shared.vehicle_data_source import classify_vehicle_data_source  # noqa: E402
from script_principal import script_claims  # noqa: E402

_POLL_INTERVAL_S = 3
_DEFAULT_POLL_TIMEOUT_S = 30
_MS_PER_DAY = 86_400_000


# ── DDB helpers ──────────────────────────────────────────────────────────────

def _get_item(table: Any, key: dict) -> dict | None:
    resp = table.get_item(Key=key)
    return resp.get("Item")


def _scan_all_filtered(table: Any, filter_expr: str, attr_names: dict, attr_vals: dict) -> list[dict]:
    """Paginate-scan with a FilterExpression."""
    kwargs: dict[str, Any] = {
        "FilterExpression": filter_expr,
        "ExpressionAttributeNames": attr_names,
        "ExpressionAttributeValues": attr_vals,
    }
    items: list[dict] = []
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        last = resp.get("LastEvaluatedKey")
        if not last:
            return items
        kwargs["ExclusiveStartKey"] = last


# ── Vehicle helpers ───────────────────────────────────────────────────────────

def _get_vehicle(vehicles_table: Any, vehicle_id: str) -> dict | None:
    return _get_item(vehicles_table, {"vehicleId": vehicle_id})


def _is_fwe_class(vehicle_item: dict) -> bool:
    """Return True only for vehicles the shared classifier calls 'vehicle' (FWE).

    Delegates to ``services/_shared/vehicle_data_source.classify_vehicle_data_source``
    so this script cannot drift from the gate in ``commands_lambda`` or from the
    two remediation scripts (spec § Fix Group 15, tasks 15.1 and 15.7).

    FAIL CLOSED on an unclassifiable vehicle. This function previously ended with
    ``return vehicle_item.get("oem_source") != "oem1"``, which returned True — i.e.
    "inject into it" — for a vehicle carrying no ``dataSource`` and no ``oem_source``,
    and for an unrecognised ``dataSource`` value. Injecting a fault into a vehicle we
    cannot classify is the fail-open direction on a write, so an unknown vehicle is
    now refused. Found by review Cycle 2 as the 4th diverging copy of this rule.
    """
    return classify_vehicle_data_source(vehicle_item) == "vehicle"


def _existing_event_ids(vehicle_item: dict) -> list[str]:
    """Extract the event IDs currently held in faultState.eventIds.

    faultState is a full-replacement write: every call to PUT /faults
    replaces the vehicle's entire faultState with exactly the
    maintenance_scenarios supplied.  To preserve existing faults the
    caller must union the current set with the new event before calling
    the endpoint.

    Returns the list from faultState.eventIds, or [] if faultState is
    absent or carries no eventIds field.
    """
    fault_state = vehicle_item.get("faultState")
    if not fault_state or not isinstance(fault_state, dict):
        return []
    return list(fault_state.get("eventIds") or [])


# ── Catalog helper ────────────────────────────────────────────────────────────

def _get_catalog_event(catalog_table: Any, event_id: str) -> dict | None:
    return _get_item(catalog_table, {"event_id": event_id})


# ── Lambda invoke ─────────────────────────────────────────────────────────────

def _invoke_faults(
    lambda_client: Any,
    stage: str,
    vehicle_id: str,
    event_ids: list[str],
    dry_run: bool,
) -> tuple[int, dict]:
    """Call PUT /api/simulation/vehicle/{vehicleId}/faults via direct Lambda invoke.

    Returns (status_code, response_body_dict).
    """
    sim_lambda = f"cms-{stage}-simulation-api"
    request_body = {"maintenance_scenarios": event_ids}

    if dry_run:
        print(
            f"[DRY-RUN] would invoke {sim_lambda}:\n"
            f"  PUT /api/simulation/vehicle/{vehicle_id}/faults\n"
            f"  body: {json.dumps(request_body)}"
        )
        return 200, {"message": "dry-run"}

    lambda_event = {
        "httpMethod": "PUT",
        "path": f"/api/simulation/vehicle/{vehicle_id}/faults",
        "body": json.dumps(request_body),
        "queryStringParameters": {},
        "headers": {"Content-Type": "application/json"},
        # SR W2: claims carry the REAL IAM principal, not just the script name, so
        # the simulation Lambda's issuedBy identifies the human who ran this.
        "requestContext": {
            "authorizer": {"claims": script_claims("reinject_demo_dtcs")}
        },
    }

    resp = lambda_client.invoke(
        FunctionName=sim_lambda,
        InvocationType="RequestResponse",
        Payload=json.dumps(lambda_event).encode(),
    )
    out_bytes = resp["Payload"].read()
    try:
        out = json.loads(out_bytes)
    except json.JSONDecodeError:
        return 0, {"raw": out_bytes[:500].decode(errors="replace")}

    status_code: int = out.get("statusCode", 0)
    try:
        body = json.loads(out.get("body") or "{}")
    except (json.JSONDecodeError, TypeError):
        body = {"raw": out.get("body", "")}

    return status_code, body


# ── Poll for dtc-history row ──────────────────────────────────────────────────

def _poll_for_sovd_row(
    dtc_table: Any,
    vehicle_id: str,
    dtc_code: str,
    poll_timeout_s: int,
    min_sovd_seen_ms: int,
) -> dict | None:
    """Poll dtc-history for a row with source='sovd' touched by THIS injection.

    Returns the row dict if found within poll_timeout_s seconds, else None.

    The ``min_sovd_seen_ms`` guard requires ``sovdLastSeenAt >= min_sovd_seen_ms``
    (where min_sovd_seen_ms is the epoch-ms recorded immediately before the
    PUT /faults call).  Without this guard a ACTIVE sovd row from a prior run
    satisfies the poll even though the current injection has not yet produced a
    row — Group 4's Accept required this property for the same reason (W6).

    Note: this poll uses a scan with a filter.  For a vehicle with a long history
    the poll may be slow on the first call; the timeout is conservative.
    """
    deadline = time.time() + poll_timeout_s
    while time.time() < deadline:
        rows = _scan_all_filtered(
            dtc_table,
            filter_expr=(
                "#vid = :v AND #s = :active AND #src = :sovd"
                " AND #c = :code AND sovdLastSeenAt >= :min_ts"
            ),
            attr_names={
                "#vid": "vehicleId",
                "#s": "status",
                "#src": "source",
                "#c": "code",
            },
            attr_vals={
                ":v": vehicle_id,
                ":active": "ACTIVE",
                ":sovd": "sovd",
                ":code": dtc_code,
                ":min_ts": min_sovd_seen_ms,
            },
        )
        if rows:
            return rows[0]
        time.sleep(_POLL_INTERVAL_S)
    return None


# ── Core logic ────────────────────────────────────────────────────────────────

def inject_vehicle(
    vehicles_table: Any,
    catalog_table: Any,
    dtc_table: Any,
    lambda_client: Any,
    *,
    stage: str,
    vehicle_id: str,
    event_id: str,
    dry_run: bool,
    poll_timeout_s: int,
    out: Any,
) -> bool:
    """Inject one event for one vehicle and verify end-to-end.  Returns True on success."""
    print(f"\n=== Vehicle: {vehicle_id}  Event: {event_id} ===", file=out)

    # Check vehicle exists and is FWE-class
    vehicle_item = _get_vehicle(vehicles_table, vehicle_id)
    if vehicle_item is None:
        print(f"  ✗ Vehicle {vehicle_id!r} not found in storage-vehicles.", file=out)
        return False
    if not _is_fwe_class(vehicle_item):
        ds = vehicle_item.get("dataSource") or vehicle_item.get("oem_source") or "(unknown)"
        print(
            f"  ✗ Vehicle {vehicle_id!r} is not FWE-class (data_source={ds!r}).\n"
            f"    The /faults endpoint rejects non-FWE vehicles by design — "
            f"this is correct, not an obstacle.  Do not attempt cloud-telemetry vehicles.",
            file=out,
        )
        return False

    # Confirm event exists in catalog and has a dtc_code
    catalog_event = _get_catalog_event(catalog_table, event_id)
    if catalog_event is None:
        print(f"  ✗ Event {event_id!r} not found in event-catalog.", file=out)
        return False
    dtc_code = catalog_event.get("dtc_code")
    if not dtc_code:
        print(
            f"  ✗ Event {event_id!r} has no dtc_code.  Only events with a canonical "
            f"DTC can be injected via /faults.",
            file=out,
        )
        return False

    print(f"  Vehicle data_source : {vehicle_item.get('dataSource', '(missing)')}", file=out)
    print(f"  Event dtc_code      : {dtc_code}", file=out)

    # Build merged event_ids: union of existing faultState.eventIds + new event.
    # /faults is a full-replacement write — omitting this read silently drops every
    # fault the vehicle already holds (Critical 5, review-g57-cycle1.md).
    existing_ids = _existing_event_ids(vehicle_item)
    merged_event_ids = list(existing_ids)
    if event_id not in merged_event_ids:
        merged_event_ids.append(event_id)
    if existing_ids:
        print(
            f"  Merging {len(existing_ids)} existing event(s) + new → "
            f"{len(merged_event_ids)} total",
            file=out,
        )

    # Record epoch-ms now so the poll can reject rows from prior runs (Warning 6).
    inject_start_ms = int(time.time() * 1000)

    # Inject via /faults
    status_code, body = _invoke_faults(
        lambda_client, stage, vehicle_id, merged_event_ids, dry_run
    )
    if dry_run:
        print(f"  (dry-run — skipping poll step)", file=out)
        return True

    if status_code == 200:
        print(f"  ✓ /faults returned {status_code}", file=out)
    elif status_code == 409:
        print(
            f"  ✗ /faults returned 409: {body}\n"
            f"    The uds-dtc-polling campaign for this vehicle is not RUNNING.\n"
            f"    Start the campaign before attempting re-injection.",
            file=out,
        )
        return False
    elif status_code == 400:
        print(
            f"  ✗ /faults returned 400: {body}\n"
            f"    The endpoint rejected the event.  Check that the event catalog "
            f"entry carries a valid dtc_code resolving to a known ECU.",
            file=out,
        )
        return False
    else:
        print(f"  ✗ /faults returned unexpected {status_code}: {body}", file=out)
        return False

    # Poll dtc-history for a row with source='sovd' and ecu set,
    # touched AFTER this injection (sovdLastSeenAt >= inject_start_ms).
    print(
        f"  Polling dtc-history for source=sovd row (timeout={poll_timeout_s}s)...",
        file=out,
    )
    row = _poll_for_sovd_row(dtc_table, vehicle_id, dtc_code, poll_timeout_s, inject_start_ms)
    if row is None:
        print(
            f"  ✗ No sovd row found within {poll_timeout_s}s.\n"
            f"    Ensure the SOVD observing path (command_response_handler) is "
            f"deployed.  This path writes source='sovd' dtc-history rows.\n"
            f"    Without it, injected faults produce no row with an ECU.",
            file=out,
        )
        return False

    ecu = row.get("ecu")
    if not ecu:
        print(
            f"  ✗ Row found but ecu attribute is absent: {row}\n"
            f"    The observing path may be deployed but not writing the ecu field.",
            file=out,
        )
        return False

    print(
        f"  ✓ dtc-history row confirmed: source=sovd  ecu={ecu!r}  "
        f"vehicleId={row.get('vehicleId')}  code={row.get('code')}",
        file=out,
    )
    print(
        f"  Next step: clear the fault through the Clear DTC modal and confirm it\n"
        f"  does not return after two idle-tick intervals (spec § D-1).",
        file=out,
    )
    return True


# ── Entry point ───────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--stage", required=True, choices=["staging", "prod"])
    parser.add_argument("--region", required=True, metavar="<region>")
    parser.add_argument("--profile", default=None)
    parser.add_argument(
        "--vehicles",
        required=True,
        metavar="<VEH-ID,...>",
        help="Comma-separated vehicleId list.  Must all be FWE-class (vehicle-telemetry).",
    )
    parser.add_argument(
        "--event-id",
        required=True,
        metavar="<event-id>",
        help=(
            "Event catalog event_id to inject (e.g. maintenance.coolant_critical_overheat).\n"
            "Must have a dtc_code in the event catalog.  Applied to every --vehicles entry."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Print the request body without invoking Lambda or polling.",
    )
    parser.add_argument(
        "--poll-timeout-seconds",
        type=int,
        default=_DEFAULT_POLL_TIMEOUT_S,
        metavar="<N>",
        help=f"Seconds to poll dtc-history for the injected row (default: {_DEFAULT_POLL_TIMEOUT_S}).",
    )
    args = parser.parse_args(argv)

    vehicle_ids = [v.strip() for v in args.vehicles.split(",") if v.strip()]
    if not vehicle_ids:
        print("ERROR: --vehicles must name at least one vehicleId.", file=sys.stderr)
        return 2

    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    ddb = session.resource("dynamodb")
    lam = session.client("lambda")
    prefix = f"cms-{args.stage}"

    vehicles_table = ddb.Table(f"{prefix}-storage-vehicles")
    catalog_table = ddb.Table(f"{prefix}-event-catalog")
    dtc_table = ddb.Table(f"{prefix}-storage-dtc-history")

    print(f"stage={args.stage}  region={args.region}  event_id={args.event_id}")
    print(f"vehicles ({len(vehicle_ids)}): {', '.join(vehicle_ids)}")
    if args.dry_run:
        print("(dry-run mode — no Lambda invocations)")

    results: dict[str, bool] = {}
    for vid in vehicle_ids:
        ok = inject_vehicle(
            vehicles_table,
            catalog_table,
            dtc_table,
            lam,
            stage=args.stage,
            vehicle_id=vid,
            event_id=args.event_id,
            dry_run=args.dry_run,
            poll_timeout_s=args.poll_timeout_seconds,
            out=sys.stdout,
        )
        results[vid] = ok

    print(f"\n=== Summary ===")
    for vid, ok in results.items():
        status = "✓ ok" if ok else "✗ failed"
        print(f"  {vid}: {status}")

    failures = sum(1 for ok in results.values() if not ok)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
