"""VALUE_MAP commands (spec 2026-12-07-vss-6-1-signal-alignment D2, D11, T3.10 U3).

A command for a value-map actuator in its VSS 6.1 value maps back to the CMS integer the car takes (181/189/192/194
percent → nearest step/level; 271 "START"/"STOP" → 1/0); today's CMS integer is still accepted when in range; an
out-of-range value is refused with 400. The FWE protobuf and legacy JSON payload shapes are unchanged: the mapped
integer goes in them.

Mutation log:
  M-CMD-TRUNC   nearest replaced by truncation (largest key whose value <= vssValue)
        → test_percent_maps_to_nearest_level FAIL
  M-CMD-NORANGE the CMS-integer range check removed (any number returned as is)
        → test_out_of_range_refused, test_handler_refuses_out_of_range FAIL
  M-CMD-WIREID  the map looked up by the wire signal ID (retired -> canonical step dropped)
        → test_retired_id_takes_its_canonical_map, test_handler_refuses_retired_out_of_range FAIL
  M-CMD-NOVSSREF vssValue on a non-map signal ignored (old early return; security g3d4b cycle 1 S2)
        → test_out_of_range_refused[182/42/None vssValue], test_handler_refuses_vss_value_on_non_map_signal FAIL
  M-CMD-NULLVSS  the S2 check keyed on body.get('vssValue') is not None (review g3d4b-5 cycle 1 W1)
        → test_out_of_range_refused[182 vssValue None] FAIL
  M-CMD-FLOATMEM membership dropped on the float / numeric-string path (security g3d4b cycle 1 S3, mutant S4)
        → test_out_of_range_refused[189 "9", 189 4.0, 181 "8.0", 190 "7"] FAIL
"""
import importlib
import json
import math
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
_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE


@pytest.fixture
def mod(resolving_manifest_store):
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name=_REGION)
        ddb.create_table(TableName=_COMMANDS_TABLE,
                         KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
                         AttributeDefinitions=[{"AttributeName": "commandId", "AttributeType": "S"}],
                         BillingMode="PAY_PER_REQUEST")
        vt = f"cms-{_STAGE}-storage-vehicles"
        ddb.create_table(TableName=vt, KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                         AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
                         BillingMode="PAY_PER_REQUEST")
        boto3.resource("dynamodb", region_name=_REGION).Table(vt).put_item(
            Item={"vehicleId": "veh-vm", "vin": "VINVALUEMAP0001"})
        sys.modules.pop("commands_lambda", None)
        import commands_lambda as m
        importlib.reload(m)
        # Retire spec D3 (merged from main): an actuator command needs a resolvable manifest (conftest).
        m._manifest_store = resolving_manifest_store
        yield m


def _cv(mod, sid, **body):
    return mod._command_value(sid, body)


def test_literal_equals_value_maps_file(mod):
    with open(os.path.join(_REPO, "deployment/config/vss/value-maps-6.1.json"), encoding="utf-8") as fh:
        canon = {int(k): {int(c): v for c, v in e["map"].items()} for k, e in json.load(fh).items() if k != "about"}
    assert mod._VALUE_MAPS == canon


def test_retired_literal_equals_retired_ids_file(mod):
    """_VALUE_MAP_RETIRED is every retired-ids-6.1.json entry whose canonical has a value map, and nothing else."""
    with open(os.path.join(_REPO, "deployment/config/vss/retired-ids-6.1.json"), encoding="utf-8") as fh:
        retired = {int(k): int(v) for k, v in json.load(fh)["retired"].items()}
    assert mod._VALUE_MAP_RETIRED == {k: v for k, v in retired.items() if v in mod._VALUE_MAPS}


@pytest.mark.parametrize("retired,canonical", [(190, 189), (25, 189), (8, 140), (28, 140)])
def test_retired_id_takes_its_canonical_map(mod, retired, canonical):
    for body in ({"vssValue": 50}, {"vssValue": "BEAM"}, {"value": 2}, {"value": 4}, {"value": 9}):
        (rv, rerr), (cv, cerr) = _cv(mod, retired, **body), _cv(mod, canonical, **body)
        assert (rv, rerr is None) == (cv, cerr is None), (retired, body)
    assert _cv(mod, retired, value=4)[0] is None      # out of range on both 189 (0-3) and 140 (0-2)


def test_percent_maps_to_nearest_level(mod):
    assert _cv(mod, 189, vssValue=50) == (2, None)      # 50 % is 17 from both 33 and 67: the tie takes level 2
    assert _cv(mod, 189, vssValue=60) == (2, None)
    assert _cv(mod, 192, vssValue=34) == (1, None)
    assert _cv(mod, 194, vssValue=100) == (3, None)
    assert _cv(mod, 181, vssValue=43) == (3, None)
    assert _cv(mod, 181, vssValue=40.5) == (3, None)
    assert _cv(mod, 181, vssValue=0) == (0, None)


def test_strings_map_back(mod):
    assert _cv(mod, 271, value="START") == (1, None)
    assert _cv(mod, 271, value="stop") == (0, None)
    assert _cv(mod, 271, vssValue="START") == (1, None)
    assert _cv(mod, 140, vssValue="BEAM") == (2, None)


def test_cms_integer_still_accepted(mod):
    assert _cv(mod, 181, value=5) == (5, None)
    assert _cv(mod, 189, value=3.0) == (3, None)
    assert _cv(mod, 189, value="2") == (2, None)
    assert _cv(mod, 271, value=True) == (True, None)
    assert _cv(mod, 271, value=0) == (0, None)


@pytest.mark.parametrize("sid,body", [
    (181, {"value": 8}), (189, {"value": 4}), (189, {"value": -1}), (194, {"value": 1.5}),
    (271, {"value": 2}), (189, {"value": True}), (189, {"value": "HIGH"}), (189, {"value": None}),
    (181, {"value": 10 ** 400}), (189, {"value": "nan"}),
    (189, {"vssValue": 101}), (189, {"vssValue": -5}), (189, {"vssValue": math.inf}), (189, {"vssValue": "50"}),
    (271, {"vssValue": 1}), (271, {"vssValue": "MAYBE"}), (189, {"vssValue": 50, "value": 2}),
    # Security g3d4b cycle 1 S3 (mutant S4): the float / numeric-string membership path.
    (189, {"value": "9"}), (189, {"value": 4.0}), (181, {"value": "8.0"}), (190, {"value": "7"}),
    # Security g3d4b cycle 1 S2: vssValue on a signal with no value map (182 HVAC target temperature, 42 none).
    (182, {"vssValue": 21}), (182, {"vssValue": 21, "value": 21}), (42, {"vssValue": "ON"}), (None, {"vssValue": 1}),
    # Review g3d4b-5 cycle 1 W1: a null vssValue is still vssValue (no value -> the builder would send 0.0).
    (182, {"vssValue": None}),
])
def test_out_of_range_refused(mod, sid, body):
    value, err = mod._command_value(sid, body)
    assert value is None and err and "error" in err


def test_other_signals_unchanged(mod):
    assert _cv(mod, 42, value=12345) == (12345, None)
    assert _cv(mod, None, value="x") == ("x", None)
    assert _cv(mod, 182, value=21.5) == (21.5, None)


def test_handler_refuses_vss_value_on_non_map_signal(mod):
    """Security g3d4b cycle 1 S2: before, vssValue was ignored and the builder sent double_value 0.0."""
    resp, iot, _ = _send(mod, {"commandName": "set_hvac_temperature", "signalId": 182, "vssValue": 21})
    assert resp["statusCode"] == 400, resp
    assert "vssValue" in json.loads(resp["body"])["error"]
    iot.publish.assert_not_called()


def test_non_map_refusal_does_not_echo_signal_id(mod):
    """Review g3d4b-5 cycle 1 S1: the refusal doesn't echo caller input (as the handler's bad_signal_id rule)."""
    _, err = mod._command_value("x" * 60, {"vssValue": 1})
    assert err and "x" * 10 not in err["error"]


def _send(mod, body):
    mock_iot = MagicMock()
    mod.iot_data = mock_iot
    mock_req = MagicMock()
    mock_req.SerializeToString.return_value = b"\x08\x01"
    pb = types.ModuleType("command_request_pb2")
    pb.CommandRequest = MagicMock(return_value=mock_req)
    original = sys.modules.get("command_request_pb2")
    sys.modules["command_request_pb2"] = pb
    event = {
        "path": "/api/commands/veh-vm", "httpMethod": "POST", "body": json.dumps(body),
        "requestContext": {"authorizer": {"claims": {"cognito:groups": "platform-admin",
                                                     "email": "t@example.com", "custom:fleetIds": ""}}},
    }
    try:
        resp = mod.handler(event, None)
    finally:
        if original is None:
            sys.modules.pop("command_request_pb2", None)
        else:
            sys.modules["command_request_pb2"] = original
    return resp, mock_iot, mock_req


def test_handler_sends_mapped_integer(mod):
    resp, iot, req = _send(mod, {"commandName": "set_seat_heat_driver", "signalId": 189, "vssValue": 50})
    assert resp["statusCode"] == 200, resp
    assert req.actuator_command.double_value == 2.0
    legacy = json.loads(next(c.kwargs["payload"] for c in iot.publish.call_args_list
                             if c.kwargs["topic"] == "cms/commands/veh-vm/request"))
    assert legacy["value"] == 2


def test_handler_maps_start(mod):
    resp, iot, req = _send(mod, {"commandName": "start_stop_charging", "signalId": 271, "value": "START"})
    assert resp["statusCode"] == 200, resp
    assert req.actuator_command.double_value == 1.0


def test_handler_refuses_out_of_range(mod):
    resp, iot, _ = _send(mod, {"commandName": "set_fan_speed", "signalId": 181, "value": 9})
    assert resp["statusCode"] == 400, resp
    iot.publish.assert_not_called()


def test_handler_retired_id_maps_like_canonical_on_its_wire_id(mod):
    """A command on retired 190 maps 50 % to level 2, as 189 does, and goes out on 190 (the wire ID is not
    canonicalised: a car on an old decoder manifest knows only 190)."""
    resp, iot, req = _send(mod, {"commandName": "set_seat_heat_driver", "signalId": 190, "vssValue": 50})
    assert resp["statusCode"] == 200, resp
    assert req.actuator_command.double_value == 2.0
    assert req.actuator_command.signal_id == 190
    legacy = json.loads(next(c.kwargs["payload"] for c in iot.publish.call_args_list
                             if c.kwargs["topic"] == "cms/commands/veh-vm/request"))
    assert legacy["value"] == 2


def test_handler_refuses_retired_out_of_range(mod):
    resp, iot, _ = _send(mod, {"commandName": "set_seat_heat_driver", "signalId": 190, "value": 7})
    assert resp["statusCode"] == 400, resp
    iot.publish.assert_not_called()


@pytest.mark.parametrize("sid", [[189], {"a": 1}, [], {}])
def test_handler_refuses_non_scalar_signal_id(mod, sid):
    """security p204 c1 S1: an array/object signalId is a 400, not a TypeError (502) in _command_value."""
    resp, iot, _ = _send(mod, {"commandName": "set_seat_heat_driver", "signalId": sid, "vssValue": 50})
    assert resp["statusCode"] == 400, resp
    assert "signalId must be an integer" in resp["body"]
    iot.publish.assert_not_called()
