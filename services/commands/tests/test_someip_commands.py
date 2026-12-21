"""
T12.2a (spec 2026-12-02-fwe-edge-interfaces): SOME/IP commands in the commands Lambda.

Covers:
  - typed_value helper: all types, ranges, edge-cases
  - All seven SOME/IP commands round-trip: protobuf WhichOneof + value correct
  - Feature gate: 400 when someip_commands is off (or file unreadable)
  - Authz: driver-self → 403; off-fleet → 403
  - Exactly one publish (FWE topic only, no legacy JSON)
  - timeout validation: absent → table default; out-of-range → 400; bool → 400
  - Non-FWE car → 400
  - Generic-path guard: signalIds 1331-1337 blocked on the generic path
  - Catalog filter: SOME/IP entries hidden when feature is off, visible when on
  - DDB row fields: signalId, signalType, interface, timeoutMs, value-as-string

Mutants (each listed at the assertion that catches it):
  N1: INT32 sent as double_value      → test_int32_uses_int32_field
  N2: actuator2 signalType INT64→INT32 → test_int64_command
  N3: True accepted for INT32          → test_typed_value_int32_bool_refused
  N4: switch gate disabled             → test_feature_gate_off
  N5: legacy JSON publish added        → test_only_one_publish
  N6: generic-path 1331-1337 removed   → test_generic_path_someip_signal_id_blocked
  N7: catalog filter removed           → test_catalog_hides_someip_when_feature_off
  N8: throttle call removed            → test_throttle_enforced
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

# ── path setup (mirrors conftest.py) ─────────────────────────────────────────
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

_SERVICES_ROOT = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..")
)
if _SERVICES_ROOT not in sys.path:
    sys.path.insert(0, _SERVICES_ROOT)

# ── constants ─────────────────────────────────────────────────────────────────
_STAGE = "test"
_REGION = "us-west-2"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"
_VEHICLES_TABLE = f"cms-{_STAGE}-storage-vehicles"
_CATALOG_TABLE = f"cms-{_STAGE}-signal-catalog"
_ENROLLMENT_TABLE = f"cms-{_STAGE}-fleet-enrollment"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "x")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "x")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE
os.environ["SIGNAL_CATALOG_TABLE"] = _CATALOG_TABLE
os.environ.setdefault("FLEET_ENROLLMENT_TABLE_NAME", _ENROLLMENT_TABLE)

_SETTINGS_ON = {"features": {"someip_commands": True}}
_SETTINGS_OFF = {"features": {"someip_commands": False}}
_SETTINGS_EMPTY = {}


# ── fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture
def commands_lambda(resolving_manifest_store):
    """Fresh commands_lambda under mock_aws with tables created.

    Every car resolves to a published decoder manifest (conftest ``resolving_manifest_store``); an
    unresolved car is refused 409 MANIFEST_UNRESOLVED (spec 2026-12-07-retire-cms-fleet-model D3).
    """
    with mock_aws():
        ddb_client = boto3.client("dynamodb", region_name=_REGION)
        for tbl_name, keys, attrs, gsis in [
            (
                _COMMANDS_TABLE,
                [{"AttributeName": "commandId", "KeyType": "HASH"}],
                [{"AttributeName": "commandId", "AttributeType": "S"}],
                [],
            ),
            (
                _VEHICLES_TABLE,
                [{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                [{"AttributeName": "vehicleId", "AttributeType": "S"}],
                [],
            ),
            (
                _CATALOG_TABLE,
                [{"AttributeName": "signal_id", "KeyType": "HASH"}],
                [{"AttributeName": "signal_id", "AttributeType": "S"}],
                [],
            ),
            (
                _ENROLLMENT_TABLE,
                [
                    {"AttributeName": "fleetId", "KeyType": "HASH"},
                    {"AttributeName": "vehicleId", "KeyType": "RANGE"},
                ],
                [
                    {"AttributeName": "fleetId", "AttributeType": "S"},
                    {"AttributeName": "vehicleId", "AttributeType": "S"},
                ],
                [
                    {
                        "IndexName": "vehicleId-index",
                        "KeySchema": [{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                        "Projection": {"ProjectionType": "ALL"},
                    }
                ],
            ),
        ]:
            kw: dict = {
                "TableName": tbl_name,
                "KeySchema": keys,
                "AttributeDefinitions": attrs,
                "BillingMode": "PAY_PER_REQUEST",
            }
            if gsis:
                kw["GlobalSecondaryIndexes"] = gsis
            ddb_client.create_table(**kw)

        sys.modules.pop("commands_lambda", None)
        import commands_lambda as mod
        importlib.reload(mod)
        mod._manifest_store = resolving_manifest_store
        yield mod


def _seed_vehicle(vehicle_id: str = "fwe-001", vin: str = "1FT0FWE000SOMEIP01",
                  data_source: str = "vehicle-telemetry") -> None:
    ddb = boto3.resource("dynamodb", region_name=_REGION)
    table = ddb.Table(_VEHICLES_TABLE)
    item: dict = {"vehicleId": vehicle_id}
    if vin:
        item["vin"] = vin
    if data_source:
        item["dataSource"] = data_source
    table.put_item(Item=item)


def _seed_catalog_someip(command_name: str, signal_id: str = "1331") -> None:
    """Seed a SOME/IP actuator catalog entry."""
    ddb = boto3.resource("dynamodb", region_name=_REGION)
    table = ddb.Table(_CATALOG_TABLE)
    table.put_item(Item={
        "signal_id": signal_id,
        "json_field": "actuator1",
        "signal_name": "Vehicle.actuator1",
        "actuator": {
            "commandName": command_name,
            "category": "someip",
            "label": "SOME/IP example",
            "valueType": "integer",
            "responseTimeout": "10000",
        },
    })


def _admin_event(vehicle_id: str = "fwe-001", body: dict | None = None) -> dict:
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


def _driver_event(vehicle_id: str = "fwe-001", driver_id: str = "drv-1",
                  body: dict | None = None) -> dict:
    return {
        "path": f"/api/commands/{vehicle_id}",
        "httpMethod": "POST",
        "body": json.dumps(body or {}),
        "requestContext": {
            "authorizer": {
                "claims": {
                    "cognito:groups": "fleet-driver",
                    "custom:driverId": driver_id,
                    "sub": f"sub-{driver_id}",
                    "email": f"{driver_id}@example.com",
                    "custom:vehicleId": vehicle_id,
                    "custom:fleetIds": "",
                }
            }
        },
    }


def _get_ddb_item(command_id: str) -> dict:
    ddb = boto3.resource("dynamodb", region_name=_REGION)
    return ddb.Table(_COMMANDS_TABLE).get_item(Key={"commandId": command_id}).get("Item", {})


# ── typed_value unit tests ────────────────────────────────────────────────────

def test_typed_value_int32_happy():
    from someip_commands import typed_value
    assert typed_value('INT32', 42) == ('int32_value', 42)
    assert typed_value('INT32', '-1') == ('int32_value', -1)
    assert typed_value('INT32', -2147483648) == ('int32_value', -2147483648)
    assert typed_value('INT32', 2147483647) == ('int32_value', 2147483647)


def test_typed_value_int32_bool_refused():
    """N3: True accepted for INT32 → this must fail."""
    from someip_commands import typed_value
    import pytest
    with pytest.raises(ValueError, match='bool'):
        typed_value('INT32', True)
    with pytest.raises(ValueError, match='bool'):
        typed_value('INT32', False)


def test_typed_value_int32_out_of_range():
    from someip_commands import typed_value
    with pytest.raises(ValueError, match='INT32'):
        typed_value('INT32', 2147483648)
    with pytest.raises(ValueError, match='INT32'):
        typed_value('INT32', -2147483649)


def test_typed_value_int32_bad_string():
    from someip_commands import typed_value
    with pytest.raises(ValueError):
        typed_value('INT32', '3.14')
    with pytest.raises(ValueError):
        typed_value('INT32', '0x10')


def test_typed_value_int64_happy():
    from someip_commands import typed_value
    assert typed_value('INT64', 0) == ('int64_value', 0)
    assert typed_value('INT64', '-9223372036854775808') == ('int64_value', -9223372036854775808)
    assert typed_value('INT64', 9223372036854775807) == ('int64_value', 9223372036854775807)


def test_typed_value_boolean_happy():
    from someip_commands import typed_value
    assert typed_value('BOOLEAN', True) == ('boolean_value', True)
    assert typed_value('BOOLEAN', False) == ('boolean_value', False)
    assert typed_value('BOOLEAN', 'true') == ('boolean_value', True)
    assert typed_value('BOOLEAN', 'False') == ('boolean_value', False)


def test_typed_value_boolean_refused():
    from someip_commands import typed_value
    with pytest.raises(ValueError):
        typed_value('BOOLEAN', 1)
    with pytest.raises(ValueError):
        typed_value('BOOLEAN', 'yes')


def test_typed_value_float_happy():
    from someip_commands import typed_value
    field, val = typed_value('FLOAT', 1.5)
    assert field == 'float_value'
    assert abs(val - 1.5) < 1e-6
    # int input accepted
    field2, val2 = typed_value('FLOAT', 10)
    assert field2 == 'float_value'


def test_typed_value_float_bool_refused():
    from someip_commands import typed_value
    with pytest.raises(ValueError, match='bool'):
        typed_value('FLOAT', True)


def test_typed_value_float_inf_refused():
    from someip_commands import typed_value
    import math
    with pytest.raises(ValueError, match='finite'):
        typed_value('FLOAT', float('inf'))
    with pytest.raises(ValueError, match='finite'):
        typed_value('FLOAT', float('nan'))


def test_typed_value_float_overflow_refused():
    from someip_commands import typed_value
    with pytest.raises(ValueError, match=r'\|v\|'):
        typed_value('FLOAT', 4e38)


def test_typed_value_double_happy():
    from someip_commands import typed_value
    assert typed_value('DOUBLE', 1.23) == ('double_value', 1.23)


def test_typed_value_string_happy():
    from someip_commands import typed_value
    assert typed_value('STRING', 'hello') == ('string_value', 'hello')
    assert typed_value('STRING', 'x' * 255)[0] == 'string_value'


def test_typed_value_string_empty_refused():
    from someip_commands import typed_value
    with pytest.raises(ValueError, match='1-255'):
        typed_value('STRING', '')


def test_typed_value_string_too_long_refused():
    from someip_commands import typed_value
    with pytest.raises(ValueError, match='1-255'):
        typed_value('STRING', 'x' * 256)


def test_typed_value_none_refused():
    from someip_commands import typed_value
    with pytest.raises(ValueError, match='required'):
        typed_value('INT32', None)


# ── All seven commands: protobuf round-trip ───────────────────────────────────

def _run_someip_command(commands_lambda, command_name: str, value,
                        vehicle_id: str = "fwe-001") -> tuple:
    """Run a SOME/IP command; return (response, mock_iot, proto_payload)."""
    _seed_vehicle(vehicle_id)
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    resp = commands_lambda.handler(
        _admin_event(vehicle_id, {"commandName": command_name, "value": value}),
        None,
    )
    return resp, mock_iot


def test_int32_uses_int32_field(commands_lambda):
    """N1: INT32 sent as double_value → this test must fail."""
    import command_request_pb2 as cmd_pb
    resp, mock_iot = _run_someip_command(commands_lambda, 'someip_set_int32', 7)
    assert resp['statusCode'] == 200, resp
    # Exactly one publish
    assert mock_iot.publish.call_count == 1  # N5 also caught here
    payload_bytes = mock_iot.publish.call_args_list[0].kwargs['payload']
    req = cmd_pb.CommandRequest()
    req.ParseFromString(payload_bytes)
    # N1: must use int32_value, not double_value
    assert req.actuator_command.WhichOneof('SignalValue') == 'int32_value'
    assert req.actuator_command.int32_value == 7


def test_int64_command(commands_lambda):
    """N2: actuator2 signalType INT64→INT32 → WhichOneof would be int32_value."""
    import command_request_pb2 as cmd_pb
    resp, mock_iot = _run_someip_command(commands_lambda, 'someip_set_int64', 9000000000)
    assert resp['statusCode'] == 200, resp
    assert mock_iot.publish.call_count == 1
    payload_bytes = mock_iot.publish.call_args_list[0].kwargs['payload']
    req = cmd_pb.CommandRequest()
    req.ParseFromString(payload_bytes)
    # N2: must use int64_value
    assert req.actuator_command.WhichOneof('SignalValue') == 'int64_value'
    assert req.actuator_command.int64_value == 9000000000
    # signal_id must be 1332
    assert req.actuator_command.signal_id == 1332


def test_boolean_command(commands_lambda):
    import command_request_pb2 as cmd_pb
    resp, mock_iot = _run_someip_command(commands_lambda, 'someip_set_boolean', True)
    assert resp['statusCode'] == 200, resp
    assert mock_iot.publish.call_count == 1
    req = cmd_pb.CommandRequest()
    req.ParseFromString(mock_iot.publish.call_args_list[0].kwargs['payload'])
    assert req.actuator_command.WhichOneof('SignalValue') == 'boolean_value'
    assert req.actuator_command.boolean_value is True
    assert req.actuator_command.signal_id == 1333


def test_float_command(commands_lambda):
    import command_request_pb2 as cmd_pb
    resp, mock_iot = _run_someip_command(commands_lambda, 'someip_set_float', 1.5)
    assert resp['statusCode'] == 200, resp
    assert mock_iot.publish.call_count == 1
    req = cmd_pb.CommandRequest()
    req.ParseFromString(mock_iot.publish.call_args_list[0].kwargs['payload'])
    assert req.actuator_command.WhichOneof('SignalValue') == 'float_value'
    assert abs(req.actuator_command.float_value - 1.5) < 1e-4
    assert req.actuator_command.signal_id == 1334


def test_double_command(commands_lambda):
    import command_request_pb2 as cmd_pb
    resp, mock_iot = _run_someip_command(commands_lambda, 'someip_set_double', 3.14)
    assert resp['statusCode'] == 200, resp
    assert mock_iot.publish.call_count == 1
    req = cmd_pb.CommandRequest()
    req.ParseFromString(mock_iot.publish.call_args_list[0].kwargs['payload'])
    assert req.actuator_command.WhichOneof('SignalValue') == 'double_value'
    assert abs(req.actuator_command.double_value - 3.14) < 1e-10
    assert req.actuator_command.signal_id == 1335


def test_string_command(commands_lambda):
    import command_request_pb2 as cmd_pb
    resp, mock_iot = _run_someip_command(commands_lambda, 'someip_set_string', 'hello')
    assert resp['statusCode'] == 200, resp
    assert mock_iot.publish.call_count == 1
    req = cmd_pb.CommandRequest()
    req.ParseFromString(mock_iot.publish.call_args_list[0].kwargs['payload'])
    assert req.actuator_command.WhichOneof('SignalValue') == 'string_value'
    assert req.actuator_command.string_value == 'hello'
    assert req.actuator_command.signal_id == 1336


def test_int32_long_running_command(commands_lambda):
    import command_request_pb2 as cmd_pb
    resp, mock_iot = _run_someip_command(commands_lambda, 'someip_set_int32_long_running', -5)
    assert resp['statusCode'] == 200, resp
    assert mock_iot.publish.call_count == 1
    req = cmd_pb.CommandRequest()
    req.ParseFromString(mock_iot.publish.call_args_list[0].kwargs['payload'])
    assert req.actuator_command.WhichOneof('SignalValue') == 'int32_value'
    assert req.actuator_command.int32_value == -5
    assert req.actuator_command.signal_id == 1337
    # long-running default timeout
    assert req.timeout_ms == 30000


# ── only one publish ──────────────────────────────────────────────────────────

def test_only_one_publish(commands_lambda):
    """N5: legacy JSON publish added → call_count would be 2."""
    _seed_vehicle()
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "someip_set_int32", "value": 1}), None
    )
    assert resp['statusCode'] == 200, resp
    assert mock_iot.publish.call_count == 1
    # Topic must be the FWE protobuf topic (contains /request/protobuf)
    topic = mock_iot.publish.call_args_list[0].kwargs['topic']
    assert '/request/protobuf' in topic


# ── authz: driver-self and off-fleet refused ──────────────────────────────────

def test_driver_self_refused(commands_lambda):
    """Driver-self callers must not be able to send SOME/IP commands."""
    _seed_vehicle()
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    commands_lambda.iot_data = MagicMock()
    resp = commands_lambda.handler(
        _driver_event("fwe-001", body={"commandName": "someip_set_int32", "value": 1}),
        None,
    )
    # Driver-self SOME/IP commands are not in _DRIVER_SELF_COMMANDS → 403
    assert resp['statusCode'] == 403, resp


def test_off_fleet_refused(commands_lambda):
    """A caller not in the vehicle's fleet must be refused."""
    _seed_vehicle()
    boto3.resource("dynamodb", region_name=_REGION).Table(_ENROLLMENT_TABLE).put_item(
        Item={"fleetId": "fleet-a", "vehicleId": "fwe-001"})
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    commands_lambda.iot_data = MagicMock()
    resp = commands_lambda.handler(
        {
            "path": "/api/commands/fwe-001",
            "httpMethod": "POST",
            "body": json.dumps({"commandName": "someip_set_int32", "value": 1}),
            "requestContext": {
                "authorizer": {
                    "claims": {
                        "cognito:groups": "fleet-operator",
                        "email": "op@other.com",
                        "custom:fleetIds": "other-fleet",  # not fwe-001's fleet
                    }
                }
            },
        },
        None,
    )
    assert resp['statusCode'] == 403, resp
    commands_lambda.iot_data.publish.assert_not_called()
    assert _commands_rows() == []


# ── feature gate ─────────────────────────────────────────────────────────────

def test_feature_gate_off(commands_lambda):
    """N4: switch gate disabled → 400 must be returned when feature is off."""
    _seed_vehicle()
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_OFF
    commands_lambda.iot_data = MagicMock()
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "someip_set_int32", "value": 1}), None
    )
    assert resp['statusCode'] == 400, resp
    body = json.loads(resp['body'])
    assert 'someip_commands' in body.get('error', ''), body


def test_feature_gate_unreadable_file(commands_lambda):
    """Unreadable fwe_agent.json → feature treated as off (fail-closed)."""
    _seed_vehicle()
    commands_lambda._FWE_AGENT_SETTINGS = None  # simulate cache miss
    with patch.object(commands_lambda, '_load_fwe_agent_settings', return_value={}):
        commands_lambda.iot_data = MagicMock()
        resp = commands_lambda.handler(
            _admin_event("fwe-001", {"commandName": "someip_set_int32", "value": 1}), None
        )
    assert resp['statusCode'] == 400, resp


# ── value validation at the Lambda level ─────────────────────────────────────

def test_bad_value_returns_400(commands_lambda):
    _seed_vehicle()
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    commands_lambda.iot_data = MagicMock()
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "someip_set_int32", "value": "not-a-number"}), None
    )
    assert resp['statusCode'] == 400, resp


# ── timeout validation ────────────────────────────────────────────────────────

def test_timeout_default_from_table(commands_lambda):
    import command_request_pb2 as cmd_pb
    _seed_vehicle()
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    # someip_set_int32 → default 10000
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "someip_set_int32", "value": 1}), None
    )
    assert resp['statusCode'] == 200, resp
    req = cmd_pb.CommandRequest()
    req.ParseFromString(mock_iot.publish.call_args_list[0].kwargs['payload'])
    assert req.timeout_ms == 10000


def test_timeout_custom_accepted(commands_lambda):
    import command_request_pb2 as cmd_pb
    _seed_vehicle()
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "someip_set_int32", "value": 1, "timeout": 5000}), None
    )
    assert resp['statusCode'] == 200, resp
    req = cmd_pb.CommandRequest()
    req.ParseFromString(mock_iot.publish.call_args_list[0].kwargs['payload'])
    assert req.timeout_ms == 5000


def test_timeout_out_of_range_refused(commands_lambda):
    _seed_vehicle()
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    commands_lambda.iot_data = MagicMock()
    for bad_timeout in (999, 60001, 0):
        resp = commands_lambda.handler(
            _admin_event("fwe-001", {"commandName": "someip_set_int32", "value": 1, "timeout": bad_timeout}), None
        )
        assert resp['statusCode'] == 400, f"Expected 400 for timeout={bad_timeout}, got {resp}"


def test_timeout_bool_refused(commands_lambda):
    _seed_vehicle()
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    commands_lambda.iot_data = MagicMock()
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "someip_set_int32", "value": 1, "timeout": True}), None
    )
    assert resp['statusCode'] == 400, resp


# ── non-FWE car ───────────────────────────────────────────────────────────────

def test_non_fwe_car_refused(commands_lambda):
    """Gate 6: a car with a VIN but a non-FWE data source is refused (400), nothing published or written."""
    _seed_vehicle(vehicle_id="sim-001", vin="1FT0SIM0000SOMEIP2", data_source="simulated")
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    resp = commands_lambda.handler(
        _admin_event("sim-001", {"commandName": "someip_set_int32", "value": 1}), None
    )
    assert resp['statusCode'] == 400, resp
    assert 'dataSource' in json.loads(resp['body'])['error']
    mock_iot.publish.assert_not_called()
    assert _commands_rows() == []


def test_missing_vin_is_404(commands_lambda):
    _seed_vehicle(vehicle_id="sim-002", vin="", data_source="vehicle-telemetry")
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    resp = commands_lambda.handler(
        _admin_event("sim-002", {"commandName": "someip_set_int32", "value": 1}), None
    )
    assert resp['statusCode'] == 404, resp
    mock_iot.publish.assert_not_called()


# ── generic-path guard ────────────────────────────────────────────────────────

def test_generic_path_someip_signal_id_blocked(commands_lambda):
    """N6: 1331-1337 guard removed → these would reach the generic path."""
    _seed_vehicle()
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    commands_lambda.iot_data = MagicMock()
    for sig_id in [1331, 1332, 1333, 1334, 1335, 1336, 1337]:
        resp = commands_lambda.handler(
            _admin_event("fwe-001", {
                "commandName": "some_other_command",
                "signalId": sig_id,
                "value": 1,
            }),
            None,
        )
        assert resp['statusCode'] == 400, f"Expected 400 for signalId={sig_id}, got {resp}"
        body = json.loads(resp['body'])
        assert 'SOME/IP' in body.get('error', '') or 'someip' in body.get('error', '').lower(), body


# ── DDB row ───────────────────────────────────────────────────────────────────

def test_ddb_row_fields(commands_lambda):
    _seed_vehicle()
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {
            "commandName": "someip_set_boolean",
            "value": True,
            "label": "My label",
            "category": "someip",
        }),
        None,
    )
    assert resp['statusCode'] == 200, resp
    out = json.loads(resp['body'])
    item = _get_ddb_item(out['commandId'])
    assert item['signalId'] == 1333
    assert item['signalType'] == 'BOOLEAN'
    assert item['interface'] == 'SOMEIP'
    assert item['timeoutMs'] == 10000
    assert item['value'] == 'true'  # bool serialized as string
    assert item['label'] == 'My label'
    assert item['category'] == 'someip'


# ── catalog filter ────────────────────────────────────────────────────────────

def test_catalog_hides_someip_when_feature_off(commands_lambda):
    """N7: catalog filter removed → SOME/IP entries appear even when feature is off."""
    _seed_catalog_someip('someip_set_int32', '1331')
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_OFF
    resp = commands_lambda.handler(
        {"path": "/api/commands/catalog", "httpMethod": "GET",
         "requestContext": {"authorizer": {"claims": {
             "cognito:groups": "platform-admin",
             "email": "admin@example.com",
             "custom:fleetIds": "",
         }}}},
        None,
    )
    assert resp['statusCode'] == 200, resp
    body = json.loads(resp['body'])
    all_names = [
        act['commandName']
        for acts in body.get('actuators', {}).values()
        for act in acts
    ]
    assert 'someip_set_int32' not in all_names, (
        "SOME/IP entries must be hidden when someip_commands feature is off"
    )


def test_catalog_shows_someip_when_feature_on(commands_lambda):
    _seed_catalog_someip('someip_set_int32', '1331')
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    resp = commands_lambda.handler(
        {"path": "/api/commands/catalog", "httpMethod": "GET",
         "requestContext": {"authorizer": {"claims": {
             "cognito:groups": "platform-admin",
             "email": "admin@example.com",
             "custom:fleetIds": "",
         }}}},
        None,
    )
    assert resp['statusCode'] == 200, resp
    body = json.loads(resp['body'])
    all_names = [
        act['commandName']
        for acts in body.get('actuators', {}).values()
        for act in acts
    ]
    assert 'someip_set_int32' in all_names


# ── throttle (rate limit) ─────────────────────────────────────────────────────

def test_throttle_enforced(commands_lambda):
    """N8: throttle call removed → rate-limit 429 not returned."""
    _seed_vehicle()
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    # Inject a fake _consume_vehicle_budget that always throttles
    def _always_throttle(vin):
        from commands_lambda import _resp
        return _resp(429, {'error': 'rate limit exceeded'})

    commands_lambda._consume_vehicle_budget = _always_throttle
    resp = commands_lambda.handler(
        _admin_event("fwe-001", {"commandName": "someip_set_int32", "value": 1}), None
    )
    assert resp['statusCode'] == 429, resp
    # Nothing should have been published
    assert mock_iot.publish.call_count == 0


# ── Architect additions (prompt 99): table ↔ seed parity, strict switch, no echo, proto compatibility ──

_REPO = os.path.normpath(os.path.join(_COMMANDS_DIR, "..", ".."))
_CATALOG_SEED = os.path.join(_REPO, "deployment", "scripts", "signal_catalog_seed.json")


def _seed_someip_actuator_rows() -> dict:
    """{commandName: catalog seed row} for every seed row whose actuator names interface SOMEIP."""
    rows = json.load(open(_CATALOG_SEED))
    return {
        r["actuator"]["commandName"]: r
        for r in rows
        if isinstance(r.get("actuator"), dict) and r["actuator"].get("interface") == "SOMEIP"
    }


def test_table_matches_the_catalog_seed_rows():
    """The Lambda's table and the catalog seed agree on names, IDs, FQNs, types and timeouts, both ways."""
    from someip_commands import SOMEIP_ACTUATORS
    seed = _seed_someip_actuator_rows()
    assert set(seed) == set(SOMEIP_ACTUATORS)
    for name, meta in SOMEIP_ACTUATORS.items():
        row = seed[name]
        assert int(row["signal_id"]) == meta["signalId"], name
        assert row["vss_path"] == meta["fqn"], name
        assert row["actuator"]["signalType"] == meta["signalType"], name
        assert int(row["actuator"]["responseTimeout"]) == meta["timeoutMs"], name


def test_table_matches_the_decoder_seed_rows():
    """The protobuf field follows the decoder row's dataType (the type the agent's manifest declares)."""
    from someip_commands import SOMEIP_ACTUATORS
    scripts = os.path.join(_REPO, "deployment", "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import seed_edge_interface_signals as seed_mod
    decoder = {
        it["fullyQualifiedName"]: it
        for kind, _k, it in seed_mod.plan([], {})
        if kind == "decoder" and it.get("interfaceId") == "SOMEIP"
    }
    for name, meta in SOMEIP_ACTUATORS.items():
        row = decoder[meta["fqn"]]
        assert row["dataType"] == meta["signalType"], name
        assert row["signalId"] == meta["signalId"], name


def test_signal_id_set_is_the_table_ids():
    from someip_commands import SOMEIP_ACTUATORS, SOMEIP_SIGNAL_IDS
    assert SOMEIP_SIGNAL_IDS == {m["signalId"] for m in SOMEIP_ACTUATORS.values()} == set(range(1331, 1338))


@pytest.mark.parametrize("settings", [
    {"features": {"someip_commands": "true"}},
    {"features": {"someip_commands": 1}},
    {"features": ["someip_commands"]},
    {"features": None},
])
def test_switch_must_be_exactly_true(commands_lambda, settings):
    """A hand-edited fwe_agent.json with a truthy non-bool, or a non-object features, is off (400, not 200 or 5xx)."""
    _seed_vehicle()
    commands_lambda._FWE_AGENT_SETTINGS = settings
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    resp = commands_lambda.handler(_admin_event("fwe-001", {"commandName": "someip_set_int32", "value": 1}), None)
    assert resp["statusCode"] == 400, resp
    assert "someip_commands" in json.loads(resp["body"])["error"]
    mock_iot.publish.assert_not_called()


@pytest.mark.parametrize("settings", [{"features": {"someip_commands": "true"}}, {"features": ["x"]}])
def test_catalog_hides_someip_unless_switch_exactly_true(commands_lambda, settings):
    _seed_catalog_someip("someip_set_int32")
    commands_lambda._FWE_AGENT_SETTINGS = settings
    resp = commands_lambda.handler(
        {**_admin_event("fwe-001"), "httpMethod": "GET", "path": "/api/commands/catalog",
         "resource": "/api/commands/catalog", "pathParameters": None, "body": None},
        None,
    )
    assert resp["statusCode"] == 200, resp
    names = [a["commandName"] for acts in json.loads(resp["body"]).get("actuators", {}).values() for a in acts]
    assert "someip_set_int32" not in names


@pytest.mark.parametrize("command, value", [
    ("someip_set_int32", 10 ** 400),
    ("someip_set_int64", "9" * 20),
    ("someip_set_int32", "x" * 5000),
    ("someip_set_string", "y" * 5000),
    ("someip_set_float", 10 ** 400),
    ("someip_set_double", 10 ** 400),
    ("someip_set_string", "a\ud800b"),
    ("someip_set_int32", "5\n"),
])
def test_refusal_does_not_echo_the_value(commands_lambda, command, value):
    resp, mock_iot = _run_someip_command(commands_lambda, command, value)
    assert resp["statusCode"] == 400, resp
    assert len(resp["body"]) < 300, resp["body"][:400]
    mock_iot.publish.assert_not_called()


# Bytes from the pre-T12.2 command_request_pb2.py (HEAD 0760f3240), signal 176, sync "dm1", id "c1",
# timeout 10000, issued 1700000000000: adding int64_value/float_value must not change existing encodings.
_PRE_T12_BYTES = {
    ("double_value", 1.5): "82010263318801904e92011108b0011203646d3119000000000000f83fa00180d095ffbc31",
    ("boolean_value", True): "82010263318801904e92010a08b0011203646d312001a00180d095ffbc31",
    ("int32_value", -7): "82010263318801904e92010a08b0011203646d31480da00180d095ffbc31",
    ("string_value", "on"): "82010263318801904e92010c08b0011203646d3172026f6ea00180d095ffbc31",
}


@pytest.mark.parametrize("field_value, expected", list(_PRE_T12_BYTES.items()))
def test_existing_actuator_encodings_unchanged(field_value, expected):
    import command_request_pb2 as pb
    field, value = field_value
    r = pb.CommandRequest()
    r.command_id = "c1"
    r.timeout_ms = 10000
    r.issued_timestamp_ms = 1700000000000
    r.actuator_command.signal_id = 176
    r.actuator_command.decoder_manifest_sync_id = "dm1"
    setattr(r.actuator_command, field, value)
    assert r.SerializeToString().hex() == expected


def test_new_fields_use_fwe_numbers_and_wire_types():
    """int64_value is field 11 sint64 (zigzag varint, tag 0x58); float_value field 13 float (fixed32, tag 0x6d)."""
    import command_request_pb2 as pb
    a = pb.ActuatorCommand()
    a.int64_value = -1
    assert a.SerializeToString().hex() == "5801"
    a = pb.ActuatorCommand()
    a.float_value = 1.0
    assert a.SerializeToString().hex() == "6d0000803f"


def _commands_rows() -> list:
    return boto3.resource("dynamodb", region_name=_REGION).Table(_COMMANDS_TABLE).scan().get("Items", [])


def test_build_failure_is_500_with_nothing_published_or_written(commands_lambda):
    """A protobuf build error (here: the manifest sync-id lookup raising) must not fall through to publish."""
    _seed_vehicle()
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    def _boom(vehicle_id):
        raise RuntimeError("sync id lookup failed")

    commands_lambda._manifest_sync_id_for_vehicle = _boom
    resp = commands_lambda.handler(_admin_event("fwe-001", {"commandName": "someip_set_int32", "value": 1}), None)
    assert resp["statusCode"] == 500, resp
    mock_iot.publish.assert_not_called()
    assert _commands_rows() == []


@pytest.mark.parametrize("name", [["someip_set_int32"], {"a": 1}])
def test_non_string_command_name_is_400(commands_lambda, name):
    _seed_vehicle()
    commands_lambda._FWE_AGENT_SETTINGS = _SETTINGS_ON
    commands_lambda.iot_data = MagicMock()
    resp = commands_lambda.handler(_admin_event("fwe-001", {"commandName": name, "value": 1}), None)
    assert resp["statusCode"] == 400, resp
