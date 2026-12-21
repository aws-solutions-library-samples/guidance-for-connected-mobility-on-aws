# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Template store for FWE Last Known State state templates.

Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D3-D5, Design B.

Provides:
  validate_template  – pure validation; no AWS calls.
  load_catalog       – paginated scan of the signal catalog table.
  load_manifest_signal_ids – two-hop GetItem to get the manifest's signal set.
  def_item           – build a TEMPLATE#/DEF item dict.
  assign_item        – build a TEMPLATE#/ASSIGN# item dict.
  put_template       – conditional create (attribute_not_exists).
  update_template    – conditional update (attribute_exists).
  list_templates     – paginated scan on sk = DEF.
  get_template       – GetItem on TEMPLATE#/DEF.
  list_assignments   – paginated Query on TEMPLATE# pk with begins_with ASSIGN#.
  put_assignment     – unconditional PutItem for an assignment.
  delete_assignment  – DeleteItem for an assignment.
  delete_template_and_assignments – deletes every ASSIGN# then the DEF.

All functions accept injected boto3 DynamoDB Table-like objects; nothing reads
environment variables or files.  Numbers are stored as Decimal in DynamoDB and
returned as plain ints.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

# Import only from the two approved shared modules.
from _shared.lks_items import (
    ASSIGN_SK_PREFIX,
    DEF_SK,
    F_ASSIGNED_AT,
    F_ASSIGNED_BY,
    F_AUTO_DEPLOY,
    F_BUILT_IN,
    F_CONTENT_UPDATED_AT,
    F_CREATED_AT,
    F_DEFAULT_STRATEGY,
    F_DESCRIPTION,
    F_NAME,
    F_OWNER,
    F_SIGNAL_IDS,
    F_STRATEGY,
    F_UPDATED_AT,
    F_VEHICLE_ID,
    F_VIN,
    TEMPLATE_PK_PREFIX,
    TEMPLATES_PK,
    TEMPLATES_SK,
    assign_sk,
    template_pk,
)
from _shared.state_template_ids import (
    normalize_signal_ids,
    validate_name,
    validate_strategy,
)

# ── Constants ────────────────────────────────────────────────────────────────

# Signals no state template may name yet (fail closed), with the reason. Must equal campaign_validation.HELD_SIGNALS
# and CampaignSchemeValidator.HELD_SIGNALS (test_campaign_held_signals.py pins all three; defined here because this
# module imports only the two shared modules). 4464 is OBD PID 0x9A's current: its sign isn't settled (VSS spec
# decisions "2026-12-15 13:29Z", prompt 311).
HELD_SIGNALS: dict = {
    4464: "OBD PID 0x9A traction battery current; its sign convention is not settled",
}

_DESCRIPTION_MAX_LEN = 2048
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f\x80-\x9f]")

# DynamoDB decoder-table key shapes used by load_manifest_signal_ids.
_DECODER_CURRENT_BUILD_SK = "CURRENT_BUILD"
_DECODER_MANIFEST_SK = "MANIFEST"
_DECODER_PK_TEMPLATE = "DECODER#{}#1"
_FIELD_SYNC_ID = "syncId"
_FIELD_SIGNAL_IDS = "signalIds"


# ── Result type ──────────────────────────────────────────────────────────────

@dataclass
class ValidationResult:
    """Return value of validate_template."""

    errors: list[str] = field(default_factory=list)
    undecodable_signals: list[int] = field(default_factory=list)
    normalized: dict[str, Any] = field(default_factory=dict)
    manifest_checked: bool = True


# ── Validation ───────────────────────────────────────────────────────────────

# Catalog IDs that are ``data_type: string`` only because VSS 6.1 gives them a string type with a value map
# (``deployment/config/vss/value-maps-6.1.json``: every mapped value a string; spec 2026-12-07 D2, T3.10 U3b). The car
# still sends the CMS integer, so FWE collects them and the LKS string gate lets them through. This module reads no
# files, so the set is written out; test_state_templates_store.py pins it to the file.
VALUE_MAP_STRING_IDS: frozenset[int] = frozenset({140, 271})


def validate_template(
    body: dict[str, Any],
    *,
    catalog: dict[int, Any],
    manifest_signal_ids: set[int] | None,
    settings: dict[str, Any],
    partial: bool = False,
) -> ValidationResult:
    """Validate a template body dict.

    Parameters
    ----------
    body:
        The request body dict.  Expected keys: ``name``, ``description``
        (optional), ``signalIds``, ``strategy`` (optional on partial).
    catalog:
        dict mapping signal_id (int) → catalog item with at least ``data_type``.
    manifest_signal_ids:
        Set of signal IDs present in the current decoder manifest for the fleet,
        or None when manifest checking is skipped (result.manifest_checked will
        be False).
    settings:
        The ``settings`` dict from lks.json (or equivalent); must contain
        ``maxSignalsPerTemplate``.
    partial:
        When True, skip the name check (used for PUT where name is in the path).

    Returns
    -------
    ValidationResult
        ``errors`` is non-empty on failure. ``undecodable_signals`` lists
        catalog-valid signal IDs absent from the manifest (warning only).
        ``normalized`` carries the validated, normalized fields.
    """
    result = ValidationResult()
    max_signals: int = int(settings["maxSignalsPerTemplate"])

    # ── name ─────────────────────────────────────────────────────────────────
    if not partial:
        name = body.get("name")
        if name is None:
            result.errors.append("name is required")
        else:
            err = validate_name(name)
            if err:
                result.errors.append(err)
            else:
                result.normalized["name"] = name

    # ── description (optional) ────────────────────────────────────────────────
    if "description" in body:
        desc = body["description"]
        if not isinstance(desc, str):
            result.errors.append("description must be a string")
        elif len(desc) > _DESCRIPTION_MAX_LEN:
            result.errors.append(
                f"description must be ≤{_DESCRIPTION_MAX_LEN} characters; "
                f"got {len(desc)}"
            )
        elif _CONTROL_CHAR_RE.search(desc):
            result.errors.append(
                "description must not contain control characters"
            )
        else:
            result.normalized["description"] = desc

    # ── signalIds ─────────────────────────────────────────────────────────────
    raw_ids = body.get("signalIds")
    if raw_ids is None:
        if not partial:
            result.errors.append("signalIds is required")
    else:
        if not isinstance(raw_ids, list):
            result.errors.append("signalIds must be a list")
        else:
            # normalize_signal_ids raises ValueError for invalid entries.
            try:
                normed_ids = normalize_signal_ids(raw_ids)
            except ValueError as exc:
                result.errors.append(f"signalIds invalid: {exc}")
                normed_ids = None

            if normed_ids is not None:
                if len(normed_ids) > max_signals:
                    result.errors.append(
                        f"signalIds must have at most {max_signals} entries; "
                        f"got {len(normed_ids)}"
                    )
                else:
                    # Validate each ID against the catalog.
                    unknown: list[int] = []
                    string_typed: list[int] = []
                    held: list[int] = []
                    undecodable: list[int] = []

                    for sid in normed_ids:
                        if sid in HELD_SIGNALS:
                            held.append(sid)
                            continue
                        item = catalog.get(sid)
                        if item is None:
                            unknown.append(sid)
                            continue
                        # String-typed signals are refused: FWE doesn't collect
                        # strings for LKS (spec D5). A value-map ID is string-typed
                        # in VSS but the car sends an integer: accepted.
                        # MUTANT target: exempting every string-typed ID.
                        if item.get("data_type") == "string" and sid not in VALUE_MAP_STRING_IDS:
                            string_typed.append(sid)
                            continue
                        # Catalog signals absent from the manifest are warned,
                        # not refused (spec D5).
                        if manifest_signal_ids is not None:
                            if sid not in manifest_signal_ids:
                                undecodable.append(sid)

                    if unknown:
                        result.errors.append(
                            f"signalIds not in catalog: {sorted(unknown)}"
                        )
                    for sid in held:
                        result.errors.append(
                            f"signal {sid} is on hold ({HELD_SIGNALS[sid]}): remove it from signalIds"
                        )
                    if string_typed:
                        result.errors.append(
                            f"string-typed signals are not supported by FWE LKS: "
                            f"{sorted(string_typed)}"
                        )
                    if not result.errors:
                        result.normalized["signalIds"] = normed_ids
                        result.undecodable_signals = undecodable

    # ── strategy (optional key; required on create unless partial) ───────────
    if "strategy" in body:
        err = validate_strategy(body["strategy"])
        if err:
            result.errors.append(f"strategy: {err}")
        else:
            result.normalized["strategy"] = body["strategy"]

    # ── unknown keys refused ──────────────────────────────────────────────────
    allowed = {"name", "description", "signalIds", "strategy"}
    unknown_keys = set(body.keys()) - allowed
    if unknown_keys:
        result.errors.append(
            f"unknown fields: {sorted(unknown_keys)}"
        )

    # ── manifest flag ─────────────────────────────────────────────────────────
    result.manifest_checked = manifest_signal_ids is not None

    return result


# ── Catalog loader ────────────────────────────────────────────────────────────

def load_catalog(table: Any) -> dict[int, Any]:
    """Paginated scan of the signal catalog table.

    Returns
    -------
    dict mapping int(signal_id) → catalog item (all attributes).
    """
    catalog: dict[int, Any] = {}
    kwargs: dict[str, Any] = {}
    while True:
        resp = table.scan(**kwargs)
        for item in resp.get("Items", []):
            sid = item.get("signal_id")
            if sid is not None:
                catalog[int(sid)] = item
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return catalog


# ── Manifest signal IDs loader ────────────────────────────────────────────────

def load_manifest_signal_ids(
    decoder_table: Any,
    manifest_name: str,
) -> set[int] | None:
    """Return the set of signal IDs in the named decoder manifest.

    Two-hop GetItem:
      1. pk = DECODER#{name}#1, sk = CURRENT_BUILD  → syncId
      2. pk = DECODER#{syncId}#1, sk = MANIFEST      → signalIds

    Returns None when either item is missing.
    """
    # Hop 1: resolve the current sync ID.
    resp1 = decoder_table.get_item(
        Key={
            "pk": _DECODER_PK_TEMPLATE.format(manifest_name),
            "sk": _DECODER_CURRENT_BUILD_SK,
        }
    )
    item1 = resp1.get("Item")
    if not item1:
        return None
    sync_id = item1.get(_FIELD_SYNC_ID)
    if not sync_id:
        return None

    # Hop 2: read the manifest to get signal IDs.
    resp2 = decoder_table.get_item(
        Key={
            "pk": _DECODER_PK_TEMPLATE.format(sync_id),
            "sk": _DECODER_MANIFEST_SK,
        }
    )
    item2 = resp2.get("Item")
    if not item2:
        return None
    raw_ids = item2.get(_FIELD_SIGNAL_IDS)
    if raw_ids is None:
        return None
    return {int(sid) for sid in raw_ids}


# ── Item builders ─────────────────────────────────────────────────────────────

def def_item(
    *,
    name: str,
    signal_ids: list[int],
    owner: str,
    created_at: str,
    description: str | None = None,
    built_in: bool = False,
    auto_deploy: bool = False,
    default_strategy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a TEMPLATE#{name}/DEF item dict for DynamoDB.

    Numbers are stored as Decimal so boto3 does not reject them.
    """
    item: dict[str, Any] = {
        TEMPLATES_PK: template_pk(name),
        TEMPLATES_SK: DEF_SK,
        F_NAME: name,
        F_SIGNAL_IDS: [Decimal(s) for s in signal_ids],
        F_OWNER: owner,
        F_CREATED_AT: created_at,
        F_UPDATED_AT: created_at,
        F_CONTENT_UPDATED_AT: created_at,
        F_BUILT_IN: built_in,
        F_AUTO_DEPLOY: auto_deploy,
    }
    if description is not None:
        item[F_DESCRIPTION] = description
    if default_strategy is not None:
        item[F_DEFAULT_STRATEGY] = default_strategy
    return item


def assign_item(
    *,
    name: str,
    vehicle_id: str,
    vin: str,
    strategy: dict[str, Any],
    assigned_by: str,
    assigned_at: str,
) -> dict[str, Any]:
    """Build a TEMPLATE#{name}/ASSIGN#{vehicleId} item dict for DynamoDB."""
    return {
        TEMPLATES_PK: template_pk(name),
        TEMPLATES_SK: assign_sk(vehicle_id),
        F_VEHICLE_ID: vehicle_id,
        F_VIN: vin,
        F_STRATEGY: strategy,
        F_ASSIGNED_BY: assigned_by,
        F_ASSIGNED_AT: assigned_at,
    }


# ── Conditional writes ────────────────────────────────────────────────────────

def put_template(table: Any, item: dict[str, Any]) -> None:
    """Write a new template DEF row.

    Uses ConditionExpression attribute_not_exists(pk) to refuse a duplicate.
    Raises ClientError with ConditionalCheckFailedException on conflict.

    """
    table.put_item(
        Item=item,
        ConditionExpression=Attr(TEMPLATES_PK).not_exists(),
    )


def update_template(
    table: Any,
    *,
    name: str,
    updates: dict[str, Any],
    updated_at: str,
    signal_ids_changed: bool = False,
) -> None:
    """Update an existing template DEF row.

    Uses ConditionExpression attribute_exists(pk) to refuse updates to
    templates that have been deleted.  Sets updatedAt always; sets
    contentUpdatedAt when signal_ids_changed is True.
    Raises ClientError with ConditionalCheckFailedException when missing.
    """
    update_expr_parts = ["#ua = :ua"]
    names = {"#ua": F_UPDATED_AT}
    values: dict[str, Any] = {":ua": updated_at}

    if signal_ids_changed:
        update_expr_parts.append("#cua = :cua")
        names["#cua"] = F_CONTENT_UPDATED_AT
        values[":cua"] = updated_at

    for k, v in updates.items():
        placeholder = f"#f{len(names)}"
        val_placeholder = f":v{len(values)}"
        names[placeholder] = k
        values[val_placeholder] = v
        update_expr_parts.append(f"{placeholder} = {val_placeholder}")

    table.update_item(
        Key={
            TEMPLATES_PK: template_pk(name),
            TEMPLATES_SK: DEF_SK,
        },
        UpdateExpression="SET " + ", ".join(update_expr_parts),
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
        ConditionExpression=Attr(TEMPLATES_PK).exists(),
    )


# ── Paginated reads ───────────────────────────────────────────────────────────

def list_templates(table: Any) -> list[dict[str, Any]]:
    """Paginated scan returning all DEF items, with Decimal → int conversion."""
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {
        "FilterExpression": Attr(TEMPLATES_SK).eq(DEF_SK),
    }
    while True:
        resp = table.scan(**kwargs)
        for item in resp.get("Items", []):
            items.append(_decimals_to_ints(item))
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return items


def get_template(table: Any, name: str) -> dict[str, Any] | None:
    """GetItem for a template DEF. Returns None when not found."""
    resp = table.get_item(
        Key={
            TEMPLATES_PK: template_pk(name),
            TEMPLATES_SK: DEF_SK,
        }
    )
    item = resp.get("Item")
    if not item:
        return None
    return _decimals_to_ints(item)


def list_assignments(table: Any, name: str) -> list[dict[str, Any]]:
    """Paginated Query on the template's pk for all ASSIGN# items.

    """
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": (
            Key(TEMPLATES_PK).eq(template_pk(name))
            & Key(TEMPLATES_SK).begins_with(ASSIGN_SK_PREFIX)
        ),
    }
    while True:
        resp = table.query(**kwargs)
        for item in resp.get("Items", []):
            items.append(_decimals_to_ints(item))
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return items


def put_assignment(table: Any, item: dict[str, Any]) -> None:
    """Write (or overwrite) an assignment row."""
    table.put_item(Item=item)


def delete_assignment(table: Any, name: str, vehicle_id: str) -> None:
    """Delete a single assignment row."""
    table.delete_item(
        Key={
            TEMPLATES_PK: template_pk(name),
            TEMPLATES_SK: assign_sk(vehicle_id),
        }
    )


def delete_template_and_assignments(table: Any, name: str) -> None:
    """Delete every ASSIGN# item then the DEF item for a template."""
    assignments = list_assignments(table, name)
    for a in assignments:
        delete_assignment(table, name, a[F_VEHICLE_ID])
    table.delete_item(
        Key={
            TEMPLATES_PK: template_pk(name),
            TEMPLATES_SK: DEF_SK,
        }
    )


# ── Internal helpers ──────────────────────────────────────────────────────────

def _decimals_to_ints(value: Any) -> Any:
    """Return a copy of value with every Decimal (at any depth) replaced by int, or float when fractional.

    Strategy maps nest numbers (``{"periodic": {"periodMs": Decimal(5000)}}``), so the conversion is recursive.
    """
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _decimals_to_ints(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decimals_to_ints(v) for v in value]
    return value
