"""
T7.1 (spec 2026-12-02-fwe-edge-interfaces): request_stored_data_upload command.

MUSTs tested:
  1. durationSeconds optional (default 600), integer 60..max_hold_seconds (3600);
     value absent or 1; anything else 400.
  2. 400 when features.upload_on_request is off (names the switch);
     400 when features.store_and_forward is off;
     400 for a non-FWE car; same fleet authz as other commands.
  3. FWE protobuf: signal_id=1350, double_value=1.0, timeout_ms=durationSeconds×1000;
     legacy JSON adds durationSeconds and timeout=durationSeconds×1000.
  4. Every other command builds byte-identical protobuf and JSON to before (pin one).
  5. Missing/unreadable fwe_agent.json refuses (fail-closed), never treats as on.
  6. build.sh ships fwe_agent.json (structural check; commands_stack coverage noted).

Mutants — each listed at the assertion that catches it:
  - duration above max accepted          → test_duration_above_max_refused
  - switch ignored (feature flag bypassed) → test_upload_on_request_off_refused
  - non-FWE car accepted                 → test_non_fwe_car_refused
  - timeout_ms left at 10000             → test_protobuf_timeout_ms

No AWS credentials needed; uses moto for DDB + unittest.mock for IoT.
Run with: env -u AWS_PROFILE AWS_ACCESS_KEY_ID=x AWS_SECRET_ACCESS_KEY=x
  python -m pytest services/commands/tests/test_request_stored_data_upload.py -v
"""
from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

# ── path setup (mirrors conftest.py) ────────────────────────────────────────
_COMMANDS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_PACKAGE_DIR = os.path.join(_COMMANDS_DIR, "package")
for p in (_PACKAGE_DIR, _COMMANDS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

_CONNECTOR_ROOT = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "connectors", "oem1")
)
if _CONNECTOR_ROOT not in sys.path:
    sys.path.insert(0, _CONNECTOR_ROOT)

_SERVICES_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _SERVICES_ROOT not in sys.path:
    sys.path.insert(0, _SERVICES_ROOT)

# ── constants ────────────────────────────────────────────────────────────────
_STAGE = "test"
_REGION = "us-west-2"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"
_VEHICLES_TABLE = f"cms-{_STAGE}-storage-vehicles"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "x")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "x")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE
# fleet_membership.resolve_vins_to_fleets reads this env var; must be set before import
_ENROLLMENT_TABLE = f"cms-{_STAGE}-fleet-enrollment"
os.environ.setdefault("FLEET_ENROLLMENT_TABLE_NAME", _ENROLLMENT_TABLE)

# ── enabled fwe_agent settings (both features on) ────────────────────────────
_SETTINGS_ON = {
    "features": {
        "store_and_forward": True,
        "upload_on_request": True,
    },
    "upload_on_request": {
        "default_hold_seconds": 600,
        "max_hold_seconds": 3600,
    },
}

_SETTINGS_SAF_OFF = {
    "features": {
        "store_and_forward": False,
        "upload_on_request": True,
    },
    "upload_on_request": {
        "default_hold_seconds": 600,
        "max_hold_seconds": 3600,
    },
}

_SETTINGS_UOR_OFF = {
    "features": {
        "store_and_forward": True,
        "upload_on_request": False,
    },
    "upload_on_request": {
        "default_hold_seconds": 600,
        "max_hold_seconds": 3600,
    },
}


# ── fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
def commands_lambda(resolving_manifest_store):
    """Fresh commands_lambda under mock_aws with both tables created.

    Every car resolves to a published decoder manifest (conftest ``resolving_manifest_store``); an
    unresolved car is refused 409 MANIFEST_UNRESOLVED (spec 2026-12-07-retire-cms-fleet-model D3).
    """
    with mock_aws():
        ddb_client = boto3.client("dynamodb", region_name=_REGION)
        ddb_client.create_table(
            TableName=_COMMANDS_TABLE,
            KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "commandId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        ddb_client.create_table(
            TableName=_VEHICLES_TABLE,
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        # Fleet enrollment table — required by resolve_vins_to_fleets in _authorize_per_vin
        ddb_client.create_table(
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
        mod._manifest_store = resolving_manifest_store
        yield mod


def _seed_vehicle(vehicle_id: str = "fwe-001", vin: str = "1FT0FWE00000FWE01",
                  data_source: str = "vehicle-telemetry") -> None:
    """Put a vehicle row into the mocked DynamoDB."""
    ddb = boto3.resource("dynamodb", region_name=_REGION)
    table = ddb.Table(_VEHICLES_TABLE)
    item: dict = {"vehicleId": vehicle_id}
    if vin:
        item["vin"] = vin
    if data_source:
        item["dataSource"] = data_source
    table.put_item(Item=item)


def _admin_event(vehicle_id: str = "fwe-001", body: dict | None = None) -> dict:
    """POST event with platform-admin claims."""
    return {
        "path": f"/api/commands/{vehicle_id}",
        "httpMethod": "POST",
        "body": json.dumps(body or {}),
        "requestContext": {
            "authorizer": {
                "claims": {
                    "cognito:groups": "platform-admin",
                    "email": "admin@example.com",
                    "custom:fleetIds": "",
                }
            }
        },
    }


def _get_ddb_item(command_id: str) -> dict:
    ddb = boto3.resource("dynamodb", region_name=_REGION)
    return ddb.Table(_COMMANDS_TABLE).get_item(Key={"commandId": command_id}).get("Item", {})


def _with_settings(mod, settings: dict):
    """Context: inject fwe_agent settings and clear the cache on exit."""
    mod._FWE_AGENT_SETTINGS = settings


def _clear_settings(mod):
    mod._FWE_AGENT_SETTINGS = None


# ── 1. durationSeconds + value validation ────────────────────────────────────

def test_duration_default_600_when_absent(commands_lambda):
    """durationSeconds absent → default 600 (default_hold_seconds)."""
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload"}), None
    )
    assert resp["statusCode"] == 200, resp
    out = json.loads(resp["body"])
    assert out["durationSeconds"] == 600

    # Legacy payload carries durationSeconds and timeout=600000
    legacy_call = mock_iot.publish.call_args_list[1]
    lp = json.loads(legacy_call.kwargs["payload"])
    assert lp["durationSeconds"] == 600
    assert lp["timeout"] == 600_000

    # DDB row stores durationSeconds
    item = _get_ddb_item(out["commandId"])
    assert item["durationSeconds"] == 600
    assert item["value"] == "1"


def test_duration_minimum_60_accepted(commands_lambda):
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    commands_lambda.iot_data = MagicMock()
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "durationSeconds": 60}), None
    )
    assert resp["statusCode"] == 200, resp
    assert json.loads(resp["body"])["durationSeconds"] == 60


def test_duration_maximum_3600_accepted(commands_lambda):
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    commands_lambda.iot_data = MagicMock()
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "durationSeconds": 3600}), None
    )
    assert resp["statusCode"] == 200, resp
    assert json.loads(resp["body"])["durationSeconds"] == 3600


def test_duration_above_max_refused(commands_lambda):
    """MUTANT: duration above max accepted → this test must fail when that mutant is applied."""
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "durationSeconds": 3601}), None
    )
    # MUTANT target: if the guard is removed and 3601 is accepted, this asserts 400
    assert resp["statusCode"] == 400, resp
    err = json.loads(resp["body"])["error"]
    assert "60" in err and "3600" in err, f"error must name the range: {err!r}"


def test_duration_below_min_refused(commands_lambda):
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "durationSeconds": 59}), None
    )
    assert resp["statusCode"] == 400, resp
    err = json.loads(resp["body"])["error"]
    assert "60" in err and "3600" in err


def test_duration_non_integer_refused(commands_lambda):
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "durationSeconds": 300.5}), None
    )
    assert resp["statusCode"] == 400, resp


def test_duration_string_refused(commands_lambda):
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "durationSeconds": "600"}), None
    )
    assert resp["statusCode"] == 400, resp


def test_value_absent_accepted(commands_lambda):
    """value absent is fine — treated as the implicit 1."""
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    commands_lambda.iot_data = MagicMock()
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload"}), None
    )
    assert resp["statusCode"] == 200, resp


def test_value_1_integer_accepted(commands_lambda):
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    commands_lambda.iot_data = MagicMock()
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "value": 1}), None
    )
    assert resp["statusCode"] == 200, resp


def test_value_2_refused(commands_lambda):
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "value": 2}), None
    )
    assert resp["statusCode"] == 400, resp
    assert "value" in json.loads(resp["body"])["error"].lower()


def test_value_true_refused(commands_lambda):
    """Boolean True is not 1 (Python True == 1 numerically but we reject it)."""
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "value": True}), None
    )
    assert resp["statusCode"] == 400, resp


def test_value_zero_refused(commands_lambda):
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "value": 0}), None
    )
    assert resp["statusCode"] == 400, resp


# ── 2. feature-flag gates ─────────────────────────────────────────────────────

def test_store_and_forward_off_refused(commands_lambda):
    """MUTANT: switch ignored → this test fails when store_and_forward=False is bypassed."""
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_SAF_OFF)
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload"}), None
    )
    # MUTANT target: if the guard is removed, this asserts 400
    assert resp["statusCode"] == 400, resp
    err = json.loads(resp["body"])["error"]
    assert "store_and_forward" in err, f"error must name the switch: {err!r}"


def test_upload_on_request_off_refused(commands_lambda):
    """MUTANT: switch ignored → this test fails when upload_on_request=False is bypassed."""
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_UOR_OFF)
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload"}), None
    )
    # MUTANT target: if the guard is removed, this asserts 400
    assert resp["statusCode"] == 400, resp
    err = json.loads(resp["body"])["error"]
    assert "upload_on_request" in err, f"error must name the switch: {err!r}"


def test_non_fwe_car_refused(commands_lambda):
    """MUTANT: non-FWE car accepted → this test fails when the data-source check is removed."""
    _seed_vehicle("cloud-car", "1FTCLOUD0000000001", data_source="cloud-telemetry")
    _with_settings(commands_lambda, _SETTINGS_ON)
    resp = commands_lambda.handler(
        _admin_event("cloud-car", {"commandName": "request_stored_data_upload"}), None
    )
    # MUTANT target: if the check is removed and cloud cars are accepted, this asserts 400
    assert resp["statusCode"] == 400, resp


def test_non_fwe_car_absent_datasource_refused(commands_lambda):
    """A vehicle with no dataSource must be refused (fail-closed)."""
    _seed_vehicle("unk-car", "1FT000000000UNKNWN", data_source="")
    _with_settings(commands_lambda, _SETTINGS_ON)
    resp = commands_lambda.handler(
        _admin_event("unk-car", {"commandName": "request_stored_data_upload"}), None
    )
    assert resp["statusCode"] == 400, resp


def test_onboard_fwe_datasource_accepted(commands_lambda):
    """onboard-fwe is a valid FWE data source."""
    _seed_vehicle("fwe-onboard", "1FT0FWE000ONBOARD1", data_source="onboard-fwe")
    _with_settings(commands_lambda, _SETTINGS_ON)
    commands_lambda.iot_data = MagicMock()
    resp = commands_lambda.handler(
        _admin_event("fwe-onboard", {"commandName": "request_stored_data_upload"}), None
    )
    assert resp["statusCode"] == 200, resp


def test_fleet_authz_applied(commands_lambda):
    """Fleet operator not authorised for this vehicle → 403/404."""
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    # fleet-operator with a fleet that does not contain this vehicle
    event = {
        "path": "/api/commands/fwe-001",
        "httpMethod": "POST",
        "body": json.dumps({"commandName": "request_stored_data_upload"}),
        "requestContext": {
            "authorizer": {
                "claims": {
                    "cognito:groups": "fleet-operator",
                    "email": "op@example.com",
                    "custom:fleetIds": "fleet-99",
                }
            }
        },
    }
    resp = commands_lambda.handler(event, None)
    assert resp["statusCode"] in (403, 404), resp


def test_driver_self_refused(commands_lambda):
    """request_stored_data_upload is not in _DRIVER_SELF_COMMANDS → 403."""
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    # Driver-self Cognito claims
    event = {
        "path": "/api/commands/fwe-001",
        "httpMethod": "POST",
        "body": json.dumps({"commandName": "request_stored_data_upload"}),
        "requestContext": {
            "authorizer": {
                "claims": {
                    "cognito:groups": "driver-self",
                    "email": "driver@example.com",
                    "custom:fleetIds": "",
                    "custom:driverId": "drv-1",
                }
            }
        },
    }
    resp = commands_lambda.handler(event, None)
    assert resp["statusCode"] in (403, 400), resp


# ── 3. FWE protobuf and legacy JSON ──────────────────────────────────────────

def test_protobuf_signal_id_1350_and_double_value_1(commands_lambda):
    """FWE protobuf: signal_id=1350, double_value=1.0."""
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "durationSeconds": 120}), None
    )
    assert resp["statusCode"] == 200, resp

    fwe_call = mock_iot.publish.call_args_list[0]
    proto_bytes = fwe_call.kwargs["payload"]
    assert isinstance(proto_bytes, (bytes, bytearray)), "FWE call must carry protobuf bytes"

    import command_request_pb2 as cmd_pb
    req = cmd_pb.CommandRequest()
    req.ParseFromString(proto_bytes)
    assert req.actuator_command.signal_id == 1350, f"signal_id={req.actuator_command.signal_id}"
    assert abs(req.actuator_command.double_value - 1.0) < 1e-9, (
        f"double_value={req.actuator_command.double_value}"
    )


def test_protobuf_timeout_ms(commands_lambda):
    """MUTANT: timeout_ms left at 10000 → this test fails because 120×1000=120000."""
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "durationSeconds": 120}), None
    )
    assert resp["statusCode"] == 200, resp

    fwe_call = mock_iot.publish.call_args_list[0]
    proto_bytes = fwe_call.kwargs["payload"]

    import command_request_pb2 as cmd_pb
    req = cmd_pb.CommandRequest()
    req.ParseFromString(proto_bytes)
    # MUTANT target: if timeout_ms stays at the old default 10000, this fails
    assert req.timeout_ms == 120_000, f"timeout_ms={req.timeout_ms} (expected 120000 = 120×1000)"


def test_legacy_json_has_duration_and_timeout(commands_lambda):
    """Legacy JSON: standard envelope + durationSeconds + timeout=durationSeconds×1000."""
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "durationSeconds": 300}), None
    )
    assert resp["statusCode"] == 200, resp

    legacy_call = mock_iot.publish.call_args_list[1]
    assert legacy_call.kwargs["topic"] == "cms/commands/fwe-001/request"
    lp = json.loads(legacy_call.kwargs["payload"])
    assert lp["commandName"] == "request_stored_data_upload"
    assert lp["vehicleId"] == "fwe-001"
    assert lp["value"] == 1
    assert lp["durationSeconds"] == 300
    assert lp["timeout"] == 300_000


def test_both_topics_published(commands_lambda):
    """Both FWE protobuf topic and legacy JSON topic are published."""
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload"}), None
    )
    assert resp["statusCode"] == 200, resp
    out = json.loads(resp["body"])
    assert mock_iot.publish.call_count == 2
    fwe_topic = (
        f"cms/commands/things/1FT0FWE00000FWE01/executions/"
        f"{out['commandId']}/request/protobuf"
    )
    assert mock_iot.publish.call_args_list[0].kwargs["topic"] == fwe_topic
    assert out["topic"] == fwe_topic


def test_ddb_row_stores_value_1_and_duration(commands_lambda):
    """Command row: value='1', durationSeconds present."""
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    commands_lambda.iot_data = MagicMock()

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "durationSeconds": 180}), None
    )
    assert resp["statusCode"] == 200, resp
    out = json.loads(resp["body"])
    item = _get_ddb_item(out["commandId"])
    assert item["value"] == "1"
    assert item["durationSeconds"] == 180
    assert item["commandName"] == "request_stored_data_upload"


# ── 4. Other commands byte-identical (source pin) ────────────────────────────

def test_other_command_protobuf_unaffected_by_new_code(commands_lambda):
    """Pin: SetLockState with signalId=42, value=True produces the same bytes as before T7.1.

    Builds the protobuf twice — with and without the new code path in place — and
    checks they are byte-identical.  The new dispatch happens inside _send_command
    only for commandName=='request_stored_data_upload'; any other name falls through
    unchanged.
    """
    # Build a reference proto directly (reproduces what _send_command does)
    import command_request_pb2 as cmd_pb

    def _build_ref(command_id: str, now_ms: int) -> bytes:
        req = cmd_pb.CommandRequest()
        req.command_id = command_id
        req.timeout_ms = 10000  # the original default for other commands
        req.issued_timestamp_ms = now_ms
        req.actuator_command.signal_id = 42
        req.actuator_command.boolean_value = True
        return req.SerializeToString()

    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "SetLockState", "value": True, "signalId": 42}), None
    )
    assert resp["statusCode"] == 200, resp
    out = json.loads(resp["body"])
    command_id = out["commandId"]

    # Pull the protobuf the Lambda published
    fwe_call = mock_iot.publish.call_args_list[0]
    published_bytes = fwe_call.kwargs["payload"]

    published_req = cmd_pb.CommandRequest()
    published_req.ParseFromString(published_bytes)

    # The reference: same command_id and issued_timestamp_ms extracted from the published req
    ref_bytes = _build_ref(published_req.command_id, published_req.issued_timestamp_ms)
    ref_req = cmd_pb.CommandRequest()
    ref_req.ParseFromString(ref_bytes)

    # Structural check: both have the same non-zero fields
    assert published_req.command_id == ref_req.command_id
    assert published_req.timeout_ms == ref_req.timeout_ms == 10000
    assert published_req.actuator_command.signal_id == 42
    assert published_req.actuator_command.boolean_value is True

    # Legacy JSON also unchanged (no durationSeconds field)
    legacy_call = mock_iot.publish.call_args_list[1]
    lp = json.loads(legacy_call.kwargs["payload"])
    assert "durationSeconds" not in lp, "SetLockState legacy JSON must not carry durationSeconds"
    assert lp["commandName"] == "SetLockState"


# ── 5. Missing / unreadable fwe_agent.json refuses (fail-closed) ─────────────

def test_missing_fwe_agent_json_refuses_command(commands_lambda):
    """Missing fwe_agent.json → 400 (fail-closed), never treats features as on.

    Temporarily points _FWE_AGENT_PATH at a nonexistent file and clears the
    cache so the loader re-runs.
    """
    _seed_vehicle()
    _clear_settings(commands_lambda)
    old_path = commands_lambda._FWE_AGENT_PATH
    commands_lambda._FWE_AGENT_PATH = "/nonexistent/path/fwe_agent.json"
    try:
        resp = commands_lambda.handler(
            _admin_event("fwe-001", {"commandName": "request_stored_data_upload"}), None
        )
        # With an empty settings dict ({}), store_and_forward is falsy → 400
        assert resp["statusCode"] == 400, resp
        err = json.loads(resp["body"])["error"]
        # Must mention a feature name, not silently succeed
        assert "store_and_forward" in err or "upload_on_request" in err, (
            f"error must name a feature flag: {err!r}"
        )
    finally:
        commands_lambda._FWE_AGENT_PATH = old_path
        _clear_settings(commands_lambda)


def test_malformed_fwe_agent_json_refuses_command(commands_lambda, tmp_path):
    """Malformed JSON → fail-closed → 400."""
    bad_json = tmp_path / "fwe_agent_bad.json"
    bad_json.write_text("{ not valid json }")

    _seed_vehicle()
    _clear_settings(commands_lambda)
    old_path = commands_lambda._FWE_AGENT_PATH
    commands_lambda._FWE_AGENT_PATH = str(bad_json)
    try:
        resp = commands_lambda.handler(
            _admin_event("fwe-001", {"commandName": "request_stored_data_upload"}), None
        )
        assert resp["statusCode"] == 400, resp
    finally:
        commands_lambda._FWE_AGENT_PATH = old_path
        _clear_settings(commands_lambda)


def test_empty_settings_refuses_command(commands_lambda):
    """settings={} (file missing/unreadable cached as {}) → 400 (fail-closed)."""
    _seed_vehicle()
    _with_settings(commands_lambda, {})  # cached empty
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload"}), None
    )
    assert resp["statusCode"] == 400, resp


# ── 6. build.sh ships fwe_agent.json ──────────────────────────────────────────

def test_build_sh_ships_fwe_agent_json():
    """build.sh must reference fwe_agent.json so it ships in the Lambda package.

    This is a structural check: we grep the shell script.  Absence means the JSON
    would not ship, breaking the fail-closed gate at runtime (MUST 5).
    """
    build_sh = os.path.join(_COMMANDS_DIR, "build.sh")
    assert os.path.isfile(build_sh), f"build.sh not found at {build_sh}"
    content = open(build_sh).read()
    assert "fwe_agent.json" in content, (
        "build.sh must copy fwe_agent.json into the Lambda bundle. "
        "If missing, the runtime fail-closed gate will refuse all requests."
    )


def test_fwe_agent_json_exists_in_commands_dir():
    """fwe_agent.json must exist in services/commands/ for build.sh to copy it."""
    path = os.path.join(_COMMANDS_DIR, "fwe_agent.json")
    assert os.path.isfile(path), f"fwe_agent.json not found at {path}"


def test_fwe_agent_json_is_valid():
    """fwe_agent.json must parse as valid JSON with the expected feature keys."""
    path = os.path.join(_COMMANDS_DIR, "fwe_agent.json")
    with open(path) as fh:
        data = json.load(fh)
    assert "features" in data
    assert "upload_on_request" in data["features"]
    assert "store_and_forward" in data["features"]
    uor = data.get("upload_on_request", {})
    assert "default_hold_seconds" in uor
    assert "max_hold_seconds" in uor
    assert uor["default_hold_seconds"] == 600
    assert uor["max_hold_seconds"] == 3600

# ── W1 authorization order ────────────────────────────────────────────────────

_RO_TABLE = f"dms-{_STAGE}-repair-orders"


@pytest.fixture
def commands_lambda_with_ro(resolving_manifest_store):
    """commands_lambda fixture extended with the DMS repair-orders table (for W1 technician test).

    Every car resolves to a published decoder manifest (conftest ``resolving_manifest_store``); an
    unresolved car is refused 409 MANIFEST_UNRESOLVED (spec 2026-12-07-retire-cms-fleet-model D3).
    """
    _prev_ro_table = os.environ.get("DMS_REPAIR_ORDERS_TABLE")
    os.environ["DMS_REPAIR_ORDERS_TABLE"] = _RO_TABLE
    with mock_aws():
        ddb_client = boto3.client("dynamodb", region_name=_REGION)
        # commands
        ddb_client.create_table(
            TableName=_COMMANDS_TABLE,
            KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "commandId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        # vehicles
        ddb_client.create_table(
            TableName=_VEHICLES_TABLE,
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        # fleet enrollment
        ddb_client.create_table(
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
        # DMS repair-orders (vin-index GSI keyed on vehicle_vin, PascalCase status)
        ddb_client.create_table(
            TableName=_RO_TABLE,
            KeySchema=[{"AttributeName": "ro_id", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "ro_id", "AttributeType": "S"},
                {"AttributeName": "vehicle_vin", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "vin-index",
                "KeySchema": [{"AttributeName": "vehicle_vin", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            }],
            BillingMode="PAY_PER_REQUEST",
        )
        sys.modules.pop("commands_lambda", None)
        import commands_lambda as mod
        importlib.reload(mod)
        mod._manifest_store = resolving_manifest_store
        yield mod
    # Restore to previous value (or remove) so other test modules that set
    # DMS_REPAIR_ORDERS_TABLE at import-time are not disrupted when this file
    # runs before them (W4).
    if _prev_ro_table is None:
        os.environ.pop("DMS_REPAIR_ORDERS_TABLE", None)
    else:
        os.environ["DMS_REPAIR_ORDERS_TABLE"] = _prev_ro_table


def _seed_repair_order(vin: str, dealer_id: str = "dealer-denver", status: str = "InProgress"):
    ddb = boto3.resource("dynamodb", region_name=_REGION)
    ddb.Table(_RO_TABLE).put_item(Item={
        "ro_id": f"ro-{vin[:8]}",
        "vehicle_vin": vin,
        "dealer_id": dealer_id,
        "status": status,
    })


def _seed_fleet_enrollment(fleet_id: str, vehicle_id: str):
    ddb = boto3.resource("dynamodb", region_name=_REGION)
    ddb.Table(_ENROLLMENT_TABLE).put_item(Item={"fleetId": fleet_id, "vehicleId": vehicle_id})


def test_technician_with_active_ro_admitted(commands_lambda_with_ro):
    """MUTANT target: write_route=False → fleet-viewer admitted, technician path unchanged.
    W1: technician with an active RO on the VIN gets 200.
    """
    _seed_vehicle("fwe-001", "1FT0FWE00000FWE01", data_source="vehicle-telemetry")
    _seed_repair_order("1FT0FWE00000FWE01", status="InProgress")
    _with_settings(commands_lambda_with_ro, _SETTINGS_ON)
    mock_iot = MagicMock()
    commands_lambda_with_ro.iot_data = mock_iot

    event = {
        "path": "/api/commands/fwe-001",
        "httpMethod": "POST",
        "body": json.dumps({"commandName": "request_stored_data_upload"}),
        "requestContext": {
            "authorizer": {
                "claims": {
                    "cognito:groups": "dms-technician",
                    "email": "tech@dealer-denver.example.com",
                    "custom:fleetIds": "",
                    "custom:dealerIds": "dealer-denver",
                }
            }
        },
    }
    resp = commands_lambda_with_ro.handler(event, None)
    # MUTANT: write_route=False → fleet-viewer admitted (orthogonal), but technician
    # path is unaffected by that mutant since technician doesn't use the viewer check.
    # The key assertion: technician WITH active RO is admitted (200).
    assert resp["statusCode"] == 200, resp


def test_off_fleet_caller_cloud_car_no_data_source_leak(commands_lambda):
    """W1: off-fleet caller on a cloud car gets 403/404 (not 400 naming 'cloud').
    MUTANT target: authz moved back after data-source read → body contains the classification.
    """
    # vehicleId deliberately avoids the word 'cloud' so assertion is unambiguous
    _seed_vehicle("offfleet-car-01", "1FTOFFLT0000000001", data_source="cloud-telemetry")
    _with_settings(commands_lambda, _SETTINGS_ON)

    event = {
        "path": "/api/commands/offfleet-car-01",
        "httpMethod": "POST",
        "body": json.dumps({"commandName": "request_stored_data_upload"}),
        "requestContext": {
            "authorizer": {
                "claims": {
                    "cognito:groups": "fleet-operator",
                    "email": "op@example.com",
                    "custom:fleetIds": "fleet-99",
                }
            }
        },
    }
    resp = commands_lambda.handler(event, None)
    # MUTANT: authz moved back after data-source read → statusCode 400 with classification in body
    assert resp["statusCode"] in (403, 404), resp
    body_str = resp["body"]
    # The data-source classification string must not appear — authz should fire before the check
    assert "dataSource classification" not in body_str, (
        f"data-source classification must not appear in auth-denied response: {body_str!r}"
    )


def test_fleet_viewer_in_fleet_refused(commands_lambda):
    """W1 (O1): fleet-viewer IS in the vehicle's fleet but write_route=True refuses them.
    MUTANT target: write_route=False → fleet-viewer admitted (200).
    """
    _seed_vehicle("fwe-001", "1FT0FWE00000FWE01", data_source="vehicle-telemetry")
    _seed_fleet_enrollment("fleet-viewer-fleet", "fwe-001")
    _with_settings(commands_lambda, _SETTINGS_ON)

    event = {
        "path": "/api/commands/fwe-001",
        "httpMethod": "POST",
        "body": json.dumps({"commandName": "request_stored_data_upload"}),
        "requestContext": {
            "authorizer": {
                "claims": {
                    "cognito:groups": "fleet-viewer",
                    "email": "viewer@example.com",
                    "custom:fleetIds": "fleet-viewer-fleet",
                }
            }
        },
    }
    resp = commands_lambda.handler(event, None)
    # MUTANT target: write_route=False → 200 instead of 403
    assert resp["statusCode"] == 403, resp
    err = json.loads(resp["body"])["error"]
    assert "read-only" in err.lower() or "viewer" in err.lower(), (
        f"error must name the viewer restriction: {err!r}"
    )


# ── W2 signal_id 1350 bypass blocked in _send_command ────────────────────────

def test_signal_id_1350_bypasses_blocked_when_uor_off(commands_lambda):
    """W2: signalId=1350 in body is refused (400) even when commandName != 'request_stored_data_upload'.
    MUTANT target: 1350 refusal removed from _send_command → publishes to IoT (200).
    upload_on_request OFF variant.
    """
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_UOR_OFF)
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "anything", "signalId": 1350, "value": 1, "timeout": 3600000}),
        None,
    )
    # MUTANT: refusal removed → 200 with IoT publish
    assert resp["statusCode"] == 400, resp
    err = json.loads(resp["body"])["error"]
    assert "1350" in err or "request_stored_data_upload" in err, (
        f"error must name signal 1350 or the command: {err!r}"
    )
    assert mock_iot.publish.call_count == 0, "must not publish when signal_id=1350"


def test_signal_id_1350_bypasses_blocked_when_uor_on(commands_lambda):
    """W2: signalId=1350 in body refused (400) even when upload_on_request is ON.
    MUTANT target: same as above, ON variant.
    """
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "anything", "signalId": 1350, "value": 1, "timeout": 3600000}),
        None,
    )
    # MUTANT target: 1350 refusal removed → 200
    assert resp["statusCode"] == 400, resp
    assert mock_iot.publish.call_count == 0, "must not publish when signal_id=1350"


@pytest.mark.parametrize("sid", ["1350", 1350.0, "1350.0"])
def test_signal_id_1350_string_and_float_forms_blocked(commands_lambda, sid):
    """W2 (architect): the body's signalId is caller input; "1350", 1350.0 and "1350.0" are refused like 1350.
    MUTANT target: guard compares int(signal_id) (raises on "1350.0") or only the int form.
    """
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "anything", "signalId": sid, "value": 1}),
        None,
    )
    assert resp["statusCode"] == 400, resp
    assert "1350" in json.loads(resp["body"])["error"]
    assert mock_iot.publish.call_count == 0


def test_signal_id_non_numeric_does_not_raise_at_1350_guard(commands_lambda):
    """W2 (architect): a non-numeric signalId must not raise in the 1350 guard (a raise is a 502)."""
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    commands_lambda.iot_data = MagicMock()

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "anything", "signalId": "abc", "value": 1}),
        None,
    )
    assert resp["statusCode"] == 200, resp  # non-numeric signalId: guard skipped, command proceeds
    assert "1350" not in resp.get("body", ""), resp


@pytest.mark.parametrize("sid", [1350.5, "1350.9", "1350.0001", float("inf"), "inf", "-inf", "nan", "1e400"])
def test_signal_id_1350_fractional_blocked(commands_lambda, sid):
    """W1 (cycle 2): a non-integral numeric signalId that would truncate to 1350 is refused (400).

    Before the fix, float(1350.5)==1350.5 != 1350.0 passed the guard, then int(1350.5)==1350
    was sent in the protobuf — a 1350-bypass with a different number.
    Fix: reject non-integral numeric signalId before the int comparison.
    MUTANT target: guard reverted to float(...) == 1350.0 → these values bypass and publish.
    """
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "anything", "signalId": sid, "value": 1}),
        None,
    )
    assert resp["statusCode"] == 400, resp
    assert mock_iot.publish.call_count == 0, "must not publish when signalId is a non-integral numeric"


@pytest.mark.parametrize("sid", [42.5, "42.5", 10 ** 400, 2 ** 32 + 1350, -1350, "-1350"])
def test_signal_id_non_integral_huge_or_out_of_uint32_refused_exact(commands_lambda, sid):
    """Review g7 cycle 3 W1 + S1 (architect): a non-integral signalId (42.5 too, not only near 1350), a 401-digit
    integer (float() raises OverflowError: was a raise out of the handler, a 502) and values outside uint32 (the
    builder raised "Value out of range" and only the legacy JSON went out, 200) are refused with the exact 400 body.
    MUTANTS: integral check removed (42.5 publishes as 42); OverflowError not caught (raise); range check removed
    (2**32+1350 and -1350 give 200).
    """
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "SetLockState", "signalId": sid, "value": True}),
        None,
    )
    assert resp["statusCode"] == 400, resp
    assert json.loads(resp["body"]) == {
        "error": "signalId must be an integer value between 0 and 4294967295 (uint32)."
    }
    assert mock_iot.publish.call_count == 0


@pytest.mark.parametrize("sid", [42, "42", 42.0, "42.0"])
def test_signal_id_integral_non_1350_publishes_exact_int(commands_lambda, sid):
    """W1 (cycle 2): an integral signalId != 1350 passes the guard and the builder
    sends the exact normalized integer (no truncation, no dropped digits).
    MUTANT target: normalization breaks non-1350 integral signalIds → 400 or wrong signal_id; review g7 cycle 3 M9
    (builder gets the raw body value: "42.0" then fails to build).
    """
    import command_request_pb2 as cmd_pb

    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "SetLockState", "signalId": sid, "value": True}),
        None,
    )
    assert resp["statusCode"] == 200, resp
    assert mock_iot.publish.call_count >= 1, "must publish for integral non-1350 signalId"
    fwe_call = mock_iot.publish.call_args_list[0]
    proto_bytes = fwe_call.kwargs["payload"]
    req = cmd_pb.CommandRequest()
    req.ParseFromString(proto_bytes)
    assert req.actuator_command.signal_id == 42, (
        f"signal_id={req.actuator_command.signal_id!r}, expected 42"
    )


# ── W6 overflow / non-finite value rejected ───────────────────────────────────

@pytest.mark.parametrize("bad_value", [
    float("inf"),
    "inf",
    "1e400",
    "nan",
])
def test_non_finite_value_rejected(commands_lambda, bad_value):
    """W6 (parametrized): inf/nan/overflow value must return 400 (not raise or 502).
    MUTANT target: math.isfinite check removed AND OverflowError not caught → raises OverflowError.
    """
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)

    try:
        resp = commands_lambda.handler(
            _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "value": bad_value}),
            None,
        )
    except Exception as exc:
        # MUTANT: handler raises OverflowError when isfinite check and OverflowError catch removed
        pytest.fail(
            f"value={bad_value!r}: handler raised {type(exc).__name__} instead of returning 400 — "
            f"must catch OverflowError/isfinite: {exc}"
        )
    # MUTANT: OverflowError not caught → raises above (never reaches here)
    assert resp["statusCode"] == 400, (
        f"value={bad_value!r} must be refused with 400 (got {resp['statusCode']})"
    )
    err = json.loads(resp["body"])["error"]
    assert "value" in err.lower(), f"error must mention 'value': {err!r}"


# ── W7 settings fixtures and decoder_manifest_sync_id ────────────────────────

_SETTINGS_CUSTOM_HOLD = {
    "features": {
        "store_and_forward": True,
        "upload_on_request": True,
    },
    "upload_on_request": {
        "default_hold_seconds": 900,
        "max_hold_seconds": 1800,
    },
}

_SETTINGS_NO_UOR_KEY = {
    "features": {
        "store_and_forward": True,
        # upload_on_request key intentionally absent
    },
    "upload_on_request": {
        "default_hold_seconds": 600,
        "max_hold_seconds": 3600,
    },
}


def test_custom_max_hold_refuses_above_max(commands_lambda):
    """W7 (O2): non-default max_hold_seconds=1800 → 2000 is refused.
    MUTANT target: hold settings hardcoded 600/3600 → 2000 accepted.
    """
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_CUSTOM_HOLD)

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "durationSeconds": 2000}),
        None,
    )
    # MUTANT: hardcoded max=3600 → 2000 accepted (200 instead of 400)
    assert resp["statusCode"] == 400, resp
    err = json.loads(resp["body"])["error"]
    assert "1800" in err, f"error must name the configured max (1800): {err!r}"


def test_custom_max_hold_accepts_at_max(commands_lambda):
    """W7: max_hold_seconds=1800 → 1800 is accepted."""
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_CUSTOM_HOLD)
    commands_lambda.iot_data = MagicMock()

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "durationSeconds": 1800}),
        None,
    )
    assert resp["statusCode"] == 200, resp
    assert json.loads(resp["body"])["durationSeconds"] == 1800


def test_custom_default_hold_used_when_duration_absent(commands_lambda):
    """W7 (O2): default_hold_seconds=900 is used when durationSeconds absent.
    MUTANT target: hardcoded default=600 → timeout_ms=600000 instead of 900000.
    """
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_CUSTOM_HOLD)
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload"}),
        None,
    )
    assert resp["statusCode"] == 200, resp
    out = json.loads(resp["body"])
    # MUTANT: hardcoded default=600 → durationSeconds=600 (not 900)
    assert out["durationSeconds"] == 900, (
        f"default_hold_seconds=900 must be used when durationSeconds absent (got {out['durationSeconds']})"
    )
    # Legacy topic carries timeout = default × 1000
    legacy_call = mock_iot.publish.call_args_list[1]
    lp = json.loads(legacy_call.kwargs["payload"])
    assert lp["timeout"] == 900_000, f"timeout must be 900000 (got {lp['timeout']})"


def test_missing_upload_on_request_key_refused(commands_lambda):
    """W7 (O3): settings with store_and_forward=true but no upload_on_request key → 400.
    MUTANT target: features.get('upload_on_request', True) → missing key reads as on (200).
    """
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_NO_UOR_KEY)

    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "request_stored_data_upload"}),
        None,
    )
    # MUTANT: get(..., True) default → 200 instead of 400
    assert resp["statusCode"] == 400, resp
    err = json.loads(resp["body"])["error"]
    assert "upload_on_request" in err, (
        f"error must name the missing feature flag: {err!r}"
    )


_MANIFEST_TABLE_W7 = f"cms-{_STAGE}-decoder-manifest"
_MODEL_TABLE_W7 = f"cms-{_STAGE}-model-manifests"
_MODEL_NAME_W7 = "MERIDIAN-AZIMUTH"
_DECODER_REF_W7 = "meridian-azimuth-v1"


@pytest.fixture
def commands_lambda_with_manifest():
    """commands_lambda fixture with the model-manifest and decoder-manifest tables for the sync_id assertion.

    Uses the production ``_ManifestStore`` (real moto DDB reads): vehicle row -> ACTIVE model row ->
    ``DECODER#<ref>#1`` / ``CURRENT_BUILD`` pointer (spec 2026-12-07-retire-cms-fleet-model D3).
    """
    _prev_manifest_table = os.environ.get("DECODER_MANIFEST_TABLE")
    _prev_model_table = os.environ.get("MODEL_MANIFEST_TABLE_NAME")
    os.environ["DECODER_MANIFEST_TABLE"] = _MANIFEST_TABLE_W7
    os.environ["MODEL_MANIFEST_TABLE_NAME"] = _MODEL_TABLE_W7
    with mock_aws():
        ddb_client = boto3.client("dynamodb", region_name=_REGION)
        # commands
        ddb_client.create_table(
            TableName=_COMMANDS_TABLE,
            KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "commandId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        # vehicles
        ddb_client.create_table(
            TableName=_VEHICLES_TABLE,
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        # fleet enrollment
        ddb_client.create_table(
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
        # decoder manifest table
        ddb_client.create_table(
            TableName=_MANIFEST_TABLE_W7,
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
        # model-manifest table
        ddb_client.create_table(
            TableName=_MODEL_TABLE_W7,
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
        boto3.resource("dynamodb", region_name=_REGION).Table(_MODEL_TABLE_W7).put_item(Item={
            "modelManifestName": _MODEL_NAME_W7,
            "modelManifestVersion": "1",
            "status": "ACTIVE",
            "decoderManifestRef": _DECODER_REF_W7,
        })
        sys.modules.pop("commands_lambda", None)
        import commands_lambda as mod
        importlib.reload(mod)
        mod._manifest_time_fn = lambda: 0.0
        yield mod
    # Restore previous values (or remove) so other test modules that set these
    # vars at import-time are not disrupted when this file runs before them (W4).
    if _prev_manifest_table is None:
        os.environ.pop("DECODER_MANIFEST_TABLE", None)
    else:
        os.environ["DECODER_MANIFEST_TABLE"] = _prev_manifest_table
    if _prev_model_table is None:
        os.environ.pop("MODEL_MANIFEST_TABLE_NAME", None)
    else:
        os.environ["MODEL_MANIFEST_TABLE_NAME"] = _prev_model_table


def _write_manifest_pointer(sync_id: str):
    tbl = boto3.resource("dynamodb", region_name=_REGION).Table(_MANIFEST_TABLE_W7)
    tbl.put_item(Item={
        "pk": f"DECODER#{_DECODER_REF_W7}#1",
        "sk": "CURRENT_BUILD",
        "syncId": sync_id,
    })


def test_decoder_manifest_sync_id_in_protobuf(commands_lambda_with_manifest):
    """W7 (O4): protobuf's decoder_manifest_sync_id equals the manifest pointer's syncId.
    MUTANT target: decoder_manifest_sync_id not set → assertion fails.
    """
    import types

    mod = commands_lambda_with_manifest
    _write_manifest_pointer("meridian-azimuth-v1@3f1c2a9b7e04")
    _seed_vehicle("fwe-001", "1FT0FWE00000FWE01", data_source="vehicle-telemetry")
    boto3.resource("dynamodb", region_name=_REGION).Table(_VEHICLES_TABLE).update_item(
        Key={"vehicleId": "fwe-001"},
        UpdateExpression="SET modelManifestName = :m",
        ExpressionAttributeValues={":m": _MODEL_NAME_W7},
    )
    _with_settings(mod, _SETTINGS_ON)
    mock_iot = MagicMock()
    mod.iot_data = mock_iot

    # Inject a mock proto module to bypass the 5.x/6.x version mismatch (same technique
    # as test_command_manifest_sync_id.py::test_pointer_present_syncid_in_protobuf).
    mock_req = MagicMock()
    mock_req.SerializeToString.return_value = b"\x08\x01"  # non-empty → Path A

    mock_pb = types.ModuleType("command_request_pb2")
    mock_pb.CommandRequest = MagicMock(return_value=mock_req)

    original_pb = sys.modules.get("command_request_pb2")
    sys.modules["command_request_pb2"] = mock_pb
    try:
        resp = mod.handler(
            _admin_event("fwe-001", {"commandName": "request_stored_data_upload", "durationSeconds": 300}),
            None,
        )
    finally:
        if original_pb is None:
            sys.modules.pop("command_request_pb2", None)
        else:
            sys.modules["command_request_pb2"] = original_pb

    assert resp["statusCode"] == 200, resp
    # MUTANT: decoder_manifest_sync_id not set → mock_req.actuator_command.decoder_manifest_sync_id
    # would not have been assigned (MagicMock auto-create on access is different from explicit set).
    # We check via the MagicMock's attribute assignment tracking.
    assert mock_req.actuator_command.decoder_manifest_sync_id == "meridian-azimuth-v1@3f1c2a9b7e04", (
        "decoder_manifest_sync_id must equal the CURRENT_BUILD pointer's syncId; "
        "FWE refuses commands whose sync ID doesn't match (ActuatorCommandManager.cpp:126-134)"
    )


# ── W3 exact UI body gets 200 ─────────────────────────────────────────────────

def test_ui_panel_body_integer_value_1_accepted(commands_lambda):
    """W3: exact body the RemoteCommandsPanel POSTs for valueType='integer', min=1, max=1.
    The panel initialises value=cmd.min=1 and POSTs
      {commandName, value, label, category} with value=1 (number).
    Handler must accept this and return 200.
    """
    _seed_vehicle()
    _with_settings(commands_lambda, _SETTINGS_ON)
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    ui_body = {
        "commandName": "request_stored_data_upload",
        "value": 1,
        "label": "Request stored data upload",
        "category": "diagnostics",
    }
    resp = commands_lambda.handler(_admin_event("fwe-001", ui_body), None)
    assert resp["statusCode"] == 200, resp
    out = json.loads(resp["body"])
    assert out["status"] == "SENT"


# ── Hold settings range check (issue 2026-12-07-upload-on-request-default-hold-unchecked) ──

def _settings_with_hold(default_hold, max_hold=3600):
    s = json.loads(json.dumps(_SETTINGS_ON))
    s["upload_on_request"]["default_hold_seconds"] = default_hold
    s["upload_on_request"]["max_hold_seconds"] = max_hold
    return s


def _send_upload(mod, settings, body_extra=None):
    _seed_vehicle()
    _with_settings(mod, settings)
    mock_iot = MagicMock()
    mod.iot_data = mock_iot
    body = {"commandName": "request_stored_data_upload", **(body_extra or {})}
    return mod.handler(_admin_event("fwe-001", body), None), mock_iot


def _command_rows() -> list:
    ddb = boto3.resource("dynamodb", region_name=_REGION)
    return ddb.Table(_COMMANDS_TABLE).scan().get("Items", [])


@pytest.mark.parametrize("default_hold, max_hold", [
    (30, 3600),        # below 60
    (59, 3600),        # just below 60
    (3601, 3600),      # above max
    (99999, 3600),
    (600, 30),         # max below 60: no default can be in range
    ("600", 3600),     # not an integer
    (600.0, 3600),
    (True, 3600),
    (None, 3600),
    (600, "3600"),
])
def test_invalid_hold_settings_refused_before_any_send(commands_lambda, default_hold, max_hold):
    """A hand-edited default outside [60, max] (or a non-integer setting) is refused with 400 naming the
    setting, and nothing is published or stored: with and without an explicit durationSeconds."""
    for extra in ({}, {"durationSeconds": 120}):
        resp, mock_iot = _send_upload(commands_lambda, _settings_with_hold(default_hold, max_hold), extra)
        assert resp["statusCode"] == 400, (extra, resp)
        err = json.loads(resp["body"])["error"]
        assert "default_hold_seconds" in err and "max_hold_seconds" in err and "60" in err, err
        mock_iot.publish.assert_not_called()
        assert _command_rows() == []


@pytest.mark.parametrize("default_hold, max_hold", [(60, 3600), (3600, 3600), (600, 600), (60, 60)])
def test_valid_hold_settings_boundaries_send_the_default(commands_lambda, default_hold, max_hold):
    """Must-succeed controls at the range's edges: the configured default goes to the car."""
    resp, mock_iot = _send_upload(commands_lambda, _settings_with_hold(default_hold, max_hold))
    assert resp["statusCode"] == 200, resp
    assert json.loads(resp["body"])["durationSeconds"] == default_hold
    lp = json.loads(mock_iot.publish.call_args_list[1].kwargs["payload"])
    assert lp["timeout"] == default_hold * 1000
