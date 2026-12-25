"""A remote DTC clear marks every active dtc-history row of the code.

issues/2026-10-05-remote-clear-misses-legacy-active-rows (option 1)

`_mark_dtc_history_cleared_remote` found rows only through the sparse
`active-code-index` GSI, so an ACTIVE row written before `activeCode` existed was never
marked and kept the code active in every reader (staging, 2026-10-05: MRDN0000000000015 kept
P0420 through row d0705472 under a newer CLEARED_REMOTE row). It now reads the vehicle's
partition filtered on the code, every page, and marks every row the readers count as
active. Rows already cleared keep their record. Each write is conditioned on the row's
status being unchanged.

Assertions are on TABLE STATE (moto), as in test_sovd_clear_faultstate.py.
"""
from __future__ import annotations

import importlib
import importlib.util
import os
import sys
from decimal import Decimal
from unittest.mock import patch

import boto3
import pytest
from moto import mock_aws

_STAGE = "test"
_REGION = "us-west-2"
_DTC = f"cms-{_STAGE}-storage-dtc-history"
_CMDS = f"cms-{_STAGE}-storage-commands"
_VEH = f"cms-{_STAGE}-storage-vehicles"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _CMDS
os.environ["DTC_HISTORY_TABLE"] = _DTC
os.environ["VEHICLES_TABLE"] = _VEH

_VID = "VEH-TEST-RC-001"
_ATT = {"user_email": "op@example.com", "timestamp_ms": 1, "text": "test"}


@pytest.fixture
def ctx():
    with mock_aws():
        client = boto3.client("dynamodb", region_name=_REGION)
        client.create_table(
            TableName=_DTC, BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"},
                       {"AttributeName": "timestamp", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"},
                                  {"AttributeName": "timestamp", "AttributeType": "N"},
                                  {"AttributeName": "activeCode", "AttributeType": "S"}],
            GlobalSecondaryIndexes=[{"IndexName": "active-code-index", "Projection": {"ProjectionType": "ALL"},
                                     "KeySchema": [{"AttributeName": "vehicleId", "KeyType": "HASH"},
                                                   {"AttributeName": "activeCode", "KeyType": "RANGE"}]}])
        for name, key in ((_CMDS, "commandId"), (_VEH, "vehicleId")):
            client.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                                KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
                                AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}])
        sys.modules.pop("command_response_handler", None)
        import command_response_handler as mod
        importlib.reload(mod)
        table = boto3.resource("dynamodb", region_name=_REGION).Table(_DTC)
        yield mod, table, boto3.resource("dynamodb", region_name=_REGION).Table(_CMDS)


def _row(table, ts, code="P0420", status="ACTIVE", active_code=True, **extra):
    item = {"vehicleId": _VID, "timestamp": ts, "code": code, "status": status, "dtcId": f"d{ts}", **extra}
    if active_code and status == "ACTIVE":
        item["activeCode"] = code
    table.put_item(Item=item)


def _rows(table):
    return {int(r["timestamp"]): r for r in table.scan(ConsistentRead=True)["Items"]}


def _clear(mod, code="P0420"):
    mod._mark_dtc_history_cleared_remote(_VID, code, "issuer@example.com", _ATT, 1790000000000, "cmd-1")


def test_a_legacy_active_row_without_activecode_is_marked_too(ctx):
    mod, table, _ = ctx
    _row(table, 100, active_code=False)  # legacy: no activeCode, not in the GSI
    _row(table, 200)                      # current: in the GSI
    _clear(mod)
    rows = _rows(table)
    for ts in (100, 200):
        assert rows[ts]["status"] == "CLEARED_REMOTE", ts
        assert rows[ts]["clearedAt"] == 1790000000000
        assert rows[ts]["clearedBy"] == "issuer@example.com"
        assert "activeCode" not in rows[ts]


def test_rows_already_cleared_keep_their_record_and_other_codes_are_untouched(ctx):
    mod, table, _ = ctx
    _row(table, 100, status="CLEARED", clearedDate="2026-01-01T00:00:00Z", clearedBy="ui@example.com")
    _row(table, 150, status="CLEARED_REMOTE", clearedAt=Decimal(5), clearedBy="earlier@example.com")
    _row(table, 160, status="ACTIVE", active_code=False, resetAt="2026-02-01")  # a reader counts it cleared
    _row(table, 200, code="P0171")
    _row(table, 300)
    _clear(mod)
    rows = _rows(table)
    assert (rows[100]["status"], rows[100]["clearedBy"]) == ("CLEARED", "ui@example.com")
    assert (rows[150]["status"], rows[150]["clearedBy"], rows[150]["clearedAt"]) == (
        "CLEARED_REMOTE", "earlier@example.com", 5)
    assert rows[160]["status"] == "ACTIVE" and "clearedAt" not in rows[160]
    assert rows[200]["status"] == "ACTIVE" and rows[200]["activeCode"] == "P0171"
    assert rows[300]["status"] == "CLEARED_REMOTE"


def test_every_page_of_the_partition_is_read(ctx):
    mod, table, _ = ctx
    for ts in range(1, 40):
        _row(table, ts, code="B0001", status="CLEARED")
    _row(table, 1000, active_code=False)
    _row(table, 2000)
    real_query = mod.DTC_HISTORY_TABLE.query
    calls = []

    def small_pages(**kw):  # moto doesn't cut 1 MB pages; force small ones
        calls.append(kw)
        return real_query(Limit=3, **kw)

    with patch.object(mod.DTC_HISTORY_TABLE, "query", side_effect=small_pages):
        _clear(mod)
    rows = _rows(table)
    assert rows[1000]["status"] == "CLEARED_REMOTE" and rows[2000]["status"] == "CLEARED_REMOTE"
    assert len(calls) > 10
    assert all("IndexName" not in c for c in calls)  # the partition, not the sparse GSI


def test_a_row_that_changed_since_the_read_is_left_as_is(ctx):
    mod, table, cmds = ctx
    _row(table, 100, active_code=False)
    _row(table, 200)
    real_update = mod.DTC_HISTORY_TABLE.update_item
    raced = {"done": False}

    def racing_update(**kw):
        if not raced["done"]:
            raced["done"] = True
            # Someone else cleared row 100 between our read and our write.
            table.update_item(Key={"vehicleId": _VID, "timestamp": 100},
                              UpdateExpression="SET #s = :s, clearedBy = :b",
                              ExpressionAttributeNames={"#s": "status"},
                              ExpressionAttributeValues={":s": "CLEARED", ":b": "ui@example.com"})
        return real_update(**kw)

    with patch.object(mod.DTC_HISTORY_TABLE, "update_item", side_effect=racing_update), \
            patch.object(mod, "_surface_clear_error") as surfaced:
        _clear(mod)
    rows = _rows(table)
    assert (rows[100]["status"], rows[100]["clearedBy"]) == ("CLEARED", "ui@example.com")
    assert rows[200]["status"] == "CLEARED_REMOTE"
    surfaced.assert_not_called()  # a lost race is not an error


def test_a_query_failure_is_surfaced_on_the_command(ctx):
    mod, table, _ = ctx
    with patch.object(mod.DTC_HISTORY_TABLE, "query", side_effect=RuntimeError("boom")), \
            patch.object(mod, "_surface_clear_error") as surfaced:
        _clear(mod)
    surfaced.assert_called_once()


def test_rule_matches_main_apis_vehicle_health(ctx):
    mod, _, _ = ctx
    path = os.path.normpath(os.path.join(os.path.dirname(__file__),
                                         "../../../modules/cms_ui/source/handlers/main_api/vehicle_health.py"))
    spec = importlib.util.spec_from_file_location("main_api_vehicle_health_for_parity", path)
    vh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vh)
    cases = [
        {}, {"status": "ACTIVE"}, {"status": "cleared"}, {"status": "CLEARED_REMOTE"}, {"status": "RESOLVED"},
        {"status": "ACTIVE", "clearedDate": ""}, {"status": "ACTIVE", "clearedDate": "2026-01-01"},
        {"status": "ACTIVE", "resetAt": "x"}, {"clearedAt": Decimal(1)}, {"clearedAt": Decimal(0)},
        {"clearedAt": Decimal("1.5")}, {"clearedAt": True}, {"clearedAt": "abc"}, {"clearedAt": Decimal("Infinity")},
        {"clearedAt": Decimal("NaN")}, {"clearedAt": -5}, {"clearedAt": 1790000000000}, {"status": None},
        {"status": "DTC_CLEARED_INDICATOR_ACTIVE"},
        {"status": "DTC_CLEARED_INDICATOR_ACTIVE", "clearedDate": "2026-12-01T00:00:00Z"},
        {"status": "dtc_cleared_indicator_active", "resetAt": "x", "clearedAt": 1790000000000},
    ]
    for c in cases:
        assert mod._row_is_cleared(c) == vh._row_is_cleared(c), c


def test_a_row_with_no_status_is_marked(ctx):
    """W3 (review cycle 1): a row with no `status` reads as active; it is marked, with the
    write conditioned on the status still being absent."""
    mod, table, _ = ctx
    table.put_item(Item={"vehicleId": _VID, "timestamp": 100, "code": "P0420", "dtcId": "d100"})
    _row(table, 200)
    real_update = mod.DTC_HISTORY_TABLE.update_item
    conds = []

    def spy(**kw):
        conds.append((kw["Key"]["timestamp"], kw.get("ConditionExpression")))
        return real_update(**kw)

    with patch.object(mod.DTC_HISTORY_TABLE, "update_item", side_effect=spy):
        _clear(mod)
    rows = _rows(table)
    assert rows[100]["status"] == "CLEARED_REMOTE"
    assert (100, "attribute_not_exists(#s)") in conds


def test_a_cleared_indicator_active_row_is_marked(ctx):
    """Issue 2026-12-16-remote-clear-skips-cleared-indicator-active-rows: OEM1 writes
    DTC_CLEARED_INDICATOR_ACTIVE with a clearedDate (code cleared at the port, light still on).
    Vehicle health counts it as open, so a remote clear must mark it CLEARED_REMOTE, with the
    write conditioned on that status."""
    mod, table, _ = ctx
    _row(table, 100, status="DTC_CLEARED_INDICATOR_ACTIVE", clearedDate="2026-12-01T00:00:00Z")
    _row(table, 200, status="CLEARED", clearedDate="2026-11-01T00:00:00Z")
    real_update = mod.DTC_HISTORY_TABLE.update_item
    conds = []

    def spy(**kw):
        conds.append((kw["Key"]["timestamp"], kw["ExpressionAttributeValues"].get(":prev")))
        return real_update(**kw)

    with patch.object(mod.DTC_HISTORY_TABLE, "update_item", side_effect=spy):
        assert _clear_returns(mod) is True
    rows = _rows(table)
    assert rows[100]["status"] == "CLEARED_REMOTE"
    assert rows[100]["clearedAt"] == 1790000000000
    assert rows[200]["status"] == "CLEARED"  # already cleared: record kept
    assert conds == [(100, "DTC_CLEARED_INDICATOR_ACTIVE")]


def _clear_returns(mod, code="P0420"):
    return mod._mark_dtc_history_cleared_remote(_VID, code, "issuer@example.com", _ATT, 1790000000000, "cmd-1")
