"""
maintenance_alerts_latest — per-vehicle alert summary for the alert routes at fleet scale.

Trigger: DynamoDB Stream on ``cms-{stage}-storage-maintenance-alerts``
         (NEW_AND_OLD_IMAGES), from TRIM_HORIZON.
Writes:  ``cms-{stage}-storage-maintenance-alerts-latest`` (key ``vehicleId``): ``latestTs``
         and one counter per (severity, status), ``c#<SEVERITY>#<STATUS>``;
         ``cms-{stage}-storage-maintenance-alerts-counted`` (key ``alertId``): what each
         alert is counted as (``vehicleId``, ``ck`` = the counter attribute name).

Why it exists
-------------
main_api's ``GET /api/v1/maintenance-alerts`` and ``/maintenance-alerts/stats`` used one
COUNT query (and, for a scoped caller, one row query) per vehicle on every request, which
passes API Gateway's 29 s at ~1,600-2,000 vehicles in scope. With this table they read
the caller's counters and query vehicles newest ``latestTs`` first, stopping early
(main_api ``maintenance_alerts_read.py``). issues/2026-10-05-maintenance-alerts-fleet-scale.

What it does
------------
* ``latestTs``: raised to the image's ``timestamp`` with a conditional write
  (``attribute_not_exists(latestTs) OR latestTs < :ts``) on INSERT and MODIFY, so it only
  goes up. REMOVE leaves it. The read needs it at or above the vehicle's newest alert.
* Counters, exactly once. Each alert's marker row says which counter it is in. A record
  moves the marker from what it holds now (read consistently) to the record's state, and
  moves one count between the two counters, in ONE transaction conditioned on the marker
  still holding what was read. A replayed record, a retried batch or the backfill racing
  this Lambda finds the marker already there and changes nothing; a status change or a
  delete (route, TTL) moves exactly one count. Records for one alert arrive in order
  (DynamoDB Streams orders each item's records), so the marker ends at the alert's last
  state.
* Alerts the per-vehicle index doesn't hold (no string ``vehicleId``, no finite numeric
  ``timestamp``) are not counted: counts equal what the lists can show.
* A failure reports that record and every later record of the same alert in
  ``batchItemFailures``; the event source retries until the record expires (24 h). After a
  longer outage, delete the ``#backfill`` row and re-run
  ``deployment/scripts/backfill_maintenance_alerts_latest.py --apply``.

Logs carry counts and error codes only.

Environment
-----------
  MAINTENANCE_ALERTS_LATEST_TABLE_NAME    the summary table (required)
  MAINTENANCE_ALERTS_COUNTED_TABLE_NAME   the marker table (required)
  AWS_REGION                              set by Lambda
"""
from __future__ import annotations

import logging
import os
import random
import re
import time
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from typing import Any, NamedTuple, Optional

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

_SUMMARY_TABLE: str = os.environ.get("MAINTENANCE_ALERTS_LATEST_TABLE_NAME", "")
_COUNTED_TABLE: str = os.environ.get("MAINTENANCE_ALERTS_COUNTED_TABLE_NAME", "")
_REGION: str = os.environ.get("AWS_REGION", "us-east-1")

#: Summary row that main_api requires before it uses the table (written only by the
#: backfill script). An alert naming this vehicle id is not counted.
SUMMARY_MARKER = "#backfill"
COUNTER_PREFIX = "c#"
#: Bucket for a severity or status that isn't a word (missing, empty, odd characters).
#: No query-string filter value can be "~", so it never matches a filter.
OTHER = "~"
_WORD = re.compile(r"[A-Za-z_]{1,32}")

_RAISE = "SET latestTs = :ts"
_RAISE_IF = "attribute_not_exists(latestTs) OR latestTs < :ts"
_ATTEMPTS = 8
#: Errors that mean "another write held the item": the summary row is shared by a
#: vehicle's alerts, and transactions conflict with each other and with plain writes on
#: the same item. botocore does not retry these, so this module does, with jitter.
_CONFLICTS = ("TransactionCanceledException", "TransactionConflictException")

_ddb: Any = None


def _backoff(attempt: int) -> None:
    time.sleep(random.uniform(0, min(0.05 * (2 ** attempt), 1.0)))


def _client() -> Any:  # pragma: no cover (replaced in tests)
    global _ddb  # noqa: PLW0603
    if _ddb is None:
        _ddb = boto3.client("dynamodb", region_name=_REGION)
    return _ddb


class State(NamedTuple):
    """What an alert is counted as."""
    vehicle_id: str
    ck: str  # counter attribute name, e.g. "c#MEDIUM#OPEN"


def bucket(value: Any) -> str:
    """A severity or status as stored in a counter name: the word itself, else OTHER."""
    return value if isinstance(value, str) and _WORD.fullmatch(value) else OTHER


def counter_name(severity: Any, status: Any) -> str:
    return f"{COUNTER_PREFIX}{bucket(severity)}#{bucket(status)}"


def _s(image: dict, name: str) -> Optional[str]:
    v = (image.get(name) or {}).get("S") if isinstance(image.get(name), dict) else None
    return v if isinstance(v, str) else None


def state_of(image: Optional[dict]) -> tuple[Optional[State], Optional[str]]:
    """(state, timestamp as sent) for a DynamoDB-JSON alert image, or (None, None).

    None when there is no image (REMOVE) or the per-vehicle index would not hold it.
    """
    if not isinstance(image, dict):
        return None, None
    vid = _s(image, "vehicleId")
    raw = (image.get("timestamp") or {}).get("N") if isinstance(image.get("timestamp"), dict) else None
    if not vid or vid == SUMMARY_MARKER or not isinstance(raw, str):
        return None, None
    try:
        ts = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None, None
    if not ts.is_finite():
        return None, None
    return State(vid, counter_name(_s(image, "severity"), _s(image, "status"))), raw


def _code(exc: ClientError) -> str:
    return exc.response.get("Error", {}).get("Code", "")


def raise_latest(client: Any, summary_table: str, vehicle_id: str, ts_raw: str) -> bool:
    """Raise the vehicle's latestTs to ts. False when it was already at or above.

    Retries a conflict with a concurrent transaction on the same row.
    """
    for attempt in range(_ATTEMPTS):
        try:
            client.update_item(
                TableName=summary_table,
                Key={"vehicleId": {"S": vehicle_id}},
                UpdateExpression=_RAISE,
                ConditionExpression=_RAISE_IF,
                ExpressionAttributeValues={":ts": {"N": ts_raw}},
            )
            return True
        except ClientError as exc:
            if _code(exc) == "ConditionalCheckFailedException":
                return False
            if _code(exc) in _CONFLICTS and attempt < _ATTEMPTS - 1:
                _backoff(attempt)
                continue
            raise
    raise RuntimeError("unreachable")


def _current(client: Any, counted_table: str, alert_id: str) -> Optional[State]:
    item = client.get_item(TableName=counted_table, Key={"alertId": {"S": alert_id}},
                           ConsistentRead=True).get("Item")
    if not item:
        return None
    vid, ck = _s(item, "vehicleId"), _s(item, "ck")
    if not vid or not ck:
        raise ValueError("marker row without vehicleId/ck")
    return State(vid, ck)


def _transaction(counted_table: str, summary_table: str, alert_id: str,
                 cur: Optional[State], new: Optional[State]) -> list:
    key = {"alertId": {"S": alert_id}}
    if cur is None:
        held = {"ConditionExpression": "attribute_not_exists(alertId)"}
    else:
        held = {
            "ConditionExpression": "vehicleId = :ov AND ck = :ok",
            "ExpressionAttributeValues": {":ov": {"S": cur.vehicle_id}, ":ok": {"S": cur.ck}},
        }
    if new is None:
        marker = {"Delete": dict(TableName=counted_table, Key=key, **held)}
    else:
        item = dict(key, vehicleId={"S": new.vehicle_id}, ck={"S": new.ck})
        marker = {"Put": dict(TableName=counted_table, Item=item, **held)}
    deltas: dict = defaultdict(lambda: defaultdict(int))
    if cur is not None:
        deltas[cur.vehicle_id][cur.ck] -= 1
    if new is not None:
        deltas[new.vehicle_id][new.ck] += 1
    items = [marker]
    for vid in sorted(deltas):
        moves = sorted((ck, d) for ck, d in deltas[vid].items() if d)
        if not moves:
            continue
        names = {f"#c{i}": ck for i, (ck, _) in enumerate(moves)}
        values = {f":d{i}": {"N": str(d)} for i, (_, d) in enumerate(moves)}
        items.append({"Update": {
            "TableName": summary_table,
            "Key": {"vehicleId": {"S": vid}},
            "UpdateExpression": "ADD " + ", ".join(f"#c{i} :d{i}" for i in range(len(moves))),
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": values,
        }})
    return items


def reconcile(client: Any, counted_table: str, summary_table: str, alert_id: str,
              new: Optional[State], create_only: bool = False) -> str:
    """Make the alert's marker (and its count) say `new`. Returns what happened.

    'noop' (already so), 'created', 'moved', 'removed', or with `create_only` (the
    backfill's first pass) 'held' when a marker already exists: only this Lambda moves an
    existing marker, so a stale backfill read can't move it back.
    """
    for attempt in range(_ATTEMPTS):
        cur = _current(client, counted_table, alert_id)
        if cur == new:
            return "noop"
        if create_only and cur is not None:
            return "held"
        try:
            client.transact_write_items(
                TransactItems=_transaction(counted_table, summary_table, alert_id, cur, new))
        except ClientError as exc:
            # The marker changed between the read and the write (a concurrent backfill
            # or replay), or another write held one of the items: back off, read again.
            if _code(exc) in _CONFLICTS:
                _backoff(attempt)
                continue
            raise
        return "created" if cur is None else ("removed" if new is None else "moved")
    raise RuntimeError("marker kept changing; giving up for this attempt")


def handler(event: dict, context: Any) -> dict:
    stats: dict = defaultdict(int)
    failed: list = []
    failed_alerts: set = set()
    client = _client() if (_SUMMARY_TABLE and _COUNTED_TABLE) else None
    if client is None and event.get("Records"):
        logger.error("summary/counted table names are not set; reporting every record for retry")
    for rec in event.get("Records", []) or []:
        ddb = rec.get("dynamodb") or {}
        seq = ddb.get("SequenceNumber")
        alert_id = _s(ddb.get("Keys") or {}, "alertId")
        name = rec.get("eventName")
        if name not in ("INSERT", "MODIFY", "REMOVE") or not alert_id:
            stats["skipped"] += 1
            continue
        if client is None or alert_id in failed_alerts:
            # A later record of an alert whose earlier record failed waits for it.
            if seq is not None:
                failed.append(seq)
            failed_alerts.add(alert_id)
            continue
        new, ts_raw = state_of(ddb.get("NewImage")) if name != "REMOVE" else (None, None)
        try:
            if new is not None:
                stats["raised" if raise_latest(client, _SUMMARY_TABLE, new.vehicle_id, ts_raw)
                      else "latest_unchanged"] += 1
            stats[reconcile(client, _COUNTED_TABLE, _SUMMARY_TABLE, alert_id, new)] += 1
        except ClientError as exc:
            logger.warning("maintenance alert summary update failed: %s", _code(exc))
            failed_alerts.add(alert_id)
            if seq is not None:
                failed.append(seq)
        except Exception as exc:  # noqa: BLE001 — any failure must be retried, not acknowledged
            logger.warning("maintenance alert summary update failed: %s", type(exc).__name__)
            failed_alerts.add(alert_id)
            if seq is not None:
                failed.append(seq)
    logger.info("maintenance_alerts_latest: %s failed_records=%d",
                " ".join(f"{k}={v}" for k, v in sorted(stats.items())), len(failed))
    return {"batchItemFailures": [{"itemIdentifier": s} for s in failed]}
