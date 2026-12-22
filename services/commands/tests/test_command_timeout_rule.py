"""
T3.1b (spec 2026-12-10-one-cloud-connection-per-car R4, decisions.md answer E): command timeouts.

  1. Request clamp: the standard path's client ``timeout`` is a plain int in [1000, 60000]; anything
     else is a 400 with nothing published and no row. Absent/null → 10000. The effective value goes
     to the protobuf ``timeout_ms``, the legacy envelope ``timeout`` and the row's ``timeoutMs``.
  2. Read-time rule: a SENT/IN_PROGRESS row reads as TIMEOUT once now > issued + timeout + GRACE_MS,
     on ``GET /api/commands/{vehicleId}`` (the only read path that returns command rows; there is no
     single-command GET). The stored row is not written.
  3. Terminal statuses are returned as stored.

Mutants (scratch copy): clamp removed (timeout 0 accepted); age rule dropped; ``>=`` at the
boundary; rule applied to a terminal status. Each fails a test here.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from unittest.mock import MagicMock

import boto3
import pytest
from moto import mock_aws

_STAGE = "test"
_REGION = "us-west-2"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"
_VEHICLES_TABLE = f"cms-{_STAGE}-storage-vehicles"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "x")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "x")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE

_VEHICLE_ID = "VEH-TO-001"
_VIN = "1FT0TIMEOUT000001"
_NOW_MS = 1_800_000_000_000
_GRACE_MS = 30000  # the spec's value; the module constant is checked against it below


@pytest.fixture
def mod(resolving_manifest_store):
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name=_REGION)
        ddb.create_table(
            TableName=_COMMANDS_TABLE,
            KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "commandId", "AttributeType": "S"},
                {"AttributeName": "vehicleId", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "vehicleId-index",
                "KeySchema": [{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            }],
            BillingMode="PAY_PER_REQUEST",
        )
        ddb.create_table(
            TableName=_VEHICLES_TABLE,
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        boto3.resource("dynamodb", region_name=_REGION).Table(_VEHICLES_TABLE).put_item(
            Item={"vehicleId": _VEHICLE_ID, "vin": _VIN})
        sys.modules.pop("commands_lambda", None)
        import commands_lambda as m
        importlib.reload(m)
        m.iot_data = MagicMock()
        m._clock_ms = lambda: _NOW_MS
        # Since main's retire-cms-fleet-model D3 an unresolved manifest is a 409; these tests
        # are about the timeout rule, so the car resolves (conftest.resolving_manifest_store).
        m._manifest_store = resolving_manifest_store
        yield m


def _claims() -> dict:
    return {"cognito:groups": "platform-admin", "email": "admin@example.com", "custom:fleetIds": ""}


def _post(m, body: dict) -> dict:
    return m.handler({
        "path": f"/api/commands/{_VEHICLE_ID}", "httpMethod": "POST", "body": json.dumps(body),
        "requestContext": {"authorizer": {"claims": _claims()}},
    }, None)


def _get_statuses(m) -> dict:
    resp = m.handler({
        "path": f"/api/commands/{_VEHICLE_ID}", "httpMethod": "GET",
        "queryStringParameters": {"limit": "50"},
        "requestContext": {"authorizer": {"claims": _claims()}},
    }, None)
    assert resp["statusCode"] == 200, resp
    return {c["commandId"]: c["status"] for c in json.loads(resp["body"])["commands"]}


def _table():
    return boto3.resource("dynamodb", region_name=_REGION).Table(_COMMANDS_TABLE)


def _rows() -> list:
    return _table().scan().get("Items", [])


def _put(command_id: str, status: str, issued_ms: int, **extra) -> None:
    _table().put_item(Item={"commandId": command_id, "vehicleId": _VEHICLE_ID, "status": status,
                            "timestamp": issued_ms, **extra})


def _published_timeouts(m) -> tuple[set, set]:
    """(protobuf timeout_ms values, legacy envelope timeout values) from the mocked publishes."""
    import command_request_pb2 as pb
    proto, legacy = set(), set()
    for c in m.iot_data.publish.call_args_list:
        if c.kwargs["topic"].endswith("/request/protobuf"):
            req = pb.CommandRequest()
            req.ParseFromString(c.kwargs["payload"])
            proto.add(req.timeout_ms)
        else:
            legacy.add(json.loads(c.kwargs["payload"])["timeout"])
    return proto, legacy


_LOCK = {"commandName": "lock_all_doors", "value": "1", "signalId": 42}


# ── 1. Request clamp ─────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", [0, -1, 999, 60001, 10**12, True, False, 5000.0, 1.5, "5000", [5000], {}])
def test_bad_timeout_is_400_with_nothing_sent(mod, bad):
    resp = _post(mod, {**_LOCK, "timeout": bad})
    assert resp["statusCode"] == 400, resp
    assert "timeout" in json.loads(resp["body"])["error"]
    assert mod.iot_data.publish.call_args_list == []
    assert _rows() == []


@pytest.mark.parametrize("good", [1000, 5000, 60000])
def test_good_timeout_is_forwarded_and_stored(mod, good):
    resp = _post(mod, {**_LOCK, "timeout": good})
    assert resp["statusCode"] == 200, resp
    assert _published_timeouts(mod) == ({good}, {good})
    assert [int(r["timeoutMs"]) for r in _rows()] == [good]


@pytest.mark.parametrize("body", [_LOCK, {**_LOCK, "timeout": None}])
def test_absent_timeout_defaults_to_10000(mod, body):
    resp = _post(mod, body)
    assert resp["statusCode"] == 200, resp
    assert _published_timeouts(mod) == ({10000}, {10000})
    assert [int(r["timeoutMs"]) for r in _rows()] == [10000]


# ── 2. Read-time TIMEOUT rule ────────────────────────────────────────────────────────────────

def test_grace_constant_is_the_spec_value(mod):
    assert mod.GRACE_MS == _GRACE_MS


@pytest.mark.parametrize("status", ["SENT", "IN_PROGRESS"])
def test_pending_row_boundary(mod, status):
    """Deadline = issued + timeoutMs + GRACE_MS. At the deadline: still pending. 1 ms past: TIMEOUT."""
    deadline_issue = _NOW_MS - (5000 + _GRACE_MS)
    _put("at-deadline", status, deadline_issue, timeoutMs=5000)
    _put("past-deadline", status, deadline_issue - 1, timeoutMs=5000)
    _put("fresh", status, _NOW_MS - 1000, timeoutMs=5000)
    assert _get_statuses(mod) == {"at-deadline": status, "past-deadline": "TIMEOUT", "fresh": status}


def test_rule_does_not_write_the_stored_row(mod):
    _put("old", "SENT", _NOW_MS - 10**7, timeoutMs=5000)
    assert _get_statuses(mod) == {"old": "TIMEOUT"}
    assert {r["commandId"]: r["status"] for r in _rows()} == {"old": "SENT"}


def test_missing_timeout_uses_path_defaults(mod):
    """No timeoutMs: 10000 (standard), SOVD_DEFAULT_TIMEOUT_MS (sovd), durationSeconds (stored upload)."""
    sovd = mod.SOVD_DEFAULT_TIMEOUT_MS
    _put("std-at", "SENT", _NOW_MS - (10000 + _GRACE_MS))
    _put("std-past", "SENT", _NOW_MS - (10000 + _GRACE_MS) - 1)
    _put("sovd-at", "SENT", _NOW_MS - (sovd + _GRACE_MS), type="sovd")
    _put("sovd-past", "SENT", _NOW_MS - (sovd + _GRACE_MS) - 1, type="sovd")
    _put("upload-at", "SENT", _NOW_MS - (600_000 + _GRACE_MS), durationSeconds=600)
    _put("upload-past", "SENT", _NOW_MS - (600_000 + _GRACE_MS) - 1, durationSeconds=600)
    assert _get_statuses(mod) == {
        "std-at": "SENT", "std-past": "TIMEOUT",
        "sovd-at": "SENT", "sovd-past": "TIMEOUT",
        "upload-at": "SENT", "upload-past": "TIMEOUT",
    }


def test_issued_at_iso_is_used_when_timestamp_is_missing(mod):
    from datetime import datetime, timezone
    old_iso = datetime.fromtimestamp((_NOW_MS - 10**7) / 1000, tz=timezone.utc).isoformat()
    _table().put_item(Item={"commandId": "iso", "vehicleId": _VEHICLE_ID, "status": "SENT",
                            "issuedAt": old_iso})
    assert _get_statuses(mod) == {"iso": "TIMEOUT"}


def test_sent_command_reads_timeout_after_its_window(mod):
    """End to end: POST with timeout 2000, then read at issue + 2000 + grace (+1)."""
    resp = _post(mod, {**_LOCK, "timeout": 2000})
    assert resp["statusCode"] == 200, resp
    cid = json.loads(resp["body"])["commandId"]
    issued = int(_rows()[0]["timestamp"])
    mod._clock_ms = lambda: issued + 2000 + _GRACE_MS
    assert _get_statuses(mod) == {cid: "SENT"}
    mod._clock_ms = lambda: issued + 2000 + _GRACE_MS + 1
    assert _get_statuses(mod) == {cid: "TIMEOUT"}


# ── 3. Terminal statuses ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("status", ["SUCCEEDED", "FAILED", "TIMEOUT", "REJECTED", "RATE_LIMITED", "UNKNOWN"])
def test_terminal_status_is_never_changed(mod, status):
    _put("done", status, _NOW_MS - 10**9, timeoutMs=1000)
    assert _get_statuses(mod) == {"done": status}
