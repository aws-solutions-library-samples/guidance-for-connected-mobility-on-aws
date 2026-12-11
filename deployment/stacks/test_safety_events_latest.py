"""Guards for the safety-events latest-event table and its stream updater.

issues/2026-10-01-safety-alerts-operator-scan (section "Fleet scale")

The scoped safety-alerts read (main_api) skips vehicles whose latest-event row says
they cannot reach the page, so a missed or mis-wired update hides events. Pinned:

  * The table name is the one main_api derives from SAFETY_EVENTS_TABLE_NAME (main_api
    has no env var for it; a `cms-{stage}-ui` deploy would be needed to add one).
  * The updater reads the safety-events stream from TRIM_HORIZON, retries until a
    record expires, and reports per-record failures.
  * Its only write is UpdateItem on that one table.
  * It exists whether or not DMS is configured (the DMS consumers are gated; this is not).

Run with:
  cd deployment && .venv/bin/python -m pytest stacks/test_safety_events_latest.py -v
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
_HANDLER = _REPO / "services/data_processing/lambda/safety_events_latest/handler.py"
_MAIN_API_MODULE = _REPO / "modules/cms_ui/source/handlers/main_api/safety_alerts_scoped.py"


def _synth(with_bus: bool) -> Template:
    app = cdk.App(context={"dmsEventBusName": "dms-test-events"} if with_bus else {})
    stack = StorageStack(app, _ID, env=cdk.Environment(account=_ACCT, region=_REGION))
    return Template.from_stack(stack)


@pytest.fixture(scope="module", params=[True, False], ids=["with-dms", "without-dms"])
def template(request) -> Template:
    return _synth(request.param)


def _logical_id(template: Template, resource_type: str, needle: str) -> str:
    ids = [lid for lid in template.find_resources(resource_type) if needle in lid]
    assert len(ids) == 1, (resource_type, needle, ids)
    return ids[0]


def _updater(template: Template) -> tuple[str, dict]:
    lid = _logical_id(template, "AWS::Lambda::Function", "SafetyEventLatestUpdater")
    return lid, template.find_resources("AWS::Lambda::Function")[lid]


def test_table_name_matches_what_main_api_derives(template: Template) -> None:
    spec = importlib.util.spec_from_file_location("safety_alerts_scoped_for_cdk_test", _MAIN_API_MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    events = template.find_resources("AWS::DynamoDB::Table")
    names = {r["Properties"].get("TableName") for r in events.values()}
    assert f"{_ID}-safety-events" in names
    assert mod.latest_table_name(f"{_ID}-safety-events", env={}) in names


def test_table_shape(template: Template) -> None:
    lid = _logical_id(template, "AWS::DynamoDB::Table", "SafetyEventsLatestTable")
    res = template.find_resources("AWS::DynamoDB::Table")[lid]
    props = res["Properties"]
    assert props["TableName"] == f"{_ID}-safety-events-latest"
    assert props["KeySchema"] == [{"AttributeName": "vehicleId", "KeyType": "HASH"}]
    assert props["AttributeDefinitions"] == [{"AttributeName": "vehicleId", "AttributeType": "S"}]
    assert props["BillingMode"] == "PAY_PER_REQUEST"
    assert "GlobalSecondaryIndexes" not in props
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
    assert "SAFETY_EVENTS_LATEST_TABLE_NAME" in read
    assert read - {"AWS_REGION"} <= set(env)
    table_lid = _logical_id(template, "AWS::DynamoDB::Table", "SafetyEventsLatestTable")
    assert env["SAFETY_EVENTS_LATEST_TABLE_NAME"] == {"Ref": table_lid}


def test_updater_reads_the_safety_events_stream(template: Template) -> None:
    fn_lid, _ = _updater(template)
    events_lid = _logical_id(template, "AWS::DynamoDB::Table", "SafetyEventsTable")
    mappings = [
        m["Properties"] for m in template.find_resources("AWS::Lambda::EventSourceMapping").values()
        if m["Properties"].get("FunctionName") == {"Ref": fn_lid}
    ]
    assert len(mappings) == 1
    m = mappings[0]
    assert m["EventSourceArn"] == {"Fn::GetAtt": [events_lid, "StreamArn"]}
    assert m["StartingPosition"] == "TRIM_HORIZON"
    assert m["FunctionResponseTypes"] == ["ReportBatchItemFailures"]
    assert m.get("MaximumRetryAttempts", -1) == -1
    assert m.get("MaximumRecordAgeInSeconds", -1) == -1
    assert m.get("Enabled", True) is True
    # Review cycle 1 W2: an event filter (say INSERT only) would drop the MODIFYs
    # that move events between vehicles (re-VIN) or into the index.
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


def _as_list(x):
    return x if isinstance(x, list) else [x]


def test_updater_writes_only_updateitem_on_the_latest_table(template: Template) -> None:
    fn_lid, _ = _updater(template)
    table_lid = _logical_id(template, "AWS::DynamoDB::Table", "SafetyEventsLatestTable")
    stmts = _role_statements(template, fn_lid)
    read_only = {"dynamodb:DescribeStream", "dynamodb:GetRecords", "dynamodb:GetShardIterator",
                 "dynamodb:ListStreams"}
    writes = []
    for s in stmts:
        actions = set(_as_list(s["Action"]))
        if actions <= read_only:
            continue
        writes.append(s)
    assert len(writes) == 1, writes
    w = writes[0]
    assert w["Effect"] == "Allow"
    assert set(_as_list(w["Action"])) == {"dynamodb:UpdateItem"}
    assert _as_list(w["Resource"]) == [{"Fn::GetAtt": [table_lid, "Arn"]}]
    assert "Condition" not in w


def test_stream_read_is_scoped_to_the_safety_events_stream(template: Template) -> None:
    fn_lid, _ = _updater(template)
    events_lid = _logical_id(template, "AWS::DynamoDB::Table", "SafetyEventsTable")
    for s in _role_statements(template, fn_lid):
        actions = set(_as_list(s["Action"]))
        if actions & {"dynamodb:GetRecords", "dynamodb:GetShardIterator", "dynamodb:DescribeStream"}:
            assert _as_list(s["Resource"]) == [{"Fn::GetAtt": [events_lid, "StreamArn"]}]



def test_not_shared_through_the_tables_dict() -> None:
    # flink_stack.py grants read/write on every `tables` entry and the storage stack
    # exports every entry; neither should reach this table.
    app = cdk.App()
    stack = StorageStack(app, _ID, env=cdk.Environment(account=_ACCT, region=_REGION))
    assert stack.safety_events_latest_table not in stack.tables.values()
    outputs = Template.from_stack(stack).find_outputs("*")
    table_lid = _logical_id(Template.from_stack(stack), "AWS::DynamoDB::Table", "SafetyEventsLatestTable")
    assert table_lid not in str(outputs)



def test_updater_lag_alarms_to_a_topic_that_delivers(template: Template) -> None:
    # Review cycle 1 W4: a stuck updater makes the read skip new events silently.
    fn_lid, _ = _updater(template)
    alarms = [a["Properties"] for a in template.find_resources("AWS::CloudWatch::Alarm").values()
              if a["Properties"].get("AlarmName") == f"{_ID}-safety-events-latest-updater-lag"]
    assert len(alarms) == 1
    a = alarms[0]
    assert (a["MetricName"], a["Namespace"], a["Statistic"]) == ("IteratorAge", "AWS/Lambda", "Maximum")
    assert a["Dimensions"] == [{"Name": "FunctionName", "Value": {"Ref": fn_lid}}]
    assert a["Threshold"] == 15 * 60 * 1000
    assert a["ComparisonOperator"] == "GreaterThanThreshold"
    assert (a["Period"], a["EvaluationPeriods"], a["DatapointsToAlarm"]) == (300, 3, 3)
    assert a["TreatMissingData"] == "notBreaching"
    topic = f"arn:aws:sns:{_REGION}:{_ACCT}:cms-{_STAGE}-simulation-alarms"
    assert a["AlarmActions"] == [topic]
    assert a["OKActions"] == [topic]


def test_alarm_topic_name_matches_the_simulation_stack() -> None:
    # The alarm names the topic by string; the simulation stack creates it.
    src = (_REPO / "deployment/stacks/simulation_stack.py").read_text()
    assert 'topic_name=f"{prefix}-simulation-alarms"' in src


@pytest.mark.parametrize("stack_id", ["storage-without-prefix", "cms-storage", "cms--storage"])
def test_unexpected_stack_id_fails_synth(stack_id) -> None:
    with pytest.raises(ValueError, match="is not cms-<stage>-storage"):
        StorageStack(cdk.App(), stack_id, env=cdk.Environment(account=_ACCT, region=_REGION))


def test_marker_constant_matches_the_backfill() -> None:
    mods = []
    for name, path in (("safety_alerts_scoped_marker", _MAIN_API_MODULE),
                       ("backfill_marker", _REPO / "deployment/scripts/backfill_safety_events_latest.py")):
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mods.append(mod)
    assert mods[0].LATEST_MARKER == mods[1].LATEST_MARKER == "#backfill"
