# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for _lib/delivery_stats.py.

All DDB tests use moto mock_aws with a real table (no MagicMock for DDB).

MUST coverage:
  3. record_pull: counters ADD across two calls same day; VIN sets union;
     expires_at = day + 35 days (epoch s); last_pull_at updated;
     zero withheld writes no withheld_* attribute.
  4. read_window: 7 dicts oldest first; zeros for missing days.
  5. stats_table_name raises when DELIVERY_STATS_TABLE_NAME is unset.

Mutants tried:
  M3. stats SET instead of ADD → test_counters_add_across_two_calls FAILS
  M4. read_window drops empty days → test_read_window_fills_zeros_for_missing_days FAILS
"""
from __future__ import annotations

import os
import unittest.mock as mock
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

from _lib.delivery_stats import STATS_TTL_DAYS, read_window, record_pull, stats_table_name

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TABLE = "test-stats"
SUB_ID = "sub-0001"
PRODUCT_ID = "charging-sessions-v1"
VIN1 = "MRDN0000001000001"
VIN2 = "MRDN0000001000002"
VIN3 = "MRDN0000001000003"

NOW = datetime(2026, 11, 9, 12, 0, 0, tzinfo=timezone.utc)
TODAY = NOW.date()


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------

@pytest.fixture
def ddb():
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(
            TableName=TABLE,
            KeySchema=[
                {"AttributeName": "subscription_id", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "subscription_id", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield client


def _record(client, delivered: int = 10, withheld: dict | None = None,
            now: datetime = NOW, delivered_vins: list | None = None) -> None:
    record_pull(
        client=client, table_name=TABLE, subscription_id=SUB_ID,
        product_id=PRODUCT_ID, now=now, delivered=delivered,
        withheld=withheld or {},
        delivered_vins=delivered_vins or [],
    )


def _get_item(client, day_str: str) -> dict | None:
    from boto3.dynamodb.types import TypeDeserializer
    _d = TypeDeserializer()
    resp = client.get_item(
        TableName=TABLE,
        Key={
            "subscription_id": {"S": SUB_ID},
            "sk": {"S": f"day#{day_str}"},
        },
    )
    if "Item" not in resp:
        return None
    return {k: _d.deserialize(v) for k, v in resp["Item"].items()}


# ---------------------------------------------------------------------------
# MUST 3 — record_pull
# ---------------------------------------------------------------------------

class TestRecordPull:
    def test_counters_add_across_two_calls_same_day(self, ddb):
        """Mutation M3: if SET is used instead of ADD, second call overwrites first.
        First call delivers=5; second call delivers=7; expect total=12."""
        _record(ddb, delivered=5)
        _record(ddb, delivered=7)
        item = _get_item(ddb, TODAY.isoformat())
        assert int(item["delivered"]) == 12   # M3 caught: 12, not 7

    def test_vin_sets_union_across_two_calls(self, ddb):
        """VIN sets from two calls are unioned (ADD SS behaviour)."""
        _record(ddb, delivered=3, withheld={"not_granted": {VIN1: 2, VIN2: 1}})
        _record(ddb, delivered=2, withheld={"not_granted": {VIN3: 2}})
        item = _get_item(ddb, TODAY.isoformat())
        assert int(item["withheld_not_granted"]) == 5  # 3 + 2
        assert set(item["vins_not_granted"]) == {VIN1, VIN2, VIN3}

    def test_expires_at_is_day_plus_35_days(self, ddb):
        """expires_at = midnight UTC of (day + 35) as epoch seconds."""
        _record(ddb)
        item = _get_item(ddb, TODAY.isoformat())
        expire_day = TODAY + timedelta(days=STATS_TTL_DAYS)
        from datetime import datetime, timezone
        expected_epoch = int(
            datetime(expire_day.year, expire_day.month, expire_day.day,
                     tzinfo=timezone.utc).timestamp()
        )
        assert int(item["expires_at"]) == expected_epoch

    def test_last_pull_at_updated(self, ddb):
        """last_pull_at reflects the time of the latest call."""
        earlier = datetime(2026, 11, 9, 8, 0, 0, tzinfo=timezone.utc)
        _record(ddb, now=earlier)
        _record(ddb, now=NOW)
        item = _get_item(ddb, TODAY.isoformat())
        expected_ts = NOW.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        assert item["last_pull_at"] == expected_ts

    def test_zero_withheld_writes_no_withheld_attrs(self, ddb):
        """withheld with all-zero counts must not create withheld_* attributes."""
        _record(ddb, delivered=5, withheld={"not_granted": {}})
        item = _get_item(ddb, TODAY.isoformat())
        assert all(not k.startswith("withheld_") for k in item)
        assert all(not k.startswith("vins_") for k in item)

    def test_zero_count_vins_skipped(self, ddb):
        """Reason with all-zero vin counts → no withheld_* attribute written."""
        _record(ddb, delivered=5, withheld={"not_granted": {VIN1: 0, VIN2: 0}})
        item = _get_item(ddb, TODAY.isoformat())
        assert "withheld_not_granted" not in item

    def test_multiple_reasons_written_correctly(self, ddb):
        _record(ddb, delivered=8, withheld={
            "not_granted": {VIN1: 3},
            "no_consent": {VIN2: 5},
        })
        item = _get_item(ddb, TODAY.isoformat())
        assert int(item["withheld_not_granted"]) == 3
        assert int(item["withheld_no_consent"]) == 5
        assert VIN1 in item["vins_not_granted"]
        assert VIN2 in item["vins_no_consent"]

    def test_product_id_stored(self, ddb):
        _record(ddb)
        item = _get_item(ddb, TODAY.isoformat())
        assert item["product_id"] == PRODUCT_ID

    def test_vins_delivered_unioned_across_two_calls(self, ddb):
        """vins_delivered accumulates across calls via ADD SS.

        Mutant: if SET is used instead of ADD, second call would overwrite the first
        set → {VIN2} instead of {VIN1, VIN2} — test catches it.
        """
        _record(ddb, delivered=3, delivered_vins=[VIN1])
        _record(ddb, delivered=2, delivered_vins=[VIN2])
        item = _get_item(ddb, TODAY.isoformat())
        assert "vins_delivered" in item
        assert set(item["vins_delivered"]) == {VIN1, VIN2}  # union across calls

    def test_vins_delivered_absent_when_empty(self, ddb):
        """No delivered_vins → vins_delivered attribute must not appear."""
        _record(ddb, delivered=5, delivered_vins=[])
        item = _get_item(ddb, TODAY.isoformat())
        assert "vins_delivered" not in item

    def test_vins_delivered_absent_by_default(self, ddb):
        """Calling record_pull with no delivered_vins arg writes no vins_delivered."""
        record_pull(
            client=ddb, table_name=TABLE, subscription_id=SUB_ID,
            product_id=PRODUCT_ID, now=NOW, delivered=1, withheld={},
        )
        item = _get_item(ddb, TODAY.isoformat())
        assert "vins_delivered" not in item


# ---------------------------------------------------------------------------
# MUST 4 — read_window
# ---------------------------------------------------------------------------

class TestReadWindow:
    def test_returns_7_dicts_oldest_first(self, ddb):
        """Mutation M4: if empty days are dropped, len < 7 and test FAILS."""
        # Write only 2 of the 7 days
        day4 = TODAY - timedelta(days=3)
        day7 = TODAY
        _record(ddb, delivered=4, now=datetime(day4.year, day4.month, day4.day,
                                               12, 0, tzinfo=timezone.utc))
        _record(ddb, delivered=7, now=datetime(day7.year, day7.month, day7.day,
                                               12, 0, tzinfo=timezone.utc))

        window = read_window(client=ddb, table_name=TABLE,
                             subscription_id=SUB_ID, end=TODAY)
        assert len(window) == 7                          # M4 caught: not fewer
        # Oldest first: window[0] is 6 days ago
        start_day = TODAY - timedelta(days=6)
        assert window[0]["sk"] == f"day#{start_day.isoformat()}"
        assert window[-1]["sk"] == f"day#{TODAY.isoformat()}"

    def test_zeros_for_missing_days(self, ddb):
        """Missing day entries have delivered=0."""
        _record(ddb, delivered=10)  # only write today
        window = read_window(client=ddb, table_name=TABLE,
                             subscription_id=SUB_ID, end=TODAY)
        missing_days = [d for d in window if d["sk"] != f"day#{TODAY.isoformat()}"]
        assert all(int(d["delivered"]) == 0 for d in missing_days)

    def test_real_days_have_correct_delivered(self, ddb):
        """Days that exist in the table return the actual delivered count."""
        _record(ddb, delivered=42)
        window = read_window(client=ddb, table_name=TABLE,
                             subscription_id=SUB_ID, end=TODAY)
        today_row = next(d for d in window if d["sk"] == f"day#{TODAY.isoformat()}")
        assert int(today_row["delivered"]) == 42

    def test_custom_days_parameter(self, ddb):
        """days=3 returns exactly 3 entries."""
        window = read_window(client=ddb, table_name=TABLE,
                             subscription_id=SUB_ID, end=TODAY, days=3)
        assert len(window) == 3
        start = TODAY - timedelta(days=2)
        assert window[0]["sk"] == f"day#{start.isoformat()}"

    def test_no_rows_returns_all_zeros(self, ddb):
        """With no rows at all, still return 7 zero-filled dicts."""
        window = read_window(client=ddb, table_name=TABLE,
                             subscription_id=SUB_ID, end=TODAY)
        assert len(window) == 7
        assert all(int(d["delivered"]) == 0 for d in window)

    def test_different_subscription_id_isolated(self, ddb):
        """Stats for another subscription don't appear in the window."""
        # Write for a different subscription
        record_pull(client=ddb, table_name=TABLE, subscription_id="sub-OTHER",
                    product_id=PRODUCT_ID, now=NOW, delivered=100, withheld={})
        window = read_window(client=ddb, table_name=TABLE,
                             subscription_id=SUB_ID, end=TODAY)
        assert all(int(d["delivered"]) == 0 for d in window)


# ---------------------------------------------------------------------------
# MUST 5 — stats_table_name
# ---------------------------------------------------------------------------

class TestStatsTableName:
    def test_raises_when_env_unset(self):
        env = {k: v for k, v in os.environ.items() if k != "DELIVERY_STATS_TABLE_NAME"}
        with mock.patch.dict(os.environ, env, clear=True):
            with pytest.raises(RuntimeError, match="DELIVERY_STATS_TABLE_NAME"):
                stats_table_name()

    def test_returns_env_value_when_set(self):
        with mock.patch.dict(os.environ, {"DELIVERY_STATS_TABLE_NAME": "my-stats-table"}):
            assert stats_table_name() == "my-stats-table"
