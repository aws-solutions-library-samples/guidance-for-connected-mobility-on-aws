# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""GET /products — the seeded data-product catalog.

Spec `2026-09-10-cms-connected-services-subscriptions`, T3.5 (Group 3).

The Lambda-bundled `products.json` file is the source of truth (spec D3
seeds the telemetry product only in Group 1; T4.1 / T4.2 add diagnostics
and charging). This route reads that file and returns the catalog so the
frontend can flip its `DataProductsView` off the fixture path.

## Cognito groups

`subscriber` OR `connected-services`. Nothing else, and `platform-admin` is
deliberately not a bypass (spec D6).

The original gate was `subscriber` alone, on the premise that operators "see
the catalog in another surface, if at all". That surface turned out to be the
operator portal's own Data Products screen, which every operator was refused
on. Admitting operators exposes nothing tenant-specific: the response is the
bundled catalog, identical for every caller, and carries no consumer id,
subscription or VIN. See
issues/2026-10-02-cs-operator-screens-call-subscriber-only-routes/.

## No caching in the handler

The Lambda's execution environment caches the file in
`_load_catalog`'s `functools.lru_cache` (same shape as
`subscription_crud`'s implementation) — the catalog cannot change without a
redeploy anyway, so an in-Lambda cache is correct and an external cache
(ElastiCache, DAX) is not warranted at this scale.

## Env vars

    DEPLOYMENT_STAGE, AWS_DEFAULT_REGION

## IAM

    logs:CreateLogGroup, logs:CreateLogStream, logs:PutLogEvents

(No DynamoDB, no S3 — the catalog is bundled with the Lambda.)
"""
from __future__ import annotations

import functools
import json
import logging
import os
import sys

# Ensure _lib is importable in both source-tree and Lambda flat-bundle layouts.
_SUBSCRIPTIONS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SUBSCRIPTIONS_DIR not in sys.path:
    sys.path.insert(0, _SUBSCRIPTIONS_DIR)

from _lib.catalog import CatalogError, validate_catalog  # noqa: E402
from _lib.cors import cors_headers as _cors_headers  # noqa: E402
from _lib.cs_portal_client import (  # noqa: E402
    WRONG_CLIENT,
    cs_portal_client_id,
    is_cs_portal_token,
)

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

#: Sheet fields returned by GET /products (M1). Keeps the response stable:
#: new fields added to the catalog are only visible here when this tuple is updated.
_SHEET_FIELDS: tuple[str, ...] = (
    "product_id",
    "name",
    "status",
    "schema_version",
    "data_category",
    "delivery_profile",
    "source",
    "purpose",
    "personal_data",
    "data_categories",
    "consent_requirement",
    "retention_days",
    "delivery_mode",
    "freshness",
    "terms_version",
    "signals",
    "record_fields",
    "versions",
)

_SUBSCRIBER_GROUP = "subscriber"
_OPERATOR_GROUP = "connected-services"

#: Groups admitted to the catalog. Exact-match membership, never a prefix.
_ALLOWED_GROUPS = frozenset({_SUBSCRIBER_GROUP, _OPERATOR_GROUP})


def _api_response(status_code: int, body: dict) -> dict:
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            # AWS_PROXY returns this verbatim — API Gateway adds no CORS for proxy
            # integrations, so the browser blocks every read while curl sees 200.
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
    groups_raw = claims.get("cognito:groups", "")
    if isinstance(groups_raw, list):
        return [str(g).strip() for g in groups_raw if str(g).strip()]
    groups_str = str(groups_raw).strip()
    if groups_str.startswith("[") and groups_str.endswith("]"):
        groups_str = groups_str[1:-1]
    return [g.strip() for g in groups_str.split(",") if g.strip()] if groups_str else []


class _Unauthorized(Exception):
    """Caller is neither a subscriber nor an operator."""


@functools.lru_cache(maxsize=1)
def _load_catalog() -> dict:
    """Load and validate the bundled product catalog. Fail closed on invalid.

    Supports both source-tree and Lambda flat-bundle layouts
    (issues/2026-09-12-products-catalog-flat-bundle-path-500/).
    Raises CatalogError if the catalog fails validation — caller maps this to 500.

    The path search is inline (not delegated to _lib.catalog.load_catalog) so
    the handler's own path anchoring stays intact in Lambda flat-bundle tests.
    """
    _here = os.path.dirname(os.path.abspath(__file__))
    for path in (
        os.path.join(os.path.dirname(_here), "products.json"),
        os.path.join(_here, "products.json"),
    ):
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
            validate_catalog(doc)
            return doc
    raise FileNotFoundError(
        "products.json not found in source or Lambda-bundle locations"
    )


def _project_sheet(product: dict) -> dict:
    """Return only the M1 sheet fields from a product dict."""
    return {field: product[field] for field in _SHEET_FIELDS if field in product}


def products_handler(event: dict, context) -> dict:  # noqa: ANN001
    """Return the seeded product catalog with M1 sheet fields."""
    try:
        claims = _claims(event)
        groups = _parse_groups(claims)
        if not _ALLOWED_GROUPS.intersection(groups):
            raise _Unauthorized(
                f"one of {sorted(_ALLOWED_GROUPS)} groups required"
            )
        # `subscriber` stays client-agnostic; a grant held only through
        # `connected-services` exists for the CS portal, so it needs that
        # portal's ID token (prompt 302).
        if _SUBSCRIBER_GROUP not in groups and not is_cs_portal_token(
            claims, cs_portal_client_id()
        ):
            raise _Unauthorized(
                f"{WRONG_CLIENT}: '{_OPERATOR_GROUP}' needs a CS portal ID token"
            )

        catalog = _load_catalog()
        return _api_response(200, {
            "catalog_version": catalog.get("catalog_version", "unknown"),
            "purposes": catalog.get("purposes", []),
            "recipient_categories": catalog.get("recipient_categories", []),
            "restricted_recipient_categories": catalog.get(
                "restricted_recipient_categories", {}
            ),
            "products": [_project_sheet(p) for p in catalog.get("products", [])],
        })

    except _Unauthorized as exc:
        logger.warning("products denied: %s", exc)
        return _api_response(403, {"error": "Forbidden"})
    except CatalogError:
        logger.exception("Catalog validation failed — refusing to serve invalid catalog")
        return _api_response(500, {"error": "Internal server error"})
    except Exception:  # noqa: BLE001
        logger.exception("Internal error in products_handler")
        return _api_response(500, {"error": "Internal server error"})
