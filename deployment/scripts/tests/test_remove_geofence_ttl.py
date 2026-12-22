# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""remove_geofence_ttl.py (spec 2026-12-12-geofencing T1.2; issues/2026-12-12-geofence-rows-90-day-ttl/).

botocore Stubber, not MagicMock: every call is checked against the real DynamoDB API shape
and the exact parameters, so a dropped ConditionExpression or a missing ExclusiveStartKey
fails here (memory: boto3 Table methods / Stubber).

Mutations (recorded in .kiro/specs/2026-12-12-geofencing/mutation-record-g1.md):
  - drop ConditionExpression from update_item  -> test_apply_is_conditional_per_row fails
  - stop following LastEvaluatedKey           -> test_scan_follows_last_evaluated_key fails
"""
from __future__ import annotations

import os
import sys

import boto3
import pytest
from botocore.stub import Stubber

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import remove_geofence_ttl as mod  # noqa: E402

TABLE = "cms-staging-storage-geofences"
SCAN = {
    "TableName": TABLE,
    "FilterExpression": "attribute_exists(#t)",
    "ProjectionExpression": "geofenceId, vehicleId, #t",
    "ExpressionAttributeNames": {"#t": "ttl"},
}


def _row(gf: str, ttl: str = "1798223037") -> dict:
    return {"geofenceId": {"S": gf}, "vehicleId": {"S": "MRDN0000001000031"}, "ttl": {"N": ttl}}


def _update(gf: str) -> dict:
    return {
        "TableName": TABLE,
        "Key": {"geofenceId": {"S": gf}},
        "UpdateExpression": "REMOVE #t",
        "ConditionExpression": "attribute_exists(#t)",
        "ExpressionAttributeNames": {"#t": "ttl"},
    }


@pytest.fixture
def client():
    c = boto3.client("dynamodb", region_name="us-west-2",
                     aws_access_key_id="x", aws_secret_access_key="x")
    with Stubber(c) as stub:
        yield c, stub
        stub.assert_no_pending_responses()


def test_dry_run_lists_rows_and_writes_nothing(client):
    c, stub = client
    stub.add_response("scan", {"Items": [_row("gf-1"), _row("gf-2")]}, SCAN)
    lines: list[str] = []
    changed, failed = mod.remove_ttl(c, TABLE, apply=False, out=lines.append)
    assert (changed, failed) == (2, 0)
    assert lines == [
        "would remove ttl: gf-1 vehicleId=MRDN0000001000031 expires=2026-12-25T18:23:57Z",
        "would remove ttl: gf-2 vehicleId=MRDN0000001000031 expires=2026-12-25T18:23:57Z",
        "would change: 2 row(s); failed: 0",
    ]


def test_apply_is_conditional_per_row(client):
    c, stub = client
    stub.add_response("scan", {"Items": [_row("gf-1"), _row("gf-2")]}, SCAN)
    stub.add_response("update_item", {}, _update("gf-1"))
    stub.add_response("update_item", {}, _update("gf-2"))
    lines: list[str] = []
    assert mod.remove_ttl(c, TABLE, apply=True, out=lines.append) == (2, 0)
    assert lines[-1] == "changed: 2 row(s); failed: 0"
    assert lines[0].startswith("removed ttl: gf-1 ")


def test_scan_follows_last_evaluated_key(client):
    c, stub = client
    stub.add_response("scan", {"Items": [_row("gf-1")], "LastEvaluatedKey": {"geofenceId": {"S": "gf-1"}}}, SCAN)
    stub.add_response("scan", {"Items": [_row("gf-2")]},
                      {**SCAN, "ExclusiveStartKey": {"geofenceId": {"S": "gf-1"}}})
    rows = mod.rows_with_ttl(c, TABLE)
    assert [r["geofenceId"]["S"] for r in rows] == ["gf-1", "gf-2"]


def test_second_run_changes_nothing(client):
    c, stub = client
    stub.add_response("scan", {"Items": []}, SCAN)
    lines: list[str] = []
    assert mod.remove_ttl(c, TABLE, apply=True, out=lines.append) == (0, 0)
    assert lines == ["changed: 0 row(s); failed: 0"]


def test_row_whose_ttl_went_between_scan_and_update_is_skipped(client):
    c, stub = client
    stub.add_response("scan", {"Items": [_row("gf-1")]}, SCAN)
    stub.add_client_error("update_item", service_error_code="ConditionalCheckFailedException",
                          expected_params=_update("gf-1"))
    lines: list[str] = []
    assert mod.remove_ttl(c, TABLE, apply=True, out=lines.append) == (0, 0)
    assert lines[0] == "skipped (ttl already gone): gf-1"


def test_other_update_error_is_counted_as_failed(client):
    c, stub = client
    stub.add_response("scan", {"Items": [_row("gf-1")]}, SCAN)
    stub.add_client_error("update_item", service_error_code="AccessDeniedException",
                          expected_params=_update("gf-1"))
    lines: list[str] = []
    assert mod.remove_ttl(c, TABLE, apply=True, out=lines.append) == (0, 1)
    assert lines[0] == "FAILED: gf-1: AccessDeniedException"


def test_apply_needs_account_id():
    with pytest.raises(SystemExit):
        mod.parse_args(["--stage", "staging", "--region", "us-west-2", "--apply"])


def test_apply_refuses_a_different_account():
    class _Sts:
        def get_caller_identity(self):
            return {"Account": "123456789012"}

    class _Session:
        def client(self, name, region_name=None):
            assert name == "sts", "no DynamoDB client may be made before the account check"
            return _Sts()

    rc = mod.run(["--stage", "staging", "--region", "us-west-2", "--apply", "--account-id", "0" * 12],
                 session=_Session())
    assert rc == 2
