"""
T2.3-A (spec 2026-12-10-one-cloud-connection-per-car, D3/D12 "Per-car routing"):
command routing by the vehicle row's ``edgePath``.

  - Control: a car with no ``edgePath`` gets BOTH the FWE protobuf topic and the
    legacy JSON topic, for a standard command and for request_stored_data_upload.
  - T3.1: a car with ``edgePath: "fwe-only"`` gets ONLY the protobuf topic; any other
    value (exact string compare) keeps both; an fwe-only car whose protobuf cannot be
    built is refused with nothing published and no row; a vehicles read error is a 503.

Expected topics are derived from the execution id the Lambda returned
(``commandId``), not from constants in commands_lambda.

Mutant: skip the legacy publish for every car -> the control tests fail.

Uses moto for DDB + unittest.mock for the iot-data client.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

_COMMANDS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_PACKAGE_DIR = os.path.join(_COMMANDS_DIR, "package")
for p in (_PACKAGE_DIR, _COMMANDS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)
_CONNECTOR_ROOT = os.path.normpath(os.path.join(_COMMANDS_DIR, "..", "connectors", "oem1"))
if _CONNECTOR_ROOT not in sys.path:
    sys.path.insert(0, _CONNECTOR_ROOT)
_SERVICES_ROOT = os.path.normpath(os.path.join(_COMMANDS_DIR, ".."))
if _SERVICES_ROOT not in sys.path:
    sys.path.insert(0, _SERVICES_ROOT)

_STAGE = "test"
_REGION = "us-west-2"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"
_VEHICLES_TABLE = f"cms-{_STAGE}-storage-vehicles"
_ENROLLMENT_TABLE = f"cms-{_STAGE}-fleet-enrollment"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "x")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "x")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE
os.environ.setdefault("FLEET_ENROLLMENT_TABLE_NAME", _ENROLLMENT_TABLE)

_VEHICLE_ID = "fwe-001"
_VIN = "1FT0FWE00000FWE01"

_SETTINGS_ON = {
    "features": {"store_and_forward": True, "upload_on_request": True},
    "upload_on_request": {"default_hold_seconds": 600, "max_hold_seconds": 3600},
}

@pytest.fixture
def commands_lambda(resolving_manifest_store):
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name=_REGION)
        ddb.create_table(
            TableName=_COMMANDS_TABLE,
            KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "commandId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        ddb.create_table(
            TableName=_VEHICLES_TABLE,
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        ddb.create_table(
            TableName=_ENROLLMENT_TABLE,
            KeySchema=[
                {"AttributeName": "fleetId", "KeyType": "HASH"},
                {"AttributeName": "vehicleId", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "fleetId", "AttributeType": "S"},
                {"AttributeName": "vehicleId", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "vehicleId-index",
                "KeySchema": [{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            }],
            BillingMode="PAY_PER_REQUEST",
        )
        sys.modules.pop("commands_lambda", None)
        import commands_lambda as mod
        importlib.reload(mod)
        mod._FWE_AGENT_SETTINGS = _SETTINGS_ON
        # Since main's retire-cms-fleet-model D3 an unresolved manifest is a 409; routing tests
        # need the car to resolve (conftest.resolving_manifest_store).
        mod._manifest_store = resolving_manifest_store
        yield mod
        mod._FWE_AGENT_SETTINGS = None


def _seed_vehicle(edge_path: str | None) -> None:
    item = {"vehicleId": _VEHICLE_ID, "vin": _VIN, "dataSource": "vehicle-telemetry"}
    if edge_path is not None:
        item["edgePath"] = edge_path
    boto3.resource("dynamodb", region_name=_REGION).Table(_VEHICLES_TABLE).put_item(Item=item)


def _admin_event(body: dict) -> dict:
    return {
        "path": f"/api/commands/{_VEHICLE_ID}",
        "httpMethod": "POST",
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "platform-admin",
            "email": "admin@example.com",
            "custom:fleetIds": "",
        }}},
    }


_BODIES = {
    "lock_all_doors": {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
    "request_stored_data_upload": {"commandName": "request_stored_data_upload"},
}


def _send(mod, command: str) -> tuple[set[str], str]:
    """Send one command; return (published topic set, execution id the Lambda returned)."""
    mock_iot = MagicMock()
    mod.iot_data = mock_iot
    resp = mod.handler(_admin_event(_BODIES[command]), None)
    assert resp["statusCode"] == 200, resp
    execution_id = json.loads(resp["body"])["commandId"]
    assert execution_id
    topics = {c.kwargs["topic"] for c in mock_iot.publish.call_args_list}
    return topics, execution_id


def _protobuf_topic(execution_id: str) -> str:
    return f"cms/commands/things/{_VIN}/executions/{execution_id}/request/protobuf"


def _legacy_topic() -> str:
    return f"cms/commands/{_VEHICLE_ID}/request"


@pytest.mark.parametrize("command", sorted(_BODIES))
def test_no_edge_path_publishes_protobuf_and_legacy(commands_lambda, command):
    """Control: a car with no edgePath keeps today's dual publish."""
    _seed_vehicle(edge_path=None)
    topics, execution_id = _send(commands_lambda, command)
    assert topics == {_protobuf_topic(execution_id), _legacy_topic()}


@pytest.mark.parametrize("command", sorted(_BODIES))
def test_fwe_only_edge_path_publishes_protobuf_only(commands_lambda, command):
    """edgePath=fwe-only must reach only the FWE protobuf topic."""
    _seed_vehicle(edge_path="fwe-only")
    topics, execution_id = _send(commands_lambda, command)
    assert topics == {_protobuf_topic(execution_id)}


@pytest.mark.parametrize("edge_path", ["FWE-ONLY", "fwe", "fwe-only ", ""])
@pytest.mark.parametrize("command", sorted(_BODIES))
def test_other_edge_path_values_keep_both_topics(commands_lambda, command, edge_path):
    """Exact string compare: anything but "fwe-only" is today's dual publish."""
    _seed_vehicle(edge_path=edge_path)
    topics, execution_id = _send(commands_lambda, command)
    assert topics == {_protobuf_topic(execution_id), _legacy_topic()}


def _command_rows() -> list:
    table = boto3.resource("dynamodb", region_name=_REGION).Table(_COMMANDS_TABLE)
    return table.scan().get("Items", [])


@pytest.mark.parametrize("command", sorted(_BODIES))
def test_fwe_only_protobuf_build_failure_is_refused(commands_lambda, command):
    """No protobuf for an fwe-only car: refuse, publish nothing, write no row (no legacy fallback)."""
    _seed_vehicle(edge_path="fwe-only")
    import command_request_pb2
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    with patch.object(command_request_pb2, "CommandRequest", side_effect=RuntimeError("boom")):
        resp = commands_lambda.handler(_admin_event(_BODIES[command]), None)
    assert resp["statusCode"] == 500, resp
    assert "nothing was sent" in json.loads(resp["body"])["error"]
    assert mock_iot.publish.call_args_list == []
    assert _command_rows() == []


def test_fwe_only_without_signal_id_is_refused(commands_lambda):
    """A command with no body-command map row is not one FWE can act on: refuse (400) for fwe-only (F4.3)."""
    _seed_vehicle(edge_path="fwe-only")
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    resp = commands_lambda.handler(_admin_event({"commandName": "no_such_command", "value": "1"}), None)
    assert resp["statusCode"] == 400, resp
    assert mock_iot.publish.call_args_list == []
    assert _command_rows() == []


class _FailingVehicleTable:
    """Vehicles table whose get_item raises when ``fail(kwargs)`` is true."""

    def __init__(self, real, fail):
        self._real, self._fail = real, fail

    def get_item(self, **kwargs):
        if self._fail(kwargs):
            raise RuntimeError("ProvisionedThroughputExceededException")
        return self._real.get_item(**kwargs)

    def __getattr__(self, name):
        return getattr(self._real, name)


# lock_all_doors reads the row once (VIN + edgePath); request_stored_data_upload does a keyed edgePath read.
_READ_FAILS = {
    "lock_all_doors": lambda kw: True,
    "request_stored_data_upload": lambda kw: kw.get("ProjectionExpression") == "edgePath",
}


@pytest.mark.parametrize("command", sorted(_BODIES))
def test_vehicle_read_error_fails_closed_503(commands_lambda, command):
    """The route is unknown when the vehicles row can't be read: 503, nothing published, no row."""
    _seed_vehicle(edge_path="fwe-only")
    real_table = commands_lambda.ddb.Table

    def table(name):
        t = real_table(name)
        return _FailingVehicleTable(t, _READ_FAILS[command]) if name == _VEHICLES_TABLE else t

    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    with patch.object(commands_lambda.ddb, "Table", side_effect=table):
        resp = commands_lambda.handler(_admin_event(_BODIES[command]), None)
    assert resp["statusCode"] == 503, resp
    assert mock_iot.publish.call_args_list == []
    assert _command_rows() == []


# ── fwe-only car whose manifest doesn't resolve: main's 409, nothing sent (landing review cycle 1 W1) ──
# Main's retire-cms-fleet-model D3 refuses an unresolved manifest with 409 MANIFEST_UNRESOLVED before the
# rate limit, any write and any publish. These pin that for fwe-only cars on both send paths.
# Mutants caught: fwe-only returns the 500 "could not build" refusal instead (both tests); an empty sync ID
# sent for fwe-only cars (both); resolution after the rate limit (budget assertion).

class _UnresolvedStore:
    """Every car names a model with no ACTIVE row, so the resolver raises ManifestUnresolved."""

    def vehicle(self, vin):
        return {"vehicleId": vin, "modelManifestName": "MERIDIAN-NOWHERE"}

    def model_rows(self):
        return []

    def pointer(self, base):
        return None


@pytest.mark.parametrize("command", sorted(_BODIES))
def test_fwe_only_unresolved_manifest_is_409_and_nothing_sent(commands_lambda, command):
    _seed_vehicle(edge_path="fwe-only")
    commands_lambda._manifest_store = _UnresolvedStore()
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    budget = MagicMock(return_value=None)
    commands_lambda._consume_vehicle_budget = budget

    resp = commands_lambda.handler(_admin_event(_BODIES[command]), None)

    assert resp["statusCode"] == 409, resp
    assert json.loads(resp["body"]) == {
        "code": "MANIFEST_UNRESOLVED",
        "error": "MANIFEST_UNRESOLVED: unknown model MERIDIAN-NOWHERE",
    }
    assert mock_iot.publish.call_count == 0
    assert budget.call_count == 0
    rows = boto3.resource("dynamodb", region_name=_REGION).Table(_COMMANDS_TABLE).scan()["Items"]
    assert rows == []
