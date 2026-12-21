"""
T3.1 (spec 2026-12-10-one-cloud-connection-per-car, D5): the SOVD request carries
``modelManifestName`` and ``didProfileRef`` at the top level, so the car never reads
cloud tables.

  - ``modelManifestName`` comes from the vehicle row.
  - ``didProfileRef`` comes from the highest ACTIVE model-manifest row for that name
    (the paginated, cached ``_manifest_store.model_rows()`` read, ``_version_key`` order).
  - A field that can't be resolved is omitted; the request is still published (the
    sidecar answers MISSING_MODEL_MANIFEST / MISSING_DID_PROFILE).

Contract: ``services/simulation/tests/test_car_side_no_aws_calls.py`` (top level, not
under ``parameters``).

Uses moto for DDB (real ``_ManifestStore`` reads) + unittest.mock for the iot-data client.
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
_ENROLLMENT_TABLE = f"cms-{_STAGE}-fleet-enrollment"
_MODEL_TABLE = f"cms-{_STAGE}-model-manifests"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "x")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "x")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE
os.environ.setdefault("FLEET_ENROLLMENT_TABLE_NAME", _ENROLLMENT_TABLE)

_VEHICLE_ID = "VEH-SOVD-MODEL-01"
_VIN = "1TEST0000SOVDMOD01"
_MODEL = "MERIDIAN-VOLT-EV"
_FIELDS = {"modelManifestName", "didProfileRef"}

_MODEL_ROWS = [
    {"modelManifestName": _MODEL, "modelManifestVersion": "1", "status": "ACTIVE", "didProfileRef": "ev-v1"},
    {"modelManifestName": _MODEL, "modelManifestVersion": "3", "status": "ACTIVE", "didProfileRef": "ev-v3"},
    {"modelManifestName": _MODEL, "modelManifestVersion": "2", "status": "ACTIVE", "didProfileRef": "ev-v2"},
    {"modelManifestName": _MODEL, "modelManifestVersion": "9", "status": "INACTIVE", "didProfileRef": "ev-v9"},
    {"modelManifestName": "OTHER-MODEL", "modelManifestVersion": "7", "status": "ACTIVE", "didProfileRef": "other"},
]


@pytest.fixture
def commands_lambda(monkeypatch):
    monkeypatch.setenv("MODEL_MANIFEST_TABLE_NAME", _MODEL_TABLE)
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name=_REGION)
        for name, key in ((_COMMANDS_TABLE, "commandId"), (_VEHICLES_TABLE, "vehicleId")):
            ddb.create_table(
                TableName=name,
                KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}],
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
        yield mod


def _seed(model_name: str | None, model_rows: list) -> None:
    res = boto3.resource("dynamodb", region_name=_REGION)
    item = {"vehicleId": _VEHICLE_ID, "vin": _VIN}
    if model_name is not None:
        item["modelManifestName"] = model_name
    res.Table(_VEHICLES_TABLE).put_item(Item=item)
    for row in model_rows:
        res.Table(_MODEL_TABLE).put_item(Item=row)


def _published_request(mod, command_type: str = "read_dtcs") -> dict:
    mock_iot = MagicMock()
    mod.iot_data = mock_iot
    event = {
        "path": f"/api/commands/{_VEHICLE_ID}",
        "httpMethod": "POST",
        "body": json.dumps({"command_type": command_type, "components": ["ECU_ENGINE"]}),
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "platform-admin", "email": "admin@example.com", "custom:fleetIds": "",
        }}},
    }
    resp = mod.handler(event, None)
    assert resp["statusCode"] == 200, resp
    assert mock_iot.publish.call_count == 1
    return json.loads(mock_iot.publish.call_args.kwargs["payload"])


def _model_fields(payload: dict) -> dict:
    return {k: payload[k] for k in set(payload) & _FIELDS}


def test_both_fields_at_top_level_from_highest_active_row(commands_lambda):
    _seed(_MODEL, _MODEL_ROWS)
    payload = _published_request(commands_lambda)
    assert _model_fields(payload) == {"modelManifestName": _MODEL, "didProfileRef": "ev-v3"}
    assert set(payload.get("parameters") or {}) & _FIELDS == set()


def test_no_model_name_on_vehicle_publishes_without_either_field(commands_lambda):
    _seed(None, _MODEL_ROWS)
    payload = _published_request(commands_lambda)
    assert set(payload) & _FIELDS == set()


def test_no_active_model_row_publishes_model_name_only(commands_lambda):
    _seed(_MODEL, [r for r in _MODEL_ROWS if r["modelManifestName"] != _MODEL or r["status"] != "ACTIVE"])
    payload = _published_request(commands_lambda)
    assert _model_fields(payload) == {"modelManifestName": _MODEL}


def test_active_row_without_did_profile_publishes_model_name_only(commands_lambda):
    rows = [{"modelManifestName": _MODEL, "modelManifestVersion": "4", "status": "ACTIVE"}]
    _seed(_MODEL, rows)
    payload = _published_request(commands_lambda)
    assert _model_fields(payload) == {"modelManifestName": _MODEL}


def test_model_table_unset_publishes_model_name_only(commands_lambda, monkeypatch):
    monkeypatch.delenv("MODEL_MANIFEST_TABLE_NAME")
    _seed(_MODEL, _MODEL_ROWS)
    payload = _published_request(commands_lambda)
    assert _model_fields(payload) == {"modelManifestName": _MODEL}


# --- read_identity carries the model's ECUs (prompt 203, merge with main's D7 identity baselines) ---
# Mutants caught: modelEcus added for every command type (test 2), taken from the lowest ACTIVE
# version (test 1), non-string baselineVersion passed through (test 3).

_ECUS_V3 = [{"ecu": "TCU", "baselineVersion": "3.0.0", "signalCount": 5, "displayName": "Telematics"},
            {"ecu": "BMS", "baselineVersion": "2.1.0"},
            {"ecu": "ADAS"}]


def _rows_with_ecus():
    rows = [dict(r) for r in _MODEL_ROWS]
    for r in rows:
        if r["modelManifestName"] == _MODEL and r["modelManifestVersion"] == "1":
            r["ecus"] = [{"ecu": "OLD", "baselineVersion": "0.1"}]
        if r["modelManifestName"] == _MODEL and r["modelManifestVersion"] == "3":
            r["ecus"] = _ECUS_V3
    return rows


def test_read_identity_carries_model_ecus_from_highest_active_row(commands_lambda):
    _seed(_MODEL, _rows_with_ecus())
    payload = _published_request(commands_lambda, "read_identity")
    assert payload["modelEcus"] == [{"ecu": "TCU", "baselineVersion": "3.0.0"},
                                    {"ecu": "BMS", "baselineVersion": "2.1.0"},
                                    {"ecu": "ADAS"}]


def test_only_read_identity_carries_model_ecus(commands_lambda):
    _seed(_MODEL, _rows_with_ecus())
    assert "modelEcus" not in _published_request(commands_lambda, "read_dtcs")


def test_model_ecus_drop_non_string_fields():
    import commands_lambda as mod
    assert mod._model_ecus_for_request([{"ecu": "TCU", "baselineVersion": 3}, {"ecu": 7}, "x"]) == [{"ecu": "TCU"}]
    assert mod._model_ecus_for_request({"BMS": {"baselineVersion": "1"}}) == [{"ecu": "BMS", "baselineVersion": "1"}]
    assert mod._model_ecus_for_request(None) is None
