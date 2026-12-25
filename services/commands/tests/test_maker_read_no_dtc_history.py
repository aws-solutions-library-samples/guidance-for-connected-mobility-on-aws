"""Tests for D5 (spec 2026-11-10-quality-agent-sovd-reads): commands rows whose
purpose == 'quality_investigation' must NOT produce dtc-history rows; the
command row is still updated.  Ordinary reads are unchanged.

Mutants exercised manually in the hand-back:
  (a) remove the skip: quality_investigation rows DO write dtc-history → test
      test_quality_investigation_skips_dtc_history FAILS (rows == 1 instead of 0).
  (b) read purpose from the payload instead of the row: a row without purpose but
      a payload carrying purpose='quality_investigation' would wrongly skip dtc-
      history → test test_purpose_read_from_row_not_payload FAILS (rows == 0
      instead of 1).
"""
import importlib
import os
import sys

import boto3
import pytest
from moto import mock_aws

_STAGE = "test"
_REGION = "us-west-2"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"
_DTC_HISTORY_TABLE = f"cms-{_STAGE}-storage-dtc-history"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE
os.environ["DTC_HISTORY_TABLE"] = _DTC_HISTORY_TABLE

_COMMANDS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_PACKAGE_DIR = os.path.join(_COMMANDS_DIR, "package")
for _p in (_PACKAGE_DIR, _COMMANDS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def aws_mocked():
    with mock_aws():
        yield


@pytest.fixture
def tables(aws_mocked):
    """Real production key schema: vehicleId HASH, timestamp RANGE."""
    client = boto3.client("dynamodb", region_name=_REGION)
    client.create_table(
        TableName=_COMMANDS_TABLE,
        KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "commandId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    client.create_table(
        TableName=_DTC_HISTORY_TABLE,
        KeySchema=[
            {"AttributeName": "vehicleId", "KeyType": "HASH"},
            {"AttributeName": "timestamp", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "timestamp", "AttributeType": "N"},
            {"AttributeName": "activeCode", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[{
            "IndexName": "active-code-index",
            "KeySchema": [
                {"AttributeName": "vehicleId", "KeyType": "HASH"},
                {"AttributeName": "activeCode", "KeyType": "RANGE"},
            ],
            "Projection": {"ProjectionType": "ALL"},
        }],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb = boto3.resource("dynamodb", region_name=_REGION)
    yield ddb.Table(_COMMANDS_TABLE), ddb.Table(_DTC_HISTORY_TABLE)


@pytest.fixture
def mod(tables):
    """Handler module loaded inside the moto context."""
    sys.modules.pop("command_response_handler", None)
    import command_response_handler as m
    importlib.reload(m)
    yield m


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_VIN = "MRDAZ01S0SR033L7G"
_COMPONENTS = {
    "ECU_ENGINE": {
        "id": "ECU_ENGINE",
        "protocol": "ISO 15765-4",
        "dtcs": [{"code": "P1AB", "status": "confirmed",
                   "occurrence_count": 1, "first_seen_ms": 1000, "last_seen_ms": 1000,
                   "freeze_frame": {}}],
    }
}


def _seed(cmd_table, command_id: str, *, purpose: str | None = None) -> None:
    item = {
        "commandId": command_id,
        "vehicleId": _VIN,
        "vin": _VIN,
        "commandType": "read_dtcs",
        "status": "SENT",
        "timestamp": 1785854347000,
    }
    if purpose is not None:
        item["purpose"] = purpose
    cmd_table.put_item(Item=item)


def _read_event(command_id: str, *, payload_purpose: str | None = None) -> dict:
    """IoT SOVD response event for read_dtcs."""
    ev = {
        "topic": f"cms/commands/things/{_VIN}/executions/corr-qr-001/sovd/response",
        "commandId": command_id,
        "correlationId": "corr-qr-001",
        "commandType": "read_dtcs",
        "status": "SUCCEEDED",
        "components": _COMPONENTS,
        "latency_ms": 500,
    }
    if payload_purpose is not None:
        # Only inject into the payload, NOT onto the row
        ev["purpose"] = payload_purpose
    return ev


def _dtc_rows(dtc_table) -> list:
    return dtc_table.scan(
        FilterExpression=boto3.dynamodb.conditions.Attr("vehicleId").eq(_VIN)
    ).get("Items", [])


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_quality_investigation_skips_dtc_history(tables, mod):
    """D5: a read_dtcs with purpose='quality_investigation' on the row must NOT
    write any dtc-history rows, but the command row must still be updated."""
    cmd_table, dtc_table = tables
    _seed(cmd_table, "cmd-qi-001", purpose="quality_investigation")

    mod.handler(_read_event("cmd-qi-001"), None)

    # dtc-history: zero rows (the skip must have fired)
    rows = _dtc_rows(dtc_table)
    assert rows == [], (
        f"Expected 0 dtc-history rows for quality_investigation read; got {len(rows)}. "
        "Mutant (a) [remove the skip] would cause this failure."
    )

    # command row: still updated (status changed to SUCCEEDED)
    cmd_row = cmd_table.get_item(Key={"commandId": "cmd-qi-001"}).get("Item", {})
    assert cmd_row.get("status") == "SUCCEEDED", (
        "Command row must still be updated even when dtc-history is skipped"
    )
    assert "respondedAt" in cmd_row, "respondedAt must be written even for quality_investigation"


def test_ordinary_read_dtcs_still_writes_dtc_history(tables, mod):
    """Non-quality_investigation reads must still produce dtc-history rows (unchanged behaviour)."""
    cmd_table, dtc_table = tables
    _seed(cmd_table, "cmd-normal-001")  # no purpose field

    mod.handler(_read_event("cmd-normal-001"), None)

    rows = _dtc_rows(dtc_table)
    assert len(rows) == 1, (
        f"Expected 1 dtc-history row for a normal read_dtcs; got {len(rows)}"
    )
    assert rows[0].get("code") == "P1AB"
    assert rows[0].get("source") == "sovd"


def test_purpose_read_from_row_not_payload(tables, mod):
    """Mutant (b) guard: purpose must come from the commands row, never the payload.

    Scenario: row has NO purpose, payload carries purpose='quality_investigation'.
    Real code: cmd_item.get('purpose') is None → not equal to 'quality_investigation'
               → dtc-history IS written.
    Mutant (b): payload.get('purpose') is 'quality_investigation' → dtc-history is
               NOT written → test fails (expected 1 row, got 0).
    """
    cmd_table, dtc_table = tables
    _seed(cmd_table, "cmd-payload-purpose-001")  # no purpose on the row

    # payload carries purpose='quality_investigation' — but the ROW does not
    mod.handler(_read_event("cmd-payload-purpose-001",
                             payload_purpose="quality_investigation"), None)

    rows = _dtc_rows(dtc_table)
    assert len(rows) == 1, (
        f"Expected 1 dtc-history row (purpose is on payload only, not the row); "
        f"got {len(rows)}. "
        "Mutant (b) [read purpose from payload] would cause this failure."
    )


def test_other_purpose_values_write_dtc_history(tables, mod):
    """Purpose values other than 'quality_investigation' must not suppress dtc-history."""
    cmd_table, dtc_table = tables
    _seed(cmd_table, "cmd-other-purpose-001", purpose="technician_scan")

    mod.handler(_read_event("cmd-other-purpose-001"), None)

    rows = _dtc_rows(dtc_table)
    assert len(rows) == 1, (
        f"Purpose 'technician_scan' should not suppress dtc-history; got {len(rows)} rows"
    )
