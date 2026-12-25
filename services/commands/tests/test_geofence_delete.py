# SPDX-License-Identifier: Apache-2.0
"""DELETE geofence soft delete (issues/2026-09-26-commands-api-delete-geofence-missing-updateitem/).

- A delete sets `active = false` and keeps the row.
- A delete of a missing id returns 404 and writes nothing (no stub row).
- A failed write returns a generic 500 body: the AWS error text names the Lambda's role ARN.

Mutations (issue summary.md): return `str(e)` in the 500 body -> test_failed_write_body_is_generic
fails; drop the ConditionExpression -> test_missing_id_is_404_and_creates_no_row fails.
"""
from __future__ import annotations

import os

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")

TABLE = "cms-test-storage-geofences"
_ROLE_TEXT = ("User: arn:aws:sts::123456789012:assumed-role/cms-test-commands-Role/cms-test-commands-api "
              "is not authorized to perform: dynamodb:UpdateItem")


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


def _table():
    return boto3.resource("dynamodb", region_name="us-west-2").Table(TABLE)


def test_delete_sets_active_false_and_keeps_row(mod):
    _table().put_item(Item={"geofenceId": "gf-d1", "vehicleId": "VEH-1", "name": "Depot", "active": True})
    resp = mod._delete_geofence("gf-d1")
    assert resp["statusCode"] == 200
    item = _table().get_item(Key={"geofenceId": "gf-d1"})["Item"]
    assert item["active"] is False
    assert item["name"] == "Depot"


def test_missing_id_is_404_and_creates_no_row(mod):
    resp = mod._delete_geofence("gf-missing")
    assert resp["statusCode"] == 404
    assert _table().scan()["Items"] == []


def test_failed_write_body_is_generic(mod, monkeypatch):
    def denied(**_kwargs):
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": _ROLE_TEXT}}, "UpdateItem")
    monkeypatch.setattr(mod.GEOFENCES_TABLE, "update_item", denied)
    resp = mod._delete_geofence("gf-d1")
    assert resp["statusCode"] == 500
    assert "arn:" not in resp["body"]
    assert "assumed-role" not in resp["body"]
    assert "geofence delete failed" in resp["body"]
