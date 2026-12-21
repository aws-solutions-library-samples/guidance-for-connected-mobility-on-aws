"""Guards for the maintenance-alert summary tables and their stream updater.

issues/2026-10-05-maintenance-alerts-fleet-scale

main_api serves alert totals and /stats from the summary table's counters and skips
vehicles its `latestTs` says can't reach a page, so a mis-wired updater shows wrong
numbers or hides alerts. Pinned:

  * The summary table name is the one main_api derives from MAINTENANCE_ALERTS_TABLE_NAME.
  * The updater reads the alerts stream (no event filter) from TRIM_HORIZON, retries until
    a record expires, and reports per-record failures.
  * Its writes are exactly: UpdateItem on the summary table; GetItem/PutItem/DeleteItem on
    the marker table. No other table, no wildcard.
  * Neither table is shared through `StorageStack.tables` (no Flink grant, no export).
  * A lag alarm goes to the topic that delivers.

Run with:
  cd deployment && .venv/bin/python -m pytest stacks/test_maintenance_alerts_latest.py -v
"""
from __future__ import annotations

import ast
import importlib.util
import pathlib

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from stacks.storage_stack import StorageStack

_STAGE = "test"
_ID = f"cms-{_STAGE}-storage"
_ACCT, _REGION = "111111111111", "us-west-2"
_REPO = pathlib.Path(__file__).resolve().parents[2]
_HANDLER = _REPO / "services/data_processing/lambda/maintenance_alerts_latest/handler.py"
_MAIN_API_MODULE = _REPO / "modules/cms_ui/source/handlers/main_api/maintenance_alerts_read.py"


@pytest.fixture(scope="module", params=[True, False], ids=["with-dms", "without-dms"])
def template(request) -> Template:
    app = cdk.App(context={"dmsEventBusName": "dms-test-events"} if request.param else {})
    return Template.from_stack(StorageStack(app, _ID, env=cdk.Environment(account=_ACCT, region=_REGION)))


def _lid(template: Template, resource_type: str, needle: str) -> str:
    ids = [lid for lid in template.find_resources(resource_type) if needle in lid]
    assert len(ids) == 1, (resource_type, needle, ids)
    return ids[0]


def _updater(template: Template) -> tuple[str, dict]:
    lid = _lid(template, "AWS::Lambda::Function", "MaintenanceAlertsLatestUpdater")
    return lid, template.find_resources("AWS::Lambda::Function")[lid]


def _as_list(x):
    return x if isinstance(x, list) else [x]


def test_summary_name_matches_what_main_api_derives(template: Template) -> None:
    spec = importlib.util.spec_from_file_location("maintenance_alerts_read_for_cdk_test", _MAIN_API_MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    names = {r["Properties"].get("TableName") for r in template.find_resources("AWS::DynamoDB::Table").values()}
    assert f"{_ID}-maintenance-alerts" in names
    assert mod.summary_table_name(f"{_ID}-maintenance-alerts", env={}) == f"{_ID}-maintenance-alerts-latest"
    assert f"{_ID}-maintenance-alerts-latest" in names


@pytest.mark.parametrize("needle,name,key", [
    ("MaintenanceAlertsLatestTable", "maintenance-alerts-latest", "vehicleId"),
    ("MaintenanceAlertsCountedTable", "maintenance-alerts-counted", "alertId"),
])
def test_table_shape(template: Template, needle, name, key) -> None:
    res = template.find_resources("AWS::DynamoDB::Table")[_lid(template, "AWS::DynamoDB::Table", needle)]
    props = res["Properties"]
    assert props["TableName"] == f"{_ID}-{name}"
    assert props["KeySchema"] == [{"AttributeName": key, "KeyType": "HASH"}]
    assert props["AttributeDefinitions"] == [{"AttributeName": key, "AttributeType": "S"}]
    assert props["BillingMode"] == "PAY_PER_REQUEST"
    assert "GlobalSecondaryIndexes" not in props
    assert "StreamSpecification" not in props
    assert props["PointInTimeRecoverySpecification"]["PointInTimeRecoveryEnabled"] is True
    assert res["DeletionPolicy"] == "Retain"


def test_updater_env_matches_what_the_handler_reads(template: Template) -> None:
    _, fn = _updater(template)
    env = fn["Properties"]["Environment"]["Variables"]
    tree = ast.parse(_HANDLER.read_text())
    read = {
        n.args[0].value for n in ast.walk(tree)
        if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "get"
        and getattr(getattr(n.func, "value", None), "attr", "") == "environ"
        and n.args and isinstance(n.args[0], ast.Constant)
    }
    assert {"MAINTENANCE_ALERTS_LATEST_TABLE_NAME", "MAINTENANCE_ALERTS_COUNTED_TABLE_NAME"} <= read
    assert read - {"AWS_REGION"} == set(env)
    assert env["MAINTENANCE_ALERTS_LATEST_TABLE_NAME"] == {
        "Ref": _lid(template, "AWS::DynamoDB::Table", "MaintenanceAlertsLatestTable")}
    assert env["MAINTENANCE_ALERTS_COUNTED_TABLE_NAME"] == {
        "Ref": _lid(template, "AWS::DynamoDB::Table", "MaintenanceAlertsCountedTable")}


def test_updater_reads_the_alerts_stream(template: Template) -> None:
    fn_lid, _ = _updater(template)
    alerts_lid = _lid(template, "AWS::DynamoDB::Table", "MaintenanceEventsTable")
    mappings = [m["Properties"] for m in template.find_resources("AWS::Lambda::EventSourceMapping").values()
                if m["Properties"].get("FunctionName") == {"Ref": fn_lid}]
    assert len(mappings) == 1
    m = mappings[0]
    assert m["EventSourceArn"] == {"Fn::GetAtt": [alerts_lid, "StreamArn"]}
    assert m["StartingPosition"] == "TRIM_HORIZON"
    assert m["FunctionResponseTypes"] == ["ReportBatchItemFailures"]
    assert m.get("MaximumRetryAttempts", -1) == -1
    assert m.get("MaximumRecordAgeInSeconds", -1) == -1
    assert m.get("Enabled", True) is True
    # Every INSERT, MODIFY and REMOVE moves a count; a filter would leave counts wrong.
    assert "FilterCriteria" not in m


def _role_statements(template: Template, fn_lid: str) -> list[dict]:
    fn = template.find_resources("AWS::Lambda::Function")[fn_lid]
    role_ref = fn["Properties"]["Role"]["Fn::GetAtt"][0]
    out = []
    for pol in template.find_resources("AWS::IAM::Policy").values():
        if {"Ref": role_ref} in pol["Properties"].get("Roles", []):
            out.extend(pol["Properties"]["PolicyDocument"]["Statement"])
    role = template.find_resources("AWS::IAM::Role")[role_ref]
    for inline in role["Properties"].get("Policies", []):
        out.extend(inline["PolicyDocument"]["Statement"])
    return out


_STREAM_READ = {"dynamodb:DescribeStream", "dynamodb:GetRecords", "dynamodb:GetShardIterator",
                "dynamodb:ListStreams"}


def test_updater_writes_exactly_its_two_tables(template: Template) -> None:
    fn_lid, _ = _updater(template)
    summary = {"Fn::GetAtt": [_lid(template, "AWS::DynamoDB::Table", "MaintenanceAlertsLatestTable"), "Arn"]}
    counted = {"Fn::GetAtt": [_lid(template, "AWS::DynamoDB::Table", "MaintenanceAlertsCountedTable"), "Arn"]}
    grants = {}
    for s in _role_statements(template, fn_lid):
        actions = set(_as_list(s["Action"]))
        if actions <= _STREAM_READ:
            continue
        assert s["Effect"] == "Allow" and "Condition" not in s, s
        for r in _as_list(s["Resource"]):
            grants.setdefault(str(r), set()).update(actions)
    assert grants == {
        str(summary): {"dynamodb:UpdateItem"},
        str(counted): {"dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"},
    }


def test_stream_read_is_scoped_to_the_alerts_stream(template: Template) -> None:
    fn_lid, _ = _updater(template)
    alerts_lid = _lid(template, "AWS::DynamoDB::Table", "MaintenanceEventsTable")
    seen = False
    for s in _role_statements(template, fn_lid):
        if set(_as_list(s["Action"])) & {"dynamodb:GetRecords", "dynamodb:GetShardIterator", "dynamodb:DescribeStream"}:
            assert _as_list(s["Resource"]) == [{"Fn::GetAtt": [alerts_lid, "StreamArn"]}]
            seen = True
    assert seen


def test_not_shared_through_the_tables_dict() -> None:
    app = cdk.App()
    stack = StorageStack(app, _ID, env=cdk.Environment(account=_ACCT, region=_REGION))
    assert stack.maintenance_alerts_latest_table not in stack.tables.values()
    assert stack.maintenance_alerts_counted_table not in stack.tables.values()
    t = Template.from_stack(stack)
    outputs = str(t.find_outputs("*"))
    for needle in ("MaintenanceAlertsLatestTable", "MaintenanceAlertsCountedTable"):
        assert _lid(t, "AWS::DynamoDB::Table", needle) not in outputs


def test_updater_lag_alarms_to_a_topic_that_delivers(template: Template) -> None:
    fn_lid, _ = _updater(template)
    alarms = [a["Properties"] for a in template.find_resources("AWS::CloudWatch::Alarm").values()
              if a["Properties"].get("AlarmName") == f"{_ID}-maintenance-alerts-latest-updater-lag"]
    assert len(alarms) == 1
    a = alarms[0]
    assert (a["MetricName"], a["Namespace"], a["Statistic"]) == ("IteratorAge", "AWS/Lambda", "Maximum")
    assert a["Dimensions"] == [{"Name": "FunctionName", "Value": {"Ref": fn_lid}}]
    assert a["Threshold"] == 15 * 60 * 1000
    assert (a["Period"], a["EvaluationPeriods"], a["DatapointsToAlarm"]) == (300, 3, 3)
    topic = f"arn:aws:sns:{_REGION}:{_ACCT}:cms-{_STAGE}-simulation-alarms"
    assert a["AlarmActions"] == [topic]
    assert a["OKActions"] == [topic]
