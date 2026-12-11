"""
dms_alert_publisher — DynamoDB Streams → EventBridge (DMS bus) fan-out.

Trigger: DynamoDB Stream on ``cms-{stage}-storage-maintenance-alerts``
         (configured for NEW_AND_OLD_IMAGES).

Processes **INSERT** records, plus **MODIFY** records whose ``status``
changed.  A new alert row is a net-new fault event (DetailType
``CMS Maintenance Alert``).  A status change (e.g. OPEN → COMPLETED) is
published as ``CMS Maintenance Alert Status Changed`` with the same detail
and one extra field, ``status_changed_at``, so DMS can mark its stored copy
of the alert (DMS issue 2026-11-12-owner-booking-fault-codes: before this,
DMS kept every alert OPEN forever).  A MODIFY that leaves ``status``
unchanged, or lacks either image, publishes nothing; REMOVE is cleanup and
publishes nothing.

Published event
---------------
  Source:     ``cms.telematics``  (DMS EventBridge rule matches exactly this)
  DetailType: ``CMS Maintenance Alert`` (INSERT), or
              ``CMS Maintenance Alert Status Changed`` (MODIFY that changed
              ``status``; the same detail plus ``status_changed_at``)
  Bus:        env var ``DMS_EVENT_BUS_NAME``

  Detail body (snake_case to match DMS telematics_event_v1.json style):

    Required (schema-mandated):
      vin          — resolved from vehicles table; event is DROPPED if absent
      last_updated — ISO 8601 UTC string derived from alert timestamp

    Alert context (additionalProperties accepted by telematics_event_v1.json):
      vehicle_id, alert_id, alert_type, severity, status, category,
      trigger_condition, trigger_field, current_value, threshold_value,
      estimated_cost

    Optional (present only when dtcCode is non-empty):
      dtcs — [{code: <str>, protocol: "j2012"}]
              SAE J2012 5-character codes; protocol always "j2012".
              Omitted entirely when dtcCode is absent/empty — an omitted
              dtcs field is explicitly valid in the schema for a vehicle
              with no active faults.

Idempotency
-----------
NOT handled here.  DMS's ``telematics_ingest`` already enforces a 15-minute
deduplication window via a DDB ConditionExpression on {vin, last_updated}.
Adding a CMS-side dedupe table would be defence-in-depth at best and would
introduce a resource that can drift out of sync.  Do NOT add one.

Batch safety
------------
Uses ``ReportBatchItemFailures``.  A single bad record does not lose the
whole batch — only failed sequence-numbers are returned for retry.

Privacy
-------
VINs are NEVER written to logs.  See _redact_vin() for the last-6
convention used throughout the portfolio (telematics_ingest.py prior art).
Raw item values are never logged.  Only identifiers (alertId, vehicleId)
and reason codes appear in log lines.

No-op when unconfigured
-----------------------
If DMS_EVENT_BUS_NAME is unset (stages without a DMS integration), the
handler returns immediately without touching EventBridge.  This lets the
Lambda be deployed before the DMS stack exists without causing errors.

Environment variables
---------------------
  DMS_EVENT_BUS_NAME     Name of the DMS EventBridge event bus.  Leave
                         unset to disable publishing (no-op mode).
  VEHICLES_TABLE_NAME    DDB vehicles table (default: cms-local-storage-vehicles)
  STAGE                  Deployment stage; the ``Stage`` dimension of the
                         not-published metric (the storage stack's alarm
                         filters on it)
  AWS_REGION             Region for boto3 clients (default: us-east-1)

Not-published metric
--------------------
Every INSERT or status-change record this handler fails to publish is counted
in the EMF metric ``CMS/DmsAlertPublisher`` / ``AlertsNotPublished`` (dimension
``Stage``), one record per invocation: records reported as batch item failures
(retried, then dropped by the event-source mapping after 3 retries) and records
skipped for good (no VIN, no NewImage, a MODIFY with no OldImage). Lambda
``Errors`` can't show these, because a partial batch failure is a normal return.
The storage stack alarms on any non-zero sum. An invocation that fails as a
whole (timeout, init error) emits no metric; that shows as Lambda ``Errors``,
which the storage stack alarms on separately. Issue
2026-12-09-dms-alert-publisher-decimal-typeerror: a TypeError dropped every
catalog alert for a day with ``Errors`` at 0.

IAM (wired by architect in storage_stack.py)
---------------------------------------------
  dynamodb:GetItem      on VEHICLES_TABLE_NAME (VIN lookup)
  events:PutEvents      on the DMS bus ARN (scoped — not *)
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import boto3
from boto3.dynamodb.types import TypeDeserializer

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# ── Environment / config ──────────────────────────────────────────────────────

_DMS_BUS_NAME: str = os.environ.get("DMS_EVENT_BUS_NAME", "")
# The alerts table name was read here and never used — the records arrive on the
# stream, so the handler never queries the table it is triggered by. Removed rather
# than wired up: unused configuration is a trap, because the next reader assumes
# something depends on it and the CDK side keeps setting a variable for no consumer.
_VEHICLES_TABLE: str = os.environ.get(
    "VEHICLES_TABLE_NAME", "cms-local-storage-vehicles"
)
_AWS_REGION: str = os.environ.get("AWS_REGION", "us-east-1")
_STAGE: str = os.environ.get("STAGE", "")

# ── Not-published metric ──────────────────────────────────────────────────────
# The storage stack's alarm reads these two names; its test parses them from this
# file so the two can't drift apart.
NOT_PUBLISHED_METRIC_NAMESPACE = "CMS/DmsAlertPublisher"
NOT_PUBLISHED_METRIC_NAME = "AlertsNotPublished"

# ── EventBridge detail-type ───────────────────────────────────────────────────
#
# "CMS Maintenance Alert" — identifies this event class in the DMS bus.
# DMS's telematics_ingest Lambda subscribes via a rule matching
# source="cms.telematics".  The DetailType is a free-form label;
# downstream consumers can filter on it to distinguish alert-sourced events
# from trip-sourced or OBD-live-sourced events.
_DETAIL_TYPE: str = "CMS Maintenance Alert"
# A MODIFY that changed the alert's status. DMS's telematics_ingest matches this
# exact string and only updates the stored alert's status (never creates a row).
_STATUS_CHANGED_DETAIL_TYPE: str = "CMS Maintenance Alert Status Changed"

# ── Lazy client singletons ─────────────────────────────────────────────────────
# Initialised on first use so tests can monkey-patch at module level before
# any handler call, matching the pattern used across this service directory
# (e.g. simulation_lambda.py, websocket_handler.py).

_ddb_client: Any = None
_events_client: Any = None

# DynamoDB Streams delivers items in DDB JSON ({"S": "...", "N": "..."} shape).
# TypeDeserializer converts that to plain Python.
_deserializer = TypeDeserializer()


def _get_ddb() -> Any:  # pragma: no cover (replaced by test)
    global _ddb_client  # noqa: PLW0603
    if _ddb_client is None:
        _ddb_client = boto3.client("dynamodb", region_name=_AWS_REGION)
    return _ddb_client


def _get_events() -> Any:  # pragma: no cover (replaced by test)
    global _events_client  # noqa: PLW0603
    if _events_client is None:
        _events_client = boto3.client("events", region_name=_AWS_REGION)
    return _events_client


# ── Privacy helpers ───────────────────────────────────────────────────────────

def _redact_vin(vin: str) -> str:
    """Return a log-safe suffix of the VIN (last 6 chars, prefixed with ***).

    Industry convention (ISO 3779 §5.4): the last 6 characters are the
    sequential production number — sufficient for correlation within a fleet
    log without exposing the full identifier.  Adopted from the DMS
    telematics_ingest.py prior art (F8.6).
    """
    if not vin or len(vin) < 6:  # noqa: PLR2004
        return "***"
    return f"***{vin[-6:]}"


# ── DDB record helpers ────────────────────────────────────────────────────────

def _deserialize_item(ddb_item: dict[str, Any]) -> dict[str, Any]:
    """Convert a DDB Stream image (DDB JSON) to a plain Python dict."""
    return {k: _deserializer.deserialize(v) for k, v in ddb_item.items()}


def _epoch_ms_to_iso(epoch_ms: Any) -> str:
    """Convert epoch milliseconds (int or Decimal) to ISO 8601 UTC string.

    DDB Streams delivers Number attributes as Decimal; we handle both.
    The schema requires a UTC timestamp ending in Z or +00:00.
    """
    ts = int(epoch_ms) / 1000.0
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_number(value: Any) -> Any:
    """A stream-image number as a JSON-native ``int`` or ``float``; anything else as is.

    ``TypeDeserializer`` returns every DynamoDB ``N`` attribute as ``Decimal``, and
    ``json.dumps`` refuses ``Decimal``. Catalog alerts store ``currentValue``,
    ``thresholdValue`` and ``estimatedCost`` as numbers, so before this every one of
    them failed with a TypeError and was dropped after 3 retries (issue
    2026-12-09-dms-alert-publisher-decimal-typeerror). A whole number becomes an
    ``int`` (``350`` stays ``350``, not ``350.0``); DMS's ingest turns floats back
    into ``Decimal`` for its own table.
    """
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    return value


# ── Vehicle lookup ────────────────────────────────────────────────────────────

class _VinNotFound(Exception):
    """Raised when the vehicle row exists but carries no usable VIN.

    This is a *permanent* condition (the row was found but has no vin) —
    retrying would produce the same outcome, so callers skip without adding
    the record to batchItemFailures.
    """


def _resolve_vin(vehicle_id: str) -> str:
    """Look up the VIN for a vehicleId in the vehicles table.

    Returns the VIN string on success.

    Raises:
        _VinNotFound — vehicle row not found, or vin attribute absent/empty.
                       This is a permanent condition; callers should SKIP
                       (do NOT add to batchItemFailures — retrying won't help).
        Exception    — any DDB client error (transient / permissions / network).
                       Callers should add the record to batchItemFailures so
                       Lambda retries it.

    VIN is never written to logs (see _redact_vin).
    """
    resp = _get_ddb().get_item(
        TableName=_VEHICLES_TABLE,
        Key={"vehicleId": {"S": vehicle_id}},
        ProjectionExpression="vin",
    )

    item = resp.get("Item", {})
    if not item:
        logger.warning(
            "VIN lookup: vehicle not found: vehicle_id=%s", vehicle_id
        )
        raise _VinNotFound(f"vehicle_id={vehicle_id}")

    vin_attr = item.get("vin", {})
    vin = _deserializer.deserialize(vin_attr) if vin_attr else None
    if not vin:
        logger.warning(
            "VIN lookup: vin attribute absent or empty: vehicle_id=%s", vehicle_id
        )
        raise _VinNotFound(f"vehicle_id={vehicle_id} vin_absent")

    return vin


# ── Event detail builder ──────────────────────────────────────────────────────

def _build_detail(alert: dict[str, Any], vin: str) -> dict[str, Any]:
    """Build the EventBridge detail payload for one alert.

    Required schema fields: vin (string), last_updated (ISO 8601 UTC).
    Additional alert context carried as additionalProperties (accepted by
    telematics_event_v1.json's additionalProperties: true).

    dtcs: included only when dtcCode is non-empty.  All observed CMS dtcCode
    values are SAE J2012 5-character codes (P0420, C1234, etc.) so protocol
    is always "j2012".  When dtcCode is absent/empty, the field is omitted
    entirely — an empty dtcs list would still fail the schema's item-level
    required-fields check if DMS ever tightens validation, and the schema
    explicitly says omitting the field is valid for zero-fault alerts.
    """
    # Resolve timestamp: prefer 'timestamp' (epoch ms), fall back to 'createdDate'.
    ts_raw = alert.get("timestamp") or alert.get("createdDate")
    last_updated = _epoch_ms_to_iso(ts_raw) if ts_raw is not None else (
        datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )

    detail: dict[str, Any] = {
        # ── Required by telematics_event_v1.json ──────────────────────────
        "vin": vin,
        "last_updated": last_updated,
        # ── Alert context ──────────────────────────────────────────────────
        # Carried as additionalProperties; snake_case matches schema style.
        "vehicle_id": str(alert.get("vehicleId", "")),
        "alert_id": str(alert.get("alertId", "")),
        "alert_type": str(alert.get("alertType", "")),
        "severity": str(alert.get("severity", "")),
        "status": str(alert.get("status", "")),
        "category": str(alert.get("category", "")),
        "trigger_condition": str(alert.get("triggerCondition", "")),
        "trigger_field": str(alert.get("triggerField", "")),
        "current_value": _json_number(alert.get("currentValue")),
        "threshold_value": _json_number(alert.get("thresholdValue")),
        "estimated_cost": _json_number(alert.get("estimatedCost")),
    }

    # dtcs: include only when dtcCode is present and non-empty.
    # Protocol is always "j2012" for CMS-observed SAE J2012 codes.
    dtc_code = alert.get("dtcCode", "")
    if dtc_code:
        detail["dtcs"] = [{"code": str(dtc_code), "protocol": "j2012"}]
    # If dtcCode is absent/empty, omit dtcs entirely — the schema explicitly
    # accepts this for a vehicle with no active faults.  Do NOT emit dtcs: []
    # or dtcs: [{protocol: "j2012"}] — the schema requires both code AND protocol
    # on every item, so a partial entry would be a schema violation.

    return detail


_CHANGED_AT_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def _status_changed_at(alert: dict[str, Any]) -> str:
    """When the alert's status changed, as ``YYYY-MM-DDTHH:MM:SS.ffffffZ`` UTC.

    Taken from the alert's ``updatedAt`` (the PATCH route writes an ISO 8601 string)
    when it parses with a timezone, else now. DMS keeps the newest change by comparing
    these strings, so every value has the same fixed-width UTC form.
    """
    updated_at = alert.get("updatedAt")
    if isinstance(updated_at, str) and updated_at.strip():
        try:
            parsed = datetime.fromisoformat(updated_at.strip().replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc).strftime(_CHANGED_AT_FORMAT)
    return datetime.now(tz=timezone.utc).strftime(_CHANGED_AT_FORMAT)


def _emit_not_published(failed: int, dropped: int, reasons: Counter) -> None:
    """Print the EMF record counting this invocation's unpublished alerts; nothing at 0.

    ``failed``: records returned as batch item failures (retried, and dropped by the
    event-source mapping once its 3 retries are used up). ``dropped``: records skipped
    for good. The metric value is their sum; ``reasons`` (exception class names and
    skip reasons, never field values) is a plain property for reading the log line.
    Never raises: a metric must not change which records are retried.
    """
    try:
        total = int(failed) + int(dropped)
        if total <= 0:
            return
        record = {
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [{
                    "Namespace": NOT_PUBLISHED_METRIC_NAMESPACE,
                    "Dimensions": [["Stage"]],
                    "Metrics": [{"Name": NOT_PUBLISHED_METRIC_NAME, "Unit": "Count"}],
                }],
            },
            "Stage": _STAGE,
            "failed": int(failed),
            "dropped": int(dropped),
            "reasons": dict(reasons),
            NOT_PUBLISHED_METRIC_NAME: total,
        }
        print(json.dumps(record))
    except Exception:  # noqa: BLE001
        pass


# ── Core handler ──────────────────────────────────────────────────────────────

def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda handler — invoked by DynamoDB Streams.

    Args:
        event:   DDB Stream event; ``event["Records"]`` is the batch.
        context: Lambda context (unused).

    Returns:
        ``{"batchItemFailures": [...]}`` per ReportBatchItemFailures contract.
        An empty list means all records succeeded (or were intentionally skipped).
        Only records that raised unexpected exceptions are returned for retry;
        records skipped by design (REMOVE, a MODIFY that leaves status
        unchanged, missing VIN, no bus configured)
        are NOT retried.
    """
    # No-op when DMS bus is unconfigured (stages without DMS integration).
    # Return immediately — do not process records, do not produce failures.
    if not _DMS_BUS_NAME:
        logger.debug(
            "DMS_EVENT_BUS_NAME is unset — skipping %d record(s)",
            len(event.get("Records", [])),
        )
        return {"batchItemFailures": []}

    batch_failures: list[dict[str, str]] = []
    # Records skipped for good (never retried) and why; batch failures are counted
    # from `batch_failures`. Both go into the not-published metric at the end.
    dropped = 0
    reasons: Counter = Counter()

    for record in event.get("Records", []):
        sequence_number = record.get("dynamodb", {}).get("SequenceNumber", "")
        event_name = record.get("eventName", "")

        # ── INSERT = a new fault; MODIFY = maybe a status change ──────────
        # REMOVE is cleanup, not a diagnostic event.
        if event_name not in ("INSERT", "MODIFY"):
            logger.debug("Skipping record: event=%s seq=%s", event_name, sequence_number)
            continue

        new_image = record.get("dynamodb", {}).get("NewImage")
        if not new_image:
            # Unexpected (the stream carries NEW_AND_OLD_IMAGES) and not retryable,
            # so it is counted as dropped rather than skipped silently.
            logger.warning("%s record has no NewImage: seq=%s", event_name, sequence_number)
            dropped += 1
            reasons["NoNewImage"] += 1
            continue

        detail_type = _DETAIL_TYPE
        if event_name == "MODIFY":
            # Only a change of `status` is news to DMS. A MODIFY without an
            # OldImage can't show one, so it is skipped like an unchanged status.
            old_image = record.get("dynamodb", {}).get("OldImage")
            if not old_image:
                # Unexpected on a NEW_AND_OLD_IMAGES stream, and it could hide a
                # status change, so it is counted like a missing NewImage.
                logger.warning("MODIFY record has no OldImage: seq=%s", sequence_number)
                dropped += 1
                reasons["NoOldImage"] += 1
                continue
            if old_image.get("status") == new_image.get("status"):
                logger.debug("Skipping MODIFY without a status change: seq=%s", sequence_number)
                continue
            detail_type = _STATUS_CHANGED_DETAIL_TYPE

        try:
            alert = _deserialize_item(new_image)
            vehicle_id = str(alert.get("vehicleId", ""))
            alert_id = str(alert.get("alertId", ""))

            # ── Resolve VIN ────────────────────────────────────────────────
            # The alert item carries vehicleId but NOT vin.  Resolve it now.
            # Fail closed: if the VIN is missing, skip without publishing —
            # the schema REQUIRES vin and we must not emit a violating event.
            #
            # Two distinct failure modes:
            #   _VinNotFound — permanent (no vehicle row or no vin attr).
            #                  Skip silently; do NOT retry (retrying won't help).
            #   Any other exception — transient DDB error (network, throttle).
            #                  Add to batchItemFailures so Lambda retries.
            try:
                vin = _resolve_vin(vehicle_id)
            except _VinNotFound:
                logger.warning(
                    "Skipping alert — VIN not resolved: alert_id=%s vehicle_id=%s",
                    alert_id,
                    vehicle_id,
                )
                dropped += 1
                reasons["VinNotResolved"] += 1
                continue  # intentional permanent skip — NOT a batch failure

            detail = _build_detail(alert, vin)
            if detail_type == _STATUS_CHANGED_DETAIL_TYPE:
                detail["status_changed_at"] = _status_changed_at(alert)

            resp = _get_events().put_events(
                Entries=[
                    {
                        "Source": "cms.telematics",
                        "DetailType": detail_type,
                        "Detail": json.dumps(detail),
                        "EventBusName": _DMS_BUS_NAME,
                    }
                ]
            )

            # PutEvents returns HTTP 200 with FailedEntryCount > 0 for per-entry
            # failures — a nonexistent bus name, a throttle, an oversized detail.
            # Treating any non-exception return as success would log "Published"
            # while DMS received nothing, which is the same looks-fine-does-nothing
            # shape as the env-var mismatch this handler already shipped once.
            # Raised as W1 in review cycle 7.
            failed = (resp or {}).get("FailedEntryCount", 0)
            if failed:
                entry = ((resp or {}).get("Entries") or [{}])[0]
                logger.error(
                    "PutEvents rejected alert: alert_id=%s failed_count=%s "
                    "error_code=%s",
                    alert_id,
                    failed,
                    entry.get("ErrorCode", "unknown"),
                )
                # Retryable: a throttle succeeds on replay, and a genuine
                # misconfiguration should keep failing visibly rather than
                # silently dropping alerts.
                batch_failures.append({"itemIdentifier": sequence_number})
                reasons["PutEventsRejected"] += 1
                continue

            logger.info(
                "Published maintenance alert: alert_id=%s vehicle_id=%s vin=%s dtcs=%s type=%s",
                alert_id,
                vehicle_id,
                _redact_vin(vin),      # last-6 only — never the full VIN
                "present" if "dtcs" in detail else "absent",
                "status_changed" if detail_type == _STATUS_CHANGED_DETAIL_TYPE else "new",
            )

        except Exception as exc:  # noqa: BLE001
            # An unexpected error on one record must not drop the rest of
            # the batch.  Log with identifiers only; no raw field values.
            logger.error(
                "Failed to process record: seq=%s reason=%s",
                sequence_number,
                type(exc).__name__,
            )
            batch_failures.append({"itemIdentifier": sequence_number})
            reasons[type(exc).__name__] += 1

    _emit_not_published(len(batch_failures), dropped, reasons)
    return {"batchItemFailures": batch_failures}
