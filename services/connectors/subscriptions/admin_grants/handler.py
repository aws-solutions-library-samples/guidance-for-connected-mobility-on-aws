# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Admin grants Lambda: list, grant and revoke data-product access.

Spec `2026-11-09-cs-data-products`, D8 (audit), D10 (confirm/expected_count),
D12 (OEM-view projections — no fleetId / fleet name / driver / subscriber credentials).

Routes (dispatch on httpMethod + resource):
    GET  /admin/grants?product=&fleet_ref=&state=&cursor=
    POST /admin/grants
    POST /admin/grants/revoke

Authorization: Cognito group `connected-services` only.

## State vocabulary (GET rows)

VIN grants:
  enrolled  — active grant, VIN is in at least one active subscription's scope
  unclaimed — active grant, VIN not in any active subscription's scope
  revoked   — grant.state == "revoked"
  expired   — grant.expires_at is in the past

Fleet grants:
  granted   — active grant
  revoked   — grant.state == "revoked"
  expired   — grant.expires_at is in the past

## D12 — OEM-view allowlist

Every row carries exactly: grant_ref, target_type, vin, fleet_ref, fleet_type,
vehicle_count, product_id, state, held_by [{subscription_id, subscriber_label}],
granted_at, expires_at, revoked_at, consent_state.
Nothing else: no operator identity (`granted_by` stays on the stored row and the audit
items). fleet_ref is the obfuscated `flt_<sha256[:10]>` form; raw fleetId
never leaves this Lambda.

## Env vars

    DATA_GRANTS_TABLE_NAME
    CONSENT_TABLE_NAME
    VEHICLES_TABLE_NAME
    FLEETS_TABLE_NAME
    SUBSCRIPTION_PLANE_TABLE_NAME
    SUBSCRIBER_PROFILES_TABLE_NAME
    DEPLOYMENT_STAGE, AWS_DEFAULT_REGION
"""
from __future__ import annotations

import binascii
import hashlib
import json
import logging
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from typing import Optional, Sequence

import boto3
from boto3.dynamodb.types import TypeDeserializer

try:
    from _lib import catalog as _catalog
    from _lib import consent as _consent_mod
    from _lib import profiles as _profiles_mod
    from _lib.grants import (
        CountMismatch,
        GrantConflict,
        grant as _lib_grant,
        list_grants as _list_grants_lib,
        load_grants as _load_grants_direct,
        revoke as _lib_revoke,
    )
    from _lib.gate import GateTables, load_vehicle_facts as _load_vehicle_facts_gate
    from _lib.entitlement import (
        VehicleFacts, GrantRow, evaluate_vin,
        SENSITIVE_CATEGORIES,
    )
    from _lib.cors import cors_headers as _cors_headers
    from _lib.cs_portal_client import WRONG_CLIENT, cs_portal_client_id, is_cs_portal_token
except ModuleNotFoundError:
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
    from _lib import catalog as _catalog  # noqa: F811
    from _lib import consent as _consent_mod  # noqa: F811
    from _lib import profiles as _profiles_mod  # noqa: F811
    from _lib.grants import (  # noqa: F811
        CountMismatch,
        GrantConflict,
        grant as _lib_grant,
        list_grants as _list_grants_lib,
        load_grants as _load_grants_direct,
        revoke as _lib_revoke,
    )
    from _lib.gate import GateTables, load_vehicle_facts as _load_vehicle_facts_gate  # noqa: F811
    from _lib.entitlement import (  # noqa: F811
        VehicleFacts, GrantRow, evaluate_vin,
        SENSITIVE_CATEGORIES,
    )
    from _lib.cors import cors_headers as _cors_headers  # noqa: F811
    from _lib.cs_portal_client import WRONG_CLIENT, cs_portal_client_id, is_cs_portal_token  # noqa: F811

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

_STAGE = os.environ.get("DEPLOYMENT_STAGE", "staging")
_OPERATOR_GROUP = "connected-services"
_MAX_VINS = 500
_VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")

_des = TypeDeserializer()
_ddb_client: Optional[object] = None


# ---------------------------------------------------------------------------
# Infrastructure helpers
# ---------------------------------------------------------------------------


def _get_client():
    global _ddb_client
    if _ddb_client is None:
        _ddb_client = boto3.client(
            "dynamodb",
            region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
        )
    return _ddb_client


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is unset — refusing to guess a table name")
    return value


def _api_response(status_code: int, body: dict) -> dict:
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            **_cors_headers(),
        },
        "body": json.dumps(body),
    }


def _parse_dt_str(s: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 string from DDB into a timezone-aware datetime."""
    if not s:
        return None
    try:
        normalized = s[:-1] + "+00:00" if s.endswith("Z") else s
        return datetime.fromisoformat(normalized)
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Auth helpers  (mirrors admin_mark_available/handler.py exactly)
# ---------------------------------------------------------------------------


def _claims(event: dict) -> dict:
    return (
        (event.get("requestContext") or {}).get("authorizer", {}).get("claims", {})
    ) or {}


def _parse_groups(claims: dict) -> list:
    groups_raw = claims.get("cognito:groups", "")
    if isinstance(groups_raw, list):
        return [str(g).strip() for g in groups_raw if str(g).strip()]
    groups_str = str(groups_raw).strip()
    if groups_str.startswith("[") and groups_str.endswith("]"):
        groups_str = groups_str[1:-1]
    return [g.strip() for g in groups_str.split(",") if g.strip()] if groups_str else []


class _Unauthorized(Exception):
    """Caller is not in the operator group (D6 fail-closed; no fallback)."""


def _require_operator(event: dict) -> str:
    """Enforce group membership; return actor identity (email > sub)."""
    claims = _claims(event)
    groups = _parse_groups(claims)
    if _OPERATOR_GROUP not in groups:
        raise _Unauthorized(f"'{_OPERATOR_GROUP}' group required")
    if not is_cs_portal_token(claims, cs_portal_client_id()):
        raise _Unauthorized(f"{WRONG_CLIENT}: '{_OPERATOR_GROUP}' needs a CS portal ID token")
    actor = (
        str(claims.get("email", "") or "").strip()
        or str(claims.get("sub", "") or "").strip()
    )
    if not actor:
        raise _Unauthorized("token carries no identity claim")
    return actor


# ---------------------------------------------------------------------------
# Fleet-ref helpers (D12 — obfuscate fleetId for OEM view)
# ---------------------------------------------------------------------------


def _fleet_ref(fleet_id: str) -> str:
    """OEM-view fleet reference: `flt_` + first 10 hex chars of sha256(fleetId)."""
    return "flt_" + hashlib.sha256(fleet_id.encode()).hexdigest()[:10]


def _load_all_fleets(client, table_name: str) -> dict:
    """Scan fleets table (4 rows); returns {fleetId: item_dict}."""
    resp = client.scan(TableName=table_name)
    result: dict = {}
    for raw in resp.get("Items", []):
        item = {k: _des.deserialize(v) for k, v in raw.items()}
        fid = item.get("fleetId")
        if fid:
            result[fid] = item
    return result


def _resolve_fleet_ref(fleet_ref: str, fleets: dict) -> Optional[str]:
    """Return the fleetId whose computed fleet_ref matches, or None."""
    for fid in fleets:
        if _fleet_ref(fid) == fleet_ref:
            return fid
    return None


# ---------------------------------------------------------------------------
# Vehicle / fleet membership helpers
# ---------------------------------------------------------------------------


def _scan_fleet_member_ids(client, vehicles_table: str, fleet_id: str) -> dict:
    """Scan vehicles table for fleet_id members; returns {VIN: vehicleId}.

    Follows all pages (LastEvaluatedKey) so fleets with 3,000+ members are
    fully enumerated, not silently truncated.
    """
    result: dict = {}
    kwargs: dict = {
        "TableName": vehicles_table,
        "FilterExpression": "fleetId = :fid",
        "ExpressionAttributeValues": {":fid": {"S": fleet_id}},
        "ProjectionExpression": "vin, vehicleId",
    }
    last_key = None
    while True:
        if last_key:
            kwargs["ExclusiveStartKey"] = last_key
        resp = client.scan(**kwargs)
        for raw in resp.get("Items", []):
            item = {k: _des.deserialize(v) for k, v in raw.items()}
            vin = item.get("vin")
            vid = item.get("vehicleId")
            if vin and vid:
                result[vin] = vid
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
    return result


def _resolve_vins_to_vehicle_ids(client, vehicles_table: str, vins: list) -> dict:
    """Query vin-index GSI for each VIN; returns {VIN: vehicleId} for found VINs."""
    result: dict = {}
    for vin in vins:
        resp = client.query(
            TableName=vehicles_table,
            IndexName="vin-index",
            KeyConditionExpression="vin = :v",
            ExpressionAttributeValues={":v": {"S": vin}},
            Limit=1,
        )
        items = resp.get("Items", [])
        if items:
            vid_raw = items[0].get("vehicleId")
            if vid_raw:
                vid = _des.deserialize(vid_raw)
                if isinstance(vid, str):
                    result[vin] = vid
    return result


def _load_vehicle_facts_for_vins(
    client, vehicles_table: str, consent_table: str, vins: list
) -> dict:
    """Load VehicleFacts for a list of VINs; returns {VIN: VehicleFacts}.

    Uses gate.load_vehicle_facts (the same path as the pull route) so
    subject resolution is identical throughout the system.
    """
    resolved = _resolve_vins_to_vehicle_ids(client, vehicles_table, vins)
    if not resolved:
        return {}
    tables = GateTables(vehicles=vehicles_table, grants="", consent=consent_table)
    return _load_vehicle_facts_gate(client=client, tables=tables, resolved=resolved)


# ---------------------------------------------------------------------------
# Subscription and profile helpers
# ---------------------------------------------------------------------------


def _load_subscriptions_for_product(client, table_name: str, product_id: str) -> list:
    """Scan subscription plane table for active subscriptions of product_id.

    Follows all pages. Returns plain-Python dicts.
    """
    result: list = []
    kwargs: dict = {
        "TableName": table_name,
        "FilterExpression": "product_id = :pid AND #st = :active",
        "ExpressionAttributeNames": {"#st": "state"},
        "ExpressionAttributeValues": {
            ":pid": {"S": product_id},
            ":active": {"S": "active"},
        },
    }
    last_key = None
    while True:
        if last_key:
            kwargs["ExclusiveStartKey"] = last_key
        resp = client.scan(**kwargs)
        for raw in resp.get("Items", []):
            result.append({k: _des.deserialize(v) for k, v in raw.items()})
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
    return result


# ---------------------------------------------------------------------------
# Effect computation — full entitlement rule (Warning 1 fix)
# ---------------------------------------------------------------------------


def _compute_effect_from_rule(
    *,
    client,
    grants_table: str,
    vehicles_table: str,
    consent_table: str,
    subs_table: str,
    product: dict,
    restrictions: dict,
    target_vins: set,
    fleet_id: Optional[str],
    planned_rows: Sequence[GrantRow],
    now: datetime,
) -> dict:
    """Return {enrolled_vins_changed, subscriptions} using the full entitlement rule.

    For each target VIN enrolled in an active subscription of the product,
    computes evaluate_vin(...).decide(now, conforms=True) on the current
    grant rows and again with ``planned_rows`` (the rows the library call
    writes, from its dry run) in place of the current rows for the same
    targets (same vehicle facts, consent, catalog restrictions, and that
    subscription row). A target the library leaves unchanged keeps its
    current row, so ``effect`` reports only what the write changes (review c3
    W1). A VIN is in enrolled_vins_changed iff the deliver flag differs.

    Must be called BEFORE the write so both preview and confirm return the
    same effect.
    """
    product_id = product["product_id"]
    purpose = product.get("purpose") or ""

    subs = _load_subscriptions_for_product(client, subs_table, product_id)
    enrolled: dict = {}  # VIN → [sub, ...]
    for sub in subs:
        scope = sub.get("vehicle_scope") or set()
        scope_set = set(scope) if not isinstance(scope, set) else scope
        for vin in target_vins & scope_set:
            enrolled.setdefault(vin, []).append(sub)

    if not enrolled or not planned_rows:
        return {"enrolled_vins_changed": [], "subscriptions": []}

    enrolled_vin_list = list(enrolled.keys())

    # Resolve VehicleFacts for ownership and fleet-id lookup
    resolved = _resolve_vins_to_vehicle_ids(client, vehicles_table, enrolled_vin_list)
    tables = GateTables(vehicles=vehicles_table, grants="", consent=consent_table)
    facts = _load_vehicle_facts_gate(client=client, tables=tables, resolved=resolved)

    # Load consents for enrolled VINs' subject keys
    subject_keys = {v.subject_key for v in facts.values() if v.subject_key}
    consents: dict = {}
    if subject_keys and purpose:
        consents = _consent_mod.load_consents(
            client=client,
            table_name=consent_table,
            subject_keys=list(subject_keys),
            purpose=purpose,
        )

    # Fleet IDs needed for grant loading
    fleet_ids_to_load: list = list({v.fleet_id for v in facts.values() if v.fleet_id})
    if fleet_id and fleet_id not in fleet_ids_to_load:
        fleet_ids_to_load.append(fleet_id)

    current_grants = _load_grants_direct(
        client=client,
        table_name=grants_table,
        product_id=product_id,
        vins=enrolled_vin_list,
        fleet_ids=fleet_ids_to_load,
    )

    # The "after" rows: what the write leaves, built from the library's plan.
    planned_targets = {g.target for g in planned_rows}
    after_grants: list = [
        g for g in current_grants if g.target not in planned_targets
    ] + list(planned_rows)

    changed_vins: set = set()
    changed_sub_ids: set = set()

    for vin, vin_subs in enrolled.items():
        vehicle = facts.get(vin)
        consent = (
            consents.get(vehicle.subject_key)
            if vehicle and vehicle.subject_key
            else None
        )
        # Evaluate before and after for each subscription the VIN is in
        for sub in vin_subs:
            before_delivers = evaluate_vin(
                product=product,
                subscription=sub,
                vin=vin,
                vehicle=vehicle,
                grants=current_grants,
                consent=consent,
                restrictions=restrictions,
                now=now,
            ).decide(now, conforms=True).deliver
            after_delivers = evaluate_vin(
                product=product,
                subscription=sub,
                vin=vin,
                vehicle=vehicle,
                grants=after_grants,
                consent=consent,
                restrictions=restrictions,
                now=now,
            ).decide(now, conforms=True).deliver
            if before_delivers != after_delivers:
                changed_vins.add(vin)
                changed_sub_ids.add(sub["subscription_id"])

    return {
        "enrolled_vins_changed": sorted(changed_vins),
        "subscriptions": sorted(changed_sub_ids),
    }


# ---------------------------------------------------------------------------
# Audit log (D8 — JSON log line alongside TransactWriteItems)
# ---------------------------------------------------------------------------


def _audit(*, actor: str, action: str, product_id: str, **extra) -> None:
    logger.info(
        "subscription audit",
        extra={
            "action": action,
            "actor": actor,
            "product_id": product_id,
            "stage": _STAGE,
            **extra,
        },
    )


# ---------------------------------------------------------------------------
# GET /admin/grants
# ---------------------------------------------------------------------------


def _handle_list(event: dict) -> dict:
    try:
        actor = _require_operator(event)
    except _Unauthorized as exc:
        logger.warning("admin_grants list denied: %s", exc)
        return _api_response(403, {"error": "Forbidden"})

    try:
        return _handle_list_inner(event, actor)
    except (ValueError, binascii.Error, json.JSONDecodeError) as exc:
        logger.warning("admin_grants list bad request: %s", exc)
        return _api_response(400, {"error": "invalid cursor"})
    except Exception:
        logger.exception("unexpected error in admin_grants list")
        return _api_response(500, {"error": "internal"})


def _handle_list_inner(event: dict, actor: str) -> dict:
    params = event.get("queryStringParameters") or {}
    product_id = (params.get("product") or "").strip()
    fleet_ref_filter = (params.get("fleet_ref") or "").strip()
    state_filter = (params.get("state") or "").strip()
    cursor = (params.get("cursor") or "").strip() or None

    if not product_id:
        return _api_response(400, {"error": "product query parameter is required"})

    try:
        catalog_doc = _catalog.load_catalog()
    except Exception:
        logger.exception("catalog load failed in _handle_list")
        return _api_response(500, {"error": "catalog unavailable"})

    products_by_id = {p["product_id"]: p for p in catalog_doc.get("products", [])}
    if product_id not in products_by_id:
        return _api_response(404, {"error": f"product '{product_id}' not found"})
    product = products_by_id[product_id]
    purpose = product.get("purpose") or ""

    now = datetime.now(timezone.utc)

    client = _get_client()
    grants_table = _required_env("DATA_GRANTS_TABLE_NAME")
    vehicles_table = _required_env("VEHICLES_TABLE_NAME")
    consent_table = _required_env("CONSENT_TABLE_NAME")
    fleets_table = _required_env("FLEETS_TABLE_NAME")
    subs_table = _required_env("SUBSCRIPTION_PLANE_TABLE_NAME")
    profiles_table = _required_env("SUBSCRIBER_PROFILES_TABLE_NAME")

    # --- Raw grant rows from product-index GSI ---
    items, next_cursor = _list_grants_lib(
        client=client,
        table_name=grants_table,
        product_id=product_id,
        limit=100,
        cursor=cursor,
    )

    # --- Fleet metadata (only 4 rows; always small) ---
    fleets = _load_all_fleets(client, fleets_table)
    fleet_id_to_ref = {fid: _fleet_ref(fid) for fid in fleets}

    # --- Vehicle facts for VIN grants (for fleet_type and consent subject) ---
    vin_grant_vins = [
        item["grant_key"][4:]
        for item in items
        if str(item.get("grant_key", "")).startswith("vin#")
    ]
    vin_vehicle_facts: dict = {}
    if vin_grant_vins:
        vin_vehicle_facts = _load_vehicle_facts_for_vins(
            client, vehicles_table, consent_table, vin_grant_vins
        )

    # --- Collect subjects for batch consent load ---
    subjects: set = set()
    for item in items:
        gk = str(item.get("grant_key", ""))
        if gk.startswith("fleet#"):
            subjects.add(f"fleet#{gk[6:]}")
        elif gk.startswith("vin#"):
            facts = vin_vehicle_facts.get(gk[4:])
            if facts and facts.subject_key:
                subjects.add(facts.subject_key)

    consents: dict = {}
    if subjects and purpose:
        consents = _consent_mod.load_consents(
            client=client,
            table_name=consent_table,
            subject_keys=list(subjects),
            purpose=purpose,
        )

    # --- Subscriptions and profiles ---
    subs = _load_subscriptions_for_product(client, subs_table, product_id)
    consumer_ids = [s["consumer_id"] for s in subs if s.get("consumer_id")]
    profiles: dict = {}
    if consumer_ids:
        profiles = _profiles_mod.get_profiles(
            client=client,
            table_name=profiles_table,
            consumer_ids=list(set(consumer_ids)),
        )

    # Build VIN → [subscription] map for held_by computation
    vin_to_subs: dict = {}
    for sub in subs:
        scope = sub.get("vehicle_scope") or set()
        scope_set = set(scope) if not isinstance(scope, set) else scope
        for vin in scope_set:
            vin_to_subs.setdefault(vin, []).append(sub)

    # --- Build response rows (D12: allowlist keys only) ---
    rows = []
    for item in items:
        gk = str(item.get("grant_key", ""))
        state_raw = item.get("state", "")

        # Parse expires_at for expiry check (M4)
        expires_at_str = item.get("expires_at")
        expires_at_dt = _parse_dt_str(expires_at_str)

        if gk.startswith("fleet#"):
            raw_fleet_id = gk[6:]
            fr = fleet_id_to_ref.get(raw_fleet_id) or _fleet_ref(raw_fleet_id)
            fleet_info = fleets.get(raw_fleet_id, {})
            fleet_type = fleet_info.get("fleetType")
            covered = item.get("covered_owners") or {}
            vehicle_count = len(covered)
            row_vin = None
            row_fleet_ref = fr
            subject_key: Optional[str] = f"fleet#{raw_fleet_id}"
            grant_ref = f"fleet#{fr}"

            # held_by: subscriptions containing any fleet member VIN
            fleet_member_vins = set(covered.keys())
            held_sub_ids: set = set()
            for fmv in fleet_member_vins:
                for sub in vin_to_subs.get(fmv, []):
                    held_sub_ids.add(sub["subscription_id"])
            held_by_subs = [s for s in subs if s["subscription_id"] in held_sub_ids]

            # M4: expired state
            if state_raw == "revoked":
                derived_state = "revoked"
            elif expires_at_dt is not None and expires_at_dt <= now:
                derived_state = "expired"
            else:
                derived_state = "granted"

        else:
            row_vin = gk[4:] if gk.startswith("vin#") else None
            facts = vin_vehicle_facts.get(row_vin) if row_vin else None
            fid = facts.fleet_id if facts else None
            fleet_type = None
            row_fleet_ref = None
            vehicle_count = 1
            subject_key = facts.subject_key if facts else None
            grant_ref = f"vin#{row_vin}"

            if fid:
                row_fleet_ref = fleet_id_to_ref.get(fid) or _fleet_ref(fid)
                fleet_info = fleets.get(fid, {})
                fleet_type = fleet_info.get("fleetType")

            held_by_subs = vin_to_subs.get(row_vin, []) if row_vin else []

            # M4: expired state; ignore expired for enrolled/unclaimed
            if state_raw == "revoked":
                derived_state = "revoked"
            elif expires_at_dt is not None and expires_at_dt <= now:
                derived_state = "expired"
            elif held_by_subs:
                derived_state = "enrolled"
            else:
                derived_state = "unclaimed"

        held_by = [
            {
                "subscription_id": s["subscription_id"],
                "subscriber_label": (
                    profiles.get(s.get("consumer_id", "")) or {}
                ).get("label", ""),
            }
            for s in held_by_subs
        ]

        # M4: consent_state from the rule — explicit and timing checks
        # (decisions.md 2026-11-09 ~23:10Z; spec D1: one rule)
        if subject_key:
            c = consents.get(subject_key)
            if c is None:
                consent_state = "none"
            elif (c.state == "granted"
                  and c.granted_at is not None and c.granted_at <= now
                  and (not (product.get("consent_requirement") == "explicit_purpose"
                            or bool(set(product.get("data_categories") or ())
                                    & SENSITIVE_CATEGORIES))
                       or c.explicit)):
                consent_state = "granted"
            elif c.state == "revoked":
                consent_state = "revoked"
            else:
                consent_state = "none"
        else:
            consent_state = "none"

        # D12: exact allowlist — no fleetId, fleet_name, driverId, subscriber email,
        # and no operator identity: `granted_by` stays on the stored row and in the
        # audit items, never on the wire (security review g5 cycle 1 W1).
        row = {
            "grant_ref": grant_ref,
            "target_type": item.get("target_type"),
            "vin": row_vin,
            "fleet_ref": row_fleet_ref,
            "fleet_type": fleet_type,
            "vehicle_count": vehicle_count,
            "product_id": product_id,
            "state": derived_state,
            "held_by": held_by,
            "granted_at": item.get("granted_at"),
            "expires_at": item.get("expires_at"),
            "revoked_at": item.get("revoked_at"),
            "consent_state": consent_state,
        }
        rows.append(row)

    # --- Apply optional query-param filters (post-page; both are optional) ---
    if state_filter:
        rows = [r for r in rows if r["state"] == state_filter]
    if fleet_ref_filter:
        rows = [r for r in rows if r.get("fleet_ref") == fleet_ref_filter]

    return _api_response(200, {"rows": rows, "next_cursor": next_cursor})


# ---------------------------------------------------------------------------
# POST /admin/grants  and  POST /admin/grants/revoke
# ---------------------------------------------------------------------------


def _handle_write(event: dict, *, revoke_op: bool) -> dict:
    actor = "unknown"
    try:
        actor = _require_operator(event)
    except _Unauthorized as exc:
        logger.warning("admin_grants write denied: %s", exc)
        return _api_response(403, {"error": "Forbidden"})

    try:
        return _handle_write_inner(event, actor=actor, revoke_op=revoke_op)
    except Exception:
        logger.exception("unexpected error in admin_grants write")
        return _api_response(500, {"error": "internal"})


def _handle_write_inner(event: dict, *, actor: str, revoke_op: bool) -> dict:
    body_raw = event.get("body") or "{}"
    try:
        body: dict = json.loads(body_raw)
    except json.JSONDecodeError:
        return _api_response(400, {"error": "invalid JSON body"})

    product_id = (body.get("product_id") or "").strip()
    if not product_id:
        return _api_response(400, {"error": "product_id is required"})

    try:
        catalog_doc = _catalog.load_catalog()
    except Exception:
        logger.exception("catalog load failed in _handle_write")
        return _api_response(500, {"error": "catalog unavailable"})

    products_by_id = {p["product_id"]: p for p in catalog_doc.get("products", [])}
    if product_id not in products_by_id:
        return _api_response(404, {"error": f"product '{product_id}' not found"})
    product = products_by_id[product_id]
    catalog_restrictions = _catalog.restrictions(catalog_doc)

    vins_raw = body.get("vins")
    fleet_ref_raw = (body.get("fleet_ref") or "").strip() or None
    confirm = body.get("confirm") is True
    expected_count = body.get("expected_count")

    # D10: expected_count is required when confirm is true
    if confirm and expected_count is None:
        return _api_response(400, {"error": "expected_count is required when confirm is true"})
    if expected_count is not None and not isinstance(expected_count, int):
        return _api_response(400, {"error": "expected_count must be an integer"})

    if vins_raw is None and not fleet_ref_raw:
        return _api_response(400, {"error": "vins or fleet_ref is required"})
    if vins_raw is not None and fleet_ref_raw:
        return _api_response(400, {"error": "provide vins or fleet_ref, not both"})

    if vins_raw is not None:
        if not isinstance(vins_raw, list):
            return _api_response(400, {"error": "vins must be a list"})
        if len(vins_raw) > _MAX_VINS:
            return _api_response(400, {
                "error": f"too many VINs; maximum is {_MAX_VINS} per request"
            })

    # M1: expires_at must be timezone-aware, normalised to UTC, in the future
    expires_at = None
    if body.get("expires_at"):
        try:
            s = str(body["expires_at"])
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            expires_at = datetime.fromisoformat(s)
        except (ValueError, TypeError):
            return _api_response(400, {"error": "invalid expires_at; expected ISO-8601 UTC"})
        if expires_at.tzinfo is None or expires_at.utcoffset() is None:
            return _api_response(400, {"error": "expires_at must be timezone-aware UTC"})
        expires_at = expires_at.astimezone(timezone.utc)

    now = datetime.now(timezone.utc)

    if expires_at is not None and expires_at <= now:
        return _api_response(400, {"error": "expires_at must be in the future"})

    request_id = (
        ((event.get("requestContext") or {}).get("requestId") or "").strip()
        or str(uuid.uuid4())
    )

    client = _get_client()
    grants_table = _required_env("DATA_GRANTS_TABLE_NAME")
    vehicles_table = _required_env("VEHICLES_TABLE_NAME")
    consent_table = _required_env("CONSENT_TABLE_NAME")
    fleets_table = _required_env("FLEETS_TABLE_NAME")
    subs_table = _required_env("SUBSCRIPTION_PLANE_TABLE_NAME")

    fleet_id: Optional[str] = None
    fleet_members: Optional[dict] = None
    target_vins: set = set()
    unresolved_vins: list = []
    member_count: Optional[int] = None

    if fleet_ref_raw:
        fleets = _load_all_fleets(client, fleets_table)
        fleet_id = _resolve_fleet_ref(fleet_ref_raw, fleets)
        if not fleet_id:
            return _api_response(404, {"error": f"fleet_ref '{fleet_ref_raw}' not found"})
        # Scan members: needed for grant's covered_owners and effect computation
        raw_scan = _scan_fleet_member_ids(client, vehicles_table, fleet_id)
        target_vins = set(raw_scan.keys())
        member_count = len(target_vins)

        # D10: compare expected_count with member count (not grant row count)
        if confirm and expected_count is not None and expected_count != member_count:
            return _api_response(409, {"error": "count_changed", "planned": member_count})

        # Load VehicleFacts for covered_owners computation
        tables_for_facts = GateTables(vehicles=vehicles_table, grants="", consent=consent_table)
        fleet_members = _load_vehicle_facts_gate(
            client=client, tables=tables_for_facts, resolved=raw_scan
        )
    else:
        # M1: validate VIN pattern
        vins_stripped = [str(v).strip().upper() for v in (vins_raw or [])]
        malformed = [v for v in vins_stripped if not _VIN_RE.match(v)]
        if malformed:
            return _api_response(400, {"error": "malformed_vins", "vins": malformed})

        vin_list = list(dict.fromkeys(vins_stripped))  # deduplicate, preserve order

        # M1: resolve VINs; unresolved are listed, never granted
        facts_map = _load_vehicle_facts_for_vins(
            client, vehicles_table, consent_table, vin_list
        )
        unresolved_vins = [v for v in vin_list if v not in facts_map]
        resolved_vins = [v for v in vin_list if v in facts_map]
        target_vins = set(resolved_vins)

    # --- If nothing to operate on, return early (all VINs were unresolved) ---
    if not target_vins and not fleet_id:
        effect_empty: dict = {"enrolled_vins_changed": [], "subscriptions": []}
        base_early: dict = {
            "planned": 0, "unchanged": 0, "effect": effect_empty,
        }
        if unresolved_vins:
            base_early["unresolved_vins"] = unresolved_vins
        if confirm:
            base_early["written"] = 0
        return _api_response(200, base_early)

    vin_facts = [facts_map[v] for v in resolved_vins] if fleet_id is None else []

    def _call_library(*, dry_run: bool, count: Optional[int]):
        if revoke_op:
            return _lib_revoke(
                client=client,
                table_name=grants_table,
                product_id=product_id,
                actor=actor,
                now=now,
                request_id=request_id,
                vins=list(target_vins) if fleet_id is None else [],
                fleet_id=fleet_id,
                expected_count=count if fleet_id is None else None,
                dry_run=dry_run,
            )
        if fleet_id is not None:
            return _lib_grant(
                client=client,
                table_name=grants_table,
                product_id=product_id,
                actor=actor,
                now=now,
                request_id=request_id,
                fleet_id=fleet_id,
                fleet_members=fleet_members,
                expires_at=expires_at,
                # D10 fleet count check is already done above; don't double-check
                expected_count=None,
                dry_run=dry_run,
            )
        return _lib_grant(
            client=client,
            table_name=grants_table,
            product_id=product_id,
            actor=actor,
            now=now,
            request_id=request_id,
            vins=vin_facts,
            expires_at=expires_at,
            expected_count=count,
            dry_run=dry_run,
        )

    try:
        # Plan first (no write), compute effect from the rows the plan writes,
        # BEFORE the write, so preview and confirm return the same effect and
        # it matches what is written (review c3 W1).
        plan = _call_library(dry_run=True, count=None)
        effect = _compute_effect_from_rule(
            client=client,
            grants_table=grants_table,
            vehicles_table=vehicles_table,
            consent_table=consent_table,
            subs_table=subs_table,
            product=product,
            restrictions=catalog_restrictions,
            target_vins=target_vins,
            fleet_id=fleet_id,
            planned_rows=plan.planned_rows,
            now=now,
        )
        result = (
            _call_library(dry_run=False, count=expected_count) if confirm else plan
        )
    except CountMismatch as exc:
        _audit(
            actor=actor,
            action="REVOKE_REJECTED_COUNT_MISMATCH" if revoke_op else "GRANT_REJECTED_COUNT_MISMATCH",
            product_id=product_id,
            expected_count=expected_count,
            planned=exc.planned,
            request_id=request_id,
        )
        return _api_response(409, {"error": "count_changed", "planned": exc.planned})
    except GrantConflict as exc:
        # M5: include written count in 409 response
        _audit(
            actor=actor,
            action="REVOKE_CONFLICT" if revoke_op else "GRANT_CONFLICT",
            product_id=product_id,
            request_id=request_id,
        )
        return _api_response(409, {"error": "grant_conflict", "written": exc.written})

    # M5: preview uses GRANT_PREVIEW / REVOKE_PREVIEW audit action
    _audit(
        actor=actor,
        action=("REVOKE_PREVIEW" if revoke_op else "GRANT_PREVIEW") if not confirm
               else ("REVOKE" if revoke_op else "GRANT"),
        product_id=product_id,
        planned=result.planned,
        written=result.written,
        unchanged=result.unchanged,
        refreshed=len(getattr(result, "refreshed", ())),
        confirm=confirm,
        request_id=request_id,
    )

    base: dict = {
        "planned": result.planned,
        "unchanged": result.unchanged,
        "effect": effect,
    }
    # M2: fleet preview includes vehicle_count
    if fleet_id is not None and not confirm:
        base["vehicle_count"] = member_count
    # M1: unresolved VINs (VIN targets only)
    if unresolved_vins:
        base["unresolved_vins"] = unresolved_vins

    if not confirm:
        return _api_response(200, base)

    base["written"] = result.written
    return _api_response(200, base)


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------


def handler(event: dict, context) -> dict:  # noqa: ANN001
    """Lambda entry point — dispatches on httpMethod + resource."""
    method = (event.get("httpMethod") or "").upper()
    resource = event.get("resource") or ""

    if method == "GET" and resource == "/admin/grants":
        return _handle_list(event)
    if method == "POST" and resource == "/admin/grants":
        return _handle_write(event, revoke_op=False)
    if method == "POST" and resource == "/admin/grants/revoke":
        return _handle_write(event, revoke_op=True)

    return _api_response(404, {"error": "route not found"})
