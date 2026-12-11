# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Consent writer and reader for CS data products.

Spec: `.kiro/specs/2026-11-09-cs-data-products/interfaces.md` § `_lib/consent.py`

Writes go through TransactWriteItems with the low-level client and TypeSerializer
(precedent: services/fleet_intelligence/moves.py).  No function reads the clock or
env except consent_table_name().
"""
from __future__ import annotations

import calendar
import os
import re
from datetime import datetime, timedelta
from typing import Sequence

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from _lib.entitlement import ConsentState

_SER = TypeSerializer()
_DES = TypeDeserializer()

# ---------------------------------------------------------------------------
# Public constants
# ---------------------------------------------------------------------------

PURPOSES = (
    "fleet_operations",
    "insurance",
    "energy_and_charging",
    "service_and_repair",
    "mapping",
)
CHANNELS = ("companion_app", "fleet_agreement", "dealer", "call_center")
# ("days"|"months", amount) — "gdpr months 1" = same calendar day next month, clamped.
DSR_DUE: dict[str, tuple[str, int]] = {"ccpa": ("days", 45), "gdpr": ("months", 1)}

_CONSENT_STATES = ("granted", "revoked")
_DSR_REQUEST_TYPES = ("access", "deletion", "opt_out_of_sharing")
_DSR_STATES = ("received", "in_progress", "completed", "rejected")

_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_NV_RE = re.compile(r"^v\d+(\.\d+){0,2}$")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class ConsentConflict(Exception):
    """A concurrent change cancelled the transaction; caller should return 409."""


class InvalidConsentInput(ValueError):
    """A field fails enumeration, ID-pattern, or notice-version validation."""


# ---------------------------------------------------------------------------
# Serialisation / deserialisation helpers
# ---------------------------------------------------------------------------


def _s(val):
    return _SER.serialize(val)


def _d(val):
    return _DES.deserialize(val)


def _ser_item(d: dict) -> dict:
    """Serialise a plain-Python item dict to DynamoDB typed form, dropping None values."""
    return {k: _s(v) for k, v in d.items() if v is not None}


def _des_item(item: dict) -> dict:
    """Deserialise a DynamoDB typed item dict to plain Python."""
    return {k: _d(v) for k, v in item.items()}


def _ts(dt: datetime) -> str:
    """ISO-8601 with milliseconds, UTC, Z suffix."""
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_dt(s: str) -> datetime:
    """Parse stored ISO-8601 Z-suffix string to an aware datetime."""
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _check_id(value: str, name: str) -> None:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise InvalidConsentInput(f"invalid {name}: {value!r}")


def _validate_subject_key(subject_key: str) -> str:
    """Validate and return subject_type ('owner' or 'fleet_customer')."""
    if not isinstance(subject_key, str):
        raise InvalidConsentInput(f"subject_key must be a string, got {type(subject_key)}")
    if subject_key.startswith("owner#"):
        _check_id(subject_key[len("owner#"):], "owner_id in subject_key")
        return "owner"
    if subject_key.startswith("fleet#"):
        _check_id(subject_key[len("fleet#"):], "fleet_id in subject_key")
        return "fleet_customer"
    raise InvalidConsentInput(
        f"subject_key must start with 'owner#' or 'fleet#': {subject_key!r}"
    )


# ---------------------------------------------------------------------------
# Table-name helper
# ---------------------------------------------------------------------------


def consent_table_name() -> str:
    v = os.environ.get("CONSENT_TABLE_NAME", "")
    if not v:
        raise RuntimeError("CONSENT_TABLE_NAME environment variable is not set")
    return v


# ---------------------------------------------------------------------------
# Subject resolver (D5)
# ---------------------------------------------------------------------------


def resolve_subject(
    *, vin, fleet_id: str | None, registry_owner_id: str | None
) -> str | None:
    """Registry owner wins → owner#<id>; else fleet#<fleetId>; else None."""
    if registry_owner_id is not None:
        return f"owner#{registry_owner_id}"
    if fleet_id is not None:
        return f"fleet#{fleet_id}"
    return None


# ---------------------------------------------------------------------------
# BatchGetItem helper (100-key chunks + UnprocessedKeys loop)
# ---------------------------------------------------------------------------


def _batch_get_items(client, table_name: str, keys: list[dict]) -> list[dict]:
    """BatchGetItem with 100-key chunking and UnprocessedKeys loop."""
    if not keys:
        return []
    results: list[dict] = []
    chunk = 100
    for i in range(0, len(keys), chunk):
        remaining: dict = {table_name: {"Keys": keys[i : i + chunk]}}
        while remaining:
            resp = client.batch_get_item(RequestItems=remaining)
            for raw in resp.get("Responses", {}).get(table_name, []):
                results.append(_des_item(raw))
            remaining = resp.get("UnprocessedKeys") or {}
    return results


# ---------------------------------------------------------------------------
# Owner registry
# ---------------------------------------------------------------------------


def load_registry(*, client, table_name: str, vins: Sequence[str]) -> dict[str, str]:
    """BatchGetItem VIN → owner_id from the owner registry."""
    keys = [{"pk": {"S": f"vin#{v}"}, "sk": {"S": "subject"}} for v in vins]
    items = _batch_get_items(client, table_name, keys)
    return {item["pk"][len("vin#"):]: item["owner_id"] for item in items}


def register_owner(
    *,
    client,
    table_name: str,
    vin: str,
    owner_id: str,
    actor: str,
    now: datetime,
    request_id: str,
) -> None:
    """Write the owner-registry entry + audit item in one transaction.

    No-op (no write, no audit) when the VIN is already registered to the same owner.
    The audit item carries `vin` and `previous_owner_id` (absent when no prior registration).
    """
    _check_id(vin, "vin")
    _check_id(owner_id, "owner_id")
    _check_id(actor, "actor")
    _check_id(request_id, "request_id")

    # Read current registry entry to detect same-owner no-op and capture previous owner.
    resp = client.get_item(
        TableName=table_name,
        Key={"pk": {"S": f"vin#{vin}"}, "sk": {"S": "subject"}},
        ConsistentRead=True,
    )
    current = _des_item(resp["Item"]) if "Item" in resp else None

    # No-op: same owner already registered — no write, no audit.
    if current is not None and current.get("owner_id") == owner_id:
        return

    previous_owner_id: str | None = current.get("owner_id") if current is not None else None

    ts = _ts(now)
    date = now.strftime("%Y-%m-%d")

    # Key set — registry item (exact)
    registry_item: dict = {
        "pk": f"vin#{vin}",
        "sk": "subject",
        "owner_id": owner_id,
        "registered_at": ts,
    }
    # Key set — audit item; includes vin and previous_owner_id (omitted when None)
    audit_item: dict = {
        "pk": f"audit#{date}",
        "sk": f"{ts}#{request_id}#0",
        "action": "register_owner",
        "actor": actor,
        "vin": vin,
        "subject_key": f"owner#{owner_id}",
        "previous_owner_id": previous_owner_id,
        "request_id": request_id,
        "at": ts,
    }

    client.transact_write_items(
        TransactItems=[
            {"Put": {"TableName": table_name, "Item": _ser_item(registry_item)}},
            {"Put": {"TableName": table_name, "Item": _ser_item(audit_item)}},
        ]
    )


# ---------------------------------------------------------------------------
# Consent record
# ---------------------------------------------------------------------------


def record_consent(
    *,
    client,
    table_name: str,
    subject_key: str,
    purpose: str,
    state: str,
    explicit: bool,
    notice_version: str,
    channel: str,
    actor: str,
    now: datetime,
    request_id: str,
    effective_at: datetime | None = None,
) -> bool:
    """Write/update current consent + history + audit in one transaction.

    Returns False (unchanged) when the write would be a no-op.
    Raises InvalidConsentInput before any I/O if any field is invalid.
    Raises ConsentConflict when a concurrent change cancels the transaction.

    effective_at (optional, must be aware and ≤ now):
      When given, the grant's stored granted_at (or revoke's revoked_at) and the
      history item's `at` use effective_at; the audit item's `at` always uses now.
    """
    # --- Validate everything before touching the table ---
    if purpose not in PURPOSES:
        raise InvalidConsentInput(f"invalid purpose: {purpose!r}")
    if channel not in CHANNELS:
        raise InvalidConsentInput(f"invalid channel: {channel!r}")
    if state not in _CONSENT_STATES:
        raise InvalidConsentInput(f"invalid state: {state!r}")
    if not isinstance(notice_version, str) or not _NV_RE.match(notice_version):
        raise InvalidConsentInput(f"invalid notice_version: {notice_version!r}")
    subject_type = _validate_subject_key(subject_key)
    _check_id(actor, "actor")
    _check_id(request_id, "request_id")

    if effective_at is not None:
        if effective_at.tzinfo is None:
            raise InvalidConsentInput("effective_at must be timezone-aware (no tzinfo)")
        if effective_at > now:
            raise InvalidConsentInput(
                f"effective_at {effective_at!r} must not be after now {now!r}"
            )

    ts = _ts(now)
    date = now.strftime("%Y-%m-%d")
    effective_ts = _ts(effective_at) if effective_at is not None else ts
    pk = f"subject#{subject_key}"
    sk = f"purpose#{purpose}"

    # --- Read current item (ConsistentRead) ---
    resp = client.get_item(
        TableName=table_name,
        Key={"pk": {"S": pk}, "sk": {"S": sk}},
        ConsistentRead=True,
    )
    current: dict | None = _des_item(resp["Item"]) if "Item" in resp else None

    # --- Unchanged check ---
    if state == "granted":
        if (
            current is not None
            and current.get("state") == "granted"
            and current.get("explicit") == explicit
            and current.get("notice_version") == notice_version
        ):
            return False
    else:  # state == "revoked"
        if current is None or current.get("state") == "revoked":
            return False

    # --- Build before/after audit state snapshots ---
    if current is None:
        before_state: dict = {"state": "none"}
    else:
        before_state = {
            "state": current.get("state"),
            "explicit": current.get("explicit"),
            "notice_version": current.get("notice_version"),
        }

    if state == "granted":
        after_state: dict = {
            "state": "granted",
            "explicit": explicit,
            "notice_version": notice_version,
        }
    else:  # state == "revoked"
        after_state = {
            "state": "revoked",
            "explicit": current.get("explicit"),  # type: ignore[union-attr]
            "notice_version": current.get("notice_version"),  # type: ignore[union-attr]
        }

    # --- Build the current-consent item for the write ---
    event = "granted" if state == "granted" else "revoked"

    if state == "granted":
        # Key set — current item (exact, no revoked_at)
        current_item: dict = {
            "pk": pk,
            "sk": sk,
            "subject_key": subject_key,
            "subject_type": subject_type,
            "purpose": purpose,
            "state": "granted",
            "explicit": explicit,
            "notice_version": notice_version,
            "channel": channel,
            "granted_at": effective_ts,
            "updated_at": ts,
        }
    else:
        # Key set — current item (exact, includes revoked_at)
        current_item = {
            "pk": pk,
            "sk": sk,
            "subject_key": subject_key,
            "subject_type": subject_type,
            "purpose": purpose,
            "state": "revoked",
            "explicit": current.get("explicit"),  # type: ignore[union-attr]
            "notice_version": current.get("notice_version"),  # type: ignore[union-attr]
            "channel": current.get("channel"),  # type: ignore[union-attr]
            "granted_at": current.get("granted_at"),  # type: ignore[union-attr]
            "revoked_at": effective_ts,
            "updated_at": ts,
        }

    # Key set — history item (exact); `at` uses effective_ts so D2 collection-time works
    history_item: dict = {
        "pk": pk,
        "sk": f"hist#{purpose}#{effective_ts}#{request_id}",
        "event": event,
        "channel": channel,
        "notice_version": notice_version,
        "explicit": explicit,
        "actor": actor,
        "at": effective_ts,
    }
    # Key set — audit item (exact); `at` always uses real now; carries before/after
    audit_item: dict = {
        "pk": f"audit#{date}",
        "sk": f"{ts}#{request_id}#0",
        "action": event,
        "actor": actor,
        "subject_key": subject_key,
        "purpose": purpose,
        "request_id": request_id,
        "at": ts,
        "before": before_state,
        "after": after_state,
    }

    # --- Condition on the current item to guard against races ---
    if current is None:
        condition = "attribute_not_exists(pk)"
        put_kwargs: dict = {}
    else:
        condition = "#s = :s"
        put_kwargs = {
            "ExpressionAttributeNames": {"#s": "state"},
            "ExpressionAttributeValues": {":s": {"S": current["state"]}},
        }

    put_item: dict = {
        "TableName": table_name,
        "Item": _ser_item(current_item),
        "ConditionExpression": condition,
        **put_kwargs,
    }

    try:
        client.transact_write_items(
            TransactItems=[
                {"Put": put_item},
                {"Put": {"TableName": table_name, "Item": _ser_item(history_item)}},
                {"Put": {"TableName": table_name, "Item": _ser_item(audit_item)}},
            ]
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code == "TransactionCanceledException":
            raise ConsentConflict("concurrent consent change") from exc
        raise

    return True


# ---------------------------------------------------------------------------
# Load consents (BatchGetItem)
# ---------------------------------------------------------------------------


def load_consents(
    *, client, table_name: str, subject_keys: Sequence[str], purpose: str
) -> dict[str, ConsentState]:
    """BatchGetItem → ConsentState per subject_key; aware datetimes."""
    keys = [
        {"pk": {"S": f"subject#{k}"}, "sk": {"S": f"purpose#{purpose}"}}
        for k in subject_keys
    ]
    items = _batch_get_items(client, table_name, keys)

    result: dict[str, ConsentState] = {}
    for item in items:
        sk_raw = item["subject_key"]
        result[sk_raw] = ConsentState(
            subject_key=sk_raw,
            purpose=item["purpose"],
            state=item["state"],
            explicit=item["explicit"],
            granted_at=_parse_dt(item["granted_at"]),
            revoked_at=_parse_dt(item["revoked_at"]) if item.get("revoked_at") else None,
        )
    return result


# ---------------------------------------------------------------------------
# Consent history
# ---------------------------------------------------------------------------


def consent_history(
    *, client, table_name: str, subject_key: str, purpose: str | None = None
) -> list[dict]:
    """Query history items; filter to one purpose when given."""
    prefix = f"hist#{purpose}#" if purpose else "hist#"
    resp = client.query(
        TableName=table_name,
        KeyConditionExpression="pk = :pk AND begins_with(sk, :prefix)",
        ExpressionAttributeValues={
            ":pk": {"S": f"subject#{subject_key}"},
            ":prefix": {"S": prefix},
        },
    )
    return [_des_item(raw) for raw in resp.get("Items", [])]


# ---------------------------------------------------------------------------
# DSR
# ---------------------------------------------------------------------------


def due_date(regime: str, received_at: datetime) -> datetime:
    """Return the statutory deadline for a DSR regime.

    CCPA: +45 calendar days.
    GDPR: same day next calendar month, clamped to month end
          (e.g. Jan 31 → Feb 28 in a non-leap year).
    """
    entry = DSR_DUE.get(regime)
    if entry is None:
        raise InvalidConsentInput(f"unknown regime: {regime!r}")
    unit, amount = entry
    if unit == "days":
        return received_at + timedelta(days=amount)
    if unit == "months":
        total = received_at.month - 1 + amount
        year = received_at.year + total // 12
        month = total % 12 + 1
        max_day = calendar.monthrange(year, month)[1]
        day = min(received_at.day, max_day)
        return received_at.replace(year=year, month=month, day=day)
    raise InvalidConsentInput(f"unknown DSR_DUE unit: {unit!r}")  # pragma: no cover


def create_dsr(
    *,
    client,
    table_name: str,
    request_type: str,
    regime: str,
    subject_key: str,
    received_at: datetime,
    state: str,
    actor: str,
    now: datetime,
    request_id: str,
) -> dict:
    """Create a DSR record + audit item in one transaction; return the item as a plain dict."""
    if request_type not in _DSR_REQUEST_TYPES:
        raise InvalidConsentInput(f"invalid request_type: {request_type!r}")
    if regime not in DSR_DUE:
        raise InvalidConsentInput(f"invalid regime: {regime!r}")
    if state not in _DSR_STATES:
        raise InvalidConsentInput(f"invalid state: {state!r}")
    _validate_subject_key(subject_key)
    _check_id(actor, "actor")
    _check_id(request_id, "request_id")

    ts = _ts(now)
    date = now.strftime("%Y-%m-%d")
    received_str = _ts(received_at)
    due_str = _ts(due_date(regime, received_at))

    # Key set — DSR item (exact)
    item: dict = {
        "pk": "dsr",
        "sk": f"{received_str}#{request_id}",
        "dsr_id": request_id,
        "request_type": request_type,
        "regime": regime,
        "subject_key": subject_key,
        "received_at": received_str,
        "due_at": due_str,
        "state": state,
        "updated_at": ts,
    }
    # Key set — audit item (exact, same transaction as DSR write)
    audit_item: dict = {
        "pk": f"audit#{date}",
        "sk": f"{ts}#{request_id}#0",
        "action": "create_dsr",
        "actor": actor,
        "subject_key": subject_key,
        "dsr_id": request_id,
        "request_id": request_id,
        "at": ts,
    }

    client.transact_write_items(
        TransactItems=[
            {"Put": {"TableName": table_name, "Item": _ser_item(item)}},
            {"Put": {"TableName": table_name, "Item": _ser_item(audit_item)}},
        ]
    )
    return item


def list_dsr(*, client, table_name: str, limit: int = 200) -> list[dict]:
    """Query all DSR records, newest received_at first."""
    resp = client.query(
        TableName=table_name,
        KeyConditionExpression="pk = :pk",
        ExpressionAttributeValues={":pk": {"S": "dsr"}},
        ScanIndexForward=False,
        Limit=limit,
    )
    return [_des_item(raw) for raw in resp.get("Items", [])]
