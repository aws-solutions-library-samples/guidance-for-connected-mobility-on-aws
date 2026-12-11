"""Remote DTC clear completes the code's open maintenance alerts.

spec: .kiro/specs/2026-11-12-dtc-clear-completes-alert/spec.md  task: B

Acceptance criteria covered (moto table-state assertions):
  - Only that vehicle's alerts are completed
  - Only that code's alerts are completed
  - Only OPEN/SCHEDULED/IN_PROGRESS alerts are completed (COMPLETED/RESOLVED skipped)
  - Every page of the alerts index is read
  - Exact update_item kwargs (expression, condition, attribute names/values)
  - Lost race (ConditionalCheckFailedException) is skipped, not an error
  - Alert failure never raises (function completes cleanly)
  - _mark_dtc_history_cleared_remote returning False → no alert write
  - Parity test: four constants equal main_api/dtc_clear.py (AST literal read)

Mutants each caught:
  - Drop code filter: test_only_same_code_alerts_are_completed
  - Drop status filter: test_already_completed_alert_is_left_alone
  - Drop condition: test_exact_update_expression_condition_and_attribute_values
  - Drop the clear-instant bound: test_alert_raised_after_the_clear_stays_open
  - First page only: test_every_page_of_alerts_index_is_read
  - Complete alerts after a failed row marking: test_failed_row_marking_skips_alert_completion
"""
from __future__ import annotations

import ast
import importlib
import importlib.util
import os
import sys
from unittest.mock import patch

import boto3
import pytest
from moto import mock_aws

_STAGE = "test"
_REGION = "us-west-2"
_DTC   = f"cms-{_STAGE}-storage-dtc-history"
_CMDS  = f"cms-{_STAGE}-storage-commands"
_VEH   = f"cms-{_STAGE}-storage-vehicles"
_ALERTS = f"cms-{_STAGE}-storage-maintenance-alerts"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _CMDS
os.environ["DTC_HISTORY_TABLE"] = _DTC
os.environ["VEHICLES_TABLE"] = _VEH
os.environ["MAINTENANCE_ALERTS_TABLE"] = _ALERTS

_VID = "VEH-TEST-ALERT-001"
_ATT = {"user_email": "op@example.com", "timestamp_ms": 1, "text": "test"}


@pytest.fixture
def ctx():
    with mock_aws():
        client = boto3.client("dynamodb", region_name=_REGION)
        # DTC history table (same as test_remote_clear_marks_every_active_row)
        client.create_table(
            TableName=_DTC, BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"},
                       {"AttributeName": "timestamp", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId", "AttributeType": "S"},
                {"AttributeName": "timestamp", "AttributeType": "N"},
                {"AttributeName": "activeCode", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "active-code-index",
                "Projection": {"ProjectionType": "ALL"},
                "KeySchema": [{"AttributeName": "vehicleId", "KeyType": "HASH"},
                              {"AttributeName": "activeCode", "KeyType": "RANGE"}],
            }])
        # commands table
        client.create_table(
            TableName=_CMDS, BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "commandId", "AttributeType": "S"}])
        # vehicles table
        client.create_table(
            TableName=_VEH, BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}])
        # maintenance alerts table with GSI vehicleId-timestamp-index
        client.create_table(
            TableName=_ALERTS, BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "alertId", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "alertId",   "AttributeType": "S"},
                {"AttributeName": "vehicleId", "AttributeType": "S"},
                {"AttributeName": "timestamp", "AttributeType": "N"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "vehicleId-timestamp-index",
                "Projection": {"ProjectionType": "ALL"},
                "KeySchema": [{"AttributeName": "vehicleId", "KeyType": "HASH"},
                              {"AttributeName": "timestamp", "KeyType": "RANGE"}],
            }])
        sys.modules.pop("command_response_handler", None)
        import command_response_handler as mod
        importlib.reload(mod)
        ddb = boto3.resource("dynamodb", region_name=_REGION)
        yield mod, ddb.Table(_DTC), ddb.Table(_CMDS), ddb.Table(_ALERTS)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _dtc(table, ts, code="P0420", status="ACTIVE"):
    table.put_item(Item={"vehicleId": _VID, "timestamp": ts, "code": code,
                         "status": status, "dtcId": f"d{ts}", "activeCode": code})


def _alert(table, alert_id, vehicle_id=_VID, code="P0420", status="OPEN", ts=1000):
    table.put_item(Item={"alertId": alert_id, "vehicleId": vehicle_id,
                         "dtcCode": code, "status": status, "timestamp": ts})


def _get_alert(table, alert_id):
    return table.get_item(Key={"alertId": alert_id})["Item"]


_CLEAR_MS = 1790000000000  # the clear's clearedAt in _clear() and the _apply_revocations tests


def _complete(mod, vid=_VID, code="P0420"):
    mod._complete_code_alerts(vid, code, _CLEAR_MS)


def _clear(mod, code="P0420"):
    return mod._mark_dtc_history_cleared_remote(
        _VID, code, "issuer@example.com", _ATT, 1790000000000, "cmd-1")


# ── Parity test ───────────────────────────────────────────────────────────────

def test_constants_match_main_api_dtc_clear(ctx):
    """Six alert constants (four original + two metric) are identical to main_api/dtc_clear.py."""
    mod, _, _, _ = ctx
    path = os.path.normpath(os.path.join(
        os.path.dirname(__file__),
        "../../../modules/cms_ui/source/handlers/main_api/dtc_clear.py"))
    tree = ast.parse(open(path).read())
    want = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in {
                    "OPEN_ALERT_STATUSES", "ALERTS_INDEX",
                    "ALERT_COMPLETE_UPDATE", "ALERT_COMPLETE_CONDITION",
                    "ALERTS_KEY_CONDITION",
                    "ALERT_COMPLETION_METRIC_NAMESPACE",
                    "ALERT_COMPLETION_METRIC_NAME",
                }:
                    want[target.id] = ast.literal_eval(node.value)
    assert len(want) == 7, f"expected 7 constants in dtc_clear.py, found {list(want)}"
    assert want["OPEN_ALERT_STATUSES"] == mod.OPEN_ALERT_STATUSES
    assert want["ALERTS_INDEX"] == mod.ALERTS_INDEX
    assert want["ALERT_COMPLETE_UPDATE"] == mod.ALERT_COMPLETE_UPDATE
    assert want["ALERT_COMPLETE_CONDITION"] == mod.ALERT_COMPLETE_CONDITION
    assert want["ALERTS_KEY_CONDITION"] == mod.ALERTS_KEY_CONDITION
    assert want["ALERT_COMPLETION_METRIC_NAMESPACE"] == mod.ALERT_COMPLETION_METRIC_NAMESPACE
    assert want["ALERT_COMPLETION_METRIC_NAME"] == mod.ALERT_COMPLETION_METRIC_NAME


# ── Status filter ─────────────────────────────────────────────────────────────

def test_open_alert_is_completed(ctx):
    mod, dtc_table, _, alert_table = ctx
    _dtc(dtc_table, 100)
    _alert(alert_table, "a1", status="OPEN")
    _complete(mod)
    assert _get_alert(alert_table, "a1")["status"] == "COMPLETED"


def test_scheduled_alert_is_completed(ctx):
    mod, dtc_table, _, alert_table = ctx
    _dtc(dtc_table, 100)
    _alert(alert_table, "a1", status="SCHEDULED")
    _complete(mod)
    assert _get_alert(alert_table, "a1")["status"] == "COMPLETED"


def test_in_progress_alert_is_completed(ctx):
    mod, dtc_table, _, alert_table = ctx
    _dtc(dtc_table, 100)
    _alert(alert_table, "a1", status="IN_PROGRESS")
    _complete(mod)
    assert _get_alert(alert_table, "a1")["status"] == "COMPLETED"


def test_already_completed_alert_is_left_alone(ctx):
    """Catches mutant: drop status filter."""
    mod, dtc_table, _, alert_table = ctx
    _dtc(dtc_table, 100)
    _alert(alert_table, "a1", status="COMPLETED", ts=999)
    updates = []
    real_update = mod.MAINTENANCE_ALERTS_TABLE.update_item
    with patch.object(mod.MAINTENANCE_ALERTS_TABLE, "update_item",
                      side_effect=lambda **kw: (updates.append(kw), real_update(**kw))[1]):
        _complete(mod)
    assert updates == [], "COMPLETED alert should not be updated"
    assert _get_alert(alert_table, "a1")["status"] == "COMPLETED"


def test_resolved_alert_is_left_alone(ctx):
    mod, dtc_table, _, alert_table = ctx
    _dtc(dtc_table, 100)
    _alert(alert_table, "a1", status="RESOLVED", ts=999)
    updates = []
    real_update = mod.MAINTENANCE_ALERTS_TABLE.update_item
    with patch.object(mod.MAINTENANCE_ALERTS_TABLE, "update_item",
                      side_effect=lambda **kw: (updates.append(kw), real_update(**kw))[1]):
        _complete(mod)
    assert updates == [], "RESOLVED alert should not be updated"


# ── Code filter ───────────────────────────────────────────────────────────────

def test_only_same_code_alerts_are_completed(ctx):
    """Catches mutant: drop code filter.

    Without the code filter the Python loop includes wrong-code alerts; this checks
    update_item is only CALLED for the matching alert (not attempted and then
    condition-rejected for the other one).
    """
    mod, dtc_table, _, alert_table = ctx
    _dtc(dtc_table, 100)
    _alert(alert_table, "a-p0420", code="P0420", status="OPEN", ts=1)
    _alert(alert_table, "a-p0171", code="P0171", status="OPEN", ts=2)
    attempted = []
    real_update = mod.MAINTENANCE_ALERTS_TABLE.update_item

    def spy(**kw):
        attempted.append(kw["Key"]["alertId"])
        return real_update(**kw)

    with patch.object(mod.MAINTENANCE_ALERTS_TABLE, "update_item", side_effect=spy):
        _complete(mod, code="P0420")

    assert attempted == ["a-p0420"], (
        f"update_item must only be called for the matching-code alert, got {attempted}"
    )
    assert _get_alert(alert_table, "a-p0420")["status"] == "COMPLETED"
    assert _get_alert(alert_table, "a-p0171")["status"] == "OPEN"


# ── Vehicle filter ────────────────────────────────────────────────────────────

def test_python_vehicle_filter_excludes_injected_wrong_vehicle_item(ctx):
    """The Python-side vehicleId check excludes items even if the query injected them.

    Moto's GSI correctly filters by vehicleId, so we patch query to inject an extra
    item for a different vehicle and verify _complete_code_alerts ignores it.
    """
    mod, _, _, alert_table = ctx
    _alert(alert_table, "a1", vehicle_id=_VID, code="P0420", status="OPEN", ts=1)
    real_query = mod.MAINTENANCE_ALERTS_TABLE.query

    def injecting_query(**kw):
        resp = real_query(**kw)
        resp["Items"].append({
            "alertId": "a-other", "vehicleId": "OTHER-VID",
            "dtcCode": "P0420", "status": "OPEN", "timestamp": 2,
        })
        return resp

    updates = []
    real_update = mod.MAINTENANCE_ALERTS_TABLE.update_item

    def spy_update(**kw):
        updates.append(kw["Key"]["alertId"])
        return real_update(**kw)

    with patch.object(mod.MAINTENANCE_ALERTS_TABLE, "query", side_effect=injecting_query), \
         patch.object(mod.MAINTENANCE_ALERTS_TABLE, "update_item", side_effect=spy_update):
        _complete(mod)

    assert updates == ["a1"], f"only a1 should be updated, got {updates}"
    assert _get_alert(alert_table, "a1")["status"] == "COMPLETED"


# ── Pagination ────────────────────────────────────────────────────────────────

def test_every_page_of_alerts_index_is_read(ctx):
    """Catches mutant: first page only."""
    mod, _, _, alert_table = ctx
    for i in range(25):
        _alert(alert_table, f"a{i:03d}", status="OPEN", ts=i + 1)
    real_query = mod.MAINTENANCE_ALERTS_TABLE.query
    calls = []

    def small_pages(**kw):
        calls.append(kw)
        return real_query(Limit=3, **kw)

    with patch.object(mod.MAINTENANCE_ALERTS_TABLE, "query", side_effect=small_pages):
        _complete(mod)

    completed = alert_table.scan()["Items"]
    assert all(a["status"] == "COMPLETED" for a in completed), [
        a for a in completed if a["status"] != "COMPLETED"
    ]
    assert len(calls) > 7, f"expected >7 pages, got {len(calls)}"


# ── Exact update kwargs ───────────────────────────────────────────────────────

def test_exact_update_expression_condition_and_attribute_values(ctx):
    """Exact UpdateExpression, ConditionExpression, ExpressionAttributeNames/Values."""
    mod, _, _, alert_table = ctx
    _alert(alert_table, "a1", status="OPEN")
    captured = []
    real_update = mod.MAINTENANCE_ALERTS_TABLE.update_item

    def spy(**kw):
        captured.append(kw)
        return real_update(**kw)

    with patch.object(mod.MAINTENANCE_ALERTS_TABLE, "update_item", side_effect=spy):
        _complete(mod)

    assert len(captured) == 1
    u = captured[0]
    assert u["UpdateExpression"] == mod.ALERT_COMPLETE_UPDATE
    assert u["ConditionExpression"] == mod.ALERT_COMPLETE_CONDITION
    assert u["ExpressionAttributeNames"] == {"#s": "status"}
    vals = u["ExpressionAttributeValues"]
    assert vals[":s"] == "COMPLETED"
    assert vals[":prev"] == "OPEN"
    assert vals[":v"] == _VID
    assert vals[":c"] == "P0420"
    assert set(vals) == {":s", ":u", ":prev", ":v", ":c"}
    # The alert PATCH route's form: ISO 8601 with a UTC offset (DmsAlertPublisher's
    # status_changed_at reads it).
    from datetime import datetime
    assert datetime.fromisoformat(vals[":u"]).utcoffset() is not None


# ── Lost race ─────────────────────────────────────────────────────────────────

def test_lost_race_on_alert_is_skipped_not_an_error(ctx):
    """A lost race is skipped quietly (the drop-condition mutant is caught by
    test_exact_update_expression_condition_and_attribute_values, not here).

    Here we simulate a lost race (the alert status changed between our read and write)
    by patching update_item to raise ConditionalCheckFailedException.  The function
    must complete without raising and must not log an error.
    """
    mod, _, _, alert_table = ctx
    _alert(alert_table, "a1", status="OPEN")

    class _CondFailed(Exception):
        response = {"Error": {"Code": "ConditionalCheckFailedException"}}

    with patch.object(mod.MAINTENANCE_ALERTS_TABLE, "update_item",
                      side_effect=_CondFailed()), \
         patch.object(mod.logger, "error") as mock_err:
        _complete(mod)  # must not raise

    mock_err.assert_not_called()


# ── Alert failure never raises ────────────────────────────────────────────────

def test_alert_query_failure_does_not_raise(ctx):
    mod, _, _, _ = ctx
    with patch.object(mod.MAINTENANCE_ALERTS_TABLE, "query",
                      side_effect=RuntimeError("DDB boom")):
        _complete(mod)  # must not raise


def test_alert_write_failure_does_not_raise(ctx):
    mod, _, _, alert_table = ctx
    _alert(alert_table, "a1", status="OPEN")
    with patch.object(mod.MAINTENANCE_ALERTS_TABLE, "update_item",
                      side_effect=RuntimeError("DDB boom")):
        _complete(mod)  # must not raise


def test_alert_failure_logs_dtc_clear_alert_completion_failed_token(ctx):
    mod, _, _, alert_table = ctx
    _alert(alert_table, "a1", status="OPEN")
    logged = []
    with patch.object(mod.MAINTENANCE_ALERTS_TABLE, "update_item",
                      side_effect=RuntimeError("boom")):
        with patch.object(mod.logger, "error",
                          side_effect=lambda msg, *a, **kw: logged.append(msg)):
            _complete(mod)
    assert any("DTC_CLEAR_ALERT_COMPLETION_FAILED" in str(m) for m in logged), logged


# ── False gate: failed row marking skips alert completion ─────────────────────

def test_failed_row_marking_skips_alert_completion(ctx):
    """Catches mutant: complete alerts after a failed row marking.

    _apply_revocations must call _complete_code_alerts ONLY when
    _mark_dtc_history_cleared_remote returns True.
    """
    mod, _, cmds_table, alert_table = ctx
    _alert(alert_table, "a1", status="OPEN")

    # Put command row (needed by _surface_clear_error)
    cmds_table.put_item(Item={"commandId": "cmd-fail"})

    with patch.object(mod.DTC_HISTORY_TABLE, "query",
                      side_effect=RuntimeError("dtc fail")), \
         patch.object(mod, "_remove_fault_state_for_ecu"):
        mod._apply_revocations(
            vehicle_id=_VID,
            command_id="cmd-fail",
            pending=[{"ecu_name": "ECU1", "ecu_num_str": "1", "dtcs": ["P0420"],
                      "cleared_by": "op@example.com", "attestation": _ATT}],
            now_ms=1790000000000,
        )

    assert _get_alert(alert_table, "a1")["status"] == "OPEN", (
        "Alert must NOT be completed when row marking failed")


def test_successful_row_marking_does_complete_alert(ctx):
    """_apply_revocations completes the alert when marking succeeds (True)."""
    mod, dtc_table, cmds_table, alert_table = ctx
    _dtc(dtc_table, 100)
    _alert(alert_table, "a1", status="OPEN")
    cmds_table.put_item(Item={"commandId": "cmd-ok"})

    with patch.object(mod, "_remove_fault_state_for_ecu"):
        mod._apply_revocations(
            vehicle_id=_VID,
            command_id="cmd-ok",
            pending=[{"ecu_name": "ECU1", "ecu_num_str": "1", "dtcs": ["P0420"],
                      "cleared_by": "op@example.com", "attestation": _ATT}],
            now_ms=1790000000000,
        )

    assert _get_alert(alert_table, "a1")["status"] == "COMPLETED"


# ── _mark_dtc_history_cleared_remote return values ───────────────────────────

def test_mark_returns_false_on_query_failure(ctx):
    mod, _, _, _ = ctx
    with patch.object(mod.DTC_HISTORY_TABLE, "query", side_effect=RuntimeError("fail")), \
         patch.object(mod, "_surface_clear_error"):
        result = _clear(mod)
    assert result is False


def test_mark_returns_true_when_no_active_rows(ctx):
    mod, _, _, _ = ctx
    result = _clear(mod)
    assert result is True


def test_mark_returns_true_on_success(ctx):
    mod, dtc_table, _, _ = ctx
    _dtc(dtc_table, 100)
    result = _clear(mod)
    assert result is True


def test_mark_returns_true_on_lost_race_only(ctx):
    """A pure lost-race (all rows race) is still True — not an error."""
    mod, dtc_table, _, _ = ctx
    _dtc(dtc_table, 100)
    real_update = mod.DTC_HISTORY_TABLE.update_item

    class _CondFailed(Exception):
        response = {"Error": {"Code": "ConditionalCheckFailedException"}}

    with patch.object(mod.DTC_HISTORY_TABLE, "update_item",
                      side_effect=_CondFailed()):
        result = _clear(mod)
    assert result is True


def test_mark_returns_false_on_update_failure(ctx):
    mod, dtc_table, _, _ = ctx
    _dtc(dtc_table, 100)
    with patch.object(mod.DTC_HISTORY_TABLE, "update_item",
                      side_effect=RuntimeError("fail")), \
         patch.object(mod, "_surface_clear_error"):
        result = _clear(mod)
    assert result is False


# ── Clear-instant bound ───────────────────────────────────────────────────────

def test_alert_raised_after_the_clear_stays_open(ctx):
    """A recurrence's alert (timestamp after the clear's clearedAt) is not completed: its new
    dtc-history row is ACTIVE, and completing it would hide an active fault from DMS."""
    mod, _, _, alert_table = ctx
    _alert(alert_table, "a-before", status="OPEN", ts=_CLEAR_MS)
    _alert(alert_table, "a-after", status="OPEN", ts=_CLEAR_MS + 1)
    queries = []
    real_query = mod.MAINTENANCE_ALERTS_TABLE.query
    with patch.object(mod.MAINTENANCE_ALERTS_TABLE, "query",
                      side_effect=lambda **kw: (queries.append(kw), real_query(**kw))[1]):
        _complete(mod)
    assert _get_alert(alert_table, "a-before")["status"] == "COMPLETED"
    assert _get_alert(alert_table, "a-after")["status"] == "OPEN"
    assert [(q["KeyConditionExpression"], q["ExpressionAttributeValues"]) for q in queries] == [
        ("vehicleId = :v AND #ts <= :t", {":v": _VID, ":t": _CLEAR_MS})]


def test_apply_revocations_bounds_alerts_by_the_rows_cleared_at(ctx):
    """_apply_revocations passes the clear's now_ms (the rows' clearedAt) as the bound."""
    mod, dtc_table, cmds_table, alert_table = ctx
    _dtc(dtc_table, 100)
    _alert(alert_table, "a-before", status="OPEN", ts=_CLEAR_MS - 5)
    _alert(alert_table, "a-after", status="OPEN", ts=_CLEAR_MS + 5)
    cmds_table.put_item(Item={"commandId": "cmd-bound"})
    with patch.object(mod, "_remove_fault_state_for_ecu"):
        mod._apply_revocations(
            vehicle_id=_VID, command_id="cmd-bound",
            pending=[{"ecu_name": "ECU1", "ecu_num_str": "1", "dtcs": ["P0420"],
                      "cleared_by": "op@example.com", "attestation": _ATT}],
            now_ms=_CLEAR_MS,
        )
    assert dtc_table.get_item(Key={"vehicleId": _VID, "timestamp": 100})["Item"]["clearedAt"] == _CLEAR_MS
    assert _get_alert(alert_table, "a-before")["status"] == "COMPLETED"
    assert _get_alert(alert_table, "a-after")["status"] == "OPEN"

# ── EMF emission tests ────────────────────────────────────────────────────────

def test_write_failure_emits_one_emf_line_with_failure_count(ctx, capsys):
    """Catches mutant: drop emit call; also value always 1 when two writes fail."""
    import json as _json
    mod, dtc_table, _, alert_table = ctx
    _dtc(dtc_table, 100)
    # Two OPEN alerts — both writes will fail → errors should be 2
    _alert(alert_table, "b1", code="P0420", status="OPEN", ts=1)
    _alert(alert_table, "b2", code="P0420", status="OPEN", ts=2)

    class _WriteErr(Exception):
        response = {"Error": {"Code": "InternalServerError"}}

    with patch.object(mod.MAINTENANCE_ALERTS_TABLE, "update_item",
                      side_effect=_WriteErr("write fail")):
        _complete(mod)

    out_lines = [ln for ln in capsys.readouterr().out.splitlines()
                 if ln.strip() and '"_aws"' in ln]
    assert len(out_lines) == 1, f"expected 1 EMF line, got {len(out_lines)}"
    rec = _json.loads(out_lines[0])
    assert rec[mod.ALERT_COMPLETION_METRIC_NAME] == 2, (
        f"expected value=2 (two write failures), got {rec[mod.ALERT_COMPLETION_METRIC_NAME]}"
    )
    assert rec["Stage"] == _STAGE
    assert rec["writer"] == "remote_clear"
    # The whole directive: a metric's identity is namespace + name + the full dimension
    # set, and the alarm reads Stage only (review cycle 1, W3).
    assert rec["_aws"]["CloudWatchMetrics"] == [{
        "Namespace": "CMS/DtcClear",
        "Dimensions": [["Stage"]],
        "Metrics": [{"Name": "AlertCompletionFailed", "Unit": "Count"}],
    }]
    assert isinstance(rec["_aws"]["Timestamp"], int)


def test_read_failure_emits_one_emf_line(ctx, capsys):
    """Catches mutant: drop emit call on read failure path."""
    import json as _json
    mod, _, _, _ = ctx
    with patch.object(mod.MAINTENANCE_ALERTS_TABLE, "query",
                      side_effect=RuntimeError("DDB read boom")):
        _complete(mod)

    out_lines = [ln for ln in capsys.readouterr().out.splitlines()
                 if ln.strip() and '"_aws"' in ln]
    assert len(out_lines) == 1, f"expected 1 EMF line on read failure, got {len(out_lines)}"
    rec = _json.loads(out_lines[0])
    assert rec[mod.ALERT_COMPLETION_METRIC_NAME] == 1
    assert rec["Stage"] == _STAGE
    assert rec["writer"] == "remote_clear"
    assert rec["_aws"]["CloudWatchMetrics"][0]["Dimensions"] == [["Stage"]]


def test_no_emf_on_success(ctx, capsys):
    """Catches mutant: emit on success. A clean write must not print any EMF line."""
    mod, dtc_table, _, alert_table = ctx
    _dtc(dtc_table, 100)
    _alert(alert_table, "c1", code="P0420", status="OPEN", ts=1)
    _complete(mod)
    assert _get_alert(alert_table, "c1")["status"] == "COMPLETED"
    out_lines = [ln for ln in capsys.readouterr().out.splitlines()
                 if ln.strip() and '"_aws"' in ln]
    assert out_lines == [], f"expected no EMF on success, got {out_lines}"


def test_no_emf_on_lost_race(ctx, capsys):
    """A lost race (ConditionalCheckFailedException) is not an error — no EMF."""
    mod, dtc_table, _, alert_table = ctx
    _dtc(dtc_table, 100)
    _alert(alert_table, "d1", code="P0420", status="OPEN", ts=1)

    class _CondFailed(Exception):
        response = {"Error": {"Code": "ConditionalCheckFailedException"}}

    with patch.object(mod.MAINTENANCE_ALERTS_TABLE, "update_item",
                      side_effect=_CondFailed()):
        _complete(mod)

    out_lines = [ln for ln in capsys.readouterr().out.splitlines()
                 if ln.strip() and '"_aws"' in ln]
    assert out_lines == [], f"expected no EMF on lost race, got {out_lines}"
