# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""DynamoDB read/write helpers for the live-tier plan table.

Table: ``cms-{stage}-storage-live-plan``
  PK  planDate (S) — ISO-8601 date e.g. ``"2026-10-09"``, or ``"roster"`` for the roster partition
  SK  sk (S)        — ``"{vehicleId}#{seq:03d}"`` for plan items; ``vehicleId`` for roster rows
  TTL ttl (N)       — epoch seconds; set by writers, not the dispatcher

The roster partition (planDate = ROSTER_PARTITION) holds one row per active
vehicle; the planner writes it before writing plan items so the dispatcher
knows which vehicles are in scope.
"""
from __future__ import annotations

import calendar
import datetime
import time
from decimal import Decimal, ROUND_DOWN
from typing import Any

from boto3.dynamodb.conditions import Attr, Key

# The planDate value used for the roster partition.  Refused as an ordinary
# plan date so a mis-typed plan date never silently corrupts the roster.
ROSTER_PARTITION: str = "roster"


# ──────────────────────────────────────────────────────────────────────────────
# DynamoDB ↔ Python type conversions
# ──────────────────────────────────────────────────────────────────────────────

def to_ddb(d: Any) -> Any:
    """Recursively convert ``float`` to ``Decimal(str(x))`` for DynamoDB storage.

    DynamoDB's boto3 resource layer rejects ``float``; every number must be a
    ``Decimal``.  Integers and strings pass through unchanged.
    """
    if isinstance(d, float):
        return Decimal(str(d))
    if isinstance(d, dict):
        return {k: to_ddb(v) for k, v in d.items()}
    if isinstance(d, list):
        return [to_ddb(v) for v in d]
    return d


def from_ddb(d: Any) -> Any:
    """Recursively convert ``Decimal`` back to ``int`` (if integral) or ``float``.

    ``Decimal("14")`` → ``14``; ``Decimal("1.5")`` → ``1.5``.
    """
    if isinstance(d, Decimal):
        return int(d) if d == d.to_integral_value() else float(d)
    if isinstance(d, dict):
        return {k: from_ddb(v) for k, v in d.items()}
    if isinstance(d, list):
        return [from_ddb(v) for v in d]
    return d


# ──────────────────────────────────────────────────────────────────────────────
# TTL helpers
# ──────────────────────────────────────────────────────────────────────────────

def item_ttl(plan_date: str, days: int = 14) -> int:
    """Epoch-seconds of ``plan_date 00:00 UTC`` + ``days``.

    Example: ``item_ttl("2026-10-09", 14)`` → epoch of 2026-10-23T00:00:00Z.
    """
    d = datetime.date.fromisoformat(plan_date)
    midnight = datetime.datetime(d.year, d.month, d.day, tzinfo=datetime.timezone.utc)
    return int(calendar.timegm(midnight.timetuple())) + days * 86400


# ──────────────────────────────────────────────────────────────────────────────
# Plan item writers / readers
# ──────────────────────────────────────────────────────────────────────────────

def write_plan_items(table: Any, items: list[dict]) -> dict:
    """Write plan items idempotently; the dispatcher's row is never overwritten.

    For each item:
    * Attempts a conditional ``put_item`` with ``attribute_not_exists(sk)``
      (and a TTL set to 14 days past the plan date).
    * On ``ConditionalCheckFailedException``, fetches the existing row and
      compares ``planHash``:
      - equal   → counts as *unchanged* (idempotent re-plan; dispatcher owns it)
      - different → appends the ``sk`` to *drift* (plan changed; not overwritten)
    * Raises ``ValueError`` if any item has ``planDate == ROSTER_PARTITION``.

    Returns:
        ``{"written": int, "unchanged": int, "drift": list[str]}``
    """
    written = 0
    unchanged = 0
    drift: list[str] = []

    for raw in items:
        if raw.get("planDate") == ROSTER_PARTITION:
            raise ValueError(
                f"plan_date '{ROSTER_PARTITION}' is reserved for the roster; "
                "use put_roster_entry() instead"
            )
        # Attach TTL; convert floats for DDB storage.
        item = to_ddb(dict(raw))
        item["ttl"] = item_ttl(str(raw["planDate"]))

        try:
            table.put_item(
                Item=item,
                ConditionExpression=Attr("sk").not_exists(),
            )
            written += 1
        except table.meta.client.exceptions.ConditionalCheckFailedException:
            # Row already exists — compare planHash to decide outcome.
            resp = table.get_item(
                Key={"planDate": raw["planDate"], "sk": raw["sk"]},
                ProjectionExpression="planHash",
            )
            existing = resp.get("Item") or {}
            if existing.get("planHash") == raw.get("planHash"):
                unchanged += 1
            else:
                drift.append(str(raw["sk"]))

    return {"written": written, "unchanged": unchanged, "drift": drift}


def query_items(table: Any, plan_date: str) -> list[dict]:
    """Return all plan items for ``plan_date`` (all pages, plain Python dicts)."""
    kwargs: dict = {
        "KeyConditionExpression": Key("planDate").eq(plan_date),
    }
    items: list[dict] = []
    while True:
        resp = table.query(**kwargs)
        items.extend(from_ddb(row) for row in resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return items
        kwargs["ExclusiveStartKey"] = lek


# ──────────────────────────────────────────────────────────────────────────────
# Dispatcher state transitions
# ──────────────────────────────────────────────────────────────────────────────

def claim(table: Any, item: dict, *, attempt_id: str, now_iso: str) -> bool:
    """Atomically transition a PENDING item to STARTED.

    Condition: ``status = PENDING`` AND ``planHash = :h`` (plan must not have
    drifted between query and claim).

    Returns ``True`` on success, ``False`` if the condition fails (already
    claimed by another dispatcher, or plan hash changed).
    """
    try:
        table.update_item(
            Key={"planDate": item["planDate"], "sk": item["sk"]},
            UpdateExpression="SET #s = :started, attemptId = :a, startedAt = :t",
            ConditionExpression=(
                Attr("status").eq("PENDING") & Attr("planHash").eq(item["planHash"])
            ),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":started": "STARTED",
                ":a": attempt_id,
                ":t": now_iso,
            },
        )
        return True
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        return False


def finish(
    table: Any,
    item: dict,
    *,
    attempt_id: str,
    status: str,
    now_iso: str,
    fields: dict | None = None,
) -> bool:
    """Transition a STARTED item to DONE or FAILED.

    Condition: ``status = STARTED`` AND ``attemptId = :a`` (prevents a late
    worker from finalising an item that was re-claimed by another worker).

    Args:
        status:  Must be ``"DONE"`` or ``"FAILED"``.
        fields:  Optional extra attributes to persist alongside the status.

    Returns ``True`` on success, ``False`` on conditional failure.
    Raises ``ValueError`` if ``status`` is not DONE or FAILED.
    """
    if status not in ("DONE", "FAILED"):
        raise ValueError(f"finish: status must be DONE or FAILED, got {status!r}")

    ts_attr = "doneAt" if status == "DONE" else "failedAt"
    set_parts = ["#s = :s", f"{ts_attr} = :t"]
    # No ":a" here: the condition is built with Attr("attemptId").eq(attempt_id),
    # which generates its own placeholder.  DynamoDB rejects an
    # ExpressionAttributeValues entry that no expression token uses.
    values: dict = {":s": status, ":t": now_iso}
    names: dict = {"#s": "status"}

    if fields:
        for k, v in fields.items():
            safe = f"#f_{k}"
            names[safe] = k
            values[f":f_{k}"] = to_ddb(v)
            set_parts.append(f"{safe} = :f_{k}")

    try:
        table.update_item(
            Key={"planDate": item["planDate"], "sk": item["sk"]},
            UpdateExpression="SET " + ", ".join(set_parts),
            ConditionExpression=Attr("status").eq("STARTED") & Attr("attemptId").eq(attempt_id),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
        return True
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        return False


def mark_from_pending(
    table: Any,
    item: dict,
    *,
    to_status: str,
    now_iso: str,
    reason: str,
) -> bool:
    """Transition a PENDING item to MISSED or SKIPPED without claiming it.

    Used by the scheduler to expire items that can no longer run (MISSED) or
    that should be skipped for policy reasons (SKIPPED).

    Condition: ``status = PENDING``.

    Returns ``True`` on success, ``False`` on conditional failure.
    Raises ``ValueError`` if ``to_status`` is not MISSED or SKIPPED.
    """
    if to_status not in ("MISSED", "SKIPPED"):
        raise ValueError(
            f"mark_from_pending: to_status must be MISSED or SKIPPED, got {to_status!r}"
        )
    try:
        table.update_item(
            Key={"planDate": item["planDate"], "sk": item["sk"]},
            UpdateExpression="SET #s = :s, markedAt = :t, markReason = :r",
            ConditionExpression=Attr("status").eq("PENDING"),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":s": to_status, ":t": now_iso, ":r": reason},
        )
        return True
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        return False


# ──────────────────────────────────────────────────────────────────────────────
# Roster helpers
# ──────────────────────────────────────────────────────────────────────────────

def read_roster(table: Any) -> list[dict]:
    """Return all roster entries (all pages, plain Python dicts)."""
    kwargs: dict = {
        "KeyConditionExpression": Key("planDate").eq(ROSTER_PARTITION),
    }
    items: list[dict] = []
    while True:
        resp = table.query(**kwargs)
        items.extend(from_ddb(row) for row in resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return items
        kwargs["ExclusiveStartKey"] = lek


def put_roster_entry(table: Any, entry: dict) -> None:
    """Write a roster entry (planDate='roster', sk=vehicleId) if not present.

    Idempotent: does nothing if the entry already exists.  Raises
    ``ConditionalCheckFailedException`` for a pre-existing entry with the same
    vehicleId — callers that want update-or-insert must delete first.
    """
    item = to_ddb(dict(entry))
    item["planDate"] = ROSTER_PARTITION
    item["sk"] = entry["vehicleId"]
    table.put_item(
        Item=item,
        ConditionExpression=Attr("sk").not_exists(),
    )


def delete_roster_entry(table: Any, vehicle_id: str) -> None:
    """Delete a roster entry by vehicleId (no-op if absent)."""
    table.delete_item(
        Key={"planDate": ROSTER_PARTITION, "sk": vehicle_id},
    )
