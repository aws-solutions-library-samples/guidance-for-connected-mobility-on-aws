"""
Lambda handler for the owner-visit-history writer.
EventBridge → handler(event, context) → DynamoDB writes.
stdlib + boto3 only. Python 3.13.

Resources are created lazily so tests can inject a fake ``_Tables`` instance
before calling ``handler()``.
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

try:  # Lambda: the asset root is this directory, so the module is top-level.
    from visit import eligibility, history_row, render, _normalise_dt
except ImportError:  # tests and tools run from the repo root
    from services.owner_visit_history.visit import eligibility, history_row, render, _normalise_dt

log = logging.getLogger(__name__)
log.setLevel(logging.INFO)

_RO_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


# ── Helpers ───────────────────────────────────────────────────────────────────


def _env(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        raise RuntimeError(f"Required env var {name!r} is not set")
    return val


def _mask_vin(vin: str) -> str:
    """Return only the first 4 characters of the VIN so logs never carry a full VIN."""
    return (vin or "")[:4]


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _log(*, event: str, **fields) -> None:
    """Emit a single JSON log line.  ``vin`` fields must arrive already masked."""
    payload = {"event": event, **fields}
    # The message keeps the JSON text (tests and plain-text readers); ``extra`` makes the same fields
    # top-level keys in Lambda's JSON log format, so Logs Insights can filter on ``event``.
    log.info(json.dumps(payload), extra=payload)


def _is_conditional_check_failed(exc: ClientError) -> bool:
    return exc.response["Error"]["Code"] == "ConditionalCheckFailedException"


# ── DynamoDB table wrapper ────────────────────────────────────────────────────


class _Tables:
    """Lazily created DynamoDB Table resources.

    Pass a pre-built ``boto3.resource("dynamodb")`` instance as *ddb* to avoid
    real AWS calls in tests.
    """

    def __init__(self, *, ddb=None):
        self._ddb = ddb

    @property
    def _dynamodb(self):
        if self._ddb is None:
            self._ddb = boto3.resource("dynamodb", region_name=_env("AWS_REGION"))
        return self._ddb

    @property
    def repair_orders(self):
        return self._dynamodb.Table(_env("DMS_REPAIR_ORDERS_TABLE"))

    @property
    def rooftops(self):
        return self._dynamodb.Table(_env("DMS_ROOFTOPS_TABLE"))

    @property
    def vehicles(self):
        return self._dynamodb.Table(_env("VEHICLES_TABLE"))

    @property
    def service_history(self):
        return self._dynamodb.Table(_env("SERVICE_HISTORY_TABLE"))

    @property
    def ledger(self):
        return self._dynamodb.Table(_env("LEDGER_TABLE"))


# Module-level singleton — replaced by tests before calling handler().
_tables: _Tables | None = None


def _get_tables() -> _Tables:
    global _tables
    if _tables is None:
        _tables = _Tables()
    return _tables


# ── VIN-index query (paginated) ───────────────────────────────────────────────


def _query_vin_index(tables: _Tables, vin: str) -> list[str]:
    """Return every vehicleId registered to *vin* via the KEYS_ONLY vin-index.

    Follows all pages via LastEvaluatedKey.
    """
    vehicle_ids: list[str] = []
    kwargs: dict = {
        "IndexName": "vin-index",
        "KeyConditionExpression": "vin = :vin",
        "ExpressionAttributeValues": {":vin": vin},
        "ProjectionExpression": "vin, vehicleId",
    }
    while True:
        resp = tables.vehicles.query(**kwargs)
        for item in resp.get("Items", []):
            vid = item.get("vehicleId")
            if vid:
                vehicle_ids.append(vid)
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return vehicle_ids


# ── Main handler ──────────────────────────────────────────────────────────────


def handler(event, context):  # noqa: ARG001
    """EventBridge rule target.

    Returns normally on ineligible/no-op paths.  Raises on table errors so
    Lambda's async retries (2) and then its dead-letter queue (the raw event as the body).
    """
    # ── 1. Validate event ────────────────────────────────────────────────────
    try:
        source = event.get("source")
        detail_type = event.get("detail-type")
        detail = event.get("detail") or {}
        ro_id = str(detail.get("ro_id") or "")
        to_status = detail.get("to_status")
        from_status = detail.get("from_status")
        changed_at = str(detail.get("changed_at") or "")

        if (
            source != "dms.service-lane"
            or detail_type != "dms.ro.status_changed"
            or not _RO_ID_RE.fullmatch(ro_id)
            or not isinstance(to_status, str)
            or not to_status
            or not isinstance(from_status, str)
            or not from_status
            or not changed_at
        ):
            _log(event="bad_event", reason="validation_failed")
            return

        # Validate changed_at is parseable ISO 8601
        _normalise_dt(changed_at)
    except Exception:  # noqa: BLE001
        _log(event="bad_event", reason="validation_exception")
        return

    tables = _get_tables()

    # ── 2. GetItem the RO ────────────────────────────────────────────────────
    ro_resp = tables.repair_orders.get_item(
        Key={"ro_id": ro_id},
        ConsistentRead=True,
    )
    ro = ro_resp.get("Item")
    if ro is None:
        _log(event="ro_missing", ro_id=ro_id)
        return

    # DMS stores the VIN as ``vehicle_vin`` (owner_appointments.py, repair_orders.py); ``vin`` is
    # accepted only as a legacy fallback.
    vin: str = str(ro.get("vehicle_vin") or ro.get("vin") or "")
    if not vin:
        _log(event="missing_vehicle_vin", ro_id=ro_id)
        return
    dealer_id: str = str(ro.get("dealer_id") or "")
    if not dealer_id:
        # Checked before the ledger claim so a data defect never leaves an orphan "claimed" item.
        _log(event="missing_dealer_id", ro_id=ro_id, vin_masked=_mask_vin(vin))
        return

    # ── 3. eligibility ───────────────────────────────────────────────────────
    reason = eligibility(ro, from_status=from_status, to_status=to_status)
    if reason is not None:
        _log(event="ineligible", ro_id=ro_id, reason=reason, vin_masked=_mask_vin(vin))
        return

    # ── 4. VIN → vehicleId ───────────────────────────────────────────────────
    vehicle_ids = _query_vin_index(tables, vin)
    if len(vehicle_ids) != 1:
        _log(
            event="vin_lookup_bad",
            ro_id=ro_id,
            vin_masked=_mask_vin(vin),
            count=len(vehicle_ids),
        )
        return

    vehicle_id = vehicle_ids[0]
    vehicle_resp = tables.vehicles.get_item(Key={"vehicleId": vehicle_id})
    vehicle = vehicle_resp.get("Item")
    if vehicle is None or (vehicle.get("attributes") or {}).get("fleetType") != "oem-owner":
        _log(event="not_owner", ro_id=ro_id, vin_masked=_mask_vin(vin))
        return

    service_date = _normalise_dt(changed_at)

    # ── 5. Ledger claim ──────────────────────────────────────────────────────
    try:
        tables.ledger.put_item(
            Item={
                "ro_id": ro_id,
                "vehicleId": vehicle_id,
                "serviceDate": service_date,
                "state": "claimed",
                "claimedAt": _now_iso(),
            },
            ConditionExpression="attribute_not_exists(ro_id)",
        )
    except ClientError as exc:
        if not _is_conditional_check_failed(exc):
            raise
        existing_ledger = tables.ledger.get_item(
            Key={"ro_id": ro_id},
            ConsistentRead=True,
        ).get("Item")
        if existing_ledger is None:
            _log(event="ledger_lost", ro_id=ro_id, vin_masked=_mask_vin(vin))
            raise RuntimeError(
                f"Ledger item for ro_id={ro_id!r} not found after ConditionalCheckFailed — retryable"
            )
        if existing_ledger.get("state") == "written":
            _log(event="already_written", ro_id=ro_id, vin_masked=_mask_vin(vin))
            return
        # state == "claimed" → resume with stored key
        vehicle_id = existing_ledger["vehicleId"]
        service_date = existing_ledger["serviceDate"]

    # ── 6. Render and write history row ──────────────────────────────────────
    dealer_resp = tables.rooftops.get_item(Key={"dealer_id": dealer_id})
    dealer_name: str = (dealer_resp.get("Item") or {}).get("name", "")

    rendered = render(ro, dealer_name)
    # The row's key is the ledger's (vehicle_id, service_date): on a resume from a later event
    # (e.g. Closed after a crashed Delivered run) the row lands where the claim said it would.
    row = history_row(
        vehicle_id=vehicle_id,
        changed_at=service_date,
        vin=vin,
        ro_id=ro_id,
        dealer_id=dealer_id,
        ro_status=str(ro.get("status") or to_status),
        rendered=rendered,
        written_at=_now_iso(),
    )

    try:
        tables.service_history.put_item(
            Item=row,
            ConditionExpression="attribute_not_exists(vehicleId)",
        )
    except ClientError as exc:
        if not _is_conditional_check_failed(exc):
            raise
        # Row already exists at this (vehicleId, serviceDate) — check idempotency
        existing_row_resp = tables.service_history.get_item(
            Key={"vehicleId": vehicle_id, "serviceDate": service_date},
            ConsistentRead=True,
        )
        existing_row = existing_row_resp.get("Item") or {}
        if existing_row.get("serviceId") != ro_id:
            raise RuntimeError(
                f"service_history key collision: existing serviceId="
                f"{existing_row.get('serviceId')!r} vs ro_id={ro_id!r}"
            ) from exc

    # ── 7. Update ledger to written ──────────────────────────────────────────
    tables.ledger.update_item(
        Key={"ro_id": ro_id},
        UpdateExpression="SET #s = :written, writtenAt = :written_at",
        ExpressionAttributeNames={"#s": "state"},
        ExpressionAttributeValues={":written": "written", ":written_at": _now_iso()},
        ConditionExpression="attribute_exists(ro_id)",
    )

    _log(event="written", ro_id=ro_id, vin_masked=_mask_vin(vin), outcome="ok")
