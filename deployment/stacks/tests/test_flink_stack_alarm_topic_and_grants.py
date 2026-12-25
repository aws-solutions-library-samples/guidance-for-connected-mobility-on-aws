"""Synth tests for FlinkStack's alarm delivery and the retired action-queue grant.

CMS issues:
- 2026-10-04-cms-flink-alarm-topic-cannot-deliver: the alarm topic used alias/aws/sns, which
  CloudWatch cannot use, so no Flink alarm ever reached a subscriber; and each
  `*-failed-checkpoints` alarm compared a running total with 0, so it latched in ALARM.
- 2026-10-05-flink-vfo-action-queue-writer-removed: the Flink role imported and wrote the retired
  VFO action-queue table. The storage stack no longer defines it (test_storage_stack.py
  TestVfoActionQueueRetired); the test below keeps the Flink stack from naming it again.
"""
import json
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from aws_cdk import App, Environment, Stack  # noqa: E402
from aws_cdk import aws_dynamodb as dynamodb  # noqa: E402
from aws_cdk import aws_ec2 as ec2  # noqa: E402
from aws_cdk.assertions import Template  # noqa: E402

from stacks.flink_stack import FlinkStack  # noqa: E402

ENV = Environment(account="123456789012", region="us-west-2")


@pytest.fixture(scope="module")
def synth():
    app = App()
    net = Stack(app, "cms-test-msk", env=ENV)
    vpc = ec2.Vpc(net, "Vpc", max_azs=2)
    sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
    storage = Stack(app, "cms-test-storage", env=ENV)
    pk = dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING)
    tables = {
        k: dynamodb.Table(storage, k, table_name=f"cms-test-storage-{k}", partition_key=pk)
        for k in ("vehicles", "fleet_enrollment", "maintenance_events", "safety_events", "telemetry", "trips")
    }
    flink = FlinkStack(app, "cms-test-flink", storage_tables=tables,
                       msk_stack=SimpleNamespace(vpc=vpc, msk_security_group=sg, redis_endpoint="redis.test:6379"),
                       env=ENV)
    return Template.from_stack(flink), Template.from_stack(storage)


def _resources(template, kind):
    return template.find_resources(kind)


# ── Alarm topic: a key CloudWatch can use ────────────────────────────────────────────

def test_alarm_topic_uses_a_customer_managed_key_cloudwatch_may_use(synth):
    flink, _ = synth
    topics = [t for t in _resources(flink, "AWS::SNS::Topic").values()
              if t["Properties"].get("TopicName") == "cms-staging-flink-alarms"
              or str(t["Properties"].get("TopicName", "")).endswith("-flink-alarms")]
    assert len(topics) == 1, topics
    key_ref = topics[0]["Properties"]["KmsMasterKeyId"]
    assert "alias/aws/sns" not in json.dumps(key_ref), "AWS-managed SNS key: CloudWatch cannot publish"
    assert isinstance(key_ref, dict) and "Fn::GetAtt" in key_ref, key_ref
    key_id = key_ref["Fn::GetAtt"][0]
    key = _resources(flink, "AWS::KMS::Key")[key_id]["Properties"]
    assert key["EnableKeyRotation"] is True
    grants = [s for s in key["KeyPolicy"]["Statement"]
              if s.get("Principal", {}).get("Service") == "cloudwatch.amazonaws.com"]
    assert len(grants) == 1, key["KeyPolicy"]["Statement"]
    g = grants[0]
    assert g["Effect"] == "Allow"
    assert sorted(g["Action"]) == ["kms:Decrypt", "kms:GenerateDataKey*"]
    assert g["Condition"] == {"StringEquals": {"aws:SourceAccount": "123456789012"}}


def test_every_flink_alarm_action_targets_that_topic(synth):
    flink, _ = synth
    topic_ids = [k for k, t in _resources(flink, "AWS::SNS::Topic").items()
                 if str(t["Properties"].get("TopicName", "")).endswith("-flink-alarms")]
    assert len(topic_ids) == 1
    with_actions = [a for a in _resources(flink, "AWS::CloudWatch::Alarm").values()
                    if a["Properties"].get("AlarmActions")]
    assert len(with_actions) >= 32, len(with_actions)  # 6 apps x 5 + unmatched-topic + unknown-campaign
    for a in with_actions:
        assert a["Properties"]["AlarmActions"] == [{"Ref": topic_ids[0]}], a["Properties"]["AlarmName"]


# ── Unknown campaigns: alarm on an increase of the dropped-frame counter ─────────────

def test_unknown_campaign_alarm_fires_on_an_increase_and_notifies_the_topic(synth):
    """Issue 2026-11-08-flink-unknown-campaign-drops-silent: TelemetryDataProcessor counts frames
    of campaigns no processor reads; the alarm must read that counter on the telemetry app, fire
    on any increase, and reach the Flink alarms topic."""
    flink, _ = synth
    alarms = {a["Properties"]["AlarmName"]: a["Properties"]
              for a in _resources(flink, "AWS::CloudWatch::Alarm").values()}
    p = alarms["cms-test-flink-telemetry-enhanced-final-unknown-campaign-dropped"]
    assert "MetricName" not in p, "a raw-metric alarm on a running total latches in ALARM"
    exprs = [m for m in p["Metrics"] if "Expression" in m]
    stats = [m for m in p["Metrics"] if "MetricStat" in m]
    assert len(exprs) == 1 and len(stats) == 1
    m = stats[0]["Id"]
    assert exprs[0]["Expression"] == f"IF(DIFF({m}) < 0, {m}, DIFF({m}))"
    assert exprs[0]["ReturnData"] is True and stats[0].get("ReturnData") is False
    ms = stats[0]["MetricStat"]
    assert ms["Metric"]["Namespace"] == "AWS/KinesisAnalytics"
    assert ms["Metric"]["MetricName"] == "UnknownCampaignFramesDropped"
    assert ms["Metric"]["Dimensions"] == [
        {"Name": "Application", "Value": "cms-test-flink-telemetry-enhanced-final"}]
    assert ms["Stat"] == "Maximum" and ms["Period"] == 300
    assert p["Threshold"] == 0 and p["ComparisonOperator"] == "GreaterThanThreshold"
    assert p["EvaluationPeriods"] == 2 and p["DatapointsToAlarm"] == 1
    assert p["TreatMissingData"] == "notBreaching"
    topic_ids = [k for k, t in _resources(flink, "AWS::SNS::Topic").items()
                 if str(t["Properties"].get("TopicName", "")).endswith("-flink-alarms")]
    assert p["AlarmActions"] == [{"Ref": topic_ids[0]}]


def test_the_telemetry_app_publishes_custom_metrics_at_application_level(synth):
    """The alarm names only the Application dimension, which a kinesisanalytics counter carries
    only at MetricsLevel APPLICATION; at OPERATOR or TASK the metric gains dimensions and the alarm
    would never see a datapoint (review cycle 1 W5, mutant R1)."""
    flink, _ = synth
    apps = [a["Properties"] for a in _resources(flink, "AWS::KinesisAnalyticsV2::Application").values()
            if a["Properties"].get("ApplicationName") == "cms-test-flink-telemetry-enhanced-final"]
    assert len(apps) == 1, apps
    mon = apps[0]["ApplicationConfiguration"]["FlinkApplicationConfiguration"]["MonitoringConfiguration"]
    assert mon["ConfigurationType"] == "CUSTOM"
    assert mon["MetricsLevel"] == "APPLICATION"


def test_the_alarm_reads_the_metric_name_the_java_counter_registers():
    java = os.path.abspath(os.path.join(
        os.path.dirname(__file__), "..", "..", "..", "modules", "flink", "src", "main", "java",
        "com", "cms", "telemetry", "TelemetryDataProcessor.java"))
    src = open(java, encoding="utf-8").read()
    assert 'static final String UNKNOWN_CAMPAIGN_METRIC = "UnknownCampaignFramesDropped";' in src
    assert 'root.addGroup("kinesisanalytics").counter(UNKNOWN_CAMPAIGN_METRIC)' in src


# ── D5 unmatched topic: alarm on an increase of the running total ─────────────────────

def test_unmatched_topic_alarm_fires_on_an_increase_and_clears(synth):
    """Issue 2026-09-14-d5-unmatched-topic-alarm-does-not-self-clear: the alarm was RATE() over the
    5-minute Sum of a running total that Managed Flink republishes, so it latched in ALARM after one
    unmatched record. It must read the increase of the 5-minute Maximum (0 when nothing new
    arrives), like the unknown-campaign and failed-checkpoints alarms."""
    flink, _ = synth
    alarms = {a["Properties"]["AlarmName"]: a["Properties"]
              for a in _resources(flink, "AWS::CloudWatch::Alarm").values()}
    p = alarms["cms-test-flink-oem-telemetry-processor-unmatched-topic"]
    assert "MetricName" not in p, "a raw-metric alarm on a running total latches in ALARM"
    exprs = [m for m in p["Metrics"] if "Expression" in m]
    stats = [m for m in p["Metrics"] if "MetricStat" in m]
    assert len(exprs) == 1 and len(stats) == 1
    m = stats[0]["Id"]
    assert exprs[0]["Expression"] == f"IF(DIFF({m}) < 0, {m}, DIFF({m}))"
    assert exprs[0]["ReturnData"] is True and stats[0].get("ReturnData") is False
    ms = stats[0]["MetricStat"]
    assert ms["Metric"]["Namespace"] == "AWS/KinesisAnalytics"
    assert ms["Metric"]["MetricName"] == "UnmatchedTopicRecordsTotal"
    assert ms["Metric"]["Dimensions"] == [
        {"Name": "Application", "Value": "cms-test-flink-oem-telemetry-processor"}]
    assert ms["Stat"] == "Maximum" and ms["Period"] == 300
    assert p["Threshold"] == 0 and p["ComparisonOperator"] == "GreaterThanThreshold"
    # DIFF needs the previous datapoint inside the evaluated range.
    assert p["EvaluationPeriods"] == 2 and p["DatapointsToAlarm"] == 1
    assert p["TreatMissingData"] == "notBreaching"
    topic_ids = [k for k, t in _resources(flink, "AWS::SNS::Topic").items()
                 if str(t["Properties"].get("TopicName", "")).endswith("-flink-alarms")]
    assert p["AlarmActions"] == [{"Ref": topic_ids[0]}]


def test_the_unmatched_topic_alarm_reads_the_counter_the_java_registers():
    java = os.path.abspath(os.path.join(
        os.path.dirname(__file__), "..", "..", "..", "modules", "flink", "src", "main", "java",
        "com", "cms", "telemetry", "OEMTelemetryProcessor.java"))
    src = open(java, encoding="utf-8").read()
    assert '.addGroup("kinesisanalytics")' in src
    assert '.counter("UnmatchedTopicRecordsTotal")' in src


# ── Failed checkpoints: alarm on an increase, not on the running total ───────────────

def _checkpoint_alarms(flink):
    return [a["Properties"] for a in _resources(flink, "AWS::CloudWatch::Alarm").values()
            if str(a["Properties"].get("AlarmName", "")).endswith("-failed-checkpoints")]


def test_six_failed_checkpoint_alarms(synth):
    assert len(_checkpoint_alarms(synth[0])) == 6


@pytest.mark.parametrize("i", range(6))
def test_failed_checkpoint_alarm_fires_on_an_increase(synth, i):
    p = _checkpoint_alarms(synth[0])[i]
    assert "MetricName" not in p, "a raw-metric alarm on a running total latches in ALARM"
    exprs = [m for m in p["Metrics"] if "Expression" in m]
    stats = [m for m in p["Metrics"] if "MetricStat" in m]
    assert len(exprs) == 1 and len(stats) == 1
    assert exprs[0]["ReturnData"] is True
    m = stats[0]["Id"]
    # The increase since the previous period; after a restart (negative step) the new total.
    assert exprs[0]["Expression"] == f"IF(DIFF({m}) < 0, {m}, DIFF({m}))"
    ms = stats[0]["MetricStat"]
    assert ms["Metric"]["MetricName"] == "numberOfFailedCheckpoints"
    assert ms["Stat"] == "Maximum" and ms["Period"] == 300
    assert stats[0].get("ReturnData") is False
    assert p["Threshold"] == 0 and p["ComparisonOperator"] == "GreaterThanThreshold"
    # DIFF needs the previous datapoint inside the evaluated range.
    assert p["EvaluationPeriods"] == 2 and p["DatapointsToAlarm"] == 1
    assert p["TreatMissingData"] == "notBreaching"


# ── Retired VFO action queue: no grant, no import ────────────────────────────────────

def test_flink_role_neither_grants_nor_imports_the_action_queue(synth):
    flink, _ = synth
    body = json.dumps(flink.to_json())
    assert "vfo-action-queue" not in body, "the Flink stack still names the action-queue table"
    imports = [json.dumps(v).lower() for v in _walk_imports(flink.to_json())]
    assert not [i for i in imports if "vfoactionqueue" in i or "vfo_action_queue" in i], imports


def test_other_storage_tables_are_still_granted(synth):
    """Control: the loop still grants the remaining tables (an empty loop would pass the test above)."""
    flink, _ = synth
    # A grant imports the table's ARN (Fn::GetAtt ... Arn); a table-name env var imports a Ref.
    arn_imports = [json.dumps(v).lower() for v in _walk_imports(flink.to_json())]
    arn_imports = [i for i in arn_imports if "fngetatt" in i and "arn" in i]
    for k in ("vehicles", "fleetenrollment", "trips"):
        assert any(k in i for i in arn_imports), f"{k} table ARN no longer granted to the Flink role"


def _walk_imports(node):
    if isinstance(node, dict):
        if "Fn::ImportValue" in node:
            yield node["Fn::ImportValue"]
        for v in node.values():
            yield from _walk_imports(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_imports(v)


# ── Legacy fwe-config/ manifest upload removed (spec 2026-12-07-retire-cms-fleet-model D4) ──

def test_no_bucket_deployment_writes_fwe_config(synth):
    """The committed DecoderManifest.bin and its BucketDeployment are gone; the only
    BucketDeployment left in the flink stack uploads the JAR under jars/."""
    flink, _ = synth
    deployments = _resources(flink, "Custom::CDKBucketDeployment")
    prefixes = [d["Properties"].get("DestinationBucketKeyPrefix") for d in deployments.values()]
    assert prefixes == ["jars/"], prefixes
    assert "fwe-config" not in json.dumps(deployments)
# ── Flink role VPC access: inline ec2 actions, no AmazonVPCFullAccess ─────────────────

_FLINK_VPC_EC2_ACTIONS = [
    "ec2:CreateNetworkInterface",
    "ec2:DeleteNetworkInterface",
    "ec2:DescribeNetworkInterfaces",
    "ec2:DescribeVpcs",
    "ec2:DescribeSubnets",
    "ec2:DescribeSecurityGroups",
    "ec2:DescribeDhcpOptions",
    "ec2:CreateNetworkInterfacePermission",
    "ec2:AttachNetworkInterface",
    "ec2:DetachNetworkInterface",
]


def _flink_role_logical_id(flink):
    roles = [k for k in flink.find_resources("AWS::IAM::Role") if k.startswith("FlinkExecutionRole")]
    assert len(roles) == 1, roles
    return roles[0]


def test_flink_role_does_not_carry_amazon_vpc_full_access(synth):
    flink, _ = synth
    role = flink.find_resources("AWS::IAM::Role")[_flink_role_logical_id(flink)]
    arns = json.dumps(role["Properties"].get("ManagedPolicyArns", []))
    assert "AmazonVPCFullAccess" not in arns, arns
    # Control: the role still has its one managed policy (AmazonKinesisAnalyticsFullAccess left with
    # issue 2026-12-14-flink-role-kinesisanalytics-full-access).
    assert "AmazonKinesisAnalyticsFullAccess" not in arns, arns
    assert "CloudWatchAgentServerPolicy" in arns, arns


def test_flink_role_inline_policy_grants_each_vpc_ec2_action(synth):
    flink, _ = synth
    role_id = _flink_role_logical_id(flink)
    granted = set()
    for pol in flink.find_resources("AWS::IAM::Policy").values():
        if {"Ref": role_id} not in pol["Properties"].get("Roles", []):
            continue
        for st in pol["Properties"]["PolicyDocument"]["Statement"]:
            if st.get("Effect") != "Allow":
                continue
            acts = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
            granted.update(a for a in acts if a.startswith("ec2:"))
    missing = [a for a in _FLINK_VPC_EC2_ACTIONS if a not in granted]
    assert not missing, f"Flink role no longer grants {missing}"
