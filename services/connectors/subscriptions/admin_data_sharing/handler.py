# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Admin data-sharing reads Lambda.

Spec `2026-11-09-cs-data-products`, D11 (delivery counters), D12 (OEM-view projections).

Routes (group `connected-services` else 403):
    GET /admin/products/{productId}/coverage?days=7
    GET /admin/products/{productId}/delivery?days=7
        Per active subscription: delivered/withheld per day and last pull, plus the
        subscription's terms (subscriber label, recipient category, tier, schema and
        terms version, terms accepted at, vehicle scope count) for the Subscribers tab.
    GET /admin/consent/coverage
    GET /admin/consent/vehicles/{vin}
    GET /admin/consent/requests

## D12 — no response carries fleetId, fleet_name, owner_id, subject_key,
## driverId, subscriber email, password or token.

## Env vars
    DATA_GRANTS_TABLE_NAME
    CONSENT_TABLE_NAME
    VEHICLES_TABLE_NAME
    FLEETS_TABLE_NAME
    SUBSCRIPTION_PLANE_TABLE_NAME
    SUBSCRIBER_PROFILES_TABLE_NAME
    DELIVERY_STATS_TABLE_NAME
    DEPLOYMENT_STAGE, AWS_DEFAULT_REGION
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Optional

import boto3
from boto3.dynamodb.types import TypeDeserializer

try:
    from _lib import catalog as _catalog
    from _lib import consent as _consent_mod
    from _lib import profiles as _profiles_mod
    from _lib.delivery_stats import read_window as _read_window
    from _lib.entitlement import (
        REASON_BELOW_MIN_GROUP,
        REASON_CONSENT_REVOKED,
        REASON_FORMAT,
        REASON_INACTIVE,
        REASON_NOT_ENROLLED,
        REASON_NOT_GRANTED,
        REASON_NO_CONSENT,
        REASON_OWNERSHIP_CHANGED,
        REASON_RECIPIENT_BARRED,
        REASONS,
        Decision,
    )
    from _lib.gate import GateTables, entitlements_for as _entitlements_for
    from _lib.cors import cors_headers as _cors_headers
    from _lib.cs_portal_client import WRONG_CLIENT, cs_portal_client_id, is_cs_portal_token
except ModuleNotFoundError:  # pragma: no cover — Lambda flat-bundle path
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
    from _lib import catalog as _catalog  # noqa: F811
    from _lib import consent as _consent_mod  # noqa: F811
    from _lib import profiles as _profiles_mod  # noqa: F811
    from _lib.delivery_stats import read_window as _read_window  # noqa: F811
    from _lib.entitlement import (  # noqa: F811
        REASON_BELOW_MIN_GROUP,
        REASON_CONSENT_REVOKED,
        REASON_FORMAT,
        REASON_INACTIVE,
        REASON_NOT_ENROLLED,
        REASON_NOT_GRANTED,
        REASON_NO_CONSENT,
        REASON_OWNERSHIP_CHANGED,
        REASON_RECIPIENT_BARRED,
        REASONS,
        Decision,
    )
    from _lib.gate import GateTables, entitlements_for as _entitlements_for  # noqa: F811
    from _lib.cors import cors_headers as _cors_headers  # noqa: F811
    from _lib.cs_portal_client import WRONG_CLIENT, cs_portal_client_id, is_cs_portal_token  # noqa: F811

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

_STAGE = os.environ.get("DEPLOYMENT_STAGE", "staging")
_OPERATOR_GROUP = "connected-services"
_MAX_DAYS = 90

# Reasons that block a VIN from reaching the "granted" funnel stage.
# A VIN whose decision reason is NOT in this set has passed the grant check
# (but may still fail consent).
_GRANT_BLOCKING_REASONS = frozenset({
    REASON_RECIPIENT_BARRED,
    REASON_INACTIVE,
    REASON_NOT_ENROLLED,
    REASON_FORMAT,
    REASON_NOT_GRANTED,
    REASON_OWNERSHIP_CHANGED,
    REASON_BELOW_MIN_GROUP,
})

# VIN format: permissive — alphanumeric + hyphens, 1-25 chars.
_VIN_RE = re.compile(r"^[A-Za-z0-9-]{1,25}$")

_des = TypeDeserializer()
_ddb_client: Optional[object] = None


# ---------------------------------------------------------------------------
# Infrastructure helpers  (mirror admin_grants/handler.py exactly)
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


# ---------------------------------------------------------------------------
# Auth helpers  (copy from admin_grants/handler.py exactly)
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
    """Caller is not in the operator group."""


class _BadRequest(Exception):
    """Caller sent a request that is invalid and safe to describe."""


def _require_operator(event: dict) -> str:
    """Enforce group membership; return actor identity."""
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
# DDB helpers
# ---------------------------------------------------------------------------


def _des_item(raw: dict) -> dict:
    return {k: _des.deserialize(v) for k, v in raw.items()}


def _str_or_none(value) -> Optional[str]:
    """A stored string attribute, or None when absent or not a non-empty string."""
    return value if isinstance(value, str) and value else None


def _load_active_subscriptions(client, subs_table: str, product_id: str) -> list:
    """Scan subscription plane for active subscriptions of product_id; pages all."""
    result: list = []
    kwargs: dict = {
        "TableName": subs_table,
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
            result.append(_des_item(raw))
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
    return result


def _resolve_vins(client, vehicles_table: str, vins: list) -> dict:
    """Query vin-index GSI for each VIN; returns {VIN: vehicleId}."""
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
                result[vin] = _des.deserialize(vid_raw)
    return result


def _get_vehicle_by_vin(client, vehicles_table: str, vin: str) -> Optional[dict]:
    """Resolve VIN → vehicleId via vin-index then GetItem; returns item or None."""
    resp = client.query(
        TableName=vehicles_table,
        IndexName="vin-index",
        KeyConditionExpression="vin = :v",
        ExpressionAttributeValues={":v": {"S": vin}},
        Limit=1,
    )
    items = resp.get("Items", [])
    if not items:
        return None
    vid_raw = items[0].get("vehicleId")
    if not vid_raw:
        return None
    vehicle_id = _des.deserialize(vid_raw)
    resp2 = client.get_item(
        TableName=vehicles_table,
        Key={"vehicleId": {"S": vehicle_id}},
    )
    raw = resp2.get("Item")
    return _des_item(raw) if raw else None


def _scan_all_vehicles(client, vehicles_table: str) -> list:
    """Scan vehicles table (projected: vin, fleetId); pages all."""
    result: list = []
    kwargs: dict = {
        "TableName": vehicles_table,
        "ProjectionExpression": "vin, fleetId",
    }
    last_key = None
    while True:
        if last_key:
            kwargs["ExclusiveStartKey"] = last_key
        resp = client.scan(**kwargs)
        for raw in resp.get("Items", []):
            item = _des_item(raw)
            if item.get("vin"):
                result.append(item)
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
    return result


def _query_consent_all_purposes(client, consent_table: str, subject_key: str) -> list:
    """Query all current consent records for a subject (all purposes)."""
    resp = client.query(
        TableName=consent_table,
        KeyConditionExpression="pk = :pk AND begins_with(sk, :prefix)",
        ExpressionAttributeValues={
            ":pk": {"S": f"subject#{subject_key}"},
            ":prefix": {"S": "purpose#"},
        },
    )
    return [_des_item(raw) for raw in resp.get("Items", [])]


def _parse_days(event: dict) -> int:
    """Parse ?days= query param; default 7; valid range [1, 31].

    Raises _BadRequest on non-integer or out-of-range input.
    """
    raw = (event.get("queryStringParameters") or {}).get("days")
    if raw is None or str(raw).strip() == "":
        return 7
    try:
        d = int(str(raw).strip())
    except (ValueError, TypeError):
        raise _BadRequest("days must be an integer between 1 and 31")
    if d < 1 or d > 31:
        raise _BadRequest(f"days must be between 1 and 31, got {d}")
    return d


# ---------------------------------------------------------------------------
# Route 1: GET /admin/products/{productId}/coverage?days=7
# ---------------------------------------------------------------------------


def _handle_product_coverage(event: dict, path_params: dict) -> dict:
    try:
        _require_operator(event)
    except _Unauthorized as exc:
        logger.warning("admin_data_sharing coverage denied: %s", exc)
        return _api_response(403, {"error": "Forbidden"})

    product_id = (path_params.get("productId") or "").strip()
    if not product_id:
        return _api_response(400, {"error": "productId path parameter is required"})

    try:
        catalog_doc = _catalog.load_catalog()
    except Exception:
        logger.exception("catalog load failed in coverage")
        return _api_response(500, {"error": "catalog unavailable"})

    products_by_id = {p["product_id"]: p for p in catalog_doc.get("products", [])}
    if product_id not in products_by_id:
        return _api_response(404, {"error": f"product '{product_id}' not found"})
    product = products_by_id[product_id]
    catalog_restrictions = _catalog.restrictions(catalog_doc)

    days = _parse_days(event)
    now = datetime.now(timezone.utc)

    client = _get_client()
    subs_table = _required_env("SUBSCRIPTION_PLANE_TABLE_NAME")
    vehicles_table = _required_env("VEHICLES_TABLE_NAME")
    grants_table = _required_env("DATA_GRANTS_TABLE_NAME")
    consent_table = _required_env("CONSENT_TABLE_NAME")
    stats_table = _required_env("DELIVERY_STATS_TABLE_NAME")

    subs = _load_active_subscriptions(client, subs_table, product_id)

    # Collect all enrolled VINs across all active subscriptions
    enrolled_vins: set = set()
    for sub in subs:
        scope = sub.get("vehicle_scope") or []
        enrolled_vins.update(scope)

    tables = GateTables(
        vehicles=vehicles_table,
        grants=grants_table,
        consent=consent_table,
    )

    # Resolve VINs → vehicleIds
    resolved = _resolve_vins(client, vehicles_table, list(enrolled_vins))

    # Per-VIN decision map; a VIN can appear in at most one subscription scope,
    # but we merge safely by keeping the most permissive (highest funnel stage) result.
    vin_decisions: dict = {}

    for sub in subs:
        sub_vins = set(sub.get("vehicle_scope") or [])
        if not sub_vins:
            continue
        sub_resolved = {v: resolved[v] for v in sub_vins if v in resolved}

        if sub_resolved:
            entitlements = _entitlements_for(
                client=client,
                tables=tables,
                product=product,
                subscription=sub,
                resolved=sub_resolved,
                restrictions=catalog_restrictions,
                now=now,
            )
            for vin, ent in entitlements.items():
                decision = ent.decide(now)
                # Keep the most permissive decision (deliver > consent issues > grant issues)
                if vin not in vin_decisions:
                    vin_decisions[vin] = decision
                else:
                    existing = vin_decisions[vin]
                    if decision.deliver and not existing.deliver:
                        vin_decisions[vin] = decision
                    elif (not existing.deliver and not decision.deliver
                          and decision.reason is not None
                          and existing.reason is not None):
                        ei = REASONS.index(existing.reason) if existing.reason in REASONS else 0
                        ni = REASONS.index(decision.reason) if decision.reason in REASONS else 0
                        if ni > ei:  # later in REASONS = less severe
                            vin_decisions[vin] = decision

        # VINs not in vin-index → REASON_NOT_GRANTED
        for vin in sub_vins - set(sub_resolved.keys()):
            if vin not in vin_decisions:
                vin_decisions[vin] = Decision(deliver=False, reason=REASON_NOT_GRANTED)

    # Compute granted/consented funnel from live evaluation (enrolled VINs only)
    granted_vins: set = set()
    consented_vins: set = set()

    for vin, decision in vin_decisions.items():
        if decision.deliver:
            granted_vins.add(vin)
            consented_vins.add(vin)
        elif decision.reason not in _GRANT_BLOCKING_REASONS:
            # Passes grant check; fails consent
            granted_vins.add(vin)

    # --- Stats window: delivered VINs, records count, withheld per reason ---
    # Spec D11 / decisions.md item 7: withheld counts and VIN lists come from
    # the stats items, not from a fresh live evaluation of a synthetic record.
    end_date = now.date()
    delivered_vins_set: set = set()
    records_delivered = 0
    withheld_counts: dict = defaultdict(int)
    withheld_vins_union: dict = defaultdict(set)

    for sub in subs:
        rows = _read_window(
            client=client, table_name=stats_table,
            subscription_id=sub["subscription_id"],
            end=end_date, days=days,
        )
        for row in rows:
            records_delivered += int(row.get("delivered", 0))
            vd = row.get("vins_delivered")
            if isinstance(vd, (set, frozenset)):
                delivered_vins_set.update(vd)
            elif isinstance(vd, (list, tuple)):
                delivered_vins_set.update(vd)
            for key, val in row.items():
                if key.startswith("withheld_"):
                    reason = key[len("withheld_"):]
                    withheld_counts[reason] += int(val)
                elif key.startswith("vins_") and not key == "vins_delivered":
                    reason = key[len("vins_"):]
                    if isinstance(val, (set, frozenset)):
                        withheld_vins_union[reason].update(val)
                    elif isinstance(val, (list, tuple)):
                        withheld_vins_union[reason].update(val)

    # Build withheld list in REASONS order (skip zero-count reasons)
    withheld = [
        {
            "reason": reason,
            "count": withheld_counts[reason],
            "vins": sorted(withheld_vins_union.get(reason, set())),
        }
        for reason in REASONS
        if withheld_counts[reason] > 0
    ]

    window_start = (end_date - timedelta(days=days - 1)).isoformat()
    window_end = end_date.isoformat()

    return _api_response(200, {
        "product_id": product_id,
        "funnel": {
            "enrolled": len(enrolled_vins),
            "granted": len(granted_vins),
            "consented": len(consented_vins),
            "delivered": len(delivered_vins_set),
            "records_delivered": records_delivered,
        },
        "withheld": withheld,
        "window": {"start": window_start, "end": window_end},
    })


# ---------------------------------------------------------------------------
# Route 2: GET /admin/products/{productId}/delivery?days=7
# ---------------------------------------------------------------------------


def _handle_product_delivery(event: dict, path_params: dict) -> dict:
    try:
        _require_operator(event)
    except _Unauthorized as exc:
        logger.warning("admin_data_sharing delivery denied: %s", exc)
        return _api_response(403, {"error": "Forbidden"})

    product_id = (path_params.get("productId") or "").strip()
    if not product_id:
        return _api_response(400, {"error": "productId path parameter is required"})

    try:
        catalog_doc = _catalog.load_catalog()
    except Exception:
        logger.exception("catalog load failed in delivery")
        return _api_response(500, {"error": "catalog unavailable"})

    products_by_id = {p["product_id"]: p for p in catalog_doc.get("products", [])}
    if product_id not in products_by_id:
        return _api_response(404, {"error": f"product '{product_id}' not found"})

    days = _parse_days(event)
    now = datetime.now(timezone.utc)

    client = _get_client()
    subs_table = _required_env("SUBSCRIPTION_PLANE_TABLE_NAME")
    stats_table = _required_env("DELIVERY_STATS_TABLE_NAME")
    profiles_table = _required_env("SUBSCRIBER_PROFILES_TABLE_NAME")

    subs = _load_active_subscriptions(client, subs_table, product_id)

    consumer_ids = list({s["consumer_id"] for s in subs if s.get("consumer_id")})
    profiles: dict = {}
    if consumer_ids:
        profiles = _profiles_mod.get_profiles(
            client=client, table_name=profiles_table, consumer_ids=consumer_ids
        )

    end_date = now.date()
    result = []

    for sub in subs:
        sub_id = sub["subscription_id"]
        consumer_id = sub.get("consumer_id", "")
        # null without a profile (5.0: null when absent, never a guessed default).
        label = _str_or_none((profiles.get(consumer_id) or {}).get("label"))

        day_rows = _read_window(
            client=client, table_name=stats_table,
            subscription_id=sub_id, end=end_date, days=days,
        )

        # Most recent last_pull_at across the window
        last_pull_at: Optional[str] = None
        for row in reversed(day_rows):
            if row.get("last_pull_at"):
                last_pull_at = row["last_pull_at"]
                break

        days_out = []
        for row in day_rows:
            sk = row.get("sk", "")
            day_str = sk[4:] if sk.startswith("day#") else sk
            delivered = int(row.get("delivered", 0))
            withheld: dict = {}
            for key, val in row.items():
                if key.startswith("withheld_"):
                    reason = key[len("withheld_"):]
                    withheld[reason] = int(val)
            days_out.append({
                "date": day_str,
                "delivered": delivered,
                "withheld": withheld,
            })

        # The subscription's terms (Group 5 Subscribers tab, S3 "subscribers on an
        # older version"). Recorded at create or by the backfill; a row that predates
        # them reads null, never a guessed default.
        scope = sub.get("vehicle_scope")
        result.append({
            "subscription_id": sub_id,
            "subscriber_label": label,
            "recipient_category": _str_or_none(sub.get("recipient_category")),
            "tier": _str_or_none(sub.get("tier")),
            "schema_version": _str_or_none(sub.get("schema_version")),
            "terms_version": _str_or_none(sub.get("terms_version")),
            "terms_accepted_at": _str_or_none(sub.get("terms_accepted_at")),
            "vehicle_scope_count": len(scope) if isinstance(scope, (set, frozenset, list)) else 0,
            "days": days_out,
            "last_pull_at": last_pull_at,
        })

    return _api_response(200, {"subscriptions": result})


# ---------------------------------------------------------------------------
# Route 3: GET /admin/consent/coverage
# ---------------------------------------------------------------------------


def _handle_consent_coverage(event: dict) -> dict:
    try:
        _require_operator(event)
    except _Unauthorized as exc:
        logger.warning("admin_data_sharing consent_coverage denied: %s", exc)
        return _api_response(403, {"error": "Forbidden"})

    client = _get_client()
    vehicles_table = _required_env("VEHICLES_TABLE_NAME")
    consent_table = _required_env("CONSENT_TABLE_NAME")

    # 1. Scan vehicles (projected: vin, fleetId) — no fleetId in response (D12)
    vehicle_data = _scan_all_vehicles(client, vehicles_table)
    all_vins = [vd["vin"] for vd in vehicle_data if vd.get("vin")]
    total = len(all_vins)

    if total == 0:
        return _api_response(200, {
            "purposes": [
                {"purpose": p, "valid": 0, "revoked": 0, "never_asked": 0}
                for p in _consent_mod.PURPOSES
            ]
        })

    # 2. Load owner registry
    registry = _consent_mod.load_registry(
        client=client, table_name=consent_table, vins=all_vins
    )

    # 3. Compute subject_key per VIN; build subject → [VINs] map
    subject_to_vins: dict = defaultdict(list)
    no_subject_count = 0

    for vd in vehicle_data:
        vin = vd.get("vin")
        if not vin:
            continue
        fleet_id = vd.get("fleetId")
        owner_id = registry.get(vin)
        subject = _consent_mod.resolve_subject(
            vin=vin, fleet_id=fleet_id, registry_owner_id=owner_id
        )
        if subject:
            subject_to_vins[subject].append(vin)
        else:
            no_subject_count += 1

    unique_subjects = list(subject_to_vins.keys())

    # 4. For each purpose, batch-load consent and count
    purposes_out = []
    for purpose in _consent_mod.PURPOSES:
        if not unique_subjects:
            purposes_out.append({
                "purpose": purpose,
                "valid": 0,
                "revoked": 0,
                "never_asked": total,
            })
            continue

        consents = _consent_mod.load_consents(
            client=client, table_name=consent_table,
            subject_keys=unique_subjects, purpose=purpose,
        )

        valid = 0
        revoked = 0
        for subject, vins_for_subject in subject_to_vins.items():
            c = consents.get(subject)
            if c is None:
                pass  # never_asked
            elif c.state == "granted":
                valid += len(vins_for_subject)
            else:
                revoked += len(vins_for_subject)

        never_asked = total - valid - revoked
        purposes_out.append({
            "purpose": purpose,
            "valid": valid,
            "revoked": revoked,
            "never_asked": never_asked,
        })

    return _api_response(200, {"purposes": purposes_out})


# ---------------------------------------------------------------------------
# Route 4: GET /admin/consent/vehicles/{vin}
# ---------------------------------------------------------------------------


def _handle_consent_vehicle(event: dict, path_params: dict) -> dict:
    try:
        _require_operator(event)
    except _Unauthorized as exc:
        logger.warning("admin_data_sharing consent_vehicle denied: %s", exc)
        return _api_response(403, {"error": "Forbidden"})

    vin = (path_params.get("vin") or "").strip().upper()
    if not vin or not _VIN_RE.match(vin):
        return _api_response(400, {"error": "invalid VIN"})

    client = _get_client()
    vehicles_table = _required_env("VEHICLES_TABLE_NAME")
    consent_table = _required_env("CONSENT_TABLE_NAME")

    vehicle = _get_vehicle_by_vin(client, vehicles_table, vin)
    if vehicle is None:
        return _api_response(404, {"error": f"vehicle '{vin}' not found"})

    fleet_id = vehicle.get("fleetId")
    registry = _consent_mod.load_registry(
        client=client, table_name=consent_table, vins=[vin]
    )
    owner_id = registry.get(vin)
    subject_key = _consent_mod.resolve_subject(
        vin=vin, fleet_id=fleet_id, registry_owner_id=owner_id
    )

    if not subject_key:
        return _api_response(200, {
            "vin": vin,
            "subject_type": None,
            "records": [],
            "history": [],
        })

    # Derive subject_type — do NOT include subject_key in response (D12)
    subject_type = "owner" if subject_key.startswith("owner#") else "fleet_customer"

    # Load all current consent records for this subject
    current_items = _query_consent_all_purposes(client, consent_table, subject_key)
    records = [
        {
            "purpose": item.get("purpose"),
            "state": item.get("state"),
            "explicit": item.get("explicit"),
            "channel": item.get("channel"),
            "notice_version": item.get("notice_version"),
            "granted_at": item.get("granted_at"),
            "revoked_at": item.get("revoked_at"),
        }
        for item in sorted(current_items, key=lambda x: x.get("purpose", ""))
    ]

    # Load consent history
    history_items = _consent_mod.consent_history(
        client=client, table_name=consent_table, subject_key=subject_key
    )
    history = [
        {
            "purpose": item.get("sk", "").split("#")[1] if "#" in item.get("sk", "") else "",
            "event": item.get("event"),
            "channel": item.get("channel"),
            "notice_version": item.get("notice_version"),
            "explicit": item.get("explicit"),
            "at": item.get("at"),
        }
        for item in sorted(history_items, key=lambda x: x.get("at", ""), reverse=True)
    ]

    return _api_response(200, {
        "vin": vin,
        "subject_type": subject_type,
        "records": records,
        "history": history,
    })


# ---------------------------------------------------------------------------
# Route 5: GET /admin/consent/requests
# ---------------------------------------------------------------------------


def _handle_consent_requests(event: dict) -> dict:
    try:
        _require_operator(event)
    except _Unauthorized as exc:
        logger.warning("admin_data_sharing consent_requests denied: %s", exc)
        return _api_response(403, {"error": "Forbidden"})

    client = _get_client()
    consent_table = _required_env("CONSENT_TABLE_NAME")

    now = datetime.now(timezone.utc)
    raw_dsrs = _consent_mod.list_dsr(client=client, table_name=consent_table)

    dsrs = []
    for item in raw_dsrs:
        due_str = item.get("due_at", "")
        overdue = False
        if due_str:
            try:
                s = due_str
                if s.endswith("Z"):
                    s = s[:-1] + "+00:00"
                due_dt = datetime.fromisoformat(s)
                overdue = due_dt < now and item.get("state") not in ("completed", "rejected")
            except (ValueError, TypeError):
                pass
        # D12: no subject_key, fleet name, owner_id, driver fields, emails
        dsrs.append({
            "dsr_id": item.get("dsr_id"),
            "request_type": item.get("request_type"),
            "regime": item.get("regime"),
            "received_at": item.get("received_at"),
            "due_at": item.get("due_at"),
            "state": item.get("state"),
            "overdue": overdue,
        })

    return _api_response(200, {"requests": dsrs})


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------


def handler(event: dict, context) -> dict:  # noqa: ANN001
    """Lambda entry point — dispatches on httpMethod + resource."""
    method = (event.get("httpMethod") or "").upper()
    resource = event.get("resource") or ""
    path_params = event.get("pathParameters") or {}

    try:
        if method == "GET":
            if resource == "/admin/products/{productId}/coverage":
                return _handle_product_coverage(event, path_params)
            if resource == "/admin/products/{productId}/delivery":
                return _handle_product_delivery(event, path_params)
            if resource == "/admin/consent/coverage":
                return _handle_consent_coverage(event)
            if resource == "/admin/consent/vehicles/{vin}":
                return _handle_consent_vehicle(event, path_params)
            if resource == "/admin/consent/requests":
                return _handle_consent_requests(event)

        return _api_response(404, {"error": "route not found"})

    except _BadRequest as exc:
        logger.warning("admin_data_sharing bad request: %s", exc)
        return _api_response(400, {"error": str(exc)})
    except Exception:  # noqa: BLE001
        logger.exception("Unexpected error in admin_data_sharing handler")
        return _api_response(500, {"error": "internal"})
