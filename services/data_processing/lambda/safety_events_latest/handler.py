"""
safety_events_latest — keep each vehicle's newest safety-event time.

Trigger: DynamoDB Stream on ``cms-{stage}-storage-safety-events``
         (NEW_AND_OLD_IMAGES), from TRIM_HORIZON.
Writes:  ``cms-{stage}-storage-safety-events-latest`` (key ``vehicleId``,
         attribute ``latestTs``).

Why it exists
-------------
A scoped caller's GET /api/v1/safety-alerts (main_api ``safety_alerts_scoped.py``)
queries the caller's vehicles newest first and stops once the page is filled, using
``latestTs`` to know which vehicles can still reach the page. That is exact only while
``latestTs`` is at or above the vehicle's newest event in ``vehicleId-timestamp-index``.
issues/2026-10-01-safety-alerts-operator-scan, section "Fleet scale".

What it does
------------
* INSERT and MODIFY: raise ``latestTs`` to the image's ``timestamp`` with a conditional
  write (``attribute_not_exists(latestTs) OR latestTs < :ts``), so it only goes up and
  shards can apply records in any order. A failed condition means it was already at or
  above; that is success.
* A MODIFY that changes neither ``vehicleId`` nor ``timestamp`` writes nothing. One that
  changes ``vehicleId`` (re-VIN) raises the new vehicle's value; the old vehicle's stays
  where it was, which costs at most one extra query.
* REMOVE (TTL, deletes): nothing. A value above the newest event is harmless.
* Records the index would not hold (no string ``vehicleId``, no finite numeric
  ``timestamp``) are skipped; DynamoDB rejects writes whose GSI key has the wrong type.
* One write per vehicle per batch, with the batch maximum.
* Any other write error reports that vehicle's records in ``batchItemFailures``; the
  event source retries until the record expires (24 h). After a longer outage, re-run
  ``deployment/scripts/backfill_safety_events_latest.py --apply``.

Logs carry counts only.

Environment
-----------
  SAFETY_EVENTS_LATEST_TABLE_NAME   the latest-event table (required)
  AWS_REGION                        set by Lambda
"""
from __future__ import annotations

import logging
import os
from decimal import Decimal, InvalidOperation
from typing import Any, Optional, Tuple

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

_TABLE: str = os.environ.get("SAFETY_EVENTS_LATEST_TABLE_NAME", "")
_REGION: str = os.environ.get("AWS_REGION", "us-east-1")

_UPDATE = "SET latestTs = :ts"
_CONDITION = "attribute_not_exists(latestTs) OR latestTs < :ts"

_ddb: Any = None


def _client() -> Any:  # pragma: no cover (replaced in tests)
    global _ddb  # noqa: PLW0603
    if _ddb is None:
        _ddb = boto3.client("dynamodb", region_name=_REGION)
    return _ddb


def _key(image: Optional[dict]) -> Optional[Tuple[str, Decimal, str]]:
    """(vehicleId, timestamp, timestamp as sent) for an image the index would hold."""
    if not isinstance(image, dict):
        return None
    vid = (image.get("vehicleId") or {}).get("S")
    raw = (image.get("timestamp") or {}).get("N")
    if not isinstance(vid, str) or not vid or not isinstance(raw, str):
        return None
    try:
        ts = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    if not ts.is_finite():
        return None
    return vid, ts, raw


def handler(event: dict, context: Any) -> dict:
    best: dict = {}  # vehicleId -> [timestamp, raw, [sequence numbers]]
    skipped = 0
    for rec in event.get("Records", []) or []:
        name = rec.get("eventName")
        if name not in ("INSERT", "MODIFY"):
            continue
        ddb = rec.get("dynamodb") or {}
        new = _key(ddb.get("NewImage"))
        if new is None:
            skipped += 1
            continue
        if name == "MODIFY":
            old = _key(ddb.get("OldImage"))
            if old is not None and old[:2] == new[:2]:
                continue
        vid, ts, raw = new
        seq = ddb.get("SequenceNumber")
        entry = best.setdefault(vid, [ts, raw, []])
        if ts > entry[0]:
            entry[0], entry[1] = ts, raw
        if seq is not None:
            entry[2].append(seq)

    failures: list = []
    raised = unchanged = 0
    for vid, (_, raw, seqs) in best.items():
        if not _TABLE:
            failures.extend(seqs)
            continue
        try:
            _client().update_item(
                TableName=_TABLE,
                Key={"vehicleId": {"S": vid}},
                UpdateExpression=_UPDATE,
                ConditionExpression=_CONDITION,
                ExpressionAttributeValues={":ts": {"N": raw}},
            )
            raised += 1
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                unchanged += 1
                continue
            logger.warning("latestTs update failed: %s", exc.response.get("Error", {}).get("Code"))
            failures.extend(seqs)
        except Exception as exc:  # noqa: BLE001 — any failure must be retried, not acknowledged
            logger.warning("latestTs update failed: %s", type(exc).__name__)
            failures.extend(seqs)

    if not _TABLE and best:
        logger.error("SAFETY_EVENTS_LATEST_TABLE_NAME is not set; reporting every record for retry")
    logger.info("safety_events_latest: vehicles=%d raised=%d unchanged=%d skipped=%d failed_records=%d",
                len(best), raised, unchanged, skipped, len(failures))
    return {"batchItemFailures": [{"itemIdentifier": s} for s in failures]}
