"""Tests for _current_manifest_sync_id() — T3.5 (spec § D6).

Covers:
  - pointer present  → its syncId appears in decoder_manifest_sync_id of the built protobuf
  - pointer absent   → bare manifest name returned
  - DDB error after a cached value → cached value returned
  - cache expiry (>60 s) → re-reads from DDB

Follows test_commands_lambda.py style: moto mock_aws, fresh module reload per fixture,
injectable _manifest_time_fn for deterministic cache tests.

Protobuf note: the venv uses protobuf 5.x but command_request_pb2 was compiled with 6.x.
To test the assignment without a live protobuf encode, we patch CommandRequest with a
MagicMock (same technique as test_send_command_path_b uses patch.object to force a raise).
The mock captures attribute assignments so the assertion on decoder_manifest_sync_id is exact.
"""
import importlib
import json
import os
import sys
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

_STAGE = "test"
_REGION = "us-west-2"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"
_MANIFEST_TABLE = f"cms-{_STAGE}-decoder-manifest"
_MANIFEST_NAME = "cms-fleet-v3"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _create_commands_table(ddb_client) -> None:
    ddb_client.create_table(
        TableName=_COMMANDS_TABLE,
        KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "commandId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )


def _create_manifest_table(ddb_client) -> None:
    ddb_client.create_table(
        TableName=_MANIFEST_TABLE,
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )


def _write_current_build(sync_id: str) -> None:
    tbl = boto3.resource("dynamodb", region_name=_REGION).Table(_MANIFEST_TABLE)
    tbl.put_item(Item={
        "pk": f"DECODER#{_MANIFEST_NAME}#1",
        "sk": "CURRENT_BUILD",
        "syncId": sync_id,
    })


def _create_vehicles_table(items: list | None = None) -> None:
    _vehicles_table = f"cms-{_STAGE}-storage-vehicles"
    ddb = boto3.client("dynamodb", region_name=_REGION)
    ddb.create_table(
        TableName=_vehicles_table,
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    table = boto3.resource("dynamodb", region_name=_REGION).Table(_vehicles_table)
    for it in items or []:
        table.put_item(Item=it)


def _send_event(vehicle_id: str = "veh-m1", body: dict | None = None) -> dict:
    return {
        "path": f"/api/commands/{vehicle_id}",
        "httpMethod": "POST",
        "body": json.dumps(body or {}),
        "requestContext": {
            "authorizer": {
                "claims": {
                    "cognito:groups": "platform-admin",
                    "email": "test@example.com",
                    "custom:fleetIds": "",
                }
            }
        },
    }


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def commands_with_manifest():
    """Module fixture with both COMMANDS_TABLE and DECODER_MANIFEST_TABLE."""
    os.environ["DECODER_MANIFEST_TABLE"] = _MANIFEST_TABLE
    os.environ["FWE_DECODER_MANIFEST_NAME"] = _MANIFEST_NAME
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name=_REGION)
        _create_commands_table(ddb)
        _create_manifest_table(ddb)
        sys.modules.pop("commands_lambda", None)
        import commands_lambda as mod
        importlib.reload(mod)
        # Reset cache to a known state before each test
        mod._manifest_sync_id_cache["value"] = None
        mod._manifest_sync_id_cache["ts"] = 0.0
        mod._manifest_time_fn = lambda: 0.0
        yield mod
    # Unset the manifest env vars so other test modules are not affected
    os.environ.pop("DECODER_MANIFEST_TABLE", None)
    os.environ.pop("FWE_DECODER_MANIFEST_NAME", None)


@pytest.fixture
def commands_no_manifest_table():
    """Module fixture WITHOUT DECODER_MANIFEST_TABLE set (pre-stack fallback)."""
    os.environ.pop("DECODER_MANIFEST_TABLE", None)
    os.environ["FWE_DECODER_MANIFEST_NAME"] = _MANIFEST_NAME
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name=_REGION)
        _create_commands_table(ddb)
        sys.modules.pop("commands_lambda", None)
        import commands_lambda as mod
        importlib.reload(mod)
        mod._manifest_sync_id_cache["value"] = None
        mod._manifest_sync_id_cache["ts"] = 0.0
        mod._manifest_time_fn = lambda: 0.0
        yield mod
    os.environ.pop("FWE_DECODER_MANIFEST_NAME", None)


# ---------------------------------------------------------------------------
# Test 1: pointer present → syncId in the built protobuf
# ---------------------------------------------------------------------------


def test_pointer_present_syncid_in_protobuf(commands_with_manifest):
    """CURRENT_BUILD pointer present: decoder_manifest_sync_id in the sent protobuf equals its syncId.

    Injects a mock command_request_pb2 module into sys.modules to bypass the
    protobuf 5.x/6.x version mismatch in this venv.  The mock captures attribute
    assignments so the assertion on decoder_manifest_sync_id is exact.
    """
    import types

    mod = commands_with_manifest
    _write_current_build("cms-fleet-v3@d709385d19c5")
    _create_vehicles_table([{"vehicleId": "veh-m1", "vin": "1FTFW1ET0EKE00001"}])

    mock_iot = MagicMock()
    mod.iot_data = mock_iot

    # Build a minimal fake proto module that captures attribute assignments.
    mock_req = MagicMock()
    mock_req.SerializeToString.return_value = b"\x08\x01"  # non-empty → Path A

    mock_pb = types.ModuleType("command_request_pb2")
    mock_pb.CommandRequest = MagicMock(return_value=mock_req)

    original_pb = sys.modules.get("command_request_pb2")
    sys.modules["command_request_pb2"] = mock_pb
    try:
        resp = mod.handler(
            _send_event(
                vehicle_id="veh-m1",
                body={"commandName": "SetLockState", "value": True, "signalId": 42},
            ),
            None,
        )
    finally:
        if original_pb is None:
            sys.modules.pop("command_request_pb2", None)
        else:
            sys.modules["command_request_pb2"] = original_pb

    assert resp["statusCode"] == 200, resp
    # Path A: both topics published (FWE + legacy)
    assert mock_iot.publish.call_count == 2, mock_iot.publish.call_args_list

    # The key assertion: _current_manifest_sync_id() was called and its result
    # was assigned to decoder_manifest_sync_id.
    assert mock_req.actuator_command.decoder_manifest_sync_id == "cms-fleet-v3@d709385d19c5", (
        "FWE requires decoder_manifest_sync_id to match the car's current manifest build; "
        "a stale or bare name causes REASON_CODE_DECODER_MANIFEST_OUT_OF_SYNC "
        "(ActuatorCommandManager.cpp:126-134)"
    )


# ---------------------------------------------------------------------------
# Test 2: pointer absent → bare name
# ---------------------------------------------------------------------------


def test_pointer_absent_returns_bare_name(commands_with_manifest, capsys):
    """When CURRENT_BUILD item is missing, _current_manifest_sync_id returns the bare name."""
    mod = commands_with_manifest
    # Table exists but no CURRENT_BUILD item written.

    result = mod._current_manifest_sync_id()

    assert result == _MANIFEST_NAME, (
        "With no pointer the bare name is the safe pre-versioning fallback"
    )
    out = capsys.readouterr().out
    assert "WARN" in out, "Missing pointer must log a WARN"


def test_no_table_configured_returns_bare_name(commands_no_manifest_table, capsys):
    """When DECODER_MANIFEST_TABLE env var is unset, return the bare name with WARN."""
    mod = commands_no_manifest_table
    result = mod._current_manifest_sync_id()
    assert result == _MANIFEST_NAME
    assert "WARN" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Test 3: DDB error after a cached value → cached
# ---------------------------------------------------------------------------


def test_error_after_cached_value_returns_cache(commands_with_manifest):
    """A DDB read error after a successful read returns the last cached syncId."""
    mod = commands_with_manifest
    _write_current_build("cms-fleet-v3@abc123def456")

    # Prime the cache at t=0
    mod._manifest_time_fn = lambda: 0.0
    first = mod._current_manifest_sync_id()
    assert first == "cms-fleet-v3@abc123def456"
    assert mod._manifest_sync_id_cache["value"] == "cms-fleet-v3@abc123def456"

    # Advance time beyond TTL so the next call tries a fresh read
    mod._manifest_time_fn = lambda: 100.0

    # Inject an error on the DDB client so the read fails
    original_table = mod.ddb.Table

    def _failing_table(name):
        if name == _MANIFEST_TABLE:
            class _BadTable:
                def get_item(self, **_):
                    raise RuntimeError("simulated DDB failure")
            return _BadTable()
        return original_table(name)

    mod.ddb.Table = _failing_table
    try:
        result = mod._current_manifest_sync_id()
    finally:
        mod.ddb.Table = original_table

    assert result == "cms-fleet-v3@abc123def456", (
        "After a DDB error the last cached value must be returned, never raising"
    )


# ---------------------------------------------------------------------------
# Test 4: cache expiry after 60 s → re-reads from DDB
# ---------------------------------------------------------------------------


def test_cache_expires_after_60s(commands_with_manifest):
    """After the 60 s TTL the function re-reads DDB and picks up the new syncId."""
    mod = commands_with_manifest
    _write_current_build("cms-fleet-v3@oldvalue123456")

    # First read at t=0 — caches the value.
    mod._manifest_time_fn = lambda: 0.0
    v1 = mod._current_manifest_sync_id()
    assert v1 == "cms-fleet-v3@oldvalue123456"

    # Update the pointer before the TTL expires — still within 60 s.
    _write_current_build("cms-fleet-v3@newvalue789012")
    mod._manifest_time_fn = lambda: 30.0
    v_mid = mod._current_manifest_sync_id()
    assert v_mid == "cms-fleet-v3@oldvalue123456", "Within TTL the old cached value is served"

    # Advance past the 60 s TTL.
    mod._manifest_time_fn = lambda: 61.0
    v2 = mod._current_manifest_sync_id()
    assert v2 == "cms-fleet-v3@newvalue789012", (
        "After 60 s the cache must be invalidated and the fresh pointer read"
    )
