# SPDX-License-Identifier: Apache-2.0
"""New geofence rows carry no `ttl` (spec 2026-12-12-geofencing T1.2; issues/2026-12-12-geofence-rows-90-day-ttl/).

The table's TTL is enabled on `ttl`, so any `ttl` on a fence row deletes the fence.

Mutation (mutation-record-g1.md): re-add `'ttl': int(time.time()) + 90 * 86400` to
`_create_geofence` -> test_created_row_has_no_ttl fails.
"""
from __future__ import annotations

import os

import boto3
import pytest
from moto import mock_aws

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")

TABLE = "cms-test-storage-geofences"


@pytest.fixture
def mod(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_STAGE", "test")
    monkeypatch.setenv("GEOFENCES_TABLE", TABLE)
    with mock_aws():
        boto3.client("dynamodb", region_name="us-west-2").create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "geofenceId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "geofenceId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        import importlib
        import sys
        sys.modules.pop("commands_lambda", None)
        import commands_lambda
        importlib.reload(commands_lambda)
        yield commands_lambda


def test_created_row_has_no_ttl(mod):
    resp = mod._create_geofence({"vehicleId": "VEH-1", "name": "Depot",
                                 "centerLat": 47.6, "centerLng": -122.3, "radiusKm": 1.5})
    assert resp["statusCode"] == 200
    items = boto3.resource("dynamodb", region_name="us-west-2").Table(TABLE).scan()["Items"]
    assert len(items) == 1
    assert "ttl" not in items[0]
    assert items[0]["name"] == "Depot"
    assert items[0]["active"] is True
    # Review g3 cycle 1 W3: a body with no schema 2 key is written as schema 2 (as D10 migrates).
    assert items[0]["schemaVersion"] == 2
    assert items[0]["scope"] == "vehicle" and items[0]["vehicleId"] == "VEH-1"
    assert items[0]["shape"] == "circle"
    assert items[0]["rules"] == [{"type": "exit"}]
    assert items[0]["version"] == 1
