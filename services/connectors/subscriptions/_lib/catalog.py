# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""_lib/catalog.py — pure catalog loader and validator.

Spec 2026-11-09-cs-data-products D9, M1 (T2.4).

No boto3, no os.environ, no clock reads. The caller (handler.py or tests)
loads the file and passes it in. Default deny on any validation error.

Validation rules (CatalogError on violation):
- Every product must carry: product_id, name, status, schema_version,
  data_category, delivery_profile, source, purpose, personal_data,
  data_categories, consent_requirement, retention_days, delivery_mode,
  freshness, terms_version, signals, record_fields, versions.
- purpose must be in the catalog-level purposes list.
- recipient_categories must all be in the catalog-level list.
- Sensitive categories (precise_location, driving_behavior) require
  consent_requirement == "explicit_purpose" (D7).
- personal_data==True products must NOT have min_group_size.
- personal_data==False (aggregated) products MUST have min_group_size.
- record_fields == "all_stored_fields" is only allowed on telemetry-hifi-v1.
- record_fields list must not contain "fleetId" or "driverId" (D12, Q4).
"""
from __future__ import annotations

import json
import os
from typing import Any

#: Sensitive category names — require explicit_purpose consent (D7).
_SENSITIVE_CATEGORIES: frozenset[str] = frozenset({"precise_location", "driving_behavior"})

#: The only product allowed to use "all_stored_fields" (Q4 / spec Risks).
_ALL_STORED_FIELDS_PRODUCT = "telemetry-hifi-v1"

#: Fields forbidden in any record_fields list (D12, Q4).
_FORBIDDEN_RECORD_FIELDS: frozenset[str] = frozenset({"fleetId", "driverId"})

#: Every field a product entry must carry (M1 sheet fields).
_REQUIRED_PRODUCT_FIELDS: tuple[str, ...] = (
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


class CatalogError(Exception):
    """Raised when the catalog document fails validation."""


def load_catalog() -> dict:
    """Load the bundled product catalog from both known filesystem layouts.

    Supports:
    - Source-tree layout: products.json is one directory above this file's
      package root (services/connectors/subscriptions/products.json).
    - Lambda flat-bundle layout: products.json is co-located with handler.py
      in /var/task/.  We search from the subscriptions root down.

    This mirrors the resolution in `products/handler.py._load_catalog` and
    `subscription_crud/handler.py._load_catalog`, both of which fixed the
    same flat-bundle path defect
    (issues/2026-09-12-products-catalog-flat-bundle-path-500/).

    Raises:
        FileNotFoundError: when no products.json can be found.
        CatalogError: when the loaded document fails validate_catalog().
    """
    # _lib/ lives inside the subscriptions package root, so go up one level.
    _here = os.path.dirname(os.path.abspath(__file__))
    _subscriptions_root = os.path.dirname(_here)

    candidates = (
        # Source-tree: subscriptions/products.json
        os.path.join(_subscriptions_root, "products.json"),
        # Lambda flat-bundle: products.json co-located with handler.py
        # (handler.py lives one level below subscriptions root in Lambda)
        os.path.join(_here, "products.json"),
    )
    for path in candidates:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
            validate_catalog(doc)
            return doc

    raise FileNotFoundError(
        "products.json not found in source-tree or Lambda-bundle locations"
    )


def validate_catalog(doc: dict) -> None:
    """Validate *doc* against the catalog rules; raise CatalogError on any violation.

    Rules:
    1. Every product must carry every field in _REQUIRED_PRODUCT_FIELDS.
    2. Each product's purpose must be in doc["purposes"].
    3. Each value in doc["recipient_categories"] must be a known category type
       (the catalog is self-referential: it defines the valid set).
    4. Sensitive categories require consent_requirement == "explicit_purpose".
    5. personal_data==True products must NOT have min_group_size.
    6. personal_data==False products MUST have min_group_size.
    7. record_fields == "all_stored_fields" only on telemetry-hifi-v1.
    8. record_fields list must not contain "fleetId" or "driverId".

    Args:
        doc: Parsed catalog dict (from products.json).

    Raises:
        CatalogError: on the first violation found.
    """
    if not isinstance(doc, dict):
        raise CatalogError("catalog document must be a JSON object")

    valid_purposes = set(doc.get("purposes") or [])
    valid_recipient_categories = set(doc.get("recipient_categories") or [])

    # Validate recipient categories are internally consistent (each listed
    # category must exist in the valid set — they define themselves).
    for cat in doc.get("recipient_categories") or []:
        if cat not in valid_recipient_categories:
            raise CatalogError(
                f"recipient_category {cat!r} not in catalog recipient_categories"
            )

    for product in doc.get("products") or []:
        pid = product.get("product_id", "<unknown>")

        # Rule 1: required fields
        for field in _REQUIRED_PRODUCT_FIELDS:
            if field not in product:
                raise CatalogError(
                    f"product {pid!r}: missing required field {field!r}"
                )

        # Rule 2: valid purpose
        purpose = product["purpose"]
        if purpose not in valid_purposes:
            raise CatalogError(
                f"product {pid!r}: unknown purpose {purpose!r}; "
                f"valid: {sorted(valid_purposes)}"
            )

        # Rule 4: sensitive categories require explicit_purpose
        data_categories = product["data_categories"]
        has_sensitive = any(c in _SENSITIVE_CATEGORIES for c in data_categories)
        consent_req = product["consent_requirement"]
        if has_sensitive and consent_req != "explicit_purpose":
            raise CatalogError(
                f"product {pid!r}: sensitive data categories {data_categories!r} "
                f"require consent_requirement='explicit_purpose', got {consent_req!r}"
            )

        # Rule 5 & 6: min_group_size ↔ personal_data
        personal = product["personal_data"]
        has_min_group = "min_group_size" in product
        if personal and has_min_group:
            raise CatalogError(
                f"product {pid!r}: personal_data=True products must not have min_group_size"
            )
        if not personal and not has_min_group:
            raise CatalogError(
                f"product {pid!r}: personal_data=False (aggregated) products must have min_group_size"
            )

        # Rule 7: all_stored_fields only on telemetry-hifi-v1
        record_fields = product["record_fields"]
        if record_fields == "all_stored_fields" and pid != _ALL_STORED_FIELDS_PRODUCT:
            raise CatalogError(
                f"product {pid!r}: record_fields='all_stored_fields' is only "
                f"permitted on {_ALL_STORED_FIELDS_PRODUCT!r}"
            )

        # Rule 8: forbidden fields in record_fields list
        if isinstance(record_fields, list):
            forbidden_present = _FORBIDDEN_RECORD_FIELDS.intersection(record_fields)
            if forbidden_present:
                raise CatalogError(
                    f"product {pid!r}: record_fields contains forbidden attributes "
                    f"{sorted(forbidden_present)!r} (fleetId/driverId must not be served)"
                )


def restrictions(doc: dict) -> dict[str, list[str]]:
    """Return the restricted_recipient_categories map from the catalog.

    Returns the map of {recipient_category: [data_category, ...]} pairs that
    are barred, or an empty dict if none are defined.

    Args:
        doc: Parsed and validated catalog dict.

    Returns:
        dict mapping each barred recipient category to its barred data categories.
    """
    restricted = dict(doc.get("restricted_recipient_categories") or {})
    # One key per known recipient category, so the rule can tell an unknown
    # category from an unrestricted one (decisions.md 2026-11-09 ~23:10Z item 3).
    out = {str(c): list(restricted.get(c, [])) for c in doc.get("recipient_categories") or ()}
    for c, cats in restricted.items():
        out.setdefault(str(c), list(cats))
    return out


def project_record(product: dict, item: dict) -> dict:
    """Project *item* to the fields declared in *product*'s record_fields.

    - If record_fields == "all_stored_fields": return a copy of item as-is.
    - If record_fields is a list: return only those keys present in item,
      always including "vin" even if omitted from the list.
    - Keys in the list that are absent from item are silently omitted (not
      added as None) — the subscriber sees what was stored.
    - "fleetId" and "driverId" are stripped from the output regardless of the
      record_fields declaration (D12, Q4 defence-in-depth), at every depth:
      a producer that nests them inside `signals` (or any other map or list)
      does not release them either (row "Nested ids in signals", 2026-11-10).

    Args:
        product: A validated product dict from the catalog.
        item: A DynamoDB item dict (already deserialized to Python types).

    Returns:
        Projected dict safe to hand to the subscriber. *item* is not mutated.
    """
    record_fields = product.get("record_fields")

    if record_fields == "all_stored_fields":
        result = dict(item)
    elif isinstance(record_fields, list):
        # Build an allowlist that always includes vin.
        keys_wanted: set[str] = set(record_fields) | {"vin"}
        result = {k: v for k, v in item.items() if k in keys_wanted}
    else:
        # Unknown shape — return empty to fail safe.
        result = {}

    # Defence-in-depth: strip forbidden fields regardless of record_fields, at
    # the top level and inside every nested map or list.
    return _without_forbidden(result)


def _without_forbidden(value):
    """A copy of *value* with `_FORBIDDEN_RECORD_FIELDS` keys removed from every map in it.

    Maps and lists are rebuilt, never edited in place, so the stored row the
    handler read is left as it was. Other values (strings, numbers, sets) are
    returned as they are.
    """
    if isinstance(value, dict):
        return {k: _without_forbidden(v) for k, v in value.items()
                if k not in _FORBIDDEN_RECORD_FIELDS}
    if isinstance(value, list):
        return [_without_forbidden(v) for v in value]
    return value
