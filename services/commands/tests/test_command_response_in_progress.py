"""IN_PROGRESS handling in command_response_handler.py (spec 2026-12-02-fwe-edge-interfaces T12.2, D10).

FWE reports IN_PROGRESS for long-running actuator commands before the final status (SOME/IP
setInt32LongRunning on Vehicle.actuator20: "N percent" about every second, then SUCCEEDED). IN_PROGRESS is
not final: a later SUCCEEDED/FAILED/TIMEOUT overwrites it. It never moves a settled command back, because
the IoT rule's Lambda invocations can run out of order. The progress text goes to progressReason, never
reason. Mutants this file must catch: IN_PROGRESS treated as final; the settled-row condition dropped;
progress text written to reason; firstInProgressAt overwritten by later reports.

Uses moto (as test_command_response_handler.py).
"""
import base64
import importlib
import os
import sys

import boto3
import pytest
from moto import mock_aws

_STAGE = "test"
_REGION = "us-west-2"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# FWE protobuf status enum (command_response.proto)
SUCCEEDED, TIMEOUT, FAILED, IN_PROGRESS = 1, 2, 4, 10


@pytest.fixture
def handler_mod():
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name=_REGION)
        ddb.create_table(
            TableName=_COMMANDS_TABLE,
            KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "commandId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        sys.modules.pop("command_response_handler", None)
        import command_response_handler as mod  # noqa: E402
        importlib.reload(mod)
        yield mod


def _table():
    return boto3.resource("dynamodb", region_name=_REGION).Table(_COMMANDS_TABLE)


def _seed(command_id: str, status: str = "SENT") -> None:
    _table().put_item(Item={
        "commandId": command_id,
        "vehicleId": "fwe-001",
        "commandName": "someip_set_int32_long_running",
        "interface": "SOMEIP",
        "status": status,
        "timestamp": 1785854347000,
    })


def _row(command_id: str) -> dict:
    return _table().get_item(Key={"commandId": command_id}).get("Item", {})


def _send(mod, command_id: str, status: int, reason: str = "", reason_code: int = 0) -> None:
    import command_response_pb2 as resp_pb
    r = resp_pb.CommandResponse()
    r.command_id = command_id
    r.status = status
    r.reason_code = reason_code
    r.reason_description = reason
    mod.handler({"b64_payload": base64.b64encode(r.SerializeToString()).decode(), "vehicleId": "VIN1"}, None)


def test_in_progress_records_progress_text_not_reason(handler_mod):
    _seed("c1")
    _send(handler_mod, "c1", IN_PROGRESS, reason="10 percent")
    row = _row("c1")
    assert row["status"] == "IN_PROGRESS"
    assert row["progressReason"] == "10 percent"
    assert "reason" not in row
    assert row["firstInProgressAt"] == row["progressAt"] == row["respondedAt"]


def test_long_running_sequence_settles_succeeded_with_progress_first(handler_mod):
    """0..90 percent, then SUCCEEDED (empty reason): the row settles SUCCEEDED, keeps the first progress time."""
    import time
    _seed("c2")
    _send(handler_mod, "c2", IN_PROGRESS, reason="0 percent")
    first = _row("c2")["firstInProgressAt"]
    for pct in range(10, 100, 10):
        time.sleep(0.002)  # distinct isoformat() timestamps
        _send(handler_mod, "c2", IN_PROGRESS, reason=f"{pct} percent")
    assert _row("c2")["progressAt"] > first, "progressAt follows the latest report"
    last_progress = _row("c2")["progressReason"]
    _send(handler_mod, "c2", SUCCEEDED)
    row = _row("c2")
    assert row["status"] == "SUCCEEDED"
    assert row["firstInProgressAt"] == first, "later reports must not move the first progress time"
    assert last_progress == "90 percent" and row["progressReason"] == "90 percent"
    assert row["firstInProgressAt"] <= row["respondedAt"]
    assert "reason" not in row, "a final with an empty reason must not inherit the progress text"


@pytest.mark.parametrize("final, expected", [(SUCCEEDED, "SUCCEEDED"), (FAILED, "FAILED"), (TIMEOUT, "TIMEOUT")])
def test_final_status_overwrites_in_progress(handler_mod, final, expected):
    """IN_PROGRESS is not final."""
    _seed("c3")
    _send(handler_mod, "c3", IN_PROGRESS, reason="50 percent")
    _send(handler_mod, "c3", final, reason_code=0)
    assert _row("c3")["status"] == expected


@pytest.mark.parametrize("settled", ["SUCCEEDED", "FAILED", "TIMEOUT"])
def test_late_in_progress_never_moves_a_settled_command_back(handler_mod, settled):
    _seed("c4", status=settled)
    _send(handler_mod, "c4", IN_PROGRESS, reason="90 percent")
    row = _row("c4")
    assert row["status"] == settled
    assert "progressReason" not in row and "firstInProgressAt" not in row


def test_in_progress_with_empty_reason_writes_no_progress_text_and_keeps_reason_code(handler_mod):
    """reason_code 0 is still a value FWE sent; it is stored as for final statuses (the handler's existing rule)."""
    _seed("c5")
    _send(handler_mod, "c5", IN_PROGRESS, reason="", reason_code=0)
    row = _row("c5")
    assert row["status"] == "IN_PROGRESS"
    assert "progressReason" not in row  # empty description is not written
    assert int(row["reasonCode"]) == 0


def test_succeeded_then_out_of_order_failed_keeps_succeeded(handler_mod):
    """The existing rule still holds next to the new branch."""
    _seed("c6")
    _send(handler_mod, "c6", IN_PROGRESS, reason="30 percent")
    _send(handler_mod, "c6", SUCCEEDED)
    _send(handler_mod, "c6", FAILED, reason_code=3)
    assert _row("c6")["status"] == "SUCCEEDED"
