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

import dataclasses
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

from ingest_core import IngestError, SignalValue, build_republish, decode_payload, plan_message, valid_vin
import retired_ids
import vss_units
import vss_values
from _shared import lks_items

__all__ = ["handle", "handler"]

logger = logging.getLogger(__name__)

# ── Module-level state (re-used across Lambda warm invocations) ───────────────

_state_table = None
_decoder_table = None
_iot = None

# Cache: manifest_id → ({signal_id (int): fully_qualified_name (str)}, new_units (bool, MANIFEST vssUnits == "6.1";
# always False for a bare-base ID, the pin)). Only exact snapshots with a MANIFEST item (or bare-base IDs) are cached,
# so a cached new_units is never None (unknown).
# Manifest snapshots are immutable once written, so this cache never expires.
_name_cache: dict[str, tuple[dict[int, str], bool]] = {}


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

def _query_snapshot_from_table(decoder_table, manifest_id: str) -> tuple[dict[int, str], bool, bool]:
    """Query DECODER#{manifest_id}#1 and return ({signal_id: fqn}, manifest_seen, new_units).

    *manifest_seen* is True iff the partition has a ``MANIFEST`` item (sk ``MANIFEST``). *new_units* is True iff
    that item carries ``vssUnits`` equal to ``vss_units.NEW_SNAPSHOT_MARKER`` (spec 2026-12-07-vss-6-1-signal-alignment
    D11); a missing attribute or any other value is an old (pre-switch units) snapshot. ``write_version_snapshot``
    puts the MANIFEST item last, so names without it are a read mid-write: the caller treats the units as unknown
    (review W1). The MANIFEST item is in the same partition as the signal rows, so this one pk-only Query reads both
    (no extra request, and the role's existing ``dynamodb:Query`` grant on the table covers it).

    Paginated — follows LastEvaluatedKey until exhausted.
    Returns ({}, False, False) when no items are found under the pk. A client error propagates (Lambda retries → DLQ)
    and nothing is cached.
    """
    pk = f"DECODER#{manifest_id}#1"
    names: dict[int, str] = {}
    manifest_seen = False
    new_units = False
    kwargs: dict = {
        "KeyConditionExpression": "pk = :pk",
        "ExpressionAttributeValues": {":pk": pk},
        "ProjectionExpression": "#sk, signalId, fullyQualifiedName, #vu",
        "ExpressionAttributeNames": {"#sk": "sk", "#vu": "vssUnits"},
    }
    while True:
        resp = decoder_table.query(**kwargs)
        for item in resp.get("Items", []):
            if "signalId" in item and "fullyQualifiedName" in item:
                names[int(item["signalId"])] = str(item["fullyQualifiedName"])
            if item.get("sk") == "MANIFEST":
                manifest_seen = True
                if item.get("vssUnits") == vss_units.NEW_SNAPSHOT_MARKER:
                    new_units = True
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return names, manifest_seen, new_units


def _get_snapshot(decoder_table, manifest: str) -> tuple[dict[int, str], bool | None]:
    """Return ({signal_id: fqn}, new_units) for *manifest*, with module-level caching.

    *new_units* is True (6.1 units), False (old units) or None (unknown). Same answers as the Java reader
    (``DdbSignalNameResolver.vssUnits``):

    - Checks _name_cache first (names and the units marker are cached together).
    - A bare-base manifest ID (no ``@``) is old units, found or not, whatever its MANIFEST item says (the pin;
      review W2). Its names are cached when found.
    - If not cached and the query returns nothing AND the manifest ID contains
      ``@``, retries with the base name (everything before the last ``@``).
      This handles the edge case where a regenerated manifest inherits a prior
      version's signal-name snapshot. Those are the base's names, not this
      sync ID's MANIFEST, so the units are unknown (None; review R2), and so
      are they when neither partition has anything. Not cached.
    - Names without a MANIFEST item (a read mid-write; the MANIFEST item is written last) are unknown (None) and
      not cached, so the next call re-queries (review W1). A MANIFEST item without the marker is old (False) and
      with it new (True); both are cached.
    - Only non-empty results are cached (a missing manifest re-queries each
      call, which is acceptable because it is unusual).
    """
    if manifest in _name_cache:
        return _name_cache[manifest]

    names, manifest_seen, new_units = _query_snapshot_from_table(decoder_table, manifest)

    if "@" not in manifest:
        # MUTANT target (W2, marked base answered new): returning new_units here reads a base MANIFEST's marker.
        if names:
            _name_cache[manifest] = (names, False)
        return names, False  # bare base: the pin

    if not names:
        base = manifest.rsplit("@", 1)[0]
        if base in _name_cache:
            names = _name_cache[base][0]
        else:
            base_names, _, _ = _query_snapshot_from_table(decoder_table, base)
            if base_names:
                _name_cache[base] = (base_names, False)  # the base is a bare ID: the pin
            names = base_names

        # MUTANT target (fallback answered old): returning False here converts a new snapshot's values twice.
        return names, None  # fallback or nothing found: units unknown; not cached under the versioned ID

    if not manifest_seen:
        # MUTANT target (W1, absent MANIFEST answered old): returning False here converts a new snapshot twice.
        logger.warning("Snapshot %r has names but no MANIFEST item: units unknown, will re-read", manifest[:128])
        return names, None  # read mid-write: not cached, the next call re-queries

    _name_cache[manifest] = (names, new_units)
    return names, new_units


def _get_names(decoder_table, manifest: str) -> dict[int, str]:
    """Return {signal_id: fqn} for *manifest* (see _get_snapshot)."""
    return _get_snapshot(decoder_table, manifest)[0]


def _convert_signals(signals: list[SignalValue], new_units: bool | None,
                     manifest: str = "") -> list[SignalValue]:
    """Spec D11: samples decoded by an old snapshot carry pre-switch units; convert each numeric sample whose
    (canonical, D10) ID has a ``conversions-6.1.json`` entry to its 6.1 unit (``vss_units.convert``). A converted
    sample becomes ``double_value`` (a factor or offset can make an integer field fractional or negative). New
    snapshots, non-numeric samples and IDs without an entry are unchanged. LKS stores no unit per item.

    When the units are unknown (``new_units is None``: base-name fallback or no snapshot; review R2) those samples
    are dropped, not guessed, and a WARNING names the manifest and the count; the others are kept."""
    if new_units is True:
        return signals
    out: list[SignalValue] = []
    dropped = 0
    for sv in signals:
        if sv.field in vss_units.NUMERIC_FIELDS and sv.id in vss_units.CONVERSIONS:
            # MUTANT target (unknown treated as old): converting here when new_units is None.
            if new_units is None:
                dropped += 1
                continue
            out.append(SignalValue(id=sv.id, field="double_value", value=float(vss_units.convert(sv.id, sv.value))))
        else:
            out.append(sv)
    if dropped:
        logger.warning("Snapshot units unknown for manifest %r: dropped %d converted-ID sample(s), kept the rest",
                       manifest[:128], dropped)
    return out



def _stored_in_vss_units(sv: SignalValue, new_units: bool | None) -> bool:
    """Spec D11, review g3d4b cycle 2 W1: True when *sv*, as it is about to be stored (after ``_convert_signals`` and
    ``_map_values``), is in VSS 6.1 units, so its item may carry ``vssUnits = "6.1"``.

    The one sample that is not: a numeric sample of a retired wire ID whose canonical has a conversion, decoded by an
    old or unknown snapshot. With ``RETIRED_ID_REMAP`` off it keeps its wire ID, which has no ``conversions-6.1.json``
    entry, so ``_convert_signals`` leaves it in old units; main_api converts it by the canonical's entry when the item
    is unmarked. Everything else is VSS: a new snapshot's sample, a converted sample, a value-mapped sample (mapped by
    the canonical), an ID with no conversion."""
    if new_units is True or sv.field not in vss_units.NUMERIC_FIELDS or sv.id in vss_units.CONVERSIONS:
        return True
    return retired_ids.RETIRED_TO_CANONICAL.get(sv.id, sv.id) not in vss_units.CONVERSIONS


def _map_values(signals: list[SignalValue], manifest: str = "") -> list[SignalValue]:
    """Spec D2/D11 ``VALUE_MAP`` (T3.10 U3): on every upload, whatever the snapshot's units, a value-map ID's CMS
    integer takes its VSS value (``vss_values.map_value``: 140/271 a ``string_value``, 181/189/192/194 a percent
    ``double_value``). The map is looked up by the canonical ID (D10), as the Java readers do, whether or not
    ``RETIRED_ID_REMAP`` has re-IDed the sample. A value with no map entry is dropped with a WARNING (never stored
    raw under a VSS signal); other IDs are unchanged."""
    out: list[SignalValue] = []
    dropped: set[int] = set()
    for sv in signals:
        mapped = vss_values.map_value(retired_ids.RETIRED_TO_CANONICAL.get(sv.id, sv.id), sv.field, sv.value)
        if mapped is vss_values.UNMAPPED:
            dropped.add(sv.id)
            continue
        field, value = mapped
        out.append(sv if (field, value) == (sv.field, sv.value) else SignalValue(id=sv.id, field=field, value=value))
    if dropped:
        logger.warning("Value-map IDs %s in manifest %r: dropped %d sample(s) with no VSS 6.1 map entry",
                       sorted(dropped), manifest[:128], len(signals) - len(out))
    return out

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
        # Spec D10: signal IDs are canonical (plan_message); a canonical named only under its retired ID takes that.
        snap_names, new_units = _get_snapshot(decoder_table, block.manifest)
        names = retired_ids.canonical_names(snap_names)
        # Spec D11: an old snapshot's samples are converted to 6.1 units before they are stored or republished.
        # Mutations: conversion off / new snapshot converted / missing marker read as new → test_vss_units FAILs.
        block = dataclasses.replace(block, signals=_convert_signals(block.signals, new_units, block.manifest))
        # U3: value-map IDs map on every upload (not snapshot-dependent); unmapped values are dropped.
        block = dataclasses.replace(block, signals=_map_values(block.signals, block.manifest))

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
            # VSS 6.1 (review g3d4b cycle 2 W1): the item carries vssUnits = "6.1" exactly when the value stored is
            # in 6.1 units; main_api reads LKS units by this marker, not by time. It is set (or removed) in the same
            # update as the value, so a value and its marker never disagree. The carTimeMs condition is unchanged:
            # a stale sample writes neither.
            values: dict = {
                ":v": value,
                ":vt": sv.field,
                ":n": sig_name,
                ":t": Decimal(car_time_ms),
                ":r": Decimal(received_at),
                ":tmpl": block.template,
                ":ttl": Decimal(ttl),
            }
            if _stored_in_vss_units(sv, new_units):
                units_clause = ", #vssu = :vssu"
                values[":vssu"] = lks_items.VSS_UNITS_MARKER
            else:
                units_clause = " REMOVE #vssu"

            try:
                state_table.update_item(
                    Key={lks_items.STATE_PK: vin, lks_items.STATE_SK: sig_sk},
                    UpdateExpression=(
                        "SET #val = :v, #vtype = :vt, #sname = :n,"
                        " carTimeMs = :t, receivedAt = :r,"
                        " #tmpl = :tmpl, #ttl = :ttl" + units_clause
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
                        "#vssu": lks_items.F_VSS_UNITS,    # "vssUnits"
                    },
                    ExpressionAttributeValues=values,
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
