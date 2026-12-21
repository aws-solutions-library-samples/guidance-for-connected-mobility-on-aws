"""
F4.3 (spec 2026-12-10-one-cloud-connection-per-car, Group 4 review cycle 1 Warning 2): an fwe-only car's
protobuf command is typed by the body-command map (`services/_shared/body_command_map.json`).

  1. A command with a map row (name or alias) goes out with the row's signal ID and the protobuf field for the
     row's FWE type (BOOLEAN -> boolean_value, INT32 -> int32_value), the value checked against the row; out of
     range -> 400, nothing published. No row -> 400.
  2. request_stored_data_upload -> signal 1513, int32_value = durationSeconds, timeout_ms 10000.
  3. Cars without edgePath "fwe-only": today's protobuf (pinned here) and legacy JSON.
  4. Every map row's published actuator_command is pinned by equality.

Mutants (run on a scratch copy): double_value for BOOLEAN; 1350 for the upload; skip the range check; fall back
to the old typing when the row is missing. Each fails a test here.
"""
from __future__ import annotations

import dataclasses
import json
from unittest.mock import MagicMock

import boto3
import pytest

from tests.test_edge_path_routing import (  # noqa: F401  (commands_lambda is a fixture)
    _COMMANDS_TABLE,
    _REGION,
    _VIN,
    _admin_event,
    _seed_vehicle,
    commands_lambda,
)

import command_request_pb2 as cmd_pb
from _shared import body_command_map

# name -> (signal_id, protobuf value field, value) for the request in _request_for(name).
_EXPECTED = {
    "lock_all_doors": (1500, "boolean_value", True),
    "lock_door_frontleft": (1501, "boolean_value", True),
    "lock_door_frontright": (1502, "boolean_value", True),
    "lock_door_rearleft": (1503, "boolean_value", True),
    "lock_door_rearright": (1504, "boolean_value", True),
    "lock_trunk": (1505, "boolean_value", True),
    "open_charge_door": (1506, "boolean_value", True),
    "remote_start": (1507, "boolean_value", True),
    "honk_horn": (1508, "boolean_value", True),
    "flash_hazards": (1509, "boolean_value", True),
    "find_my_vehicle": (1510, "boolean_value", True),
    "panic_mode": (1511, "boolean_value", True),
    "start_preconditioning": (1512, "boolean_value", True),
    "request_stored_data_upload": (1513, "int32_value", 900),
}


def _request_for(name: str) -> dict:
    if name == "request_stored_data_upload":
        return {"commandName": name, "durationSeconds": 900}
    return {"commandName": name, "value": "1"}


def _send(mod, body: dict):
    """Send; return (response, decoded protobuf requests, legacy JSON payloads)."""
    mock_iot = MagicMock()
    mod.iot_data = mock_iot
    resp = mod.handler(_admin_event(body), None)
    protos, legacy = [], []
    for c in mock_iot.publish.call_args_list:
        if c.kwargs["topic"].endswith("/request/protobuf"):
            protos.append(cmd_pb.CommandRequest.FromString(c.kwargs["payload"]))
        else:
            legacy.append(json.loads(c.kwargs["payload"]))
    return resp, protos, legacy


def _actuator(req) -> tuple:
    ac = req.actuator_command
    field = ac.WhichOneof("SignalValue")
    return ac.signal_id, field, getattr(ac, field)


def _rows() -> list:
    return boto3.resource("dynamodb", region_name=_REGION).Table(_COMMANDS_TABLE).scan().get("Items", [])


def test_expected_table_covers_every_map_row():
    assert set(_EXPECTED) == {r.name for r in body_command_map.load()}


@pytest.mark.parametrize("name", sorted(_EXPECTED))
def test_every_map_row_publishes_pinned_actuator_command(commands_lambda, name):
    _seed_vehicle(edge_path="fwe-only")
    resp, protos, legacy = _send(commands_lambda, _request_for(name))
    assert resp["statusCode"] == 200, resp
    assert legacy == []
    assert [_actuator(p) for p in protos] == [_EXPECTED[name]]


def test_alias_resolves_to_its_row(commands_lambda):
    _seed_vehicle(edge_path="fwe-only")
    resp, protos, _ = _send(commands_lambda, {"commandName": "trunk_lock", "value": "1"})
    assert resp["statusCode"] == 200, resp
    assert [_actuator(p) for p in protos] == [(1505, "boolean_value", True)]


def test_body_signal_id_is_not_used_for_fwe_only(commands_lambda):
    _seed_vehicle(edge_path="fwe-only")
    resp, protos, _ = _send(commands_lambda, {"commandName": "lock_all_doors", "value": "1", "signalId": 42})
    assert resp["statusCode"] == 200, resp
    assert [_actuator(p) for p in protos] == [(1500, "boolean_value", True)]


@pytest.mark.parametrize("value,expected", [
    ("0", False), ("1", True), (True, True), (False, False), (0, False), (1, True), ("true", True), ("FALSE", False),
])
def test_boolean_values_accepted(commands_lambda, value, expected):
    _seed_vehicle(edge_path="fwe-only")
    resp, protos, _ = _send(commands_lambda, {"commandName": "lock_all_doors", "value": value})
    assert resp["statusCode"] == 200, resp
    assert [_actuator(p) for p in protos] == [(1500, "boolean_value", expected)]


@pytest.mark.parametrize("value", ["2", 2, -1, 1.5, "yes", "", None, [1]])
def test_boolean_out_of_range_refused_nothing_sent(commands_lambda, value):
    _seed_vehicle(edge_path="fwe-only")
    resp, protos, legacy = _send(commands_lambda, {"commandName": "lock_all_doors", "value": value})
    assert resp["statusCode"] == 400, resp
    assert (protos, legacy, _rows()) == ([], [], [])


def test_no_map_row_refused(commands_lambda):
    _seed_vehicle(edge_path="fwe-only")
    resp, protos, legacy = _send(commands_lambda, {"commandName": "no_such_command", "value": "1", "signalId": 42})
    assert resp["statusCode"] == 400, resp
    assert (protos, legacy, _rows()) == ([], [], [])


@pytest.mark.parametrize("name", ["lock_all_doors", "request_stored_data_upload"])
def test_missing_row_refused_not_old_typing(commands_lambda, monkeypatch, name):
    """A command whose row is gone must not fall back to the catalog/JSON typing or signal 1350."""
    _seed_vehicle(edge_path="fwe-only")
    monkeypatch.setattr(body_command_map, "by_name", lambda n: None)
    resp, protos, legacy = _send(commands_lambda, _request_for(name))
    assert resp["statusCode"] == 400, resp
    assert (protos, legacy, _rows()) == ([], [], [])


def test_upload_fwe_only_signal_value_and_timeout(commands_lambda):
    _seed_vehicle(edge_path="fwe-only")
    resp, protos, legacy = _send(commands_lambda, {"commandName": "request_stored_data_upload"})
    assert resp["statusCode"] == 200, resp
    assert legacy == []
    assert [(_actuator(p), p.timeout_ms) for p in protos] == [((1513, "int32_value", 600), 10000)]
    assert commands_lambda._FWE_UPLOAD_RESPONSE_TIMEOUT_MS == 10000


def test_upload_outside_row_range_refused(commands_lambda, monkeypatch):
    """The row's argument range applies to the upload too (here narrowed below the hold range)."""
    _seed_vehicle(edge_path="fwe-only")
    row = body_command_map.by_name("request_stored_data_upload")
    narrow = dataclasses.replace(row, arg_max=700)
    monkeypatch.setattr(body_command_map, "by_name", lambda n: narrow if n == row.name else None)
    resp, protos, legacy = _send(commands_lambda, {"commandName": row.name, "durationSeconds": 900})
    assert resp["statusCode"] == 400, resp
    assert (protos, legacy, _rows()) == ([], [], [])


@pytest.mark.parametrize("value,ok", [(1, True), (86400, True), (0, False), (86401, False), ("600", True),
                                      (True, False), (6.0, False), ("6.5", False)])
def test_int32_row_range(commands_lambda, value, ok):
    row = body_command_map.by_name("request_stored_data_upload")
    field, typed, err = commands_lambda._typed_by_row(row, value)
    assert (err is None) == ok
    assert (field, typed) == (("int32_value", int(value)) if ok else (None, None))


def test_non_fwe_only_car_keeps_todays_typing(commands_lambda):
    _seed_vehicle(edge_path=None)
    resp, protos, legacy = _send(commands_lambda, {"commandName": "lock_all_doors", "value": "1", "signalId": 42})
    assert resp["statusCode"] == 200, resp
    assert [_actuator(p) for p in protos] == [(42, "string_value", "1")]
    assert [(m["commandName"], m["value"]) for m in legacy] == [("lock_all_doors", "1")]


def test_non_fwe_only_car_keeps_todays_upload(commands_lambda):
    _seed_vehicle(edge_path=None)
    resp, protos, legacy = _send(commands_lambda, {"commandName": "request_stored_data_upload"})
    assert resp["statusCode"] == 200, resp
    assert [(_actuator(p), p.timeout_ms) for p in protos] == [((1350, "double_value", 1.0), 600000)]
    assert [(m["durationSeconds"], m["timeout"]) for m in legacy] == [(600, 600000)]


def test_vin_topic_unchanged(commands_lambda):
    _seed_vehicle(edge_path="fwe-only")
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    resp = commands_lambda.handler(_admin_event({"commandName": "honk_horn", "value": True}), None)
    assert resp["statusCode"] == 200, resp
    cid = json.loads(resp["body"])["commandId"]
    assert {c.kwargs["topic"] for c in mock_iot.publish.call_args_list} == {
        f"cms/commands/things/{_VIN}/executions/{cid}/request/protobuf"}
