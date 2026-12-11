#!/usr/bin/env python3
"""Backfill the maintenance-alert summary tables, then mark them complete.

issues/2026-10-05-maintenance-alerts-fleet-scale

main_api reads ``cms-{stage}-storage-maintenance-alerts-latest`` (per-vehicle counters
and ``latestTs``) only once its marker row (``vehicleId = '#backfill'``) exists. The
marker claims: every alert the per-vehicle index holds is counted exactly once under its
current (severity, status), and every vehicle's ``latestTs`` is at or above its newest
alert. This script is the only writer of the marker, and writes it only after checking
that claim against a fresh read of the alerts table.

Order matters. The stream updater (``MaintenanceAlertsLatestUpdater``, storage stack)
must be attached and enabled first: it handles every change after its mapping started,
this script everything before. ``--apply`` refuses otherwise. Counting goes through the
updater's own ``reconcile`` (one conditional transaction per alert), so this script and
the updater can run at the same time without counting an alert twice.

Steps
  1. STS account must equal --account-id (before any table read).
  2. Preflight: both summary tables ACTIVE; the updater's event-source mapping on the
     alerts stream Enabled (--apply stops with exit 3 if not).
  3. Scan the alerts table (consistent). Dry run (default): report what --apply would
     change; no writes (a guard refuses every write call).
  4. --apply, pass 1: for each alert, re-read it (consistent) and, if the index holds it,
     raise its vehicle's latestTs and create its marker if it has none. Never moves an
     existing marker: only the updater does, so a stale read here can't undo a newer one.
  5. --apply, pass 2: every marker whose alert is gone or now differs is moved to the
     alert's current state (closes the race where an alert changed or was deleted between
     pass 1's read and its write), and any alert pass 1 couldn't count is counted. Errors
     on single alerts (a write conflict with the live updater that outlasted its retries)
     don't stop the run; pass 2 and the verify step deal with them.
  6. Verify against fresh scans (retried a few times while the updater catches up):
     markers match alerts, each vehicle's counters equal the sum of its markers, latestTs
     is at or above its newest alert. Exit 1 without a marker if not.
  7. Write the marker row.

Idempotent: a re-run changes nothing already right and rewrites the marker. To stop
main_api using the table, delete the marker row.

Exit codes: 0 ok; 1 --apply could not verify (no marker written); 2 wrong account;
3 --apply refused (table not ACTIVE or updater not enabled); 4 dry run found the marker
set while the tables disagree with the alerts (delete the marker, or run --apply).

Usage:
    python3 backfill_maintenance_alerts_latest.py --stage staging --account-id 123456789012
    python3 backfill_maintenance_alerts_latest.py --stage staging --account-id 123456789012 --apply
"""
from __future__ import annotations

import argparse
import importlib.util
import pathlib
import re
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal

import boto3

_HANDLER = (pathlib.Path(__file__).resolve().parents[2]
            / "services/data_processing/lambda/maintenance_alerts_latest/handler.py")
_spec = importlib.util.spec_from_file_location("maintenance_alerts_latest_updater_for_backfill", _HANDLER)
updater = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(updater)

UPDATER_NAME_PART = "MaintenanceAlertsLatestUpdater"
VERIFY_ATTEMPTS = 6
VERIFY_WAIT_S = 10
THREADS = 16

_READS = {
    ("sts", "GetCallerIdentity"),
    ("dynamodb", "Scan"),
    ("dynamodb", "GetItem"),
    ("dynamodb", "DescribeTable"),
    ("lambda", "ListEventSourceMappings"),
}


class GuardError(RuntimeError):
    """A call outside what this run may make."""


def table_names(stage: str) -> dict:
    alerts = f"cms-{stage}-storage-maintenance-alerts"
    return {"alerts": alerts, "summary": f"{alerts}-latest", "counted": f"{alerts}-counted"}


def install_guard(session, apply: bool, names: dict) -> None:
    """Refuse every call except reads of the three tables, plus (with --apply) the
    updater's writes: UpdateItem/PutItem on the summary table and TransactWriteItems
    touching only the summary and marker tables.

    Registered on the session before any client exists (clients copy the session's
    handlers when created). ``before-parameter-build`` sees the unserialised parameters
    and runs before a Stubber's ``before-call`` short-circuit.
    """
    ours = set(names.values())
    writable = {names["summary"], names["counted"]}

    def guard(params, model, **_):
        op = (model.service_model.service_name, model.name)
        if op in _READS and (op[0] != "dynamodb" or params.get("TableName") in ours):
            return
        if apply:
            if op in {("dynamodb", "UpdateItem"), ("dynamodb", "PutItem")} and params.get("TableName") == names["summary"]:
                return
            if op == ("dynamodb", "TransactWriteItems"):
                tables = [next(iter(i.values())).get("TableName") for i in params.get("TransactItems", [])]
                if tables and all(t in writable for t in tables):
                    return
        raise GuardError(f"refused {op[0]}:{op[1]} on {params.get('TableName')!r} (apply={apply})")

    session.events.register_first("before-parameter-build.*.*", guard)


def make_clients(session, apply: bool, names: dict) -> dict:
    install_guard(session, apply, names)
    return {"sts": session.client("sts"), "dynamodb": session.client("dynamodb"),
            "lambda": session.client("lambda")}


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


def _scan(ddb, **kwargs):
    while True:
        resp = ddb.scan(ConsistentRead=True, **kwargs)
        yield from resp.get("Items", [])
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return
        kwargs["ExclusiveStartKey"] = lek


def _alert_states(ddb, alerts_table) -> tuple[dict, dict]:
    """({alertId: State or None}, {vehicleId: newest timestamp}) from a consistent scan."""
    states, newest = {}, {}
    for item in _scan(ddb, TableName=alerts_table):
        aid = (item.get("alertId") or {}).get("S")
        if not aid:
            continue
        state, ts = updater.state_of(item)
        states[aid] = state
        if state is not None:
            newest[state.vehicle_id] = max(newest.get(state.vehicle_id, Decimal(ts)), Decimal(ts))
    return states, newest


def _markers(ddb, counted_table) -> dict:
    out = {}
    for item in _scan(ddb, TableName=counted_table):
        aid = (item.get("alertId") or {}).get("S")
        vid, ck = (item.get("vehicleId") or {}).get("S"), (item.get("ck") or {}).get("S")
        if aid:
            out[aid] = updater.State(vid, ck) if vid and ck else None
    return out


def _summary(ddb, summary_table) -> tuple[dict, bool]:
    rows, marker = {}, False
    for item in _scan(ddb, TableName=summary_table):
        vid = (item.get("vehicleId") or {}).get("S")
        if vid == updater.SUMMARY_MARKER:
            marker = True
            continue
        if not vid:
            continue
        counts = {k: int(Decimal(v["N"])) for k, v in item.items()
                  if k.startswith(updater.COUNTER_PREFIX) and "N" in v and Decimal(v["N"]) != 0}
        latest = Decimal(item["latestTs"]["N"]) if "N" in (item.get("latestTs") or {}) else None
        rows[vid] = (latest, counts)
    return rows, marker


def compare(ddb, names) -> list[str]:
    """Problems with the summary against a fresh read of the alerts (empty = complete)."""
    states, newest = _alert_states(ddb, names["alerts"])
    markers = _markers(ddb, names["counted"])
    rows, _ = _summary(ddb, names["summary"])
    problems = []
    expected = defaultdict(lambda: defaultdict(int))
    for aid, state in states.items():
        if markers.get(aid) != state:
            problems.append(f"alert marker differs ({'missing' if aid not in markers else 'stale'})")
        if state is not None:
            expected[state.vehicle_id][state.ck] += 1
    for aid in markers.keys() - states.keys():
        problems.append("marker for an alert that no longer exists")
    from_markers = defaultdict(lambda: defaultdict(int))
    for state in markers.values():
        if state is not None:
            from_markers[state.vehicle_id][state.ck] += 1
    for vid in set(rows) | set(from_markers):
        if dict(from_markers.get(vid, {})) != rows.get(vid, (None, {}))[1]:
            problems.append("vehicle counters differ from its markers")
    for vid, ts in newest.items():
        latest = rows.get(vid, (None, {}))[0]
        if latest is None or latest < ts:
            problems.append("vehicle latestTs below its newest alert")
    return problems


def preflight(clients, names) -> list[str]:
    errors = []
    ddb = clients["dynamodb"]
    for key in ("summary", "counted"):
        status = ddb.describe_table(TableName=names[key])["Table"]["TableStatus"]
        if status != "ACTIVE":
            errors.append(f"{names[key]} is {status}")
    stream = ddb.describe_table(TableName=names["alerts"])["Table"].get("LatestStreamArn")
    mappings, kwargs = [], {"EventSourceArn": stream} if stream else None
    if kwargs is None:
        errors.append("the alerts table has no stream")
    else:
        while True:
            resp = clients["lambda"].list_event_source_mappings(**kwargs)
            mappings += resp.get("EventSourceMappings", [])
            if not resp.get("NextMarker"):
                break
            kwargs["Marker"] = resp["NextMarker"]
        ours = [m for m in mappings if UPDATER_NAME_PART in m.get("FunctionArn", "")]
        if not any(m.get("State") == "Enabled" for m in ours):
            errors.append("the updater's event-source mapping on the alerts stream is not Enabled")
    return errors


def _guarded(fn, *args):
    """fn(*args), or 'error:<type>' (the verify step decides whether the run is complete).

    A GuardError is never swallowed: it means this run tried a call it may not make.
    """
    try:
        return fn(*args)
    except GuardError:
        raise
    except Exception as exc:  # noqa: BLE001
        return f"error:{type(exc).__name__}"


def _one(ddb, names, aid) -> str:
    item = ddb.get_item(TableName=names["alerts"], Key={"alertId": {"S": aid}},
                        ConsistentRead=True).get("Item")
    state, ts = updater.state_of(item)
    if state is None:
        return "skipped"
    updater.raise_latest(ddb, names["summary"], state.vehicle_id, ts)
    return updater.reconcile(ddb, names["counted"], names["summary"], aid, state, create_only=True)


def recompute_vehicle(ddb_client, names: dict, vehicle_id: str) -> dict:
    """Full-recompute the maintenance-alerts-latest summary row for vehicle_id.

    Queries every alert for vehicle_id from the alerts GSI, counts exact
    totals per counter-key (severity×status) and latestTs, then writes the
    summary row with put_item (a full SET — not a delta).  Old counter
    attributes not present in the fresh query are absent from the new row,
    so this is safe even after a stale copy or Lambda ±1 confusion.

    Idempotent: a second call with identical alerts writes the same item.

    Returns {ck: count, ..., "latestTs": ts} for logging (or {} when the
    vehicle has no countable alerts and nothing was written).
    """
    counts: dict = defaultdict(int)
    latest_ts = None

    kwargs: dict = {
        "TableName": names["alerts"],
        "IndexName": "vehicleId-index",
        "KeyConditionExpression": "vehicleId = :vid",
        "ExpressionAttributeValues": {":vid": {"S": vehicle_id}},
    }
    while True:
        resp = ddb_client.query(**kwargs)
        for item in resp.get("Items", []):
            state, ts = updater.state_of(item)
            if state is not None:
                counts[state.ck] += 1
                ts_dec = Decimal(ts)
                if latest_ts is None or ts_dec > latest_ts:
                    latest_ts = ts_dec
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek

    if not counts and latest_ts is None:
        return {}

    row: dict = {"vehicleId": {"S": vehicle_id}}
    for ck, count in counts.items():
        row[ck] = {"N": str(count)}
    if latest_ts is not None:
        row["latestTs"] = {"N": str(latest_ts)}

    ddb_client.put_item(TableName=names["summary"], Item=row)

    result = dict(counts)
    if latest_ts is not None:
        result["latestTs"] = latest_ts
    return result


def _sweep(ddb, names) -> dict:
    """Move every marker that no longer matches its alert to the alert's current state,
    and create any marker still missing (an alert pass 1 couldn't count)."""
    stats = defaultdict(int)
    markers = _markers(ddb, names["counted"])
    for aid, state in markers.items():
        stats[_guarded(_sweep_one, ddb, names, aid, state)] += 1
    states, _ = _alert_states(ddb, names["alerts"])
    for aid, state in states.items():
        if state is not None and aid not in markers:
            stats["missing:" + _guarded(_one, ddb, names, aid)] += 1
    stats.pop("unchanged", None)
    return dict(stats)


def _sweep_one(ddb, names, aid, state) -> str:
    item = ddb.get_item(TableName=names["alerts"], Key={"alertId": {"S": aid}},
                        ConsistentRead=True).get("Item")
    current, ts = updater.state_of(item)
    if current == state:
        return "unchanged"
    if current is not None:
        updater.raise_latest(ddb, names["summary"], current.vehicle_id, ts)
    return updater.reconcile(ddb, names["counted"], names["summary"], aid, current)


def main(argv=None, session=None, clients=None, sleep=time.sleep) -> int:
    args = parse_args(argv)
    names = table_names(args.stage)
    if clients is None:
        session = session or boto3.Session(region_name=args.region)
        clients = make_clients(session, args.apply, names)
    ddb = clients["dynamodb"]

    account = clients["sts"].get_caller_identity()["Account"]
    if account != args.account_id:
        print(f"wrong account: {account} (expected {args.account_id})", file=sys.stderr)
        return 2

    errors = preflight(clients, names)
    if errors:
        for e in errors:
            print(f"preflight: {e}", file=sys.stderr)
        if args.apply:
            return 3

    if not args.apply:
        problems = compare(ddb, names)
        _, marker = _summary(ddb, names["summary"])
        states, _ = _alert_states(ddb, names["alerts"])
        print(f"dry run: alerts={len(states)} countable={sum(1 for s in states.values() if s)} "
              f"marker={'set' if marker else 'absent'} problems={len(problems)}")
        for p, n in sorted(_tally(problems).items()):
            print(f"  {n} x {p}")
        return 4 if (marker and problems) else 0

    states, _ = _alert_states(ddb, names["alerts"])
    # One thread per vehicle's alerts, so pass 1 doesn't contend with itself on a
    # vehicle's summary row; conflicts with the live updater are retried by the
    # updater's functions, and anything still failing is left to pass 2 and verify.
    by_vehicle = defaultdict(list)
    for aid, state in states.items():
        if state is not None:
            by_vehicle[state.vehicle_id].append(aid)
    print(f"pass 1: {sum(len(v) for v in by_vehicle.values())} countable alerts of {len(states)}, "
          f"{len(by_vehicle)} vehicles")
    tally = defaultdict(int)
    with ThreadPoolExecutor(max_workers=THREADS) as pool:
        for results in pool.map(lambda aids: [_guarded(_one, ddb, names, aid) for aid in aids],
                                by_vehicle.values()):
            for result in results:
                tally[result] += 1
    print(f"pass 1: {dict(sorted(tally.items()))}")

    for attempt in range(1, VERIFY_ATTEMPTS + 1):
        print(f"pass 2 (attempt {attempt}): {_sweep(ddb, names)}")
        problems = compare(ddb, names)
        if not problems:
            break
        print(f"verify (attempt {attempt}): {len(problems)} problem(s): {dict(_tally(problems))}")
        if attempt < VERIFY_ATTEMPTS:
            sleep(VERIFY_WAIT_S)
    else:
        print("could not verify; marker NOT written", file=sys.stderr)
        return 1

    ddb.put_item(TableName=names["summary"], Item={
        "vehicleId": {"S": updater.SUMMARY_MARKER},
        "completedAt": {"S": datetime.now(timezone.utc).isoformat()},
    })
    print("verified; marker written")
    return 0


def _tally(problems):
    out = defaultdict(int)
    for p in problems:
        out[p] += 1
    return out


if __name__ == "__main__":
    sys.exit(main())
