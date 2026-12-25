#!/usr/bin/env python3
"""
Force a specific event to fire for a single vehicle, on demand.

This script reads an event from cms-{stage}-event-catalog and injects it by
calling **PUT /api/simulation/vehicle/{vehicleId}/faults** — the canonical
injection route. That endpoint enforces all platform invariants: the vehicle
must be FWE-class, the standing ``uds-dtc-polling-<vin>`` campaign must be
RUNNING (409 otherwise), every event_id must be in the catalog, its
``dtc_code`` must resolve to a real ECU (400 otherwise). The resulting
``faultState`` write means the fault is vehicle-backed: it persists across
restarts, it produces a ``dtc-history`` row with ``ecu`` set (via the SOVD
observing path), and the operator-attested Clear DTC flow can revoke it.

A DTC injected this way can be cleared from the UI by:
  1. Using the Clear DTC modal (vehicle path, spec § D-1).
  2. OR, after the fault is cleared bus-side, ``--clear`` below marks
     the ``dtc-history`` row CLEARED, then completes the code's open
     maintenance alerts when no row of the code is still active (an older
     ACTIVE row outside its 24 h window keeps them open; exit 1 when the
     alert completion fails).

The 400/409 responses from /faults are surfaced verbatim — those messages
are the validation operators need to see (spec § D-2).

Usage::

    # Inject a fault (default):
    python3 deployment/scripts/force_event.py \\
        --vehicle-id VEH-0025 \\
        --event-id maintenance.coolant_critical_overheat

    # Print the request body without invoking Lambda:
    python3 deployment/scripts/force_event.py \\
        --vehicle-id VEH-0025 \\
        --event-id maintenance.coolant_critical_overheat \\
        --dry-run

    # List all available events grouped by severity hint:
    python3 deployment/scripts/force_event.py --list

    # Clear the dtc-history row after a bus-side clear (mark status=CLEARED):
    python3 deployment/scripts/force_event.py \\
        --vehicle-id VEH-0025 \\
        --event-id maintenance.coolant_critical_overheat \\
        --clear

Exit codes::

    0  success
    1  event not found / vehicle not found / endpoint error / write failed
    2  bad arguments

For Monday's demo the typical runbook is::

    force_event.py --vehicle-id VEH-0025 --event-id maintenance.coolant_critical_overheat
    [run voice demo; iOS sees P0 and booking]
    [operator clears via Clear DTC modal, or via bus-side clear then:]
    force_event.py --vehicle-id VEH-0025 --event-id maintenance.coolant_critical_overheat --clear

See Sim-H runbook for demo choreography.

.. rubric:: Escape hatch for backfills / migrations

When the Lambda is unavailable (local dev, migration, pre-deploy backfill) a
direct DDB write is available via ``_fire_direct_ddb``.  Use it explicitly by
passing ``--backfill-direct-ddb``; it is intentionally **not the default**.
A row written that way produces a DTC the vehicle has never heard of; it cannot
be cleared through the vehicle-command path (spec § D-2).  Use only when:
  * target stage has no running Lambda (pre-deploy seed), OR
  * the vehicle is not FWE-class and you accept a non-clearable row.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone

import boto3

from script_principal import script_claims

# dtc_ecu is still needed by _fire_direct_ddb (the documented escape hatch),
# and by _list_events (to annotate events with their derived ECU for operators).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dtc_ecu import infer_ecu, require_ecu  # noqa: E402
import dtc_alert_completion as _dac  # noqa: E402


PROFILE = os.environ.get("AWS_PROFILE", "default")
STAGE = os.environ.get("DEPLOYMENT_STAGE", "staging")
REGION = os.environ.get("AWS_REGION", "us-west-2")

EVENT_CATALOG_TABLE = f"cms-{STAGE}-event-catalog"
DTC_HISTORY_TABLE = f"cms-{STAGE}-storage-dtc-history"
MAINTENANCE_ALERTS_TABLE = f"cms-{STAGE}-storage-maintenance-alerts"
# clearedBy on rows --clear marks CLEARED (the other clear scripts name themselves the same way).
CLEARED_BY = "force_event.py"
VEHICLES_TABLE = f"cms-{STAGE}-storage-vehicles"

# Simulation Lambda name — same pattern as test_sovd_e2e._SIMULATION_LAMBDA
_SIM_LAMBDA = f"cms-{STAGE}-simulation-api"


def _ddb_resource():
    session = boto3.Session(profile_name=PROFILE, region_name=REGION)
    return session.resource("dynamodb")


def _lambda_client():
    session = boto3.Session(profile_name=PROFILE, region_name=REGION)
    return session.client("lambda")


def _load_event(ddb, event_id: str) -> dict | None:
    """Look up an event by its event_id (the catalog PK)."""
    table = ddb.Table(EVENT_CATALOG_TABLE)
    resp = table.get_item(Key={"event_id": event_id})
    return resp.get("Item")


def _load_vehicle(ddb, vehicle_id: str) -> dict | None:
    """Look up a vehicle for context (make/model/mileage)."""
    table = ddb.Table(VEHICLES_TABLE)
    resp = table.get_item(Key={"vehicleId": vehicle_id})
    return resp.get("Item")


def _list_events(ddb) -> list[dict]:
    """Scan the catalog and return events grouped by severity_hint."""
    table = ddb.Table(EVENT_CATALOG_TABLE)
    items: list[dict] = []
    resp = table.scan()
    items.extend(resp.get("Items", []))
    while "LastEvaluatedKey" in resp:
        resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
        items.extend(resp.get("Items", []))
    return items


def _infer_system(dtc_code: str) -> str:
    """Map OBD-II code prefix → system. Matches MaintenanceProcessor logic."""
    prefix = (dtc_code or "X")[0].upper()
    return {
        "P": "POWERTRAIN",
        "C": "CHASSIS",
        "B": "BODY",
        "U": "COMMUNICATION",
    }.get(prefix, "UNKNOWN")


def _severity_hint_to_dtc_severity(hint: str) -> str:
    """VSA P-level → CMS dtc-history severity string."""
    return {
        "P0": "CRITICAL",
        "P1": "HIGH",
        "P2": "MEDIUM",
        "P3": "LOW",
    }.get(hint, "MEDIUM")


def _fire(ddb, vehicle_id: str, event: dict, vehicle: dict | None, dry_run: bool) -> int:
    """Inject a fault via PUT /api/simulation/vehicle/{vehicleId}/faults.

    The endpoint enforces all platform invariants:
    - Vehicle must be FWE-class (400 otherwise)
    - Standing ``uds-dtc-polling-<vin>`` campaign must be RUNNING (409 otherwise)
    - Every event_id must be in the catalog with a ``dtc_code`` (400 otherwise)
    - Every code must resolve to a real ECU (400 otherwise)
    The resulting faultState means the fault is vehicle-backed and clearable
    via the operator-attested Clear DTC flow (spec § D-2).

    Surface 400/409 verbatim — those messages are the validation the operator
    needs to see.

    .. note::
        This function invokes the simulation Lambda **directly** with an
        API-Gateway-style event.  A zero-exit result proves the Lambda processed
        the request correctly; it does **not** prove the route is reachable via
        the API Gateway endpoint
        (``PUT /api/simulation/vehicle/{vehicleId}/faults``).  Use the
        live-verification test (Group 4) or ``curl`` with operator credentials
        to confirm end-to-end routing through API Gateway.
    """
    event_id = event.get("event_id")
    dtc_code = event.get("dtc_code")
    if not dtc_code:
        print(
            f"✗ Event {event_id!r} has no dtc_code field. "
            f"Only events with a canonical DTC can be force-fired.",
            file=sys.stderr,
        )
        return 1

    severity_hint = event.get("severity_hint", "P2")
    make_model = ""
    if vehicle:
        make_model = f" ({vehicle.get('make', '')} {vehicle.get('model', '')})"

    # The /faults endpoint takes a list of event_ids, not a DTC code directly.
    request_body = {"maintenance_scenarios": [event_id]}

    print(f"→ Event:       {event_id} ({severity_hint})")
    print(f"→ DTC code:    {dtc_code}")
    print(f"→ Vehicle:     {vehicle_id}{make_model}")
    print(f"→ Description: {(event.get('description') or '')[:70]}")
    print(f"→ Endpoint:    PUT /api/simulation/vehicle/{vehicle_id}/faults")
    print(f"→ Request body: {json.dumps(request_body)}")

    if dry_run:
        print("(dry-run — no Lambda invoke)")
        return 0

    # Build the API Gateway-style event the simulation Lambda understands.
    # Pattern follows test_sovd_e2e._inject_fault.
    lambda_event = {
        "httpMethod": "PUT",
        "path": f"/api/simulation/vehicle/{vehicle_id}/faults",
        "body": json.dumps(request_body),
        "queryStringParameters": {},
        "headers": {"Content-Type": "application/json"},
        # Script runs with operator credentials — signal platform-admin scope.
        # SR W2: claims carry the REAL IAM principal, not just the script name, so
        # the simulation Lambda's issuedBy identifies the human who ran this.
        "requestContext": {
            "authorizer": {"claims": script_claims("force_event")}
        },
    }

    lam = _lambda_client()
    try:
        resp = lam.invoke(
            FunctionName=_SIM_LAMBDA,
            InvocationType="RequestResponse",
            Payload=json.dumps(lambda_event).encode(),
        )
    except Exception as e:  # noqa: BLE001
        print(f"✗ Lambda invoke failed: {e}", file=sys.stderr)
        return 1

    out_bytes = resp["Payload"].read()
    try:
        out = json.loads(out_bytes)
    except json.JSONDecodeError:
        print(f"✗ Lambda returned non-JSON: {out_bytes[:200]}", file=sys.stderr)
        return 1

    status_code = out.get("statusCode", 0)
    try:
        body = json.loads(out.get("body") or "{}")
    except json.JSONDecodeError:
        body = {"raw": out.get("body", "")}

    if status_code != 200:
        # Surface 400/409 verbatim — those messages are the validation the
        # operator needs to see (spec § D-2).
        # 409 = uds-dtc-polling campaign not RUNNING → Campaigns tab
        # 400 = catalog/dtc_code/ECU problem
        print(
            f"✗ /faults returned HTTP {status_code}: {json.dumps(body, indent=2)}",
            file=sys.stderr,
        )
        return 1

    applies_s = body.get("appliesWithinSeconds", "?")
    print(
        f"✅ Fault injected: {dtc_code} for {vehicle_id} "
        f"(appliesWithinSeconds={applies_s})"
    )
    if body.get("pending"):
        # Saved, but the sidecar hasn't heartbeated recently (agent stopped, or on a trip).
        print(f"\n   ⏸  {body.get('pendingMessage') or body.get('pending')}\n")
    if isinstance(applies_s, (int, float)):
        print(
            f"\n   The vehicle will start answering UDS queries with this code "
            f"in ~{applies_s} s (one idle tick + one FWE poll cycle).\n"
            f"   A dtc-history row with source='sovd' and ecu set will appear "
            f"in ~{applies_s + 30} s after the next SOVD scan cycle.\n"
        )
    print(
        f"   To clear: use the Clear DTC modal in the UI, or run:\n"
        f"   python3 {sys.argv[0]} --vehicle-id {vehicle_id} "
        f"--event-id {event_id} --clear"
    )
    return 0


def _fire_direct_ddb(ddb, vehicle_id: str, event: dict, vehicle: dict | None, dry_run: bool) -> int:
    """Escape hatch: write an active-DTC row directly to dtc-history.

    WHEN TO USE (and when NOT to use)
    ----------------------------------
    Use this only for **backfills and migrations** when the simulation Lambda
    is unavailable or the target vehicle is not FWE-class:
      * Pre-deploy seed scripts (no Lambda running yet)
      * OEM1 / cloud-telemetry rows (``/faults`` rejects non-FWE vehicles by
        design — that rejection is correct, not an obstacle to route around)
      * Historical data migrations

    Do NOT use for new operator injections — a row written this way produces a
    DTC the vehicle has never heard of.  It will not have an ``ecu`` derived
    from a live vehicle response, and the operator-attested Clear DTC flow
    cannot issue a ``clear_dtcs`` command against a fault the vehicle doesn't
    hold (spec § D-2).
    """
    dtc_code = event.get("dtc_code")
    if not dtc_code:
        print(
            f"✗ Event {event.get('event_id')!r} has no dtc_code field.",
            file=sys.stderr,
        )
        return 1

    now_ms = int(time.time() * 1000)
    severity_hint = event.get("severity_hint", "P2")
    vin = (vehicle or {}).get("vin", "")
    mileage = (vehicle or {}).get("odometer") or (vehicle or {}).get("mileage") or 0

    item = {
        "vehicleId": vehicle_id,
        "timestamp": now_ms,
        "dtcId": f"force-{uuid.uuid4().hex[:8]}",
        "code": dtc_code,
        "status": "ACTIVE",
        "severity": _severity_hint_to_dtc_severity(severity_hint),
        "system": _infer_system(dtc_code),
        # Derived from code prefix — this is a read-time fallback (spec § D-2,
        # "Explicitly NOT backfilling"). The real ECU is unknowable from a direct
        # write; the derivation keeps the row clearable via the older PATCH path.
        "ecu": infer_ecu(dtc_code),
        "description": event.get("description", f"Forced via force_event.py: {dtc_code}"),
        "firstSeenAt": now_ms,
        "persistent": True,
        "serviceRequired": True,
        "clearedDate": "",
        "relatedServiceId": "",
        "mileage": mileage,
        "vin": vin,
        "source": "force_event.py",
        "forcedEventId": event.get("event_id"),
    }

    print(f"→ Event:       {event.get('event_id')} ({severity_hint})")
    print(f"→ DTC code:    {dtc_code}")
    print(f"→ Vehicle:     {vehicle_id}")
    print(f"→ Mode:        direct DDB write (backfill escape hatch — see docstring)")
    print(f"→ Table:       {DTC_HISTORY_TABLE}")

    if dry_run:
        print("(dry-run — no write)")
        return 0

    table = ddb.Table(DTC_HISTORY_TABLE)
    try:
        table.put_item(Item=require_ecu(item))
    except Exception as e:  # noqa: BLE001
        print(f"✗ Write to {DTC_HISTORY_TABLE} failed: {e}", file=sys.stderr)
        return 1

    print(
        f"⚠️  Direct DDB row written: {dtc_code} for {vehicle_id} "
        f"(dtcId={item['dtcId']}, timestamp={now_ms})"
    )
    print(
        "   This row is NOT vehicle-backed. Clear it via the platform-side "
        "PATCH clear, not the attested modal."
    )
    return 0


def _clear(ddb, vehicle_id: str, event: dict) -> int:
    """Mark all ACTIVE rows for the (vehicleId, event's dtc_code) pair as CLEARED,
    then complete the code's open maintenance alerts when no row of the code is active.

    DDB's update requires the full primary key; we query for all matching
    rows (there may be multiple if fire was called multiple times) and
    update each.
    """
    dtc_code = event.get("dtc_code")
    if not dtc_code:
        print(f"✗ Event {event.get('event_id')!r} has no dtc_code.", file=sys.stderr)
        return 1

    table = ddb.Table(DTC_HISTORY_TABLE)
    alerts_table = ddb.Table(MAINTENANCE_ALERTS_TABLE)
    # Query in 24-hour window to cover any forced rows from the same demo day.
    cutoff = int(time.time() * 1000) - 24 * 3600 * 1000
    resp = table.query(
        KeyConditionExpression="vehicleId = :v AND #ts >= :t",
        FilterExpression="code = :c AND #s = :active",
        ExpressionAttributeNames={"#ts": "timestamp", "#s": "status"},
        ExpressionAttributeValues={
            ":v": vehicle_id,
            ":t": cutoff,
            ":c": dtc_code,
            ":active": "ACTIVE",
        },
    )
    items = resp.get("Items", [])
    if not items:
        print(f"(nothing to clear — no ACTIVE {dtc_code} rows for {vehicle_id} in last 24h)")
        return 0

    cleared_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    cleared = skipped = 0
    for item in items:
        # REMOVE activeCode takes the row out of the sparse active-code-index, as every other clear writer does
        # (issue 2026-12-16-force-event-clear-leaves-active-code). The condition skips a row another writer
        # cleared between the query and this update instead of rewriting its clearedDate/clearedBy.
        try:
            table.update_item(
                Key={"vehicleId": item["vehicleId"], "timestamp": item["timestamp"]},
                UpdateExpression="SET #s = :cleared, clearedDate = :d, clearedBy = :by REMOVE activeCode",
                ConditionExpression="#s = :active",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":cleared": "CLEARED", ":active": "ACTIVE", ":d": cleared_iso, ":by": CLEARED_BY,
                },
            )
            cleared += 1
        except Exception as exc:  # noqa: BLE001  botocore's ClientError, read by code
            if getattr(exc, "response", {}).get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            skipped += 1
    print(f"✅ Cleared {cleared} {dtc_code} row(s) for {vehicle_id}"
          + (f" ({skipped} already cleared by another writer)" if skipped else ""))

    now_iso = datetime.now(timezone.utc).isoformat()
    result = _dac.complete_alerts_after_clear(table, alerts_table, vehicle_id, dtc_code, now_iso)
    outcome = result["outcome"]
    print(
        f"alerts-{outcome}: completed={result['completed']} "
        f"errors={result['errors']} active={result['activeRows']}"
    )
    if result["errors"]:
        return 1
    return 0


def _print_listing(events: list[dict]) -> None:
    by_hint: dict[str, list[dict]] = {"P0": [], "P1": [], "P2": [], "P3": [], "other": []}
    for e in events:
        hint = e.get("severity_hint", "other")
        by_hint.setdefault(hint, []).append(e)
    print(f"📋 {len(events)} events in catalog (force-fireable = has dtc_code):")
    for level in ["P0", "P1", "P2", "P3", "other"]:
        rows = [e for e in by_hint.get(level, []) if e.get("dtc_code")]
        if not rows:
            continue
        print(f"\n  {level} ({len(rows)} events):")
        for e in sorted(rows, key=lambda x: x.get("event_id", "")):
            print(
                f"    {e.get('event_id', ''):48s} "
                f"{e.get('dtc_code', ''):6s} "
                f"{(e.get('description') or '')[:60]}"
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--vehicle-id", help="Target vehicleId (e.g. VEH-0025)")
    parser.add_argument("--event-id", help="Event catalog event_id (e.g. maintenance.coolant_critical_overheat)")
    parser.add_argument("--clear", action="store_true",
                        help="Mark dtc-history rows CLEARED (call after bus-side clear)")
    parser.add_argument("--list", action="store_true", help="List all available events")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print the request body without invoking Lambda")
    parser.add_argument(
        "--backfill-direct-ddb",
        action="store_true",
        help=(
            "Escape hatch: write a dtc-history row directly to DDB instead of "
            "calling /faults. Use only for backfills/migrations when the Lambda "
            "is unavailable or the vehicle is not FWE-class. "
            "The resulting row is NOT vehicle-backed. See _fire_direct_ddb docstring."
        ),
    )
    args = parser.parse_args()
    if args.clear and args.dry_run:
        # --clear writes rows and completes the code's alerts; it has no dry-run mode, so
        # refuse the combination rather than write while the operator expects nothing
        # (review cycle 1, spec 2026-11-12-alert-completion-followons).
        parser.error("--dry-run has no effect on --clear (it would still write); drop one")

    ddb = _ddb_resource()

    if args.list:
        _print_listing(_list_events(ddb))
        return 0

    if not args.vehicle_id or not args.event_id:
        parser.error("--vehicle-id and --event-id are required (or pass --list)")

    event = _load_event(ddb, args.event_id)
    if not event:
        print(f"✗ Event {args.event_id!r} not found in {EVENT_CATALOG_TABLE}", file=sys.stderr)
        return 1

    vehicle = _load_vehicle(ddb, args.vehicle_id)
    if not vehicle and not args.clear:
        print(
            f"⚠️  Vehicle {args.vehicle_id!r} not found in {VEHICLES_TABLE} — "
            f"proceeding but make/model will be empty.",
            file=sys.stderr,
        )

    if args.clear:
        return _clear(ddb, args.vehicle_id, event)

    if args.backfill_direct_ddb:
        return _fire_direct_ddb(ddb, args.vehicle_id, event, vehicle, args.dry_run)

    return _fire(ddb, args.vehicle_id, event, vehicle, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
