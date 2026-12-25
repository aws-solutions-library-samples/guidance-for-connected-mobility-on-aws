# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for `_lib/catalog.py` — spec 2026-11-09-cs-data-products T2.4.

Covers:
- Each validation refusal (CatalogError on each invalid shape).
- project_record: list projection, all_stored_fields copy, forbidden field stripping.
- The real products.json validates without error.
- restrictions() returns the FTC-style restricted map.

Mutants attempted and caught (see task 2.4 in tasks.md):
1. Allow blanket consent on a sensitive product
   → changed: `if has_sensitive and consent_req != "explicit_purpose"` → `if False`
   → test_sensitive_category_requires_explicit_purpose_consent FAILS ✓
2. Drop the fleetId/driverId check
   → removed the `_FORBIDDEN_RECORD_FIELDS` strip in project_record
   → test_projection_strips_fleet_and_driver_id FAILS ✓
3. Let projection pass unknown keys
   → changed: `keys_wanted = set(record_fields) | {"vin"}` to return entire item
   → test_projection_drops_unlisted_keys FAILS ✓
4. Allow all_stored_fields anywhere
   → changed: condition `pid != _ALL_STORED_FIELDS_PRODUCT` → `False`
   → test_all_stored_fields_only_on_telemetry_hifi FAILS ✓
"""
import copy
import json
import os
import sys

import pytest

_SUBSCRIPTIONS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _SUBSCRIPTIONS_DIR not in sys.path:
    sys.path.insert(0, _SUBSCRIPTIONS_DIR)

from _lib.catalog import (  # noqa: E402
    CatalogError,
    load_catalog,
    project_record,
    restrictions,
    validate_catalog,
)

# ---------------------------------------------------------------------------
# Fixtures — a minimal valid catalog and a minimal valid product
# ---------------------------------------------------------------------------

_MINIMAL_CATALOG = {
    "catalog_version": "2.0.0",
    "purposes": ["fleet_operations", "insurance", "energy_and_charging", "service_and_repair", "mapping"],
    "recipient_categories": ["fleet_platform", "insurer", "energy_partner", "repair_network", "consumer_reporting"],
    "restricted_recipient_categories": {"consumer_reporting": ["precise_location", "driving_behavior"]},
    "products": [],
}

_MINIMAL_PERSONAL_PRODUCT = {
    "product_id": "test-personal-v1",
    "name": "Test Personal Product",
    "status": "active",
    "schema_version": "1.0.0",
    "data_category": "vehicle_telemetry",
    "delivery_profile": {"frequency": "low", "fidelity": "standard"},
    "source": "telemetry",
    "purpose": "fleet_operations",
    "personal_data": True,
    "data_categories": ["vehicle_telemetry"],
    "consent_requirement": "standard",
    "retention_days": 90,
    "delivery_mode": "rest_pull",
    "freshness": "near-real-time",
    "terms_version": "v1.0",
    "signals": [],
    "record_fields": ["vin", "vehicleId", "timestamp"],
    "versions": [{"schema_version": "1.0.0", "released_at": "2024-01-01", "changes": ["initial"]}],
}

_MINIMAL_AGGREGATED_PRODUCT = {
    **_MINIMAL_PERSONAL_PRODUCT,
    "product_id": "test-agg-v1",
    "name": "Test Aggregated Product",
    "personal_data": False,
    "consent_requirement": "none",
    "min_group_size": 5,
    "record_fields": ["region", "count", "avg_score"],
}


def _catalog_with(*products):
    doc = copy.deepcopy(_MINIMAL_CATALOG)
    doc["products"] = list(products)
    return doc


def _personal_product(**overrides):
    p = copy.deepcopy(_MINIMAL_PERSONAL_PRODUCT)
    p.update(overrides)
    return p


def _aggregated_product(**overrides):
    p = copy.deepcopy(_MINIMAL_AGGREGATED_PRODUCT)
    p.update(overrides)
    return p


# ---------------------------------------------------------------------------
# TestValidateCatalog — each refusal
# ---------------------------------------------------------------------------

class TestValidateCatalog:

    def test_valid_empty_catalog_passes(self):
        validate_catalog(copy.deepcopy(_MINIMAL_CATALOG))

    def test_valid_personal_product_passes(self):
        validate_catalog(_catalog_with(_personal_product()))

    def test_valid_aggregated_product_passes(self):
        validate_catalog(_catalog_with(_aggregated_product()))

    # Rule 1: missing required fields
    @pytest.mark.parametrize("missing_field", [
        "product_id", "name", "status", "schema_version", "data_category",
        "delivery_profile", "source", "purpose", "personal_data",
        "data_categories", "consent_requirement", "retention_days",
        "delivery_mode", "freshness", "terms_version", "signals",
        "record_fields", "versions",
    ])
    def test_missing_required_field_raises(self, missing_field):
        product = _personal_product()
        del product[missing_field]
        with pytest.raises(CatalogError, match=missing_field):
            validate_catalog(_catalog_with(product))

    # Rule 2: unknown purpose
    def test_unknown_purpose_raises(self):
        product = _personal_product(purpose="nonexistent_purpose")
        with pytest.raises(CatalogError, match="unknown purpose"):
            validate_catalog(_catalog_with(product))

    # Rule 4: sensitive category requires explicit_purpose
    def test_sensitive_category_requires_explicit_purpose_consent(self):
        """Mutation guard: changing the condition to `if False` makes this fail."""
        product = _personal_product(
            data_categories=["precise_location"],
            consent_requirement="standard",
        )
        with pytest.raises(CatalogError, match="explicit_purpose"):
            validate_catalog(_catalog_with(product))

    def test_sensitive_driving_behavior_requires_explicit_purpose(self):
        product = _personal_product(
            data_categories=["driving_behavior"],
            consent_requirement="standard",
        )
        with pytest.raises(CatalogError, match="explicit_purpose"):
            validate_catalog(_catalog_with(product))

    def test_sensitive_category_with_explicit_purpose_passes(self):
        product = _personal_product(
            data_categories=["precise_location"],
            consent_requirement="explicit_purpose",
        )
        validate_catalog(_catalog_with(product))

    def test_non_sensitive_category_allows_standard_consent(self):
        product = _personal_product(
            data_categories=["vehicle_telemetry"],
            consent_requirement="standard",
        )
        validate_catalog(_catalog_with(product))

    # Rule 5: personal product must not have min_group_size
    def test_personal_product_with_min_group_size_raises(self):
        product = _personal_product(min_group_size=5)
        with pytest.raises(CatalogError, match="min_group_size"):
            validate_catalog(_catalog_with(product))

    # Rule 6: aggregated product must have min_group_size
    def test_aggregated_product_without_min_group_size_raises(self):
        product = _aggregated_product()
        del product["min_group_size"]
        with pytest.raises(CatalogError, match="min_group_size"):
            validate_catalog(_catalog_with(product))

    # Rule 7: all_stored_fields only on telemetry-hifi-v1
    def test_all_stored_fields_only_on_telemetry_hifi(self):
        """Mutation guard: removing the product_id check makes this fail."""
        product = _personal_product(
            product_id="diagnostics-v1",
            record_fields="all_stored_fields",
        )
        with pytest.raises(CatalogError, match="all_stored_fields"):
            validate_catalog(_catalog_with(product))

    def test_all_stored_fields_permitted_on_telemetry_hifi(self):
        product = _personal_product(
            product_id="telemetry-hifi-v1",
            record_fields="all_stored_fields",
            data_categories=["vehicle_telemetry", "precise_location", "driving_behavior"],
            consent_requirement="explicit_purpose",
        )
        validate_catalog(_catalog_with(product))

    # Rule 8: fleetId / driverId forbidden in record_fields
    def test_fleet_id_in_record_fields_raises(self):
        product = _personal_product(record_fields=["vin", "vehicleId", "fleetId"])
        with pytest.raises(CatalogError, match="fleetId"):
            validate_catalog(_catalog_with(product))

    def test_driver_id_in_record_fields_raises(self):
        product = _personal_product(record_fields=["vin", "vehicleId", "driverId"])
        with pytest.raises(CatalogError, match="driverId"):
            validate_catalog(_catalog_with(product))

    def test_both_forbidden_fields_raises(self):
        product = _personal_product(record_fields=["vin", "fleetId", "driverId"])
        with pytest.raises(CatalogError):
            validate_catalog(_catalog_with(product))


# ---------------------------------------------------------------------------
# TestProjectRecord — projection, all_stored_fields, forbidden field strip
# ---------------------------------------------------------------------------

class TestProjectRecord:

    def _product_with_fields(self, record_fields):
        return _personal_product(record_fields=record_fields)

    def test_list_projection_keeps_only_listed_keys(self):
        """Mutation guard: returning the whole item makes this fail."""
        product = self._product_with_fields(["vin", "timestamp"])
        item = {"vin": "VIN1", "timestamp": 123, "extra_field": "secret"}
        result = project_record(product, item)
        assert result == {"vin": "VIN1", "timestamp": 123}
        assert "extra_field" not in result

    def test_projection_drops_unlisted_keys(self):
        """Extra keys in item not in record_fields are dropped."""
        product = self._product_with_fields(["vin", "vehicleId"])
        item = {"vin": "VIN1", "vehicleId": "VID1", "alertId": "A1", "severity": "HIGH"}
        result = project_record(product, item)
        assert set(result.keys()) == {"vin", "vehicleId"}

    def test_projection_always_includes_vin(self):
        """vin is always included even when omitted from record_fields list."""
        product = self._product_with_fields(["vehicleId", "timestamp"])
        item = {"vin": "VIN1", "vehicleId": "VID1", "timestamp": 999}
        result = project_record(product, item)
        assert "vin" in result

    def test_projection_silently_omits_absent_keys(self):
        """Keys in record_fields that aren't in item are omitted, not set to None."""
        product = self._product_with_fields(["vin", "estimatedCost"])
        item = {"vin": "VIN1"}
        result = project_record(product, item)
        assert "estimatedCost" not in result
        assert result == {"vin": "VIN1"}

    def test_all_stored_fields_returns_full_copy(self):
        product = _personal_product(
            product_id="telemetry-hifi-v1",
            record_fields="all_stored_fields",
        )
        item = {"vin": "VIN1", "timestamp": 123, "signals": {"speed": 55}}
        result = project_record(product, item)
        assert result == item
        # Must be a copy, not the same object
        assert result is not item

    def test_all_stored_fields_strips_forbidden_fields(self):
        """Defence-in-depth: even all_stored_fields cannot leak fleetId/driverId."""
        product = _personal_product(
            product_id="telemetry-hifi-v1",
            record_fields="all_stored_fields",
        )
        item = {"vin": "VIN1", "fleetId": "FLEET1", "driverId": "DRIVER1", "signals": {}}
        result = project_record(product, item)
        assert "fleetId" not in result
        assert "driverId" not in result

    def test_ids_nested_in_signals_are_stripped(self):
        """Row "Nested ids in signals" (2026-11-10): a producer that writes the ids inside an
        existing `signals` map must not release them; the stored row is left as it was."""
        product = _personal_product(
            product_id="telemetry-hifi-v1",
            record_fields="all_stored_fields",
        )
        item = {"vin": "VIN1", "timestamp": 1,
                "signals": {"speed": 55, "fleetId": "FLEET1", "driverId": "DRIVER1"}}
        stored = copy.deepcopy(item)
        result = project_record(product, item)
        assert result == {"vin": "VIN1", "timestamp": 1, "signals": {"speed": 55}}
        assert item == stored, "the stored row is not mutated"

    def test_ids_nested_deeper_or_in_lists_are_stripped(self):
        product = self._product_with_fields(["vin", "signals", "events"])
        item = {"vin": "VIN1",
                "signals": {"cabin": {"driverId": "D", "temp": 20}},
                "events": [{"fleetId": "F", "code": "P0300"}, "plain"]}
        stored = copy.deepcopy(item)
        result = project_record(product, item)
        assert result == {"vin": "VIN1", "signals": {"cabin": {"temp": 20}},
                          "events": [{"code": "P0300"}, "plain"]}
        assert item == stored, "the stored row is not mutated, at any depth"

    def test_listed_projection_strips_ids_nested_in_signals(self):
        product = self._product_with_fields(["vin", "signals"])
        item = {"vin": "VIN1", "signals": {"speed": 3, "driverId": "D"}}
        assert project_record(product, item) == {"vin": "VIN1", "signals": {"speed": 3}}

    def test_projection_strips_fleet_and_driver_id(self):
        """Mutation guard: removing the forbidden-field strip makes this fail.

        Even if record_fields explicitly lists them (which validate_catalog
        would have rejected), project_record strips them as defence-in-depth.
        """
        product = self._product_with_fields(["vin", "vehicleId", "fleetId", "driverId"])
        item = {"vin": "VIN1", "vehicleId": "VID1", "fleetId": "FLEET1", "driverId": "DRV1"}
        result = project_record(product, item)
        assert "fleetId" not in result
        assert "driverId" not in result
        assert "vin" in result
        assert "vehicleId" in result

    def test_projection_does_not_mutate_input_item(self):
        """project_record must not modify the caller's item dict."""
        product = self._product_with_fields(["vin"])
        item = {"vin": "VIN1", "extra": "value"}
        original = dict(item)
        project_record(product, item)
        assert item == original


# ---------------------------------------------------------------------------
# TestRestrictions
# ---------------------------------------------------------------------------

class TestRestrictions:

    def test_returns_restricted_map(self):
        doc = copy.deepcopy(_MINIMAL_CATALOG)
        result = restrictions(doc)
        # One key per known recipient category; only consumer_reporting is barred.
        assert result == {c: [] for c in doc["recipient_categories"] if c != "consumer_reporting"} | {
            "consumer_reporting": ["precise_location", "driving_behavior"]}

    def test_known_categories_only_when_no_rule(self):
        doc = copy.deepcopy(_MINIMAL_CATALOG)
        del doc["restricted_recipient_categories"]
        result = restrictions(doc)
        assert result == {c: [] for c in doc["recipient_categories"]}

    def test_returns_copy_not_same_object(self):
        doc = copy.deepcopy(_MINIMAL_CATALOG)
        result = restrictions(doc)
        result["consumer_reporting"] = []
        # Original should be unchanged
        assert doc["restricted_recipient_categories"] == {
            "consumer_reporting": ["precise_location", "driving_behavior"]
        }


# ---------------------------------------------------------------------------
# TestRealProductsJsonValidates — the real catalog must be valid
# ---------------------------------------------------------------------------

class TestRealProductsJsonValidates:

    def test_real_products_json_validates(self):
        """The actual products.json on disk must pass validate_catalog with no error."""
        catalog = load_catalog()
        # load_catalog already calls validate_catalog; if we get here it passed.
        assert catalog["catalog_version"] == "2.0.0"

    def test_real_catalog_has_all_four_products(self):
        catalog = load_catalog()
        pids = {p["product_id"] for p in catalog["products"]}
        assert pids == {
            "telemetry-hifi-v1",
            "diagnostics-v1",
            "charging-sessions-v1",
            "driving-behavior-v1",
        }

    def test_real_catalog_has_purposes_and_recipient_categories(self):
        catalog = load_catalog()
        assert "fleet_operations" in catalog["purposes"]
        assert "insurance" in catalog["purposes"]
        assert "consumer_reporting" in catalog["recipient_categories"]

    def test_real_catalog_restrictions_match_d9(self):
        catalog = load_catalog()
        r = restrictions(catalog)
        assert set(r.get("consumer_reporting", [])) == {"precise_location", "driving_behavior"}

    def test_driving_behavior_v1_has_explicit_purpose_consent(self):
        catalog = load_catalog()
        product = next(
            (p for p in catalog["products"] if p["product_id"] == "driving-behavior-v1"),
            None,
        )
        assert product is not None
        assert product["consent_requirement"] == "explicit_purpose"
        assert "driving_behavior" in product["data_categories"]
        assert product["purpose"] == "insurance"

    def test_no_product_except_telemetry_has_all_stored_fields(self):
        catalog = load_catalog()
        for product in catalog["products"]:
            if product["product_id"] != "telemetry-hifi-v1":
                assert product["record_fields"] != "all_stored_fields", (
                    f"{product['product_id']} must not use all_stored_fields"
                )

    def test_no_record_fields_list_contains_fleet_or_driver_id(self):
        catalog = load_catalog()
        for product in catalog["products"]:
            rf = product["record_fields"]
            if isinstance(rf, list):
                assert "fleetId" not in rf, f"{product['product_id']} record_fields contains fleetId"
                assert "driverId" not in rf, f"{product['product_id']} record_fields contains driverId"

    def test_each_product_has_all_sheet_fields(self):
        """Every product must carry the M1 sheet fields."""
        required = {
            "product_id", "name", "status", "schema_version", "data_category",
            "delivery_profile", "source", "purpose", "personal_data",
            "data_categories", "consent_requirement", "retention_days",
            "delivery_mode", "freshness", "terms_version", "signals",
            "record_fields", "versions",
        }
        catalog = load_catalog()
        for product in catalog["products"]:
            missing = required - set(product.keys())
            assert not missing, (
                f"{product.get('product_id')!r} missing sheet fields: {sorted(missing)}"
            )
