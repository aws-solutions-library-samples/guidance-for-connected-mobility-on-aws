# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""AWS adapter for FWE Last Known State ingest (spec 2026-12-01-fwe-last-known-state § D8, D10).

``handler(event, context)`` is the Lambda entry point.  It builds boto3 clients
lazily (re-used across invocations) and delegates to ``handle()``, which owns
all business logic and accepts its dependencies via parameters so unit tests
can inject fakes without touching env vars.

Event shape from the IoT rule SQL::

    SELECT encode(*, 'base64') AS data, topic(4) AS vin, timestamp() AS receivedAt
    FROM 'cms/fleetwise/vehicles/+/last_known_states/data'

Error-handling policy:
- VIN validation failure  → counted, return  (no retry, it will never be valid)
- Payload decode failure  → counted, return  (no retry storm on a bad car payload)
- AWS client errors       → re-raised         (Lambda retries → SQS DLQ)
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError

# Allow running from the services/ root or directly from services/lks_ingest/.
_HERE = os.path.dirname(os.path.abspath(__file__))
_SERVICES = os.path.dirname(_HERE)
for _p in (_SERVICES, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ingest_core import IngestError, build_republish, decode_payload, plan_message, valid_vin
from _shared import lks_items

__all__ = ["handle", "handler"]

logger = logging.getLogger(__name__)

# ── Module-level state (re-used across Lambda warm invocations) ───────────────

_state_table = None
_decoder_table = None
_iot = None

# Cache: manifest_id → {signal_id (int): fully_qualified_name (str)}
# Manifest snapshots are immutable once written, so this cache never expires.
_name_cache: dict[str, dict[int, str]] = {}


# ── Settings ──────────────────────────────────────────────────────────────────

class _Settings:
    """Runtime settings drawn from environment variables."""

    __slots__ = (
        "republish_prefix",
        "retention_days",
        "snapshot_window_seconds",
        "watch_grace_seconds",
    )

    def __init__(self) -> None:
        self.republish_prefix: str = os.environ.get("LKS_REPUBLISH_PREFIX", "cms/lks/")
        self.retention_days: int = int(os.environ.get("LKS_VALUE_RETENTION_DAYS", "365"))
        self.snapshot_window_seconds: int = int(
            os.environ.get("LKS_SNAPSHOT_WINDOW_SECONDS", "60")
        )
        self.watch_grace_seconds: int = int(
            os.environ.get("LKS_WATCH_GRACE_SECONDS", "0")
        )


# ── EMF metric names and default emitter ─────────────────────────────────────

_METRIC_NAMES = (
    "LksDataRejected",
    "LksUnexpectedData",
    "LksValuesWritten",
    "LksValuesStale",
)
_NAMESPACE = "CMS/LastKnownState"


def _default_emit(metrics: dict) -> None:
    """Print one Embedded Metric Format record to stdout for CloudWatch.

    Shape mirrors services/commands/command_response_handler.py:519-546.
    Never raises (exceptions are swallowed).
    """
    try:
        stage = os.environ.get("STAGE", "dev")
        record: dict = {
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [{
                    "Namespace": _NAMESPACE,
                    "Dimensions": [["Stage"]],
                    "Metrics": [{"Name": n, "Unit": "Count"} for n in _METRIC_NAMES],
                }],
            },
            "Stage": stage,
        }
        record.update(metrics)
        print(json.dumps(record))
    except Exception:  # noqa: BLE001
        pass


# ── Decoder manifest name lookup ──────────────────────────────────────────────

def _query_names_from_table(decoder_table, manifest_id: str) -> dict[int, str]:
    """Query DECODER#{manifest_id}#1 and return {signal_id: fqn}.

    Paginated — follows LastEvaluatedKey until exhausted.
    Returns {} when no items are found under the pk.
    """
    pk = f"DECODER#{manifest_id}#1"
    names: dict[int, str] = {}
    kwargs: dict = {
        "KeyConditionExpression": "pk = :pk",
        "ExpressionAttributeValues": {":pk": pk},
        "ProjectionExpression": "signalId, fullyQualifiedName",
    }
    while True:
        resp = decoder_table.query(**kwargs)
        for item in resp.get("Items", []):
            if "signalId" in item and "fullyQualifiedName" in item:
                names[int(item["signalId"])] = str(item["fullyQualifiedName"])
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return names


def _get_names(decoder_table, manifest: str) -> dict[int, str]:
    """Return {signal_id: fqn} for *manifest*, with module-level caching.

    - Checks _name_cache first.
    - If not cached and the query returns nothing AND the manifest ID contains
      ``@``, retries with the base name (everything before the last ``@``).
      This handles the edge case where a regenerated manifest inherits a prior
      version's signal-name snapshot.
    - Only non-empty results are cached (a missing manifest re-queries each
      call, which is acceptable because it is unusual).
    """
    if manifest in _name_cache:
        return _name_cache[manifest]

    names = _query_names_from_table(decoder_table, manifest)

    if not names and "@" in manifest:
        base = manifest.rsplit("@", 1)[0]
        if base in _name_cache:
            names = _name_cache[base]
        else:
            names = _query_names_from_table(decoder_table, base)
            if names:
                _name_cache[base] = names

        return names  # fallback: not cached under the versioned ID

    if names:
        _name_cache[manifest] = names

    return names


# A message whose car time is more than this far ahead of its receive time is refused (car clock wrong).
MAX_FUTURE_SKEW_MS = 5 * 60 * 1000
# Session items expire with command rows (spec D10).
SESSION_TTL_S = 7 * 86400
# DynamoDB Number bounds (non-zero magnitudes): 1E-130 ≤ |n| < 1E+126.
# Source: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Constraints.html
# boto3 TypeSerializer's decimal context (Emax=126) is wider, so we check explicitly.
_DDB_ABS_MAX = Decimal("1E+126")   # 9.9999...E+125 < 1E+126; >= 1E+126 is out of range
_DDB_ABS_MIN = Decimal("1E-130")   # smallest positive DynamoDB magnitude


# ── Type conversion helpers ───────────────────────────────────────────────────

def _to_decimal(value: object) -> object:
    """Convert a protobuf numeric value to a DynamoDB-safe Python type.

    * float  → Decimal(str(x))  avoids DynamoDB's rejection of float literals
    * bool   → bool  (must check before int — bool is a subtype of int)
    * int    → Decimal(x)
    * other  → unchanged (str, bytes pass through)
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, int):
        return Decimal(value)
    return value


# ── Core ingest logic ─────────────────────────────────────────────────────────

def handle(
    event: dict,
    *,
    state_table,
    decoder_table,
    iot,
    settings: _Settings,
    now_ms: int,
    emit,
) -> None:
    """Process one LKS ingest event (D8 steps 1-7, D10).

    All external resources are injected so the function is testable without
    running against real AWS.  ``emit(metrics: dict)`` is called exactly once
    per invocation, even when we return early.
    """
    metrics: dict = {n: 0 for n in _METRIC_NAMES}

    # D8 step 1: VIN is always event["vin"] — the IoT rule topic(4) field.
    # Never read it from the payload (a car can't forge its own topic).
    vin = event.get("vin")
    if not valid_vin(vin):
        metrics["LksDataRejected"] += 1
        emit(metrics)
        return

    received_at = int(event.get("receivedAt", now_ms))

    # D8 step 2: raw-Snappy decompress + proto parse.
    # IngestError → count, swallow, return  (no retry storm on a bad payload).
    # Any other exception → propagates → Lambda retries → DLQ.
    data = event.get("data")
    if not isinstance(data, str):
        metrics["LksDataRejected"] += 1
        emit(metrics)
        return
    try:
        msg = decode_payload(data)
    except IngestError:
        metrics["LksDataRejected"] += 1
        emit(metrics)
        return

    # D8 step 3: get the car's SYNC item (consistent read — must reflect the
    # most recent sync so the sent-map is current).
    resp = state_table.get_item(
        Key={lks_items.STATE_PK: vin, lks_items.STATE_SK: lks_items.SYNC_SK},
        ConsistentRead=True,
    )
    sync_item = resp.get("Item")

    plan = plan_message(vin, msg, sync_item)
    metrics["LksDataRejected"] += sum(plan.rejected.values())

    if not plan.blocks:
        emit(metrics)
        return

    car_time_ms: int = plan.car_time_ms
    # A car time ahead of the cloud's receive time would make every later, correct reading look older and pin the
    # stored values until they expire. Refuse it (counted) instead of storing it.
    if car_time_ms > received_at + MAX_FUTURE_SKEW_MS:
        metrics["LksDataRejected"] += 1
        emit(metrics)
        return
    # D10: TTL is car time (epoch seconds) + retention window.
    retention_s: int = settings.retention_days * 86400
    ttl: int = (car_time_ms // 1000) + retention_s

    for block in plan.blocks:
        # D8 step 4: resolve signal names from the manifest snapshot.
        names = _get_names(decoder_table, block.manifest)

        # D8 step 5: conditional write per signal.
        # Condition: only write if no prior value OR the new car time is strictly
        # newer (later messages win; split parts share a time and a signal set so
        # they don't conflict with each other).
        for sv in block.signals:
            sig_sk = lks_items.signal_sk(sv.id)
            value = _to_decimal(sv.value)
            # W1: refuse values DynamoDB cannot store (NaN, ±Inf, out-of-range).
            # (a) NaN / ±Inf — DynamoDB never accepts these.
            if isinstance(value, Decimal) and (value.is_nan() or value.is_infinite()):
                metrics["LksDataRejected"] += 1
                continue
            # (b) Non-zero magnitudes outside [1E-130, 9.9999…E+125].
            # TypeSerializer's decimal context (Emax=126) is wider than DynamoDB's
            # documented range, so check the bounds explicitly: values with
            # abs < _DDB_ABS_MIN or abs >= _DDB_ABS_MAX raise ValidationException on
            # the real service.  Zero is always valid.
            if isinstance(value, Decimal) and not value.is_zero():
                _abs = abs(value)
                if _abs >= _DDB_ABS_MAX or _abs < _DDB_ABS_MIN:
                    metrics["LksDataRejected"] += 1
                    continue
            sig_name = names.get(sv.id, "")

            try:
                state_table.update_item(
                    Key={lks_items.STATE_PK: vin, lks_items.STATE_SK: sig_sk},
                    UpdateExpression=(
                        "SET #val = :v, #vtype = :vt, #sname = :n,"
                        " carTimeMs = :t, receivedAt = :r,"
                        " #tmpl = :tmpl, #ttl = :ttl"
                    ),
                    ConditionExpression=(
                        "attribute_not_exists(carTimeMs) OR carTimeMs < :t"
                    ),
                    ExpressionAttributeNames={
                        "#val": lks_items.F_VALUE,         # "value" (reserved word)
                        "#vtype": lks_items.F_VALUE_TYPE,  # "valueType"
                        "#sname": lks_items.F_SIGNAL_NAME, # "name"  (reserved word)
                        "#tmpl": lks_items.F_TEMPLATE,     # "template"
                        "#ttl": lks_items.F_TTL,           # "ttl"
                    },
                    ExpressionAttributeValues={
                        ":v": value,
                        ":vt": sv.field,
                        ":n": sig_name,
                        ":t": Decimal(car_time_ms),
                        ":r": Decimal(received_at),
                        ":tmpl": block.template,
                        ":ttl": Decimal(ttl),
                    },
                )
                metrics["LksValuesWritten"] += 1
            except ClientError as exc:
                if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                    # Normal outcome: an older message arrived after a newer one.
                    metrics["LksValuesStale"] += 1
                else:
                    raise

        # D8 step 6: check for unexpected data and update the session record.
        session_sk = lks_items.session_sk(block.template)
        session_resp = state_table.get_item(
            Key={lks_items.STATE_PK: vin, lks_items.STATE_SK: session_sk},
        )
        session_item = session_resp.get("Item") or {}

        watch_until_ms = int(session_item.get(lks_items.F_WATCH_UNTIL, 0))
        last_snapshot_at_ms = int(session_item.get(lks_items.F_LAST_SNAPSHOT_AT, 0))
        grace_ms = settings.watch_grace_seconds * 1000
        snapshot_window_ms = settings.snapshot_window_seconds * 1000

        # "Expected" = an activate window is still open (with grace) OR a
        # snapshot was asked recently (within the snapshot window).
        # Compare against received_at (the rule's timestamp()), not now_ms:
        # async retries and throttled events can process minutes late, so using
        # the Lambda clock would misclassify data that arrived on time (W2).
        expected = (
            watch_until_ms + grace_ms >= received_at
            or received_at - last_snapshot_at_ms <= snapshot_window_ms
        )
        if not expected:
            metrics["LksUnexpectedData"] += 1

        # Move session data-fields forward only; a ConditionalCheckFailed here
        # means an older message raced with a newer one — expected, skip silently.
        try:
            state_table.update_item(
                Key={lks_items.STATE_PK: vin, lks_items.STATE_SK: session_sk},
                UpdateExpression=(
                    "SET #lastDataAt = :r, #lastDataCarTimeMs = :c, #ttl = :sttl"
                ),
                ConditionExpression=(
                    "attribute_not_exists(#lastDataAt) OR #lastDataAt < :r"
                ),
                ExpressionAttributeNames={
                    "#lastDataAt": lks_items.F_LAST_DATA_AT,
                    "#lastDataCarTimeMs": lks_items.F_LAST_DATA_CAR_TIME,
                    "#ttl": lks_items.F_TTL,
                },
                ExpressionAttributeValues={
                    ":r": Decimal(received_at),
                    ":c": Decimal(car_time_ms),
                    ":sttl": Decimal(received_at // 1000 + SESSION_TTL_S),
                },
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise

        # D8 step 7: republish a decoded LastKnownState on cms/lks/…
        republish = build_republish(
            settings.republish_prefix, vin, block, car_time_ms, names
        )
        if republish is not None:
            iot.publish(
                topic=republish.topic,
                qos=1,
                payload=republish.payload,
                userProperties=republish.user_properties,
                contentType="application/octet-stream",
            )

    emit(metrics)


# ── Lambda entry point ────────────────────────────────────────────────────────

def handler(event: dict, context) -> None:
    """Lambda handler: lazily initialise clients and call handle()."""
    global _state_table, _decoder_table, _iot  # noqa: PLW0603

    if _state_table is None:
        ddb = boto3.resource("dynamodb")
        _state_table = ddb.Table(os.environ["LKS_VEHICLE_STATE_TABLE"])
        _decoder_table = ddb.Table(os.environ["DECODER_MANIFEST_TABLE"])
        # Same pattern as services/commands/commands_lambda.py:24
        _iot = boto3.client("iot-data")

    settings = _Settings()
    now_ms = int(time.time() * 1000)

    handle(
        event,
        state_table=_state_table,
        decoder_table=_decoder_table,
        iot=_iot,
        settings=settings,
        now_ms=now_ms,
        emit=_default_emit,
    )
