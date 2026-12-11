#!/usr/bin/env python3
"""Backfill the safety-events latest-event table, then mark it complete.

issues/2026-10-01-safety-alerts-operator-scan (section "Fleet scale")

The scoped GET /api/v1/safety-alerts read (main_api ``safety_alerts_scoped.py``) uses
``cms-{stage}-storage-safety-events-latest`` only once its completion marker row
(``vehicleId = '#backfill'``) exists. The marker claims: every vehicle in
``vehicleId-timestamp-index`` has ``latestTs`` at or above its newest event. This script
is the only writer of the marker, and writes it only after checking that claim.

Order matters. The stream updater (``SafetyEventLatestUpdater``, storage stack) must be
attached and enabled first; it covers events written after this script's scan, and
this script covers everything before. ``--apply`` refuses otherwise.

Steps
  1. STS account must equal --account-id (before any table read).
  2. Preflight: latest-event table ACTIVE; the updater's event-source mapping on the
     safety-events stream is Enabled (--apply stops with exit 3 if not).
  3. Scan the safety-events table (vehicleId and timestamp only). Per vehicle, the max
     numeric timestamp, counting only items the index holds (string vehicleId, number
     timestamp).
  4. Dry run (default): report counts and the current table state; no writes (a guard
     refuses every write call).
  5. --apply: per vehicle, the updater's conditional raise-only write; then re-scan the
     table and check every vehicle is covered (exit 1 without a marker if not); then
     write the marker.

Idempotent: re-running raises nothing already at or above and rewrites the marker.
To stop main_api using the table, delete the marker row. A re-run that exits 1 does
not remove a marker an earlier run wrote; delete it by hand if the table must be off.

Exit codes: 0 ok; 1 --apply could not cover every vehicle (no marker written);
2 wrong account; 3 --apply refused (table not ACTIVE or updater not enabled);
4 dry run found the marker set while a vehicle has a newer event than its latestTs
(the updater fell behind or was off: delete the marker, or run --apply).

Usage:
    python3 backfill_safety_events_latest.py --stage staging --account-id 123456789012
    python3 backfill_safety_events_latest.py --stage staging --account-id 123456789012 --apply
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import boto3
from botocore.exceptions import ClientError

LATEST_MARKER = "#backfill"
UPDATER_NAME_PART = "SafetyEventLatestUpdater"
_UPDATE = "SET latestTs = :ts"
_CONDITION = "attribute_not_exists(latestTs) OR latestTs < :ts"

_READS = {
    ("sts", "GetCallerIdentity"),
    ("dynamodb", "Scan"),
    ("dynamodb", "DescribeTable"),
    ("lambda", "ListEventSourceMappings"),
}
_WRITES = {("dynamodb", "UpdateItem"), ("dynamodb", "PutItem")}


class GuardError(RuntimeError):
    """A call outside what this run may make."""


def install_guard(session, apply: bool, latest_table: str) -> None:
    """Refuse every call except the reads above, plus (with --apply) UpdateItem and
    PutItem on the latest-event table.

    Registered on the session before any client exists (clients copy the session's
    handlers when created). ``before-parameter-build`` sees the unserialised API
    parameters and runs before a Stubber's ``before-call`` short-circuit.
    """

    events_table = latest_table[: -len("-latest")] if latest_table.endswith("-latest") else None

    def guard(params, model, **_):
        op = (model.service_model.service_name, model.name)
        if op in _READS:
            # Table reads only on the two tables this script works with.
            if op[0] != "dynamodb" or params.get("TableName") in (events_table, latest_table):
                return
        if apply and op in _WRITES and params.get("TableName") == latest_table:
            return
        raise GuardError(f"refused {op[0]}:{op[1]} on {params.get('TableName')!r} (apply={apply})")

    session.events.register_first("before-parameter-build.*.*", guard)


def make_clients(session, apply: bool, latest_table: str) -> dict:
    install_guard(session, apply, latest_table)
    return {
        "sts": session.client("sts"),
        "dynamodb": session.client("dynamodb"),
        "lambda": session.client("lambda"),
    }


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--stage", required=True)
    p.add_argument("--account-id", required=True)
    p.add_argument("--region", default="us-west-2")
    p.add_argument("--apply", action="store_true", help="write (default: dry run)")
    args = p.parse_args(argv)
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,30}", args.stage):
        p.error("--stage must be lowercase letters, digits and hyphens")
    if not re.fullmatch(r"[0-9]{12}", args.account_id):
        p.error("--account-id must be 12 digits")
    if not re.fullmatch(r"[a-z]{2}(-[a-z]+)+-[0-9]", args.region):
        p.error("--region looks wrong")
    return args


def _number(attr):
    raw = (attr or {}).get("N") if isinstance(attr, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


def _scan(ddb, **kwargs):
    while True:
        resp = ddb.scan(**kwargs)
        yield from resp.get("Items", [])
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return
        kwargs["ExclusiveStartKey"] = lek


def newest_per_vehicle(ddb, events_table: str):
    """({vehicleId: max timestamp}, items scanned, items the index would not hold)."""
    best, scanned, skipped = {}, 0, 0
    for item in _scan(ddb, TableName=events_table, ProjectionExpression="#v, #ts",
                      ExpressionAttributeNames={"#v": "vehicleId", "#ts": "timestamp"}):
        scanned += 1
        vid = (item.get("vehicleId") or {}).get("S")
        ts = _number(item.get("timestamp"))
        if not isinstance(vid, str) or not vid or ts is None:
            skipped += 1
            continue
        if vid not in best or ts > best[vid]:
            best[vid] = ts
    return best, scanned, skipped


def read_latest(ddb, latest_table: str, consistent: bool = False):
    """({vehicleId: latestTs or None if not a number}, marker present)."""
    rows, marker = {}, False
    kwargs = {"TableName": latest_table}
    if consistent:
        kwargs["ConsistentRead"] = True
    for item in _scan(ddb, **kwargs):
        vid = (item.get("vehicleId") or {}).get("S")
        if vid == LATEST_MARKER:
            marker = True
        elif isinstance(vid, str):
            rows[vid] = _number(item.get("latestTs"))
    return rows, marker


def marker_item(vehicles: int, events: int, stage: str, now: str) -> dict:
    return {
        "vehicleId": {"S": LATEST_MARKER},
        "completedAt": {"S": now},
        "vehicles": {"N": str(vehicles)},
        "events": {"N": str(events)},
        "stage": {"S": stage},
        "writer": {"S": "deployment/scripts/backfill_safety_events_latest.py"},
    }


def _updater_enabled(clients, events_table: str):
    desc = clients["dynamodb"].describe_table(TableName=events_table)["Table"]
    stream = desc.get("LatestStreamArn")
    if not stream:
        return False, "the safety-events table has no stream"
    mappings = clients["lambda"].list_event_source_mappings(EventSourceArn=stream).get("EventSourceMappings", [])
    for m in mappings:
        fn = (m.get("FunctionArn") or "").rsplit(":", 1)[-1]
        if UPDATER_NAME_PART in fn and m.get("State") == "Enabled":
            return True, fn
    states = [((m.get("FunctionArn") or "").rsplit(":", 1)[-1], m.get("State")) for m in mappings]
    return False, f"no enabled {UPDATER_NAME_PART} mapping on the stream (found {states})"


def run(args, clients) -> dict:
    account = clients["sts"].get_caller_identity()["Account"]
    if account != args.account_id:
        print(f"refusing: credentials are for account {account}, --account-id is {args.account_id}",
              file=sys.stderr)
        raise SystemExit(2)

    events_table = f"cms-{args.stage}-storage-safety-events"
    latest_table = f"{events_table}-latest"
    ddb = clients["dynamodb"]

    status = ddb.describe_table(TableName=latest_table)["Table"].get("TableStatus")
    enabled, detail = _updater_enabled(clients, events_table)
    report = {"stage": args.stage, "events_table": events_table, "latest_table": latest_table,
              "latest_table_status": status, "updater_enabled": enabled, "updater": detail,
              "applied": False}
    if args.apply and (status != "ACTIVE" or not enabled):
        print(f"refusing --apply: latest table {status}; {detail}", file=sys.stderr)
        raise SystemExit(3)

    best, scanned, skipped = newest_per_vehicle(ddb, events_table)
    report.update({"events_scanned": scanned, "events_skipped": skipped, "vehicles": len(best)})

    if not args.apply:
        # Strongly consistent, so the audit below cannot report a write it just missed.
        rows, marker = read_latest(ddb, latest_table, consistent=True)
        would_raise = sum(1 for v, ts in best.items() if rows.get(v) is None or rows[v] < ts)
        report.update({
            "latest_rows": len(rows), "marker": marker, "would_raise": would_raise,
            # With the marker present, main_api trusts the table; a vehicle below its
            # newest event means the stream updater has fallen behind or been off.
            "invariant_holds": (not marker) or would_raise == 0,
        })
        return report

    raised = unchanged = 0
    for vid in sorted(best):
        try:
            ddb.update_item(TableName=latest_table, Key={"vehicleId": {"S": vid}},
                            UpdateExpression=_UPDATE, ConditionExpression=_CONDITION,
                            ExpressionAttributeValues={":ts": {"N": str(best[vid])}})
            raised += 1
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            unchanged += 1
    report.update({"applied": True, "raised": raised, "already_at_or_above": unchanged})

    # Strongly consistent, so the writes just made are all visible.
    rows, _ = read_latest(ddb, latest_table, consistent=True)
    short = sorted(v for v, ts in best.items() if rows.get(v) is None or rows[v] < ts)
    if short:
        report.update({"marker": False, "not_covered": len(short)})
        print(json.dumps(report, indent=2, default=str))
        print(f"refusing to write the marker: {len(short)} vehicle(s) not covered after the update",
              file=sys.stderr)
        raise SystemExit(1)

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ddb.put_item(TableName=latest_table, Item=marker_item(len(best), scanned, args.stage, now))
    report.update({"marker": True, "completedAt": now})
    return report


def exit_code(report: dict) -> int:
    """0, or 4 for a dry run that finds the marker set while a vehicle is not covered.

    That makes the dry run an on-demand audit of the property main_api relies on.
    """
    return 4 if report.get("applied") is False and report.get("invariant_holds") is False else 0


def main(argv=None) -> int:
    args = parse_args(argv)
    session = boto3.Session(region_name=args.region)
    clients = make_clients(session, apply=args.apply, latest_table=f"cms-{args.stage}-storage-safety-events-latest")
    report = run(args, clients)
    print(json.dumps(report, indent=2, default=str))
    code = exit_code(report)
    if code:
        print(f"AUDIT FAILED: marker present but {report['would_raise']} vehicle(s) have newer events; "
              "delete the marker row or run with --apply", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
