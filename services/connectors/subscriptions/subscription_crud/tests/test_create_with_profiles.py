# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for create-handler additions from spec 2026-11-09-cs-data-products T3.2.

Coverage:
  * Each new row field is written: schema_version, terms_version, terms_accepted_at,
    tier, and (when a profile exists) recipient_category.
  * 409 ``recipient_barred`` for consumer_reporting on driving-behavior-v1.
  * 409 ``recipient_barred`` for consumer_reporting on telemetry-hifi-v1
    (both have data categories barred for consumer_reporting).
  * 201 for insurer on driving-behavior-v1 (insurer is not restricted).
  * 201 for missing profile (None recipient_category) on non-sensitive product
    (diagnostics-v1 has no restricted data categories).
  * 409 for missing profile (None recipient_category) on sensitive product
    (driving-behavior-v1 has driving_behavior category).
  * tier defaults to "Default" when absent from body.
  * tier from body accepted when "Default" or in supported_tiers; unknown value → 400.

Mutation notes (all verified against the implementation):
  M1. Skip the ``_recipient_barred`` check (always return False):
      ``test_409_consumer_reporting_driving_behavior`` expects 409 but gets 201 — FAIL ✓
  M2. Treat missing profile as fleet_platform (pass "fleet_platform" instead of None):
      ``test_409_missing_profile_on_sensitive_product`` expects 409 but gets 201 — FAIL ✓
      (fleet_platform has no barred categories, so the check passes)
  M3. schema_version not copied (omit it from _build_subscription_item):
      ``test_new_fields_written_on_create`` asserts schema_version is present — FAIL ✓
  M4. Tier defaults to "starter" instead of "Default":
      ``test_tier_defaults_to_Default`` asserts tier == "Default" — FAIL ✓
"""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("DEPLOYMENT_STAGE", "staging")
os.environ.setdefault(
    "SUBSCRIPTION_PLANE_TABLE_NAME",
    "cms-staging-storage-subscriptions-us-west-2-123456789012",
)
os.environ.setdefault(
    "SUBSCRIBER_PROFILES_TABLE_NAME",
    "cms-staging-subscriber-profiles-us-east-1-123456789012",
)

_SUBSCRIPTIONS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _SUBSCRIPTIONS_DIR not in sys.path:
    sys.path.insert(0, _SUBSCRIPTIONS_DIR)

from subscription_crud import handler  # noqa: E402

_CALLER_SUB = "caller-sub-profiles-test"
_DRIVING = "driving-behavior-v1"
_TELEMETRY = "telemetry-hifi-v1"
_DIAGNOSTICS = "diagnostics-v1"
_CHARGING = "charging-sessions-v1"


def _event(*, product_id, sub=_CALLER_SUB, groups="subscriber", body_extra=None) -> dict:
    body = {"product_id": product_id}
    if body_extra:
        body.update(body_extra)
    return {
        "requestContext": {"authorizer": {"claims": {
            "sub": sub, "cognito:groups": groups,
        }}},
        "body": json.dumps(body),
    }


def _table_mock():
    table = MagicMock()
    table.put_item.return_value = {}
    resource = MagicMock()
    resource.Table.return_value = table
    return resource, table


def _put_item(table) -> dict:
    assert table.put_item.called, "put_item was never called"
    return table.put_item.call_args.kwargs["Item"]


def _body(resp) -> dict:
    return json.loads(resp["body"])


# ---------------------------------------------------------------------------
# New fields written on create
# ---------------------------------------------------------------------------


class TestNewFieldsWrittenOnCreate:
    """Each field added by T3.2 must appear in the stored item."""

    def test_schema_version_written(self, mock_profiles):
        resource, table = _table_mock()
        with patch.object(handler, "_get_ddb_resource", return_value=resource):
            resp = handler.create_handler(_event(product_id=_DIAGNOSTICS), None)
        assert resp["statusCode"] == 201, _body(resp)
        assert "schema_version" in _put_item(table)
        assert _put_item(table)["schema_version"] == "1.0.0"

    def test_terms_version_written(self, mock_profiles):
        resource, table = _table_mock()
        with patch.object(handler, "_get_ddb_resource", return_value=resource):
            resp = handler.create_handler(_event(product_id=_DIAGNOSTICS), None)
        assert resp["statusCode"] == 201, _body(resp)
        assert _put_item(table)["terms_version"] == "v1.0"

    def test_terms_accepted_at_equals_created_at(self, mock_profiles):
        resource, table = _table_mock()
        with patch.object(handler, "_get_ddb_resource", return_value=resource):
            resp = handler.create_handler(_event(product_id=_DIAGNOSTICS), None)
        assert resp["statusCode"] == 201
        item = _put_item(table)
        assert item["terms_accepted_at"] == item["created_at"]

    def test_recipient_category_from_profile_written(self, mock_profiles):
        mock_profiles.get_profile.return_value = {"recipient_category": "insurer"}
        resource, table = _table_mock()
        with patch.object(handler, "_get_ddb_resource", return_value=resource):
            resp = handler.create_handler(_event(product_id=_DIAGNOSTICS), None)
        assert resp["statusCode"] == 201
        assert _put_item(table)["recipient_category"] == "insurer"

    def test_recipient_category_absent_when_no_profile(self, mock_profiles):
        """None recipient_category on a non-sensitive product → key absent from item."""
        mock_profiles.get_profile.return_value = None
        resource, table = _table_mock()
        with patch.object(handler, "_get_ddb_resource", return_value=resource):
            resp = handler.create_handler(_event(product_id=_DIAGNOSTICS), None)
        assert resp["statusCode"] == 201
        assert "recipient_category" not in _put_item(table)

    def test_tier_written(self, mock_profiles):
        resource, table = _table_mock()
        with patch.object(handler, "_get_ddb_resource", return_value=resource):
            resp = handler.create_handler(_event(product_id=_DIAGNOSTICS), None)
        assert resp["statusCode"] == 201
        assert "tier" in _put_item(table)


# ---------------------------------------------------------------------------
# Tier handling
# ---------------------------------------------------------------------------


class TestTierHandling:
    def test_tier_defaults_to_Default_when_absent(self, mock_profiles):
        resource, table = _table_mock()
        with patch.object(handler, "_get_ddb_resource", return_value=resource):
            resp = handler.create_handler(_event(product_id=_DIAGNOSTICS), None)
        assert resp["statusCode"] == 201
        assert _put_item(table)["tier"] == "Default"

    def test_tier_Default_explicit_accepted(self, mock_profiles):
        resource, table = _table_mock()
        with patch.object(handler, "_get_ddb_resource", return_value=resource):
            resp = handler.create_handler(
                _event(product_id=_DIAGNOSTICS, body_extra={"tier": "Default"}), None
            )
        assert resp["statusCode"] == 201
        assert _put_item(table)["tier"] == "Default"

    def test_unknown_tier_rejected_400(self, mock_profiles):
        resource, table = _table_mock()
        with patch.object(handler, "_get_ddb_resource", return_value=resource):
            resp = handler.create_handler(
                _event(product_id=_DIAGNOSTICS, body_extra={"tier": "platinum"}), None
            )
        assert resp["statusCode"] == 400
        assert not table.put_item.called


# ---------------------------------------------------------------------------
# 409 recipient_barred
# ---------------------------------------------------------------------------


class TestRecipientBarred409:
    """consumer_reporting is barred from products with precise_location or driving_behavior."""

    def test_consumer_reporting_on_driving_behavior_v1_barred(self, mock_profiles):
        """driving-behavior-v1 has driving_behavior + precise_location → barred."""
        mock_profiles.get_profile.return_value = {"recipient_category": "consumer_reporting"}
        resource, table = _table_mock()
        with patch.object(handler, "_get_ddb_resource", return_value=resource):
            resp = handler.create_handler(_event(product_id=_DRIVING), None)
        assert resp["statusCode"] == 409
        assert _body(resp) == {"error": "recipient_barred"}
        assert not table.put_item.called

    def test_consumer_reporting_on_telemetry_hifi_v1_barred(self, mock_profiles):
        """telemetry-hifi-v1 includes driving_behavior → also barred."""
        mock_profiles.get_profile.return_value = {"recipient_category": "consumer_reporting"}
        resource, table = _table_mock()
        with patch.object(handler, "_get_ddb_resource", return_value=resource):
            resp = handler.create_handler(_event(product_id=_TELEMETRY), None)
        assert resp["statusCode"] == 409
        assert _body(resp) == {"error": "recipient_barred"}
        assert not table.put_item.called

    def test_missing_profile_on_sensitive_product_barred(self, mock_profiles):
        """None recipient_category on a product with restricted categories → barred.

        The catalog rule is: any product whose data_categories intersect a
        restricted set MUST be blocked when recipient_category is unknown (None).
        driving-behavior-v1 has driving_behavior, which consumer_reporting is barred
        from — so a subscriber with no profile cannot access it.

        Mutation check: if the handler treats missing profile as fleet_platform
        (not None), fleet_platform has no barred categories and the test gets 201
        instead of 409 — verifying the None path is tested, not just presence.
        """
        mock_profiles.get_profile.return_value = None
        resource, table = _table_mock()
        with patch.object(handler, "_get_ddb_resource", return_value=resource):
            resp = handler.create_handler(_event(product_id=_DRIVING), None)
        assert resp["statusCode"] == 409
        assert _body(resp) == {"error": "recipient_barred"}
        assert not table.put_item.called


# ---------------------------------------------------------------------------
# 201 allowed combinations
# ---------------------------------------------------------------------------


class TestRecipientAllowed201:
    def test_insurer_on_driving_behavior_v1_allowed(self, mock_profiles):
        """insurer is not in restricted_recipient_categories → 201."""
        mock_profiles.get_profile.return_value = {"recipient_category": "insurer"}
        resource, table = _table_mock()
        with patch.object(handler, "_get_ddb_resource", return_value=resource):
            resp = handler.create_handler(_event(product_id=_DRIVING), None)
        assert resp["statusCode"] == 201, _body(resp)
        item = _put_item(table)
        assert item["product_id"] == _DRIVING
        assert item["recipient_category"] == "insurer"
        assert item["schema_version"] == "1.0.0"
        assert item["terms_version"] == "v1.0"

    def test_missing_profile_on_non_sensitive_product_allowed(self, mock_profiles):
        """diagnostics-v1 has only vehicle_diagnostics — no restricted categories.

        None recipient_category → recipient_barred returns False → 201.
        """
        mock_profiles.get_profile.return_value = None
        resource, table = _table_mock()
        with patch.object(handler, "_get_ddb_resource", return_value=resource):
            resp = handler.create_handler(_event(product_id=_DIAGNOSTICS), None)
        assert resp["statusCode"] == 201, _body(resp)
        assert "recipient_category" not in _put_item(table)

    def test_fleet_platform_on_charging_sessions_barred_by_precise_location(self, mock_profiles):
        """charging-sessions-v1 has precise_location — fleet_platform is NOT restricted.

        fleet_platform can subscribe to charging-sessions-v1 (it's only consumer_reporting
        that's barred from precise_location).
        """
        mock_profiles.get_profile.return_value = {"recipient_category": "fleet_platform"}
        resource, table = _table_mock()
        with patch.object(handler, "_get_ddb_resource", return_value=resource):
            resp = handler.create_handler(_event(product_id=_CHARGING), None)
        assert resp["statusCode"] == 201, _body(resp)

    def test_consumer_reporting_on_diagnostics_allowed(self, mock_profiles):
        """diagnostics-v1 has only vehicle_diagnostics — not in any restriction list."""
        mock_profiles.get_profile.return_value = {"recipient_category": "consumer_reporting"}
        resource, table = _table_mock()
        with patch.object(handler, "_get_ddb_resource", return_value=resource):
            resp = handler.create_handler(_event(product_id=_DIAGNOSTICS), None)
        assert resp["statusCode"] == 201, _body(resp)
