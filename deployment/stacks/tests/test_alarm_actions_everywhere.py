# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Every CloudWatch alarm in the Flink, OTA and OEM1 connector stacks notifies someone (prompt 451).

Issue 2026-12-19-flink-alarms-notify-nobody: eight Flink alarms (six legacy ``-down``, two ``-idle``) and the OEM1
connector's three alarms had no action, so nobody heard them. The test synthesizes each stack, including the OTA
nested stacks and the us-east-1 OTA detection stack, and requires at least one ``AlarmActions`` entry on every
``AWS::CloudWatch::Alarm``. The number of alarms checked per stack is pinned, so a stack that synthesizes no alarms (or
drops some) can't pass by having nothing to check.

Also here: the critical-event engine's downtime alarm, the connector alarms' imported topic, and the OTA Flink apps'
CloudWatch logging (log group, retention, logging option, role scope).

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_alarm_actions_everywhere.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_ACCOUNT = "123456789012"  # AWS documentation placeholder
_REGION = "us-west-2"
_STAGE = "staging"
_CLUSTER_ARN = f"arn:aws:kafka:{_REGION}:{_ACCOUNT}:cluster/cms-staging-msk/abcd-1234"

# Alarms each synthesized template must contain (prompt 451, counted from this synth). A change that adds or removes
# alarms updates the number here; a stack that stops synthesizing its alarms fails instead of passing vacuously.
_EXPECTED_ALARM_COUNTS = {
    "flink": 46,        # the 2026-12-17 synth's 45 (prompt 346 C9b) plus the engine's -down
    "ota": 16,
    "ota-ce": 17,       # + the critical-event forwarder's iterator-age alarm
    "ota-nested": 2,   # OtaSignReconcile
    "ota-global": 0,    # EventBridge rules to the topic, no alarms today; an alarm added later is checked
    "connector": 3,
}


def _assembly_templates(app) -> dict[str, dict]:
    """Every template in the synthesized assembly, top-level and nested, by file name."""
    out = Path(app.synth().directory)
    return {p.name: json.loads(p.read_text()) for p in out.glob("*.template.json")}


def _alarms(template: dict) -> dict[str, dict]:
    return {k: v["Properties"] for k, v in template.get("Resources", {}).items()
            if v["Type"] == "AWS::CloudWatch::Alarm"}


@pytest.fixture(scope="module")
def flink_tpl() -> dict:
    from aws_cdk import App, Environment, Stack
    from aws_cdk import aws_dynamodb as dynamodb
    from aws_cdk import aws_ec2 as ec2
    from aws_cdk.assertions import Template
    from stacks.flink_stack import FlinkStack

    env = Environment(account=_ACCOUNT, region=_REGION)
    app = App()
    net = Stack(app, "cms-staging-msk", env=env)
    vpc = ec2.Vpc(net, "Vpc", max_azs=2)
    sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
    storage = Stack(app, "cms-staging-storage", env=env)
    pk = dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING)
    tables = {k: dynamodb.Table(storage, k, table_name=f"cms-staging-storage-{k}", partition_key=pk)
              for k in ("vehicles", "fleet_enrollment", "maintenance_events", "safety_events", "telemetry", "trips")}
    flink = FlinkStack(app, "cms-staging-flink", storage_tables=tables,
                       msk_stack=SimpleNamespace(vpc=vpc, msk_security_group=sg, redis_endpoint="redis.test:6379"),
                       env=env)
    return Template.from_stack(flink).to_json()


def _ota_templates(critical_events_enabled: bool) -> dict[str, dict]:
    """OtaStack on the MSK path (Flink apps present) with its nested stacks, keyed 'ota' / 'nested:<file>'."""
    from aws_cdk import App, Environment, Stack
    from aws_cdk import aws_ec2 as ec2
    from stacks import ota_stack as ota

    app = App()
    env = Environment(account=_ACCOUNT, region=_REGION)
    net = Stack(app, "net", env=env)
    vpc = ec2.Vpc(net, "Vpc", max_azs=2)
    sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
    ota.OtaStack(app, ota.stack_name(_STAGE), stage=_STAGE, env=env, msk_cluster_arn=_CLUSTER_ARN, vpc=vpc,
                 vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
                 msk_security_group=sg, critical_events_enabled=critical_events_enabled)
    files = _assembly_templates(app)
    top = files.pop(f"{ota.stack_name(_STAGE)}.template.json")
    files.pop("net.template.json")
    nested = {f"nested:{k}": v for k, v in files.items() if k.endswith(".nested.template.json")}
    assert nested, sorted(files)
    return {"ota": top, **nested}


@pytest.fixture(scope="module")
def ota_templates() -> dict[str, dict]:
    """Staging's shape: the critical-event forwarder off (``OTA_CRITICAL_EVENTS`` default)."""
    return _ota_templates(False)


@pytest.fixture(scope="module")
def ota_templates_ce() -> dict[str, dict]:
    """``OTA_CRITICAL_EVENTS=true``: adds the forwarder and its iterator-age alarm."""
    return _ota_templates(True)


@pytest.fixture(scope="module")
def ota_global_tpl() -> dict:
    from aws_cdk import App, Environment
    from aws_cdk.assertions import Template
    from stacks import ota_detection
    from stacks import ota_stack as ota

    app = App()
    stack = ota_detection.OtaGlobalDetectionStack(
        app, ota_detection.global_detection_stack_name(_STAGE), stage=_STAGE,
        api_role_name=ota.api_role_name(_STAGE, _REGION),
        env=Environment(account=_ACCOUNT, region=ota_detection.GLOBAL_REGION))
    return Template.from_stack(stack).to_json()


@pytest.fixture(scope="module")
def connector_tpl() -> dict:
    from aws_cdk import App, Environment
    from stacks.connector_stack import ConnectorStack

    saved = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "CONNECTOR_NAME", "CONNECTOR_TYPE")}
    os.environ.update(DEPLOYMENT_STAGE=_STAGE, CONNECTOR_NAME="oem1-feed", CONNECTOR_TYPE="grpc_streaming")
    try:
        app = App()
        ConnectorStack(app, "ConnectorStack", env=Environment(account=_ACCOUNT, region=_REGION))
        raw = app.synth().get_stack_by_name("ConnectorStack").template
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return json.loads(json.dumps(raw))


def _silent(template: dict) -> list[str]:
    """Alarms that notify nobody (no action, or actions disabled), by alarm name (logical ID if not a literal)."""
    return sorted(str(p.get("AlarmName", k)) for k, p in _alarms(template).items()
                  if not p.get("AlarmActions") or p.get("ActionsEnabled", True) is False)


# ── Every alarm has an action ────────────────────────────────────────────────────────────────────

def test_every_flink_alarm_has_an_action(flink_tpl):
    assert len(_alarms(flink_tpl)) == _EXPECTED_ALARM_COUNTS["flink"]
    assert _silent(flink_tpl) == []


def test_every_ota_alarm_has_an_action(ota_templates):
    top = ota_templates["ota"]
    nested_alarms = sum(len(_alarms(t)) for k, t in ota_templates.items() if k.startswith("nested:"))
    assert len(_alarms(top)) == _EXPECTED_ALARM_COUNTS["ota"]
    assert nested_alarms == _EXPECTED_ALARM_COUNTS["ota-nested"]
    for key, tpl in ota_templates.items():
        assert _silent(tpl) == [], key


def test_every_ota_alarm_has_an_action_with_critical_events_on(ota_templates_ce):
    assert len(_alarms(ota_templates_ce["ota"])) == _EXPECTED_ALARM_COUNTS["ota-ce"]
    for key, tpl in ota_templates_ce.items():
        assert _silent(tpl) == [], key


def test_every_ota_global_alarm_has_an_action(ota_global_tpl):
    assert len(_alarms(ota_global_tpl)) == _EXPECTED_ALARM_COUNTS["ota-global"]
    assert _silent(ota_global_tpl) == []


def test_every_connector_alarm_has_an_action(connector_tpl):
    assert len(_alarms(connector_tpl)) == _EXPECTED_ALARM_COUNTS["connector"]
    assert _silent(connector_tpl) == []


# ── The actions go where they should ─────────────────────────────────────────────────────────────

def _flink_topic_id(flink_tpl) -> str:
    ids = [k for k, v in flink_tpl["Resources"].items() if v["Type"] == "AWS::SNS::Topic"
           and v["Properties"].get("TopicName") == f"cms-{_STAGE}-flink-alarms"]
    assert len(ids) == 1, ids
    return ids[0]


def test_the_eight_legacy_flink_alarms_notify_the_flink_topic(flink_tpl):
    """The alarms prompt 346 C9b found silent, by name, each with exactly the Flink topic."""
    topic = _flink_topic_id(flink_tpl)
    by_name = {p["AlarmName"]: p for p in _alarms(flink_tpl).values()}
    legacy = [f"cms-{_STAGE}-flink-{app}-down" for app in (
        "fw-telemetry-processor", "trip-processor", "safety-processor", "simulator-preprocessor",
        "event-driven-telemetry-processor", "maintenance-processor")]
    legacy += [f"cms-{_STAGE}-flink-{app}-idle" for app in ("fw-telemetry-processor", "trip-processor")]
    for name in legacy:
        assert by_name[name]["AlarmActions"] == [{"Ref": topic}], name


def test_the_critical_event_engine_has_a_downtime_alarm_that_fires_when_stopped(flink_tpl):
    """A stopped app publishes no metrics, so the engine's alarm treats missing data as breaching (spec Decision 2)."""
    topic = _flink_topic_id(flink_tpl)
    app = f"cms-{_STAGE}-flink-critical-event-engine"
    p = {a["AlarmName"]: a for a in _alarms(flink_tpl).values()}[f"{app}-down"]
    assert p["Namespace"] == "AWS/KinesisAnalytics" and p["MetricName"] == "downtime"
    assert p["Dimensions"] == [{"Name": "Application", "Value": app}]
    assert p["Statistic"] == "Maximum" and p["Period"] == 60
    assert p["Threshold"] == 0 and p["ComparisonOperator"] == "GreaterThanThreshold"
    assert p["EvaluationPeriods"] == 5 and p["DatapointsToAlarm"] == 5
    assert p["TreatMissingData"] == "breaching"
    assert p["AlarmActions"] == [{"Ref": topic}]
    # The app it watches is the one FlinkStack creates.
    apps = [v["Properties"]["ApplicationName"] for v in flink_tpl["Resources"].values()
            if v["Type"] == "AWS::KinesisAnalyticsV2::Application"]
    assert app in apps


def test_the_flink_stack_exports_its_alarm_topic(flink_tpl):
    from stacks.flink_stack import flink_alarms_topic_export
    topic = _flink_topic_id(flink_tpl)
    exports = {o["Export"]["Name"]: o["Value"] for o in flink_tpl["Outputs"].values() if "Export" in o}
    assert exports[flink_alarms_topic_export(_STAGE)] == {"Ref": topic}
    assert flink_alarms_topic_export(_STAGE) == "cms-staging-flink-alarms-topic-arn"


def test_the_connector_alarms_notify_the_imported_flink_topic(connector_tpl):
    for p in _alarms(connector_tpl).values():
        assert p["AlarmActions"] == [{"Fn::ImportValue": "cms-staging-flink-alarms-topic-arn"}], p["AlarmName"]


# ── OTA Flink apps log to CloudWatch ─────────────────────────────────────────────────────────────

def _ota_apps():
    from stacks import ota_detection
    from stacks import ota_stack as ota
    return {ota_detection.ota_sync_app_name(_STAGE): ota.sync_role_name(_STAGE, _REGION),
            ota.status_app_name(_STAGE): ota.status_role_name(_STAGE, _REGION)}


def _by_type(tpl: dict, kind: str) -> dict[str, dict]:
    return {k: v for k, v in tpl["Resources"].items() if v["Type"] == kind}


def test_each_ota_flink_app_has_a_logging_option_on_its_own_group(ota_templates):
    tpl = ota_templates["ota"]
    apps = {v["Properties"]["ApplicationName"]: k
            for k, v in _by_type(tpl, "AWS::KinesisAnalyticsV2::Application").items()}
    groups = {v["Properties"]["LogGroupName"]: (k, v)
              for k, v in _by_type(tpl, "AWS::Logs::LogGroup").items()}
    options = list(_by_type(tpl, "AWS::KinesisAnalyticsV2::ApplicationCloudWatchLoggingOption").values())
    streams = _by_type(tpl, "AWS::Logs::LogStream")
    assert sorted(apps) == sorted(_ota_apps())
    assert len(options) == 2
    for name, app_id in apps.items():
        group_name = f"/aws/kinesis-analytics/{name}"
        group_id, group = groups[group_name]
        assert group["Properties"]["RetentionInDays"] == 30
        assert group["DeletionPolicy"] == "Delete"
        [stream_id] = [k for k, s in streams.items()
                       if s["Properties"]["LogGroupName"] == {"Ref": group_id}]
        assert streams[stream_id]["Properties"]["LogStreamName"] == "kinesis-analytics-log-stream"
        [opt] = [o for o in options if o["Properties"]["ApplicationName"] == {"Ref": app_id}]
        arn = json.dumps(opt["Properties"]["CloudWatchLoggingOption"]["LogStreamARN"])
        assert f":log-group:{group_name}:log-stream:kinesis-analytics-log-stream" in arn, arn
        assert stream_id in opt["DependsOn"], opt["DependsOn"]
        # ...and on the role's policy, so the log grant exists before the app starts writing.
        role_id = {v["Properties"].get("RoleName"): k
                   for k, v in _by_type(tpl, "AWS::IAM::Role").items()}[_ota_apps()[name]]
        policy_ids = [k for k, v in _by_type(tpl, "AWS::IAM::Policy").items()
                      if {"Ref": role_id} in v["Properties"]["Roles"]]
        assert policy_ids and all(pid in opt["DependsOn"] for pid in policy_ids), (policy_ids, opt["DependsOn"])


def test_each_ota_role_writes_only_its_own_app_log_group(ota_templates):
    """Exactly PutLogEvents / DescribeLogStreams / DescribeLogGroups, on that app's group ARN; no Create, no other
    group, and the other OTA role gets nothing on it."""
    tpl = ota_templates["ota"]
    roles = {v["Properties"].get("RoleName"): k for k, v in _by_type(tpl, "AWS::IAM::Role").items()}
    groups = {v["Properties"]["LogGroupName"]: k for k, v in _by_type(tpl, "AWS::Logs::LogGroup").items()}
    policies = list(_by_type(tpl, "AWS::IAM::Policy").values())
    for app, role_name in _ota_apps().items():
        role_id = roles[role_name]
        stmts = [s for p in policies if {"Ref": role_id} in p["Properties"]["Roles"]
                 for s in p["Properties"]["PolicyDocument"]["Statement"]]
        log_stmts = [s for s in stmts if any(str(a).startswith("logs:")
                                             for a in (s["Action"] if isinstance(s["Action"], list) else [s["Action"]]))]
        assert len(log_stmts) == 1, log_stmts
        s = log_stmts[0]
        assert s["Effect"] == "Allow"
        assert sorted(s["Action"]) == ["logs:DescribeLogGroups", "logs:DescribeLogStreams", "logs:PutLogEvents"]
        assert s["Resource"] == {"Fn::GetAtt": [groups[f"/aws/kinesis-analytics/{app}"], "Arn"]}
