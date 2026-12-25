"""Commands Lambda: an actuator command carries the car's own decoder-manifest syncId, or is refused.

Spec 2026-12-07-retire-cms-fleet-model D3 ("Commands Lambda"), mutant M16:
  - an actuator command for a car whose manifest doesn't resolve is refused 409, body code
    ``MANIFEST_UNRESOLVED``, error ``MANIFEST_UNRESOLVED: <reason>``, before any publish and before any
    command row is written; on all three actuator paths (_send_request_stored_data_upload,
    _send_someip_command, _send_command), for each D3 reason
  - controls: ``read_dtcs`` (no manifest syncId) still publishes for the same car; an actuator command for a
    resolved car publishes with the pointer's syncId (real DDB reads through _ManifestStore)
  - ``FWE_DECODER_MANIFEST_NAME`` and ``_current_manifest_sync_id`` are gone from the source

The fleet-wide _current_manifest_sync_id() tests (pointer absent -> bare name, error -> cached value,
60 s expiry) were removed with that function (D3).

Protobuf note: the venv uses protobuf 5.x but command_request_pb2 was compiled with 6.x, so the tests
inject a MagicMock command_request_pb2 that captures the attribute assignments.
"""
import importlib
import json
import os
import sys
import types
from unittest.mock import MagicMock

import boto3
import pytest
from moto import mock_aws

_STAGE = "test"
_REGION = "us-west-2"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"
_VEHICLES_TABLE = f"cms-{_STAGE}-storage-vehicles"
_ENROLLMENT_TABLE = f"cms-{_STAGE}-fleet-enrollment"
_MANIFEST_TABLE = f"cms-{_STAGE}-decoder-manifest"
_MODEL_TABLE = f"cms-{_STAGE}-model-manifests"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE
os.environ.setdefault("FLEET_ENROLLMENT_TABLE_NAME", _ENROLLMENT_TABLE)

_HERE = os.path.dirname(os.path.abspath(__file__))
_LAMBDA_SRC = os.path.normpath(os.path.join(_HERE, "..", "commands_lambda.py"))
_VECTORS_PATH = os.path.normpath(os.path.join(
    _HERE, "..", "..", "..", "modules", "flink", "src", "test", "resources", "manifest_resolution_vectors.json",
))
with open(_VECTORS_PATH, encoding="utf-8") as _f:
    _VECTORS: list = json.load(_f)["vectors"]
_UNRESOLVED = [v for v in _VECTORS if v.get("expectCommandsUnresolved")]

_UNKNOWN_MODEL = "MERIDIAN-GALE"
_UNKNOWN_VIN = "VEH-TEST-UNKNOWN01"
_AZ_SYNC_ID = "meridian-azimuth-v1@3f1c2a9b7e04"

_SETTINGS_ON = {
    "features": {"store_and_forward": True, "upload_on_request": True, "someip_commands": True},
    "upload_on_request": {"default_hold_seconds": 600, "max_hold_seconds": 3600},
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeStore:
    """In-memory manifest store: vehicle(vin) only finds its own VIN's row."""

    def __init__(self, vehicle: dict | None, models: list, pointers: dict) -> None:
        self._vehicle, self._models, self._pointers = vehicle, models, pointers

    def vehicle(self, vin: str) -> dict | None:
        return self._vehicle if self._vehicle and vin == self._vehicle.get("vehicleId") else None

    def model_rows(self) -> list:
        return self._models

    def pointer(self, base: str) -> dict | None:
        return self._pointers.get(base)


def _unknown_model_store(vin: str = _UNKNOWN_VIN) -> _FakeStore:
    """The car names MERIDIAN-GALE, which has only an INACTIVE row; retired-base-v1 and Azimuth are published, so a
    fallback (M16) has a pointer to fall back to."""
    return _FakeStore(
        {"vehicleId": vin, "vin": vin, "modelManifestName": _UNKNOWN_MODEL},
        [
            {"modelManifestName": _UNKNOWN_MODEL, "modelManifestVersion": "1", "status": "INACTIVE",
             "decoderManifestRef": "meridian-gale-v1"},
            {"modelManifestName": "MERIDIAN-AZIMUTH", "modelManifestVersion": "1", "status": "ACTIVE",
             "decoderManifestRef": "meridian-azimuth-v1"},
        ],
        {
            "retired-base-v1": {"syncId": "retired-base-v1@d709385d19c5"},
            "meridian-azimuth-v1": {"syncId": _AZ_SYNC_ID},
            "meridian-gale-v1": {"syncId": "meridian-gale-v1@aaaaaaaaaaaa"},
        },
    )


def _vector_store(v: dict) -> _FakeStore:
    return _FakeStore(v.get("vehicle"), v.get("models", []), v.get("pointers", {}))


def _create_tables() -> None:
    ddb = boto3.client("dynamodb", region_name=_REGION)
    ddb.create_table(
        TableName=_COMMANDS_TABLE,
        KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "commandId", "AttributeType": "S"},
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "timestamp", "AttributeType": "N"},
        ],
        GlobalSecondaryIndexes=[{
            "IndexName": "vehicleId-index",
            "KeySchema": [
                {"AttributeName": "vehicleId", "KeyType": "HASH"},
                {"AttributeName": "timestamp", "KeyType": "RANGE"},
            ],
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
    ddb.create_table(
        TableName=_MANIFEST_TABLE,
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb.create_table(
        TableName=_MODEL_TABLE,
        KeySchema=[
            {"AttributeName": "modelManifestName", "KeyType": "HASH"},
            {"AttributeName": "modelManifestVersion", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "modelManifestName", "AttributeType": "S"},
            {"AttributeName": "modelManifestVersion", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )


def _seed_vehicle(vin: str, **extra) -> None:
    item = {"vehicleId": vin, "vin": vin, "dataSource": "vehicle-telemetry", **extra}
    boto3.resource("dynamodb", region_name=_REGION).Table(_VEHICLES_TABLE).put_item(Item=item)


def _command_rows() -> list:
    return boto3.resource("dynamodb", region_name=_REGION).Table(_COMMANDS_TABLE).scan().get("Items", [])


def _send_event(vehicle_id: str, body: dict) -> dict:
    return {
        "path": f"/api/commands/{vehicle_id}",
        "httpMethod": "POST",
        "body": json.dumps(body),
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


def _invoke(mod, vehicle_id: str, body: dict):
    """Call the handler with a fake command_request_pb2; return (response, captured CommandRequest mock)."""
    mock_req = MagicMock()
    mock_req.SerializeToString.return_value = b"\x08\x01"
    mock_pb = types.ModuleType("command_request_pb2")
    mock_pb.CommandRequest = MagicMock(return_value=mock_req)
    original_pb = sys.modules.get("command_request_pb2")
    sys.modules["command_request_pb2"] = mock_pb
    try:
        resp = mod.handler(_send_event(vehicle_id, body), None)
    finally:
        if original_pb is None:
            sys.modules.pop("command_request_pb2", None)
        else:
            sys.modules["command_request_pb2"] = original_pb
    return resp, mock_req


def _assert_refused_unresolved(mod, resp, reason: str) -> None:
    assert resp["statusCode"] == 409, f"expected 409 MANIFEST_UNRESOLVED ({reason}), got {resp}"
    body = json.loads(resp["body"])
    assert body.get("code") == "MANIFEST_UNRESOLVED", body
    assert body.get("error") == f"MANIFEST_UNRESOLVED: {reason}", body
    assert mod.iot_data.publish.call_count == 0, mod.iot_data.publish.call_args_list
    assert _command_rows() == [], "no command row may be written for a refused command"


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def commands():
    """Fresh commands_lambda under moto with the commands, vehicles, enrollment, pointer and model tables."""
    os.environ["DECODER_MANIFEST_TABLE"] = _MANIFEST_TABLE
    os.environ["MODEL_MANIFEST_TABLE_NAME"] = _MODEL_TABLE
    try:
        with mock_aws():
            _create_tables()
            sys.modules.pop("commands_lambda", None)
            import commands_lambda as mod
            importlib.reload(mod)
            mod._FWE_AGENT_SETTINGS = _SETTINGS_ON
            mod.iot_data = MagicMock()
            yield mod
    finally:
        os.environ.pop("DECODER_MANIFEST_TABLE", None)
        os.environ.pop("MODEL_MANIFEST_TABLE_NAME", None)


# ---------------------------------------------------------------------------
# Refusals: one per actuator path, car's model unknown
# ---------------------------------------------------------------------------

_UNKNOWN_REASON = f"unknown model {_UNKNOWN_MODEL}"


def test_send_command_unknown_model_refused_409(commands):
    """_send_command: an unresolved car gets 409, no publish, no row (M16: bare name or another model's syncId)."""
    _seed_vehicle(_UNKNOWN_VIN)
    commands._manifest_store = _unknown_model_store()
    resp, _ = _invoke(commands, _UNKNOWN_VIN, {"commandName": "SetLockState", "value": True, "signalId": 42})
    _assert_refused_unresolved(commands, resp, _UNKNOWN_REASON)


def test_request_stored_data_upload_unknown_model_refused_409(commands):
    """_send_request_stored_data_upload: same refusal."""
    _seed_vehicle(_UNKNOWN_VIN)
    commands._manifest_store = _unknown_model_store()
    resp, _ = _invoke(commands, _UNKNOWN_VIN, {"commandName": "request_stored_data_upload"})
    _assert_refused_unresolved(commands, resp, _UNKNOWN_REASON)


def test_someip_command_unknown_model_refused_409(commands):
    """_send_someip_command: same refusal."""
    _seed_vehicle(_UNKNOWN_VIN)
    commands._manifest_store = _unknown_model_store()
    resp, _ = _invoke(commands, _UNKNOWN_VIN, {"commandName": "someip_set_int32", "value": 7})
    _assert_refused_unresolved(commands, resp, _UNKNOWN_REASON)


def test_unresolved_vectors_cover_every_d3_reason():
    """The parametrized refusal below runs at least one vector per D3 reason."""
    reasons = {v["expectCommandsUnresolved"] for v in _UNRESOLVED}
    assert "no model" in reasons
    assert any(r.startswith("unknown model ") for r in reasons)
    assert "model has no decoderManifestRef" in reasons
    assert any(r.endswith(" not published") for r in reasons)


@pytest.mark.parametrize("v", _UNRESOLVED, ids=[v["expectCommandsUnresolved"] + " / " + v["vin"] for v in _UNRESOLVED])
def test_send_command_refused_for_each_d3_reason(commands, v):
    """_send_command refuses 409 ``MANIFEST_UNRESOLVED: <reason>`` for every unresolved resolution vector."""
    _seed_vehicle(v["vin"])  # the commands vehicles row (VIN lookup); the manifest store is the vector's
    commands._manifest_store = _vector_store(v)
    resp, _ = _invoke(commands, v["vin"], {"commandName": "SetLockState", "value": True, "signalId": 42})
    _assert_refused_unresolved(commands, resp, v["expectCommandsUnresolved"])


# ---------------------------------------------------------------------------
# Controls (pass before and after D3)
# ---------------------------------------------------------------------------


def test_read_dtcs_for_unresolved_car_still_publishes(commands):
    """read_dtcs carries no manifest syncId, so an unresolved car still gets it."""
    _seed_vehicle(_UNKNOWN_VIN)
    commands._manifest_store = _unknown_model_store()
    resp, _ = _invoke(commands, _UNKNOWN_VIN, {"command_type": "read_dtcs", "components": ["ECU_ENGINE"]})
    assert resp["statusCode"] == 200, resp
    commands.iot_data.publish.assert_called_once()
    assert commands.iot_data.publish.call_args.kwargs["topic"].endswith("/sovd/request")


def test_resolved_car_actuator_publishes_with_pointer_sync_id(commands):
    """A resolved car's actuator command goes out with its model's pointer syncId (real DDB reads via _ManifestStore).

    FWE requires decoder_manifest_sync_id to match the car's current manifest build; a stale or bare name causes
    REASON_CODE_DECODER_MANIFEST_OUT_OF_SYNC (ActuatorCommandManager.cpp:126-134).
    """
    vin = "VEH-TEST-AZRESOLVE1"
    _seed_vehicle(vin, modelManifestName="MERIDIAN-AZIMUTH")
    res = boto3.resource("dynamodb", region_name=_REGION)
    res.Table(_MODEL_TABLE).put_item(Item={
        "modelManifestName": "MERIDIAN-AZIMUTH", "modelManifestVersion": "1",
        "status": "ACTIVE", "decoderManifestRef": "meridian-azimuth-v1",
    })
    res.Table(_MANIFEST_TABLE).put_item(Item={
        "pk": "DECODER#meridian-azimuth-v1#1", "sk": "CURRENT_BUILD", "syncId": _AZ_SYNC_ID,
    })
    resp, req = _invoke(commands, vin, {"commandName": "SetLockState", "value": True, "signalId": 42})
    assert resp["statusCode"] == 200, resp
    assert commands.iot_data.publish.call_count == 2, commands.iot_data.publish.call_args_list  # FWE + legacy
    assert req.actuator_command.decoder_manifest_sync_id == _AZ_SYNC_ID
    assert len(_command_rows()) == 1


# ---------------------------------------------------------------------------
# Source: the fleet-wide manifest name is gone
# ---------------------------------------------------------------------------


def test_no_fwe_decoder_manifest_name_env_read():
    """D3: commands_lambda no longer reads FWE_DECODER_MANIFEST_NAME nor keeps _current_manifest_sync_id."""
    with open(_LAMBDA_SRC, encoding="utf-8") as fh:
        src = fh.read()
    assert "FWE_DECODER_MANIFEST_NAME" not in src
    assert "_current_manifest_sync_id" not in src
