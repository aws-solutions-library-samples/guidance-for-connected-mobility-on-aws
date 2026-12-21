"""test_simulation_api_reactivate_snf.py — T11.1b: _reactivate_own_row must refuse S&F rows for RUNNING.

Uses moto's DynamoDB (mock_aws, real condition evaluation) to verify DynamoDB's own
ConditionExpression rejects attempts to set RUNNING on a row that carries
collectionScheme.dataPartitions.

SUSPENDED (unassign path) must still work on an S&F row — the unassign path
must be able to suspend it.

Mutations caught:
  N3: the S&F guard clause is added only on the first condition attempt (cond index 0),
      not the second (pre-source legacy shape) → test_legacy_shape_snf_not_reactivated fails.
  N4: the S&F guard clause is added for SUSPENDED too → test_snf_row_suspend_still_works fails.
  N5: the S&F guard clause is dropped entirely → test_own_row_snf_not_reactivated fails.
"""
from __future__ import annotations

import os
import sys

import boto3
import pytest
from moto import mock_aws

HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.normpath(os.path.join(HERE, ".."))
for _p in (_SIM_DIR,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_SECURITY_TOKEN", "testing")
os.environ.setdefault("AWS_SESSION_TOKEN", "testing")

import simulation_api  # noqa: E402

STAGE = "test"
TABLE_NAME = f"cms-{STAGE}-campaigns"
CAMPAIGN_ID = "cms-fleet-telemetry-30s-TESTVIN0001"

_PARTITION = {
    "id": "p0",
    "storageOptions": {
        "maximumSizeInBytes": 1024000,
        "storageLocation": "RAM",
        "minimumTimeToLiveInSeconds": 1800,
    },
}


def _make_table(ddb):
    table = ddb.create_table(
        TableName=TABLE_NAME,
        KeySchema=[{"AttributeName": "campaignId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "campaignId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    table.meta.client.get_waiter("table_exists").wait(TableName=TABLE_NAME)
    return table


def _put(table, item: dict):
    table.put_item(Item=item)


def _get(table) -> dict:
    return table.get_item(Key={"campaignId": CAMPAIGN_ID}).get("Item", {})


def _sut(table, status: str) -> bool:
    return simulation_api.SimulationManager._reactivate_own_row(table, CAMPAIGN_ID, status)


@mock_aws
def test_own_row_snf_not_reactivated():
    """sim-owned (source=simulation_api) SUSPENDED row with dataPartitions → RUNNING refused.

    N5: without the S&F guard, _reactivate_own_row returns True and sets RUNNING → this test fails.
    """
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    table = _make_table(ddb)
    _put(table, {
        "campaignId": CAMPAIGN_ID,
        "status": "SUSPENDED",
        "source": "simulation_api",
        "owner": "platform",
        "campaignName": "cms-fleet-telemetry-30s",
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 30000, "dataPartitions": [_PARTITION]},
    })

    result = _sut(table, "RUNNING")

    assert result is False, "S&F row must NOT be re-activated to RUNNING"
    item = _get(table)
    assert item["status"] == "SUSPENDED", "row must remain SUSPENDED"


@mock_aws
def test_own_row_no_snf_reactivated():
    """sim-owned (source=simulation_api) SUSPENDED row WITHOUT dataPartitions → RUNNING succeeds.

    Positive control: ensures the S&F guard does not block non-S&F rows.
    """
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    table = _make_table(ddb)
    _put(table, {
        "campaignId": CAMPAIGN_ID,
        "status": "SUSPENDED",
        "source": "simulation_api",
        "owner": "platform",
        "campaignName": "cms-fleet-telemetry-30s",
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 30000},
    })

    result = _sut(table, "RUNNING")

    assert result is True, "Non-S&F row must be re-activated to RUNNING"
    item = _get(table)
    assert item["status"] == "RUNNING"


@mock_aws
def test_legacy_shape_snf_not_reactivated():
    """Pre-source shape (no source, owner=platform, correct campaignName) with dataPartitions → RUNNING refused.

    N3: if only the first condition attempt carries the S&F guard, this legacy-shape path
    (second attempt) would still succeed → this test fails.
    """
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    table = _make_table(ddb)
    _put(table, {
        "campaignId": CAMPAIGN_ID,
        "status": "SUSPENDED",
        # no "source" key — legacy shape written before source was stamped
        "owner": "platform",
        "campaignName": "cms-fleet-telemetry-30s",
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 30000, "dataPartitions": [_PARTITION]},
    })

    result = _sut(table, "RUNNING")

    assert result is False, "Legacy-shape S&F row must NOT be re-activated to RUNNING"
    item = _get(table)
    assert item["status"] == "SUSPENDED"


@mock_aws
def test_snf_row_suspend_still_works():
    """sim-owned S&F row with status RUNNING → SUSPENDED succeeds.

    SUSPENDED (unassign path) must still work on an S&F row.
    N4: if the S&F guard is applied for SUSPENDED too, this would return False → this test fails.
    """
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    table = _make_table(ddb)
    _put(table, {
        "campaignId": CAMPAIGN_ID,
        "status": "RUNNING",
        "source": "simulation_api",
        "owner": "platform",
        "campaignName": "cms-fleet-telemetry-30s",
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 30000, "dataPartitions": [_PARTITION]},
    })

    result = _sut(table, "SUSPENDED")

    assert result is True, "S&F row must be suspendable (unassign path)"
    item = _get(table)
    assert item["status"] == "SUSPENDED"
