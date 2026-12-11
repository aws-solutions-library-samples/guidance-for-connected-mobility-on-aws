# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for _lib/profiles.py — spec 2026-11-09-cs-data-products T3.2.

All DDB tests use moto mock_aws with a real table (no MagicMock for DDB), so the
serialisation/deserialisation round-trip is exercised.

Must-cover:
  1. put/get round-trip stores all fields.
  2. get_profile returns None for unknown consumer_id.
  3. get_profiles returns all matching items; missing IDs absent, not None.
  4. get_profiles empty sequence returns {}.
  5. Unknown recipient_category rejected with ProfileValidationError.
  6. Label not matching pattern rejected.
  7. Email-shaped label rejected (specific error message).
  8. Label exactly 60 chars accepted; 61 chars rejected.
  9. profiles_table_name() raises RuntimeError when env var unset.
 10. profiles_table_name() returns value when set.

Mutation notes (verified in the implementation):
  M1. skip validate_profile_inputs in put_profile → test_unknown_recipient_category_rejected
      still calls put_profile; if the check is absent the DDB write proceeds and no
      exception is raised — the test fails because no ProfileValidationError was raised.
  M2. return "fleet_platform" instead of the actual recipient_category from get_profile →
      test_round_trip asserts the stored value, which would then differ; test fails.
"""
from __future__ import annotations

import os

import boto3
import pytest
from moto import mock_aws

from _lib.profiles import (
    VALID_RECIPIENT_CATEGORIES,
    ProfileValidationError,
    get_profile,
    get_profiles,
    profiles_table_name,
    put_profile,
)

# ---------------------------------------------------------------------------
# Shared fixtures / constants
# ---------------------------------------------------------------------------

TABLE = "test-subscriber-profiles"
NOW = "2026-11-09T12:00:00.000Z"


@pytest.fixture
def ddb():
    """Real moto DynamoDB client with the profiles table already created."""
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "subscriber_id", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "subscriber_id", "AttributeType": "S"}
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield client


# ---------------------------------------------------------------------------
# put_profile / get_profile
# ---------------------------------------------------------------------------


class TestPutGetProfile:
    def test_round_trip_stores_all_fields(self, ddb):
        put_profile(
            client=ddb,
            table_name=TABLE,
            consumer_id="sub-000001",
            label="Acme Insurance Ltd",
            recipient_category="insurer",
            now=NOW,
        )
        item = get_profile(client=ddb, table_name=TABLE, consumer_id="sub-000001")
        assert item is not None
        assert item["subscriber_id"] == "sub-000001"
        assert item["label"] == "Acme Insurance Ltd"
        assert item["recipient_category"] == "insurer"
        assert item["created_at"] == NOW
        assert item["updated_at"] == NOW

    def test_get_profile_returns_none_for_unknown(self, ddb):
        result = get_profile(client=ddb, table_name=TABLE, consumer_id="no-such-sub")
        assert result is None

    def test_put_replaces_existing_profile(self, ddb):
        """put_profile is a full replace (PutItem, not UpdateItem)."""
        put_profile(
            client=ddb, table_name=TABLE, consumer_id="sub-r",
            label="Old Name", recipient_category="fleet_platform", now=NOW,
        )
        put_profile(
            client=ddb, table_name=TABLE, consumer_id="sub-r",
            label="New Name", recipient_category="energy_partner", now=NOW,
        )
        item = get_profile(client=ddb, table_name=TABLE, consumer_id="sub-r")
        assert item["label"] == "New Name"
        assert item["recipient_category"] == "energy_partner"

    @pytest.mark.parametrize("cat", sorted(VALID_RECIPIENT_CATEGORIES))
    def test_all_valid_recipient_categories_accepted(self, ddb, cat):
        put_profile(
            client=ddb, table_name=TABLE,
            consumer_id=f"sub-{cat}",
            label="Test Corp", recipient_category=cat, now=NOW,
        )
        item = get_profile(client=ddb, table_name=TABLE, consumer_id=f"sub-{cat}")
        assert item["recipient_category"] == cat


# ---------------------------------------------------------------------------
# get_profiles (batch)
# ---------------------------------------------------------------------------


class TestGetProfiles:
    def test_batch_returns_all_existing_profiles(self, ddb):
        for i, cat in enumerate(["insurer", "fleet_platform", "repair_network"]):
            put_profile(
                client=ddb, table_name=TABLE, consumer_id=f"sub-b{i}",
                label="Corp", recipient_category=cat, now=NOW,
            )
        result = get_profiles(
            client=ddb, table_name=TABLE,
            consumer_ids=["sub-b0", "sub-b1", "sub-b2"],
        )
        assert len(result) == 3
        assert result["sub-b0"]["recipient_category"] == "insurer"
        assert result["sub-b1"]["recipient_category"] == "fleet_platform"
        assert result["sub-b2"]["recipient_category"] == "repair_network"

    def test_missing_consumer_id_is_absent_not_none(self, ddb):
        put_profile(
            client=ddb, table_name=TABLE, consumer_id="sub-present",
            label="Present", recipient_category="fleet_platform", now=NOW,
        )
        result = get_profiles(
            client=ddb, table_name=TABLE,
            consumer_ids=["sub-present", "sub-missing"],
        )
        assert "sub-present" in result
        assert "sub-missing" not in result

    def test_empty_sequence_returns_empty_dict(self, ddb):
        result = get_profiles(client=ddb, table_name=TABLE, consumer_ids=[])
        assert result == {}

    def test_all_missing_returns_empty_dict(self, ddb):
        result = get_profiles(
            client=ddb, table_name=TABLE, consumer_ids=["ghost-1", "ghost-2"],
        )
        assert result == {}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


class TestValidation:
    def test_unknown_recipient_category_rejected(self, ddb):
        with pytest.raises(ProfileValidationError, match="unknown recipient_category"):
            put_profile(
                client=ddb, table_name=TABLE, consumer_id="sub-v",
                label="Good Label", recipient_category="hacker_category", now=NOW,
            )

    def test_label_failing_pattern_rejected(self, ddb):
        """Characters outside the allowed set (e.g. '<', '>') must be rejected."""
        with pytest.raises(ProfileValidationError, match="pattern"):
            put_profile(
                client=ddb, table_name=TABLE, consumer_id="sub-v",
                label="Bad <script>", recipient_category="insurer", now=NOW,
            )

    def test_email_shaped_label_rejected(self, ddb):
        """'@' is outside the allowed charset, but we give a specific error for emails."""
        with pytest.raises(ProfileValidationError, match="email"):
            put_profile(
                client=ddb, table_name=TABLE, consumer_id="sub-v",
                label="alice@example.com", recipient_category="insurer", now=NOW,
            )

    def test_label_exactly_60_chars_accepted(self, ddb):
        put_profile(
            client=ddb, table_name=TABLE, consumer_id="sub-60",
            label="A" * 60, recipient_category="fleet_platform", now=NOW,
        )
        item = get_profile(client=ddb, table_name=TABLE, consumer_id="sub-60")
        assert item is not None

    def test_label_61_chars_rejected(self, ddb):
        with pytest.raises(ProfileValidationError, match="pattern"):
            put_profile(
                client=ddb, table_name=TABLE, consumer_id="sub-61",
                label="A" * 61, recipient_category="fleet_platform", now=NOW,
            )

    def test_label_empty_rejected(self, ddb):
        with pytest.raises(ProfileValidationError, match="pattern"):
            put_profile(
                client=ddb, table_name=TABLE, consumer_id="sub-e",
                label="", recipient_category="fleet_platform", now=NOW,
            )

    def test_label_with_allowed_special_chars_accepted(self, ddb):
        """The label pattern allows spaces, parentheses, ampersand, comma, period, slash, dash."""
        for label in [
            "Acme & Sons",
            "Fleet (Europe) Ltd",
            "A/B Insurer, Inc.",
            "Top-tier Fleet",
        ]:
            put_profile(
                client=ddb, table_name=TABLE, consumer_id=f"sub-{label[:4]}",
                label=label, recipient_category="insurer", now=NOW,
            )

    def test_validation_happens_before_ddb_write(self, ddb):
        """If validation fails, no item should be written to DDB."""
        try:
            put_profile(
                client=ddb, table_name=TABLE, consumer_id="sub-nw",
                label="Bad<Label>", recipient_category="insurer", now=NOW,
            )
        except ProfileValidationError:
            pass
        item = get_profile(client=ddb, table_name=TABLE, consumer_id="sub-nw")
        assert item is None, "DDB write occurred despite validation failure"


# ---------------------------------------------------------------------------
# profiles_table_name env helper
# ---------------------------------------------------------------------------


class TestProfilesTableName:
    def test_raises_runtime_error_when_env_var_unset(self, monkeypatch):
        monkeypatch.delenv("SUBSCRIBER_PROFILES_TABLE_NAME", raising=False)
        with pytest.raises(RuntimeError, match="SUBSCRIBER_PROFILES_TABLE_NAME"):
            profiles_table_name()

    def test_returns_value_when_set(self, monkeypatch):
        monkeypatch.setenv("SUBSCRIBER_PROFILES_TABLE_NAME", "cms-staging-profiles-us-east-1-123")
        assert profiles_table_name() == "cms-staging-profiles-us-east-1-123"

    def test_strips_whitespace(self, monkeypatch):
        monkeypatch.setenv("SUBSCRIBER_PROFILES_TABLE_NAME", "  my-table  ")
        assert profiles_table_name() == "my-table"

    def test_empty_string_raises(self, monkeypatch):
        monkeypatch.setenv("SUBSCRIBER_PROFILES_TABLE_NAME", "")
        with pytest.raises(RuntimeError):
            profiles_table_name()

    def test_whitespace_only_raises(self, monkeypatch):
        monkeypatch.setenv("SUBSCRIBER_PROFILES_TABLE_NAME", "   ")
        with pytest.raises(RuntimeError):
            profiles_table_name()
