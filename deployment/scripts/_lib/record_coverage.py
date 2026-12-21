# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Writer helper for ``cms-{stage}-storage-record-coverage``.

Spec: ADP ``.kiro/specs/2026-10-04-cms-adp-convergence-stage2/`` § D4,
task 3.1.

A coverage row declares that, for one vehicle, CMS owns a kind of record
(``driving``, ``charging``, ``faults``) from ``fromDate`` (inclusive) to
``untilDate`` (exclusive; absent while open). ADP's ``fleet_ops`` views read
these rows (through ``cms_ingest.record_coverage``) to pick CMS rows inside an
interval and generated rows outside it, never both.

Item shape (partition key ``vehicleId``, sort key ``coverageKey``)::

    vehicleId      "VEH-..."
    coverageKey    "<source>#<fromDate>"      e.g. "live#2026-10-09"
    fromDate       "YYYY-MM-DD"               inclusive, a UTC day
    untilDate      "YYYY-MM-DD"               exclusive; absent while open
    writer         who wrote it (script name)
    writerVersion  the writer's version string
    updatedAt      ISO-8601 UTC timestamp of the write

The source lives only in the sort key, so it cannot disagree with itself.

Rules this module enforces for every writer (the D7 backfill, the D8
top-up, the D10 roster script):

* **I4**: an interval never overlaps another interval of the same vehicle
  whose source shares a kind. ``backfill`` covers driving and ``live``
  covers driving too, so an open backfill must be closed before a live
  interval opens on the same days.
* **UTC days**: both bounds are UTC day boundaries. A ``datetime`` is moved
  to the next UTC midnight unless it is one already (D4: "the roster
  script's changes take effect the next UTC day"); a naive ``datetime`` is
  refused because its zone is unknown.
* The source-to-kinds table is the one constant below, byte-pinned against
  ADP's copy (``platform-foundation/source/lib/record_coverage.py``).

No AWS call happens at import. The write functions take a boto3 DynamoDB
``Table`` resource.
"""

from __future__ import annotations

import datetime as _dt
import re
from typing import Any, Iterable, Mapping, Optional

# BEGIN KINDS_BY_SOURCE — byte-identical in CMS deployment/scripts/_lib/record_coverage.py
# and ADP platform-foundation/source/lib/record_coverage.py (digest-pinned in both repos).
KINDS_BY_SOURCE: dict[str, frozenset[str]] = {
    "agent": frozenset({"faults"}),
    "backfill": frozenset({"driving"}),
    "live": frozenset({"driving", "charging", "faults"}),
}
# END KINDS_BY_SOURCE

#: Partition and sort key attribute names of the coverage table.
PK = "vehicleId"
SK = "coverageKey"

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class OverlapError(ValueError):
    """The interval overlaps another interval of a shared kind (I4)."""


# ──────────────────────────────────────────────────────────────────────
# Pure helpers
# ──────────────────────────────────────────────────────────────────────


def align_utc_day(value: Any, *, field: str = "date") -> _dt.date:
    """``value`` aligned to a UTC day boundary.

    A ``date`` or ``YYYY-MM-DD`` string is already a day. A timezone-aware
    ``datetime`` becomes its UTC date when it is exactly midnight UTC and the
    next UTC date otherwise. A naive ``datetime`` is refused.
    """
    if isinstance(value, _dt.datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{field}: naive datetime {value!r}; pass an aware one or a date")
        utc = value.astimezone(_dt.timezone.utc)
        day = utc.date()
        if (utc.hour, utc.minute, utc.second, utc.microsecond) != (0, 0, 0, 0):
            day += _dt.timedelta(days=1)
        return day
    if isinstance(value, _dt.date):
        return value
    if isinstance(value, str) and _ISO_DATE.match(value):
        return _dt.date.fromisoformat(value)
    raise ValueError(f"{field}: expected a date, YYYY-MM-DD or aware datetime, got {value!r}")


def coverage_key(source: str, from_date: _dt.date) -> str:
    """The sort key value ``<source>#<fromDate>``."""
    return f"{source}#{from_date.isoformat()}"


def _source_of(item: Mapping[str, Any]) -> str:
    return str(item.get(SK, "")).split("#", 1)[0]


def _item_bounds(item: Mapping[str, Any]) -> tuple[_dt.date, Optional[_dt.date]]:
    start = align_utc_day(item["fromDate"], field="fromDate")
    until = item.get("untilDate")
    return start, (None if until in (None, "") else align_utc_day(until, field="untilDate"))


def check_no_overlap(
    vehicle_id: str,
    source: str,
    from_date: _dt.date,
    until_date: Optional[_dt.date],
    existing: Iterable[Mapping[str, Any]],
    *,
    ignore_key: Optional[str] = None,
) -> None:
    """Raise :class:`OverlapError` if ``[from_date, until_date)`` breaks I4.

    ``existing`` holds coverage items (the table's item shape). Only items of
    ``vehicle_id`` whose source shares a kind with ``source`` are compared.
    ``ignore_key`` skips one item (the interval being re-checked itself).
    """
    kinds = KINDS_BY_SOURCE[source]
    for item in existing:
        if item.get(PK) != vehicle_id or item.get(SK) == ignore_key:
            continue
        shared = kinds & KINDS_BY_SOURCE.get(_source_of(item), frozenset())
        if not shared:
            continue
        o_start, o_until = _item_bounds(item)
        if (o_until is None or from_date < o_until) and (until_date is None or o_start < until_date):
            raise OverlapError(
                f"{vehicle_id}: {source} [{from_date}, {until_date or 'open'}) overlaps "
                f"{item.get(SK)} [{o_start}, {o_until or 'open'}) on {sorted(shared)}"
            )


def build_item(
    *,
    vehicle_id: str,
    source: str,
    from_date: Any,
    until_date: Any,
    writer: str,
    writer_version: str,
    now: Optional[_dt.datetime] = None,
) -> dict:
    """A validated coverage item with both bounds aligned to UTC days."""
    if not isinstance(vehicle_id, str) or not vehicle_id:
        raise ValueError("vehicle_id must be a non-empty string")
    if source not in KINDS_BY_SOURCE:
        raise ValueError(f"unknown source {source!r}; expected one of {sorted(KINDS_BY_SOURCE)}")
    for name, val in (("writer", writer), ("writer_version", writer_version)):
        if not isinstance(val, str) or not val:
            raise ValueError(f"{name} must be a non-empty string")
    start = align_utc_day(from_date, field="from_date")
    until = None if until_date is None else align_utc_day(until_date, field="until_date")
    if until is not None and until <= start:
        raise ValueError(f"until_date {until} must be after from_date {start}")
    stamp = (now or _dt.datetime.now(_dt.timezone.utc)).astimezone(_dt.timezone.utc)
    item = {
        PK: vehicle_id,
        SK: coverage_key(source, start),
        "fromDate": start.isoformat(),
        "writer": writer,
        "writerVersion": writer_version,
        "updatedAt": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if until is not None:
        item["untilDate"] = until.isoformat()
    return item


# ──────────────────────────────────────────────────────────────────────
# DynamoDB writes
# ──────────────────────────────────────────────────────────────────────


def read_intervals(table: Any, vehicle_id: str) -> list[dict]:
    """Every coverage item of ``vehicle_id`` (all pages, strongly consistent)."""
    from boto3.dynamodb.conditions import Key

    kwargs: dict = {
        "KeyConditionExpression": Key(PK).eq(vehicle_id),
        "ConsistentRead": True,
    }
    items: list[dict] = []
    while True:
        resp = table.query(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return items
        kwargs["ExclusiveStartKey"] = lek


def put_interval(
    table: Any,
    *,
    vehicle_id: str,
    source: str,
    from_date: Any,
    until_date: Any = None,
    writer: str,
    writer_version: str,
    now: Optional[_dt.datetime] = None,
) -> dict:
    """Write a new interval, refusing one that breaks I4. Returns the item.

    The check reads the vehicle's intervals, writes only if none overlaps,
    and never overwrites an existing key. Two writers racing on one vehicle
    could each pass the first read, so the vehicle is read again after the
    write; if an overlap appeared, this write is deleted and
    :class:`OverlapError` raised, so a race leaves no double coverage.
    """
    item = build_item(
        vehicle_id=vehicle_id, source=source, from_date=from_date,
        until_date=until_date, writer=writer, writer_version=writer_version, now=now,
    )
    start = _dt.date.fromisoformat(item["fromDate"])
    until = _dt.date.fromisoformat(item["untilDate"]) if "untilDate" in item else None
    check_no_overlap(vehicle_id, source, start, until, read_intervals(table, vehicle_id))
    table.put_item(
        Item=item,
        ConditionExpression="attribute_not_exists(#pk) AND attribute_not_exists(#sk)",
        ExpressionAttributeNames={"#pk": PK, "#sk": SK},
    )
    try:
        check_no_overlap(
            vehicle_id, source, start, until, read_intervals(table, vehicle_id),
            ignore_key=item[SK],
        )
    except OverlapError:
        table.delete_item(
            Key={PK: vehicle_id, SK: item[SK]},
            ConditionExpression="#ua = :ua",
            ExpressionAttributeNames={"#ua": "updatedAt"},
            ExpressionAttributeValues={":ua": item["updatedAt"]},
        )
        raise
    return item


def close_interval(
    table: Any,
    *,
    vehicle_id: str,
    source: str,
    from_date: Any,
    until_date: Any,
    writer: str,
    writer_version: str,
    now: Optional[_dt.datetime] = None,
) -> dict:
    """Set ``untilDate`` on an open interval. Returns the updated attributes.

    Closing only shrinks an interval, so it cannot create an overlap. The
    update is conditional on the interval existing and still being open.
    """
    item = build_item(
        vehicle_id=vehicle_id, source=source, from_date=from_date,
        until_date=until_date, writer=writer, writer_version=writer_version, now=now,
    )
    if "untilDate" not in item:
        raise ValueError("close_interval needs an until_date")
    resp = table.update_item(
        Key={PK: vehicle_id, SK: item[SK]},
        UpdateExpression="SET #ud = :ud, #w = :w, #wv = :wv, #ua = :ua",
        ConditionExpression="attribute_exists(#sk) AND attribute_not_exists(#ud)",
        ExpressionAttributeNames={
            "#sk": SK, "#ud": "untilDate", "#w": "writer",
            "#wv": "writerVersion", "#ua": "updatedAt",
        },
        ExpressionAttributeValues={
            ":ud": item["untilDate"], ":w": item["writer"],
            ":wv": item["writerVersion"], ":ua": item["updatedAt"],
        },
        ReturnValues="ALL_NEW",
    )
    return resp.get("Attributes", {})



def extend_interval(
    table: Any,
    *,
    vehicle_id: str,
    source: str,
    from_date: Any,
    old_until: Any,
    new_until: Any,
    writer: str,
    writer_version: str,
    now: Optional[_dt.datetime] = None,
) -> dict:
    """Extend a closed interval from *old_until* to *new_until*.

    The update is conditional on the interval existing with
    ``untilDate == old_until`` so two callers racing on the same interval see a
    :class:`~botocore.exceptions.ClientError` (ConditionalCheckFailed) from
    DynamoDB.

    I4 is checked for ``[old_until, new_until)`` before the write and re-checked
    after it.  If a race caused a new overlap to appear after the write, the
    interval is restored to *old_until* (conditional on the ``updatedAt`` we
    just wrote) and :class:`OverlapError` is raised — the same shape as
    :func:`put_interval`.

    Returns the updated item as a dict.

    Raises:
        ValueError: if ``new_until <= old_until``, or if *source* or
            *vehicle_id* is invalid.
        OverlapError: if the extension would break I4, either before the write
            (pre-check) or after a race.
        botocore.exceptions.ClientError: if the DynamoDB condition fails
            (interval missing or ``untilDate`` already changed).
    """
    if source not in KINDS_BY_SOURCE:
        raise ValueError(f"unknown source {source!r}; expected one of {sorted(KINDS_BY_SOURCE)}")
    if not isinstance(vehicle_id, str) or not vehicle_id:
        raise ValueError("vehicle_id must be a non-empty string")

    from_date_d = align_utc_day(from_date, field="from_date")
    old_until_d = align_utc_day(old_until, field="old_until")
    new_until_d = align_utc_day(new_until, field="new_until")

    if new_until_d <= old_until_d:
        raise ValueError(
            f"new_until {new_until_d} must be strictly after old_until {old_until_d}"
        )

    stamp = (now or _dt.datetime.now(_dt.timezone.utc)).astimezone(_dt.timezone.utc)
    updated_at = stamp.strftime("%Y-%m-%dT%H:%M:%SZ")

    key = coverage_key(source, from_date_d)

    # I4 pre-check: the extension adds [old_until, new_until) to the covered range.
    # Ignore the interval being extended (it already owns up to old_until).
    check_no_overlap(
        vehicle_id, source, old_until_d, new_until_d,
        read_intervals(table, vehicle_id),
        ignore_key=key,
    )

    # Conditional update: untilDate == old_until ensures atomicity.
    table.update_item(
        Key={PK: vehicle_id, SK: key},
        UpdateExpression="SET #ud = :new_ud, #w = :w, #wv = :wv, #ua = :ua",
        ConditionExpression="attribute_exists(#sk) AND #ud = :old_ud",
        ExpressionAttributeNames={
            "#sk": SK, "#ud": "untilDate",
            "#w": "writer", "#wv": "writerVersion", "#ua": "updatedAt",
        },
        ExpressionAttributeValues={
            ":new_ud": new_until_d.isoformat(),
            ":old_ud": old_until_d.isoformat(),
            ":w": writer,
            ":wv": writer_version,
            ":ua": updated_at,
        },
    )

    # I4 post-check: detect a concurrent write that landed in the extension range.
    try:
        check_no_overlap(
            vehicle_id, source, old_until_d, new_until_d,
            read_intervals(table, vehicle_id),
            ignore_key=key,
        )
    except OverlapError:
        # Rollback: restore old_until, conditional on the updatedAt we wrote.
        # If the rollback condition fails (another writer moved on already) we
        # still raise OverlapError — the caller must inspect and decide.
        try:
            table.update_item(
                Key={PK: vehicle_id, SK: key},
                UpdateExpression="SET #ud = :old_ud",
                ConditionExpression="#ua = :ua",
                ExpressionAttributeNames={"#ud": "untilDate", "#ua": "updatedAt"},
                ExpressionAttributeValues={
                    ":old_ud": old_until_d.isoformat(),
                    ":ua": updated_at,
                },
            )
        except Exception:
            pass  # rollback best-effort; OverlapError still propagates
        raise

    return {
        PK: vehicle_id,
        SK: key,
        "fromDate": from_date_d.isoformat(),
        "untilDate": new_until_d.isoformat(),
        "writer": writer,
        "writerVersion": writer_version,
        "updatedAt": updated_at,
    }


def shrink_interval(
    table: Any,
    *,
    vehicle_id: str,
    source: str,
    from_date: Any,
    old_until: Any,
    new_until: Any,
    writer: str,
    writer_version: str,
    now: Optional[_dt.datetime] = None,
) -> dict:
    """Shrink an interval's ``untilDate`` to an earlier value (rollback helper).

    The update is conditional on ``untilDate == old_until`` so only the holder
    of *old_until* can roll back.  Shrinking never creates a new overlap (it
    only removes coverage), so no I4 check is performed.

    *new_until* must be strictly before *old_until*.

    Returns the updated item attributes from DynamoDB (``ReturnValues=ALL_NEW``).

    Raises:
        ValueError: if ``new_until >= old_until``, or if *source* or
            *vehicle_id* is invalid.
        botocore.exceptions.ClientError: if the DynamoDB condition fails
            (interval missing or ``untilDate`` already changed).
    """
    if source not in KINDS_BY_SOURCE:
        raise ValueError(f"unknown source {source!r}; expected one of {sorted(KINDS_BY_SOURCE)}")
    if not isinstance(vehicle_id, str) or not vehicle_id:
        raise ValueError("vehicle_id must be a non-empty string")

    from_date_d = align_utc_day(from_date, field="from_date")
    old_until_d = align_utc_day(old_until, field="old_until")
    new_until_d = align_utc_day(new_until, field="new_until")

    if new_until_d >= old_until_d:
        raise ValueError(
            f"new_until {new_until_d} must be strictly before old_until {old_until_d}"
        )

    stamp = (now or _dt.datetime.now(_dt.timezone.utc)).astimezone(_dt.timezone.utc)
    updated_at = stamp.strftime("%Y-%m-%dT%H:%M:%SZ")

    key = coverage_key(source, from_date_d)

    resp = table.update_item(
        Key={PK: vehicle_id, SK: key},
        UpdateExpression="SET #ud = :new_ud, #w = :w, #wv = :wv, #ua = :ua",
        ConditionExpression="attribute_exists(#sk) AND #ud = :old_ud",
        ExpressionAttributeNames={
            "#sk": SK, "#ud": "untilDate",
            "#w": "writer", "#wv": "writerVersion", "#ua": "updatedAt",
        },
        ExpressionAttributeValues={
            ":new_ud": new_until_d.isoformat(),
            ":old_ud": old_until_d.isoformat(),
            ":w": writer,
            ":wv": writer_version,
            ":ua": updated_at,
        },
        ReturnValues="ALL_NEW",
    )
    return resp.get("Attributes", {})
