# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""GET /admin/subscriptions — every subscription on the platform, for operators.

Issue `issues/2026-10-02-cs-operator-screens-call-subscriber-only-routes/`.

## Why this route exists

The operator portal's Subscribers screen (`/sales/subscribers`) is the
producer-side view: who is consuming the platform's data products. It was
built against `GET /subscriptions`, which is caller-scoped and gated on the
`subscriber` group. Every portal user holds `connected-services`, so the
operator was refused, and a user holding both groups saw only their own
subscriptions. This route is the producer-side read that screen needed.

## Cognito group

`connected-services` only, exact match. Not `subscriber`: a subscriber must
never see another subscriber's rows, so admitting `subscriber` here would
undo the tenant isolation that `GET /subscriptions` exists to enforce. Not
`platform-admin` either (spec D6: not a bypass on the subscription plane).

## What is returned, and what is not

Per subscription: `subscription_id`, `consumer_id`, `product_id`,
`vehicle_scope` (sorted), `vehicle_scope_count`, `state`, `created_at`,
`updated_at`. That is what the roster renders.

Deliberately omitted: `delivery_target` and `quota`. They describe where and
how fast a consumer's data is delivered; the roster does not use them, so an
operator listing does not carry them. An allowlist projection, so a field
added to the stored item later is not returned by default.

## Reading the table

A paginated `Scan`, following `LastEvaluatedKey` until the table is
exhausted or `_MAX_ITEMS` rows have been read. A single-page read silently
truncates at 1 MB, which a stubbed client cannot show (the Tier 2 health
agent shipped exactly that defect). When the cap stops the read, the
response says `truncated: true` rather than presenting a partial roster as
complete. Rows are sorted newest first AFTER the cap, and a Scan returns rows
in partition-hash order, not time order, so a truncated response is newest-first within
an arbitrary subset, not the newest `_MAX_ITEMS` subscriptions.

## Env vars

    SUBSCRIPTION_PLANE_TABLE_NAME  (required, no stage-derived default)
    DEPLOYMENT_STAGE, AWS_DEFAULT_REGION

## IAM

    dynamodb:Scan on the subscription table ARN only (not its indexes)
    logs:CreateLogGroup, logs:CreateLogStream, logs:PutLogEvents
"""
from __future__ import annotations

import json
import logging
import os
import sys

try:
    from _lib.cors import cors_headers as _cors_headers
    from _lib.cs_portal_client import WRONG_CLIENT, cs_portal_client_id, is_cs_portal_token
except ModuleNotFoundError:  # pragma: no cover - import shim, mirrors sibling handlers
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
    from _lib.cors import cors_headers as _cors_headers  # noqa: F811
    from _lib.cs_portal_client import WRONG_CLIENT, cs_portal_client_id, is_cs_portal_token  # noqa: F811

import boto3

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

_STAGE = os.environ.get("DEPLOYMENT_STAGE", "staging")

#: The only group admitted. Exact-match membership.
_OPERATOR_GROUP = "connected-services"

#: Upper bound on rows read per request. The staging table holds single
#: digits; the cap exists so a runaway table cannot turn one page load into an
#: unbounded read. Reaching it is reported, never hidden.
_MAX_ITEMS = 1000

#: Fields returned per subscription. Allowlist, not denylist. The Scan's
#: ProjectionExpression reads exactly these plus `vehicle_scope`, so a field
#: outside the list is never read from the table, let alone returned.
_RETURNED_FIELDS = (
    "subscription_id",
    "consumer_id",
    "product_id",
    "state",
    "created_at",
    "updated_at",
)

_ddb_resource = None


def _get_ddb_resource():
    global _ddb_resource
    if _ddb_resource is None:
        _ddb_resource = boto3.resource(
            "dynamodb",
            region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
        )
    return _ddb_resource


def _table_name() -> str:
    """Resolve the subscription table name; fail loudly when unset."""
    name = os.environ.get("SUBSCRIPTION_PLANE_TABLE_NAME", "").strip()
    if not name:
        raise RuntimeError(
            "SUBSCRIPTION_PLANE_TABLE_NAME is unset. Refusing to guess a table "
            "name from DEPLOYMENT_STAGE."
        )
    return name


def _api_response(status_code: int, body: dict) -> dict:
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            # AWS_PROXY returns this verbatim — API Gateway adds no CORS for
            # proxy integrations, so the browser could read neither a 200 nor
            # a 403 without it.
            **_cors_headers(),
        },
        "body": json.dumps(body),
    }


def _claims(event: dict) -> dict:
    return (
        (event.get("requestContext") or {})
        .get("authorizer", {})
        .get("claims", {})
    ) or {}


def _parse_groups(claims: dict) -> list[str]:
    """Parse `cognito:groups`, which arrives as a list or a delimited string."""
    groups_raw = claims.get("cognito:groups", "")
    if isinstance(groups_raw, list):
        return [str(g).strip() for g in groups_raw if str(g).strip()]
    groups_str = str(groups_raw).strip()
    if groups_str.startswith("[") and groups_str.endswith("]"):
        groups_str = groups_str[1:-1]
    return [g.strip() for g in groups_str.split(",") if g.strip()] if groups_str else []


class _Unauthorized(Exception):
    """Caller is not an operator."""


def _require_operator(event: dict) -> str:
    """Gate on `connected-services`; return the caller's `sub` for the audit line."""
    claims = _claims(event)
    groups = _parse_groups(claims)
    if _OPERATOR_GROUP not in groups:
        # A refused attempt at a cross-tenant read is worth an audit line too.
        logger.info(
            "subscription audit",
            extra={
                "action": "admin_list_subscriptions",
                "actor": str(claims.get("sub", "") or ""),
                "groups": groups,
                "outcome": "denied",
                "stage": _STAGE,
            },
        )
        raise _Unauthorized(f"'{_OPERATOR_GROUP}' group required")
    if not is_cs_portal_token(claims, cs_portal_client_id()):
        raise _Unauthorized(f"{WRONG_CLIENT}: '{_OPERATOR_GROUP}' needs a CS portal ID token")
    sub = str(claims.get("sub", "") or "").strip()
    if not sub:
        raise _Unauthorized("token carries no 'sub' claim")
    return sub


def _operator_view(item: dict) -> dict:
    """Project a stored subscription to the operator listing shape."""
    view = {field: item.get(field) for field in _RETURNED_FIELDS}
    scope = item.get("vehicle_scope") or set()
    scope = sorted(scope) if isinstance(scope, (set, frozenset)) else list(scope)
    view["vehicle_scope"] = scope
    view["vehicle_scope_count"] = len(scope)
    return view


#: Attributes the Scan reads. Placeholders throughout, because `state` is a
#: DynamoDB reserved word and a mixed expression is easy to get wrong.
_PROJECTED = (*_RETURNED_FIELDS, "vehicle_scope")
_PROJECTION_EXPRESSION = ", ".join(f"#f{i}" for i in range(len(_PROJECTED)))
_PROJECTION_NAMES = {f"#f{i}": name for i, name in enumerate(_PROJECTED)}


def _scan_all(table) -> tuple[list[dict], bool]:
    """Scan the table to exhaustion or `_MAX_ITEMS`; return (items, truncated)."""
    items: list[dict] = []
    kwargs: dict = {
        "ProjectionExpression": _PROJECTION_EXPRESSION,
        "ExpressionAttributeNames": _PROJECTION_NAMES,
    }
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        last_key = resp.get("LastEvaluatedKey")
        if len(items) >= _MAX_ITEMS:
            return items[:_MAX_ITEMS], bool(last_key) or len(items) > _MAX_ITEMS
        if not last_key:
            return items, False
        kwargs["ExclusiveStartKey"] = last_key


def list_all_handler(event: dict, context) -> dict:  # noqa: ANN001
    """List every subscription, newest first, for the operator portal."""
    try:
        actor = _require_operator(event)

        table = _get_ddb_resource().Table(_table_name())
        raw, truncated = _scan_all(table)
        subs = [_operator_view(i) for i in raw]
        subs.sort(key=lambda s: str(s.get("created_at") or ""), reverse=True)

        logger.info(
            "subscription audit",
            extra={
                "action": "admin_list_subscriptions",
                "actor": actor,
                "outcome": "ok",
                "count": len(subs),
                "truncated": truncated,
                "stage": _STAGE,
            },
        )
        return _api_response(
            200,
            {"subscriptions": subs, "count": len(subs), "truncated": truncated},
        )

    except _Unauthorized as exc:
        logger.warning("admin_list_subscriptions denied: %s", exc)
        return _api_response(403, {"error": "Forbidden"})
    except Exception:  # noqa: BLE001
        logger.exception("Internal error in admin_list_subscriptions")
        return _api_response(500, {"error": "Internal server error"})
