"""Synth tests for T3.3: critical-event-engine Flink app, its IAM role, and alarms.

MUSTs (each with a mutation):
1. App properties: PROCESSOR_TYPE CriticalEventEngine, parallelism=1, autoscaling=off,
   SnapshotsEnabled=true, checkpointing on, topic/group/table properties, same JAR + VPC.
2. Engine role: exact name, no managed policies, exact DynamoDB action sets per table ARN,
   MSK scoped to one topic / one group, logs on own log group, s3:GetObject on JAR only.
   Shared flink_role gains nothing for the critical-events tables.
3. Alarms on the existing Flink alarms topic.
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
_STAGE = "test"


@pytest.fixture(scope="module")
def synth():
    app = App()
    net = Stack(app, "cms-test-msk", env=ENV)
    vpc = ec2.Vpc(net, "Vpc", max_azs=2)
    sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
    storage = Stack(app, "cms-test-storage", env=ENV)
    pk = dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING)
    tables = {
        k: dynamodb.Table(storage, k, table_name=f"cms-{_STAGE}-storage-{k}", partition_key=pk)
        for k in ("vehicles", "fleet_enrollment", "maintenance_events",
                  "safety_events", "telemetry", "trips")
    }
    flink = FlinkStack(
        app, f"cms-{_STAGE}-flink",
        storage_tables=tables,
        msk_stack=SimpleNamespace(vpc=vpc, msk_security_group=sg,
                                  redis_endpoint="redis.test:6379"),
        env=ENV,
    )
    return Template.from_stack(flink)


def _resources(t, kind):
    return t.find_resources(kind)


def _ce_app(synth):
    apps = [a["Properties"] for a in _resources(synth, "AWS::KinesisAnalyticsV2::Application").values()
            if a["Properties"].get("ApplicationName") == f"cms-{_STAGE}-flink-critical-event-engine"]
    assert len(apps) == 1, f"expected 1 critical-event-engine app, got {len(apps)}"
    return apps[0]


def _ce_role(synth):
    roles = [r for r in _resources(synth, "AWS::IAM::Role").values()
             if json.dumps(r["Properties"].get("RoleName", "")).count("critical-event-engine") > 0]
    assert len(roles) == 1, f"expected 1 CE role, got {len(roles)}"
    return roles[0]["Properties"]


def _ce_role_policies(synth):
    role_id = [k for k, r in _resources(synth, "AWS::IAM::Role").items()
               if json.dumps(r["Properties"].get("RoleName", "")).count("critical-event-engine") > 0]
    assert len(role_id) == 1
    return [p["Properties"] for p in _resources(synth, "AWS::IAM::Policy").values()
            if any(r.get("Ref") == role_id[0] for r in
                   p["Properties"].get("Roles", []))]


# ── MUST 1: App properties ────────────────────────────────────────────────────

def test_app_exists_with_correct_name(synth):
    _ce_app(synth)  # asserts exactly one app with this name


def test_app_runtime_flink_1_18(synth):
    assert _ce_app(synth)["RuntimeEnvironment"] == "FLINK-1_18"


def test_app_processor_type(synth):
    app = _ce_app(synth)
    props = app["ApplicationConfiguration"]["EnvironmentProperties"]["PropertyGroups"][0]["PropertyMap"]
    assert props["PROCESSOR_TYPE"] == "CriticalEventEngine"


def test_app_topic_and_group(synth):
    props = _ce_app(synth)["ApplicationConfiguration"]["EnvironmentProperties"] \
        ["PropertyGroups"][0]["PropertyMap"]
    assert props["input.topic"] == "cms-telemetry-preprocessed"
    assert props["group.id"] == "critical-event-engine-group"


def test_app_table_properties(synth):
    props = _ce_app(synth)["ApplicationConfiguration"]["EnvironmentProperties"] \
        ["PropertyGroups"][0]["PropertyMap"]
    assert props["EPISODES_TABLE"] == f"cms-{_STAGE}-critical-events"
    assert props["RULES_TABLE"] == f"cms-{_STAGE}-critical-event-rules"
    assert props["SIGNAL_CATALOG_TABLE"] == f"cms-{_STAGE}-signal-catalog"
    assert props["DEPLOYMENT_STAGE"] == _STAGE


def test_app_snapshots_enabled(synth):
    cfg = _ce_app(synth)["ApplicationConfiguration"]
    snap = cfg.get("ApplicationSnapshotConfiguration", {})
    assert snap.get("SnapshotsEnabled") is True, \
        "SnapshotsEnabled must be true (D1: start path can restore from latest snapshot)"


def test_app_parallelism_1_autoscaling_off(synth):
    pcfg = _ce_app(synth)["ApplicationConfiguration"]["FlinkApplicationConfiguration"] \
        ["ParallelismConfiguration"]
    assert pcfg["Parallelism"] == 1
    assert pcfg["AutoScalingEnabled"] is False, \
        "autoscaling must be off (parallelism=1 is the only writer; autoscale could bypass the episodes resource policy)"


def test_app_checkpointing_on(synth):
    ck = _ce_app(synth)["ApplicationConfiguration"]["FlinkApplicationConfiguration"] \
        ["CheckpointConfiguration"]
    assert ck.get("CheckpointingEnabled") is True


def test_app_uses_own_role_not_flink_role(synth):
    """The app's ServiceExecutionRole must be the CE role, not the shared flink_role."""
    ce_role_id = [k for k, r in _resources(synth, "AWS::IAM::Role").items()
                  if json.dumps(r["Properties"].get("RoleName", "")).count("critical-event-engine") > 0]
    assert len(ce_role_id) == 1
    app = _ce_app(synth)
    exec_role = app["ServiceExecutionRole"]
    assert isinstance(exec_role, dict) and "Fn::GetAtt" in exec_role
    assert exec_role["Fn::GetAtt"][0] == ce_role_id[0]


def test_app_same_jar_as_other_apps(synth):
    jars = set()
    for a in _resources(synth, "AWS::KinesisAnalyticsV2::Application").values():
        try:
            jars.add(
                a["Properties"]["ApplicationConfiguration"]
                ["ApplicationCodeConfiguration"]["CodeContent"]
                ["S3ContentLocation"]["FileKey"]
            )
        except (KeyError, TypeError):
            pass
    assert len(jars) == 1, f"apps use different JARs: {jars}"


# ── MUST 2: Engine role ───────────────────────────────────────────────────────

def test_role_name_contains_region_substitution(synth):
    """Role name must include ${AWS::Region} via Fn::Sub (cross-region-namespace.md).
    A plain string without the region suffix would collide on multi-region deploys.
    """
    role = _ce_role(synth)
    name = role["RoleName"]
    # Fn.sub renders as {"Fn::Sub": "...${AWS::Region}"} in CloudFormation
    assert isinstance(name, dict), \
        f"RoleName must be an Fn::Sub token, not a plain string: {name}"
    sub_val = name.get("Fn::Sub", "")
    assert "AWS::Region" in sub_val, \
        f"RoleName Fn::Sub must reference AWS::Region for cross-region uniqueness: {sub_val}"
    assert "critical-event-engine" in sub_val


def test_role_trusted_by_kinesisanalytics_only(synth):
    role = _ce_role(synth)
    stmts = role["AssumeRolePolicyDocument"]["Statement"]
    assert len(stmts) == 1
    assert stmts[0]["Principal"] == {"Service": "kinesisanalytics.amazonaws.com"}


def test_role_no_managed_policies(synth):
    """S4: no managed policies on the engine role."""
    role = _ce_role(synth)
    assert role.get("ManagedPolicyArns", []) == [], \
        "engine role must have no managed policies (SecretsManagerReadWrite etc.)"


def _all_ce_statements(synth):
    """Collect all IAM policy Statements from inline policies attached to the CE role."""
    stmts = []
    for pol in _ce_role_policies(synth):
        stmts.extend(pol.get("PolicyDocument", {}).get("Statement", []))
    return stmts


def test_episodes_table_exact_actions(synth):
    """Exactly PutItem, UpdateItem, GetItem, Query, ConditionCheckItem on the episodes table ARN."""
    expected = {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:GetItem",
                "dynamodb:Query", "dynamodb:ConditionCheckItem"}
    stmts = _all_ce_statements(synth)
    episodes_stmts = []
    for s in stmts:
        rsrcs = s.get("Resource", [])
        rsrcs_j = json.dumps(rsrcs)
        if "critical-events" in rsrcs_j and "critical-event-rules" not in rsrcs_j:
            episodes_stmts.append(s)
    assert len(episodes_stmts) == 1, \
        f"expected 1 statement for episodes table, got {len(episodes_stmts)}"
    actual = set(episodes_stmts[0]["Action"])
    assert actual == expected, f"episodes actions: expected {expected}, got {actual}"


def test_episodes_table_resource_exact_arn_no_wildcard(synth):
    """Resource must be the exact table ARN — no table/* or index/*."""
    stmts = _all_ce_statements(synth)
    for s in stmts:
        rsrcs = s.get("Resource", [])
        rsrcs_j = json.dumps(rsrcs)
        if "dynamodb:PutItem" in s.get("Action", []):
            assert "table/*" not in rsrcs_j, "episodes resource must not use table/*"
            assert "index" not in rsrcs_j, "episodes resource must not include an index ARN"


def test_rules_and_catalog_exact_scan_actions(synth):
    """Exactly dynamodb:Scan on the rules table and the signal catalog — nothing else."""
    stmts = _all_ce_statements(synth)
    scan_stmts = [s for s in stmts if s.get("Action") == ["dynamodb:Scan"]
                  or s.get("Action") == "dynamodb:Scan"]
    assert len(scan_stmts) >= 1
    for s in scan_stmts:
        rsrcs_j = json.dumps(s.get("Resource", []))
        for rsrc in (s.get("Resource", []) if isinstance(s.get("Resource"), list)
                     else [s.get("Resource", "")]):
            assert "table/*" not in json.dumps(rsrc)


def test_vehicles_getitem_exact_action(synth):
    """Exactly dynamodb:GetItem on the vehicles table (fuel type lookup)."""
    stmts = _all_ce_statements(synth)
    vehicle_stmts = [s for s in stmts
                     if s.get("Action") in (["dynamodb:GetItem"], "dynamodb:GetItem")
                     and "critical-event" not in json.dumps(s.get("Resource", ""))
                     and "model-manifest" not in json.dumps(s.get("Resource", ""))]
    assert len(vehicle_stmts) == 1, \
        f"expected 1 GetItem statement for vehicles, got {len(vehicle_stmts)}"


def test_msk_topic_resource_ends_with_topic_name_no_star(synth):
    """MSK topic ARN must end in /cms-telemetry-preprocessed and contain no *."""
    stmts = _all_ce_statements(synth)
    topic_stmts = [s for s in stmts
                   if any("DescribeTopic" in a or "ReadData" in a
                          for a in (s.get("Action", []) if isinstance(s.get("Action"), list)
                                    else [s.get("Action", "")]))]
    assert len(topic_stmts) == 1, f"expected 1 MSK topic statement, got {len(topic_stmts)}"
    rsrc_j = json.dumps(topic_stmts[0]["Resource"])
    assert "cms-telemetry-preprocessed" in rsrc_j
    assert "*" not in rsrc_j


def test_msk_topic_actions_exact(synth):
    stmts = _all_ce_statements(synth)
    for s in stmts:
        actions = s.get("Action", []) if isinstance(s.get("Action"), list) else [s.get("Action", "")]
        if "kafka-cluster:DescribeTopic" in actions or "kafka-cluster:ReadData" in actions:
            assert set(actions) == {"kafka-cluster:DescribeTopic", "kafka-cluster:ReadData"}, \
                f"MSK topic actions: {actions}"


def test_msk_group_resource_ends_with_group_name_no_star(synth):
    """MSK group ARN must end in /critical-event-engine-group and contain no *."""
    stmts = _all_ce_statements(synth)
    group_stmts = [s for s in stmts
                   if any("DescribeGroup" in a or "AlterGroup" in a
                          for a in (s.get("Action", []) if isinstance(s.get("Action"), list)
                                    else [s.get("Action", "")]))]
    assert len(group_stmts) == 1, f"expected 1 MSK group statement, got {len(group_stmts)}"
    rsrc_j = json.dumps(group_stmts[0]["Resource"])
    assert "critical-event-engine-group" in rsrc_j
    assert "*" not in rsrc_j


def test_msk_group_actions_exact(synth):
    stmts = _all_ce_statements(synth)
    for s in stmts:
        actions = s.get("Action", []) if isinstance(s.get("Action"), list) else [s.get("Action", "")]
        if "kafka-cluster:DescribeGroup" in actions or "kafka-cluster:AlterGroup" in actions:
            assert set(actions) == {"kafka-cluster:DescribeGroup", "kafka-cluster:AlterGroup"}, \
                f"MSK group actions: {actions}"


def test_no_dynamodb_star_action(synth):
    """Mutation guard: dynamodb:* must not appear on the CE role."""
    for s in _all_ce_statements(synth):
        actions_j = json.dumps(s.get("Action", ""))
        assert "dynamodb:*" not in actions_j, "dynamodb:* found on CE role"


def test_flink_role_has_no_critical_events_statements(synth):
    """The shared flink_role must gain nothing for the critical-events or rules tables (mutation guard)."""
    # Find the shared flink_role (not the CE role)
    flink_role_ids = [k for k, r in _resources(synth, "AWS::IAM::Role").items()
                      if json.dumps(r["Properties"].get("RoleName", "")).count("critical-event-engine") == 0
                      and "kinesisanalytics.amazonaws.com" in json.dumps(
                          r["Properties"].get("AssumeRolePolicyDocument", ""))]
    assert flink_role_ids, "could not find shared flink_role"
    # Gather all policies attached to these role IDs
    flink_stmts = []
    for pol in _resources(synth, "AWS::IAM::Policy").values():
        roles_in_pol = [r.get("Ref") for r in pol["Properties"].get("Roles", [])
                        if isinstance(r, dict)]
        if any(r in flink_role_ids for r in roles_in_pol):
            flink_stmts.extend(pol["Properties"]["PolicyDocument"]["Statement"])
    for s in flink_stmts:
        rsrc_j = json.dumps(s.get("Resource", ""))
        assert "critical-events" not in rsrc_j, \
            f"shared flink_role has a statement referencing critical-events: {s}"
        assert "critical-event-rules" not in rsrc_j, \
            f"shared flink_role has a statement referencing critical-event-rules: {s}"


# ── MUST 3: Alarms on the Flink alarms topic ──────────────────────────────────

def _ce_alarms(synth):
    return [a["Properties"] for a in _resources(synth, "AWS::CloudWatch::Alarm").values()
            if "critical-event-engine" in str(a["Properties"].get("AlarmName", ""))]


def test_two_ce_alarms(synth):
    assert len(_ce_alarms(synth)) == 5, \
        f"expected 5 CE alarms (chkpt-failed + write-failures + rules-refused + rules-loaded + down), got {len(_ce_alarms(synth))}"


def test_ce_alarms_target_flink_topic(synth):
    topic_ids = [k for k, t in _resources(synth, "AWS::SNS::Topic").items()
                 if str(t["Properties"].get("TopicName", "")).endswith("-flink-alarms")]
    assert len(topic_ids) == 1
    for a in _ce_alarms(synth):
        assert a.get("AlarmActions") == [{"Ref": topic_ids[0]}], \
            f"CE alarm not targeting flink topic: {a['AlarmName']}"


def test_ce_checkpoint_alarm_uses_diff_expression(synth):
    """The checkpoint alarm must use DIFF to avoid latching on the first failure."""
    chkpt = [a for a in _ce_alarms(synth) if "chkpt" in a["AlarmName"]]
    assert len(chkpt) == 1
    p = chkpt[0]
    assert "MetricName" not in p, "must be a math expression, not a raw metric"
    exprs = [m for m in p["Metrics"] if "Expression" in m]
    stats = [m for m in p["Metrics"] if "MetricStat" in m]
    assert len(exprs) == 1 and len(stats) == 1
    m = stats[0]["Id"]
    assert exprs[0]["Expression"] == f"IF(DIFF({m}) < 0, {m}, DIFF({m}))"
    ms = stats[0]["MetricStat"]
    assert ms["Metric"]["MetricName"] == "numberOfFailedCheckpoints"
    assert ms["Metric"]["Namespace"] == "AWS/KinesisAnalytics"
    assert ms["Metric"]["Dimensions"] == [
        {"Name": "Application",
         "Value": f"cms-{_STAGE}-flink-critical-event-engine"}]
    assert p["Threshold"] == 0
    assert p["EvaluationPeriods"] == 2 and p["DatapointsToAlarm"] == 1
    assert p["TreatMissingData"] == "notBreaching"


def test_ce_write_failures_alarm_uses_diff_expression(synth):
    """CriticalEventWriteFailures alarm: same DIFF pattern, correct metric name and dimension."""
    wf = [a for a in _ce_alarms(synth) if "write-failures" in a["AlarmName"]]
    assert len(wf) == 1
    p = wf[0]
    assert "MetricName" not in p, "must be a math expression, not a raw metric"
    exprs = [m for m in p["Metrics"] if "Expression" in m]
    stats = [m for m in p["Metrics"] if "MetricStat" in m]
    assert len(exprs) == 1 and len(stats) == 1
    m = stats[0]["Id"]
    assert exprs[0]["Expression"] == f"IF(DIFF({m}) < 0, {m}, DIFF({m}))"
    ms = stats[0]["MetricStat"]
    assert ms["Metric"]["MetricName"] == "CriticalEventWriteFailures"
    assert ms["Metric"]["Namespace"] == "AWS/KinesisAnalytics"
    assert ms["Metric"]["Dimensions"] == [
        {"Name": "Application",
         "Value": f"cms-{_STAGE}-flink-critical-event-engine"}]
    assert p["Threshold"] == 0
    assert p["EvaluationPeriods"] == 2 and p["DatapointsToAlarm"] == 1
    assert p["TreatMissingData"] == "notBreaching"


def test_ce_rules_loaded_alarm_shape(synth):
    """CriticalEventRulesLoaded alarm: Minimum statistic, LESS_THAN 1, NOT_BREACHING, raw metric (no DIFF)."""
    rl = [a for a in _ce_alarms(synth) if "rules-loaded" in a["AlarmName"]]
    assert len(rl) == 1, f"expected 1 rules-loaded alarm, got {len(rl)}"
    p = rl[0]
    # Raw metric (not MathExpression) — gauge counts rules loaded, not a counter
    assert "MetricName" in p, "rules-loaded alarm must use a raw metric, not MathExpression"
    assert p["MetricName"] == "CriticalEventRulesLoaded"
    assert p["Namespace"] == "AWS/KinesisAnalytics"
    assert p["Dimensions"] == [{"Name": "Application", "Value": f"cms-{_STAGE}-flink-critical-event-engine"}]
    assert p.get("Statistic") == "Minimum", f"statistic must be Minimum; got {p.get('Statistic')}"
    assert p["Threshold"] == 1
    assert p["ComparisonOperator"] == "LessThanThreshold"
    assert p["EvaluationPeriods"] == 2
    assert p["TreatMissingData"] == "notBreaching"


# ── W11: exact Sid→actions+resources pin (catches OWN-2 and OWN-3) ────────────

def _stmt_by_sid(synth, sid: str):
    stmts = _all_ce_statements(synth)
    matches = [s for s in stmts if s.get("Sid") == sid]
    assert len(matches) == 1, f"expected 1 statement with Sid={sid!r}, got {len(matches)}"
    return matches[0]


def test_sid_set_complete(synth):
    """Every expected Sid is present exactly once; no undocumented extra Sids."""
    expected_sids = {
        "CeEpisodesWrite", "CeRulesAndCatalogScan", "CeVehiclesFuelType",
        "CeLogs", "CeJarRead", "CeVpcEni",
        "CeMskConnect", "CeMskTopic", "CeMskGroup",
        "CeModelManifestRead", "CeGeofencesQuery", "CeFleetLocationsQuery",
        "CeGeofencesScan",  # geofencing D5 / decision 28
    }
    actual_sids = {s.get("Sid") for s in _all_ce_statements(synth) if s.get("Sid")}
    assert expected_sids == actual_sids, (
        f"Sid mismatch:\n  missing: {expected_sids - actual_sids}\n"
        f"  extra:   {actual_sids - expected_sids}"
    )


def test_jar_resource_exact_key_no_bucket_wildcard(synth):
    """CeJarRead resource must be the exact JAR object ARN, not bucket/*.
    OWN-2 mutation (JAR resource set to bucket/*) must fail here.
    """
    s = _stmt_by_sid(synth, "CeJarRead")
    actions = s.get("Action") if isinstance(s.get("Action"), list) else [s.get("Action")]
    # GetObjectVersion lets deploy-flink-fast pin the app to one JAR object version
    # (issue 2026-12-11-protobuf-java-cve-2024-7254); nothing else on the JAR.
    assert sorted(actions) == ["s3:GetObject", "s3:GetObjectVersion"], \
        f"CeJarRead actions: {s.get('Action')}"
    rsrc = s.get("Resource", [])
    rsrc_j = json.dumps(rsrc)
    # Must end with the exact JAR key — not a wildcard
    assert "jars/cms-telemetry-processor-1.0.0.zip" in rsrc_j, \
        f"CeJarRead resource must name the exact JAR key: {rsrc_j}"
    assert "bucket/*" not in rsrc_j, \
        f"OWN-2: CeJarRead resource must NOT be bucket/*: {rsrc_j}"
    assert "/*" not in rsrc_j, \
        f"CeJarRead resource must not use a wildcard path: {rsrc_j}"


def test_scan_resources_only_rules_and_catalog_not_episodes_or_vehicles(synth):
    """CeRulesAndCatalogScan resources must be ONLY the rules table and the signal catalog.
    OWN-3 mutation (Scan resources widened to the episodes and vehicles tables) must fail here.
    """
    s = _stmt_by_sid(synth, "CeRulesAndCatalogScan")
    actions = s.get("Action", [])
    if isinstance(actions, str):
        actions = [actions]
    assert actions == ["dynamodb:Scan"], f"CeRulesAndCatalogScan actions must be exactly [dynamodb:Scan]: {actions}"
    rsrcs = s.get("Resource", [])
    rsrc_j = json.dumps(rsrcs)
    # Must reference rules and catalog
    assert "critical-event-rules" in rsrc_j, "CeRulesAndCatalogScan must include the rules table"
    assert "signal-catalog" in rsrc_j, "CeRulesAndCatalogScan must include the signal catalog"
    # Must NOT include the episodes table or the vehicles table (OWN-3)
    assert "critical-events\"" not in rsrc_j and ":table/cms-" + _STAGE + "-critical-events}" not in rsrc_j, \
        f"OWN-3: CeRulesAndCatalogScan must NOT include the episodes table: {rsrc_j}"
    # Vehicles table ARN should not appear in the Scan statement
    assert "storage-vehicles" not in rsrc_j, \
        f"OWN-3: CeRulesAndCatalogScan must NOT include the vehicles table: {rsrc_j}"


def test_logs_statement_exact(synth):
    """CeLogs actions and resource: scoped to this app's log group, not /aws/kinesis-analytics/*."""
    s = _stmt_by_sid(synth, "CeLogs")
    actions = set(s.get("Action", []) if isinstance(s.get("Action"), list) else [s.get("Action")])
    expected_logs_actions = {
        "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents",
        "logs:DescribeLogGroups", "logs:DescribeLogStreams",
    }
    assert actions == expected_logs_actions, f"CeLogs actions: {actions}"
    rsrc_j = json.dumps(s.get("Resource", ""))
    # The resource is a CFN Fn::Join that embeds the log group Ref — it won't contain
    # the literal string "critical-event-engine", but it must NOT be /aws/kinesis-analytics/*
    assert "log-group:/aws/kinesis-analytics/*" not in rsrc_j, \
        "CeLogs must not use a wildcard log group"
    # Must reference the CE log group via a Ref or Fn::Sub, not an arbitrary log group
    assert "CriticalEventEngineLogGroup" in rsrc_j or "critical-event-engine" in rsrc_j, \
        f"CeLogs resource must reference the CE engine log group: {rsrc_j}"


def test_vpc_eni_statement_exact(synth):
    """CeVpcEni: exact EC2 ENI actions on resource *."""
    s = _stmt_by_sid(synth, "CeVpcEni")
    actions = set(s.get("Action", []) if isinstance(s.get("Action"), list) else [s.get("Action")])
    expected_eni = {
        "ec2:CreateNetworkInterface", "ec2:DeleteNetworkInterface",
        "ec2:DescribeNetworkInterfaces", "ec2:DescribeVpcs",
        "ec2:DescribeSubnets", "ec2:DescribeSecurityGroups",
        "ec2:DescribeDhcpOptions", "ec2:CreateNetworkInterfacePermission",
        "ec2:AttachNetworkInterface", "ec2:DetachNetworkInterface",
    }
    assert actions == expected_eni, f"CeVpcEni actions: {actions}"
    rsrc = s.get("Resource")
    assert rsrc == "*" or rsrc == ["*"], f"CeVpcEni resource must be *: {rsrc}"


# ── W10: Makefile mutation guard ──────────────────────────────────────────────

import subprocess  # noqa: E402  (import at bottom, only needed for Makefile tests)
_DEPLOYMENT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _make_n_deploy_fast(stage="staging") -> str:
    proc = subprocess.run(
        ["make", "-n", "deploy-flink-fast", f"DEPLOYMENT_STAGE={stage}",
         "AWS_PROFILE=test", "AWS_REGION=us-west-2"],
        cwd=_DEPLOYMENT_DIR, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, f"make -n deploy-flink-fast failed:\n{proc.stderr}"
    return proc.stdout


def test_deploy_fast_ce_engine_uses_clean_stop_not_force():
    """deploy-flink-fast must NOT pass --force to the CE engine stop.
    W10 mutation: re-adding --force to the CE engine stop must fail this test.
    The CE app stop block uses CE_APP=cms-{stage}-flink-critical-event-engine then
    stop-application --application-name $CE_APP (no --force).
    """
    rendered = _make_n_deploy_fast()
    lines = rendered.splitlines()
    # The CE_APP assignment must be present (the clean-stop block)
    ce_app_lines = [l for l in lines if "CE_APP=cms-" in l and "critical-event-engine" in l]
    assert ce_app_lines, \
        "deploy-flink-fast must set CE_APP=cms-{stage}-flink-critical-event-engine"
    # The stop-application call that uses CE_APP must not carry --force
    ce_stop_lines = [l for l in lines if "stop-application" in l and "$CE_APP" in l]
    assert ce_stop_lines, \
        "deploy-flink-fast must call stop-application with $CE_APP (the CE engine)"
    for line in ce_stop_lines:
        assert "--force" not in line, (
            f"W10: deploy-flink-fast must not force-stop critical-event-engine "
            f"(would skip snapshot): {line!r}"
        )


def test_deploy_fast_other_apps_still_force_stopped():
    """deploy-flink-fast must still force-stop non-CE-engine apps (performance)."""
    rendered = _make_n_deploy_fast()
    assert "--force" in rendered, \
        "deploy-flink-fast must still force-stop other apps"


def test_deploy_fast_ce_engine_excluded_from_force_stop_query():
    """The JMESPath query in the force-stop loop must exclude the CE engine by name."""
    rendered = _make_n_deploy_fast()
    assert "critical-event-engine" in rendered, \
        "deploy-flink-fast must reference the CE engine name (for exclusion)"
    # The exclusion must be in the query that feeds --force stop
    # We verify this by checking the FORCE_STOPPING line's loop excludes the CE engine name
    # specifically via the && ApplicationName != ... filter
    assert "ApplicationName != 'cms-staging-flink-critical-event-engine'" in rendered, \
        "force-stop loop JMESPath must exclude critical-event-engine by name"


# ── W11 (prompt 97): every engine-role statement pinned exactly ─────────────────
# Sid → (sorted actions, Resource exactly as synthesized). Any widening (a second table, a bucket wildcard, a
# different group, an extra action) fails here. CeVehiclesFuelType (GetItem on the vehicles table, the fuel gate's
# registry lookup) and CeVpcEni (ENI actions on "*", as the shared flink_role has: EC2 ENI actions don't support
# resource-level scoping at create time) are recorded in decisions.md "Fix Group 3".

def _sub(s):
    return {"Fn::Sub": s}


_ACCT = "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/"
_MSK_UUID = {"Fn::Select": [1, {"Fn::Split": [":cluster/", {"Fn::ImportValue": "cms-test-msk-cluster-arn"}]}]}

_EXPECTED_CE_STATEMENTS = {
    "CeEpisodesWrite": (
        ["dynamodb:ConditionCheckItem", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query",
         "dynamodb:UpdateItem"],
        _sub(_ACCT + f"cms-{_STAGE}-critical-events"),
    ),
    "CeRulesAndCatalogScan": (
        ["dynamodb:Scan"],
        [_sub(_ACCT + f"cms-{_STAGE}-critical-event-rules"), _sub(_ACCT + f"cms-{_STAGE}-signal-catalog")],
    ),
    "CeVehiclesFuelType": (
        ["dynamodb:GetItem"],
        {"Fn::ImportValue": "cms-test-storage:ExportsOutputFnGetAttvehicles9004C116Arn41023DAD"},
    ),
    "CeModelManifestRead": (["dynamodb:GetItem"], _sub(_ACCT + f"cms-{_STAGE}-model-manifest")),
    "CeGeofencesQuery": (
        ["dynamodb:Query"], _sub(_ACCT + f"cms-{_STAGE}-storage-geofences/index/vehicleId-index"),
    ),
    # Geofencing D5 / decision 28: FenceSource's Scan, exact base table ARN.
    "CeGeofencesScan": (["dynamodb:Scan"], _sub(_ACCT + f"cms-{_STAGE}-storage-geofences")),
    "CeFleetLocationsQuery": (["dynamodb:Query"], _sub(_ACCT + f"cms-{_STAGE}-storage-fleet-locations")),
    "CeLogs": (
        ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:DescribeLogGroups", "logs:DescribeLogStreams",
         "logs:PutLogEvents"],
        {"Fn::GetAtt": ["CriticalEventEngineLogGroup84AB5519", "Arn"]},
    ),
    "CeJarRead": (
        ["s3:GetObject", "s3:GetObjectVersion"],
        {"Fn::Join": ["", [{"Fn::GetAtt": ["FlinkJarBucketD8DC3634", "Arn"]},
                           "/jars/cms-telemetry-processor-1.0.0.zip"]]},
    ),
    "CeVpcEni": (
        ["ec2:AttachNetworkInterface", "ec2:CreateNetworkInterface", "ec2:CreateNetworkInterfacePermission",
         "ec2:DeleteNetworkInterface", "ec2:DescribeDhcpOptions", "ec2:DescribeNetworkInterfaces",
         "ec2:DescribeSecurityGroups", "ec2:DescribeSubnets", "ec2:DescribeVpcs", "ec2:DetachNetworkInterface"],
        "*",
    ),
    "CeMskConnect": (["kafka-cluster:Connect"], {"Fn::ImportValue": "cms-test-msk-cluster-arn"}),
    "CeMskTopic": (
        ["kafka-cluster:DescribeTopic", "kafka-cluster:ReadData"],
        {"Fn::Join": ["", ["arn:aws:kafka:us-west-2:123456789012:topic/", _MSK_UUID,
                           "/cms-telemetry-preprocessed"]]},
    ),
    "CeMskGroup": (
        ["kafka-cluster:AlterGroup", "kafka-cluster:DescribeGroup"],
        {"Fn::Join": ["", ["arn:aws:kafka:us-west-2:123456789012:group/", _MSK_UUID,
                           "/critical-event-engine-group"]]},
    ),
}


def test_ce_role_statements_exact(synth):
    stmts = _all_ce_statements(synth)
    got = {}
    for s in stmts:
        assert s.get("Effect") == "Allow" and "Condition" not in s, s
        a = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
        assert s.get("Sid") not in got, f"duplicate Sid {s.get('Sid')}"
        got[s.get("Sid")] = (sorted(a), s["Resource"])
    assert got == _EXPECTED_CE_STATEMENTS


def _walk_fn_sub(node, path, bad):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "Fn::Sub":
                first = v[0] if isinstance(v, list) else v
                if not isinstance(first, str):
                    bad.append(path)
            _walk_fn_sub(v, path + [k], bad)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            _walk_fn_sub(v, path + [str(i)], bad)


def test_no_fn_sub_with_intrinsic_template_string(synth):
    """CloudFormation rejects Fn::Sub whose template string is itself an intrinsic (Fn.sub over a token)."""
    bad = []
    _walk_fn_sub(synth.to_json(), [], bad)
    assert bad == [], f"Fn::Sub with a non-string template at: {bad}"


def test_ce_rules_refused_alarm_shape(synth):
    """A refused rule row pages: DIFF > 0 on EventRulesRefused (kinesisanalytics group), on the Flink topic."""
    rr = [a for a in _ce_alarms(synth) if a["AlarmName"].endswith("-rules-refused")]
    assert len(rr) == 1
    a = rr[0]
    assert a["ComparisonOperator"] == "GreaterThanThreshold" and a["Threshold"] == 0
    assert a["TreatMissingData"] == "notBreaching"
    m = [q for q in a["Metrics"] if "MetricStat" in q][0]["MetricStat"]
    assert m["Metric"]["Namespace"] == "AWS/KinesisAnalytics"
    assert m["Metric"]["MetricName"] == "EventRulesRefused"
    assert m["Metric"]["Dimensions"] == [{"Name": "Application", "Value": f"cms-{_STAGE}-flink-critical-event-engine"}]


# ── Deploy ordering (issue 2026-12-10-ce-engine-app-races-its-role-policy) ────────────────────

def test_app_waits_for_its_role_policy_and_the_jar_upload(synth):
    """CreateApplication checks the role can read the JAR, so the app's DependsOn must name the
    engine role's DefaultPolicy (s3:GetObject) and the JAR BucketDeployment. Without them the
    2026-12-10 staging deploy created the app in parallel with the policy and rolled back.
    Mutants: drop either add_dependency in flink_stack.py -> this test fails."""
    apps = {k: a for k, a in _resources(synth, "AWS::KinesisAnalyticsV2::Application").items()
            if a["Properties"].get("ApplicationName") == f"cms-{_STAGE}-flink-critical-event-engine"}
    assert len(apps) == 1
    depends = set(next(iter(apps.values())).get("DependsOn", []))
    role_ids = [k for k, r in _resources(synth, "AWS::IAM::Role").items()
                if json.dumps(r["Properties"].get("RoleName", "")).count("critical-event-engine") > 0]
    assert len(role_ids) == 1
    policy_ids = [k for k, p in _resources(synth, "AWS::IAM::Policy").items()
                  if any(r.get("Ref") == role_ids[0] for r in p["Properties"].get("Roles", []))]
    assert policy_ids, "engine role has no AWS::IAM::Policy"
    assert set(policy_ids) <= depends, f"app DependsOn {sorted(depends)} lacks role policy {policy_ids}"
    jar_ids = [k for k, r in synth.to_json()["Resources"].items()
               if r["Type"] == "Custom::CDKBucketDeployment" and k.startswith("FlinkJarDeployment")]
    assert len(jar_ids) == 1, f"expected one FlinkJarDeployment custom resource, got {jar_ids}"
    assert jar_ids[0] in depends, f"app DependsOn {sorted(depends)} lacks {jar_ids[0]}"


def test_deploy_fast_pins_ce_engine_to_the_jar_object_version():
    """Step 3 of deploy-flink-fast pins every cms-{stage}-flink-* app, the CE engine
    included, to the new JAR's S3 object version (ObjectVersionUpdate). The CE role's
    s3:GetObjectVersion (CeJarRead) is what lets KDA accept that pin; excluding the engine
    from the step-3 query would leave it loading whatever version was uploaded last
    (issue 2026-12-11-protobuf-java-cve-2024-7254, backlog CE engine JAR pin).
    """
    rendered = _make_n_deploy_fast()
    step3_at = rendered.index("Step 3/4")
    pin_at = rendered.index("ObjectVersionUpdate", step3_at)
    step3 = rendered[step3_at:pin_at]
    queries = [l for l in step3.splitlines() if "list-applications" in l or "starts_with(ApplicationName" in l]
    assert queries, "step 3 must list the flink apps it pins"
    for q in queries:
        assert "critical-event-engine" not in q, \
            f"step 3 must not exclude the CE engine from the JAR version pin: {q!r}"


# ── T3.3 (stage 2): lookup-table properties, read grants, ObjectVersion mechanism ───────────────

def _ce_props(synth):
    return _ce_app(synth)["ApplicationConfiguration"]["EnvironmentProperties"]["PropertyGroups"][0]["PropertyMap"]


def test_app_stage2_lookup_table_properties(synth):
    """The engine job reads these three keys from consumer.config.0 (CriticalEventEngineJob.parseConfig).
    Mutant M2: drop one key -> fails."""
    props = _ce_props(synth)
    assert props["MODEL_MANIFEST_TABLE"] == "cms-test-model-manifest"
    assert props["GEOFENCES_TABLE"] == "cms-test-storage-geofences"
    assert props["FLEET_LOCATIONS_TABLE"] == "cms-test-storage-fleet-locations"


def test_stage2_read_grants_exact(synth):
    """Exactly the calls the job makes: GetItem on the manifest, Query on the geofences
    vehicleId-index and on fleet-locations. Mutant M1 (table/*) fails here."""
    want = {
        "CeModelManifestRead": (["dynamodb:GetItem"],
                                _sub(_ACCT + "cms-test-model-manifest")),
        "CeGeofencesQuery": (["dynamodb:Query"],
                             _sub(_ACCT + "cms-test-storage-geofences/index/vehicleId-index")),
        "CeFleetLocationsQuery": (["dynamodb:Query"],
                                  _sub(_ACCT + "cms-test-storage-fleet-locations")),
    }
    for sid, (actions, resource) in want.items():
        s = _stmt_by_sid(synth, sid)
        a = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
        assert sorted(a) == actions, f"{sid} actions: {a}"
        assert s["Resource"] == resource, f"{sid} resource: {s['Resource']}"
        rj = json.dumps(s["Resource"])
        assert "table/*" not in rj and '"*"' not in rj and "index/*" not in rj, f"{sid} wildcard: {rj}"


def test_no_dynamodb_wildcard_resource_on_engine_role(synth):
    """No DynamoDB statement on the engine role names table/*, index/* or *. Mutant M1 fails here."""
    for s in _all_ce_statements(synth):
        a = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
        if not any(x.startswith("dynamodb:") for x in a):
            continue
        rj = json.dumps(s["Resource"])
        assert "table/*" not in rj and "index/*" not in rj and s["Resource"] != "*", f"{s.get('Sid')}: {rj}"


def test_query_only_on_episodes_geofences_index_and_fleet_locations(synth):
    """Query is granted on exactly three resources; never on the vehicles table or any other cms-* table.
    Mutant M3 (Query on the vehicles table) fails here."""
    query_resources = []
    for s in _all_ce_statements(synth):
        a = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
        if "dynamodb:Query" in a:
            r = s["Resource"] if isinstance(s["Resource"], list) else [s["Resource"]]
            query_resources.extend(json.dumps(x, sort_keys=True) for x in r)
    expected = sorted(json.dumps(x, sort_keys=True) for x in [
        _sub(_ACCT + "cms-test-critical-events"),
        _sub(_ACCT + "cms-test-storage-geofences/index/vehicleId-index"),
        _sub(_ACCT + "cms-test-storage-fleet-locations"),
    ])
    assert sorted(query_resources) == expected, f"Query resources: {query_resources}"
    assert not any("vehicles" in r for r in query_resources)


def test_engine_role_dynamodb_resources_are_exactly_the_known_tables(synth):
    """The set of DynamoDB resources on the engine role is closed: stage 1's four plus stage 2's three.
    A grant on any other cms-* table fails here."""
    got = []
    for s in _all_ce_statements(synth):
        a = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
        if any(x.startswith("dynamodb:") for x in a):
            r = s["Resource"] if isinstance(s["Resource"], list) else [s["Resource"]]
            got.extend(json.dumps(x, sort_keys=True) for x in r)
    expected = sorted(json.dumps(x, sort_keys=True) for x in [
        _sub(_ACCT + "cms-test-critical-events"),
        _sub(_ACCT + "cms-test-critical-event-rules"),
        _sub(_ACCT + "cms-test-signal-catalog"),
        {"Fn::ImportValue": "cms-test-storage:ExportsOutputFnGetAttvehicles9004C116Arn41023DAD"},
        _sub(_ACCT + "cms-test-model-manifest"),
        _sub(_ACCT + "cms-test-storage-geofences/index/vehicleId-index"),
        _sub(_ACCT + "cms-test-storage-fleet-locations"),
        _sub(_ACCT + "cms-test-storage-geofences"),  # geofencing D5: FenceSource Scan
    ])
    assert sorted(got) == expected, f"DynamoDB resources: {got}"


def test_object_version_mechanism_is_deploy_flink_fast(synth):
    """Spec L5 / docs/tech.md B2-B5 option 4: aws-cdk-lib 2.257.0 (main checkout venv) has no
    BucketDeployment.object_version_ids, so CFN carries BucketARN + FileKey only and
    deploy-flink-fast's UpdateApplication ObjectVersionUpdate is the code pin. If someone wires
    ObjectVersion in CFN later, this test must be updated with the new mechanism."""
    loc = _ce_app(synth)["ApplicationConfiguration"]["ApplicationCodeConfiguration"] \
        ["CodeContent"]["S3ContentLocation"]
    assert loc["FileKey"] == "jars/cms-telemetry-processor-1.0.0.zip"
    assert loc["BucketARN"] == {"Fn::GetAtt": ["FlinkJarBucketD8DC3634", "Arn"]}
    assert "ObjectVersion" not in loc
    with open(os.path.join(_DEPLOYMENT_DIR, "Makefile")) as f:
        mk = f.read()
    import re
    start = mk.index("\ndeploy-flink-fast:") + 1
    nxt = re.compile(r"^[A-Za-z0-9_.-]+:", re.M).search(mk, start + 1)
    body = mk[start:nxt.start() if nxt else len(mk)]
    assert "S3ContentLocationUpdate" in body and "ObjectVersionUpdate" in body, \
        "deploy-flink-fast must pin the JAR object version via UpdateApplication ObjectVersionUpdate"


# ── Geofencing T4.1c: FleetTypeLookup (owner_or_fleet → owner/fleet) ─────────────────────────────────────────────
# The engine GetItems attributes.fleetType from the vehicles table named by TABLE_NAME. The grant it uses is
# CeVehiclesFuelType: exactly dynamodb:GetItem on exactly the vehicles table ARN (no table/*, no /index/).

def test_fleet_type_lookup_grant_is_getitem_on_exact_vehicles_table(synth):
    stmts = [s for s in _all_ce_statements(synth) if s.get("Sid") == "CeVehiclesFuelType"]
    assert len(stmts) == 1
    assert stmts[0]["Effect"] == "Allow"
    assert stmts[0]["Action"] == "dynamodb:GetItem"
    assert stmts[0]["Resource"] == {
        "Fn::ImportValue": "cms-test-storage:ExportsOutputFnGetAttvehicles9004C116Arn41023DAD"}
    rsrc = json.dumps(stmts[0]["Resource"])
    assert "*" not in rsrc and "/index" not in rsrc


def test_fleet_type_lookup_table_env_is_vehicles_table(synth):
    # Cross-stack ref to the vehicles table's name (Ref), the same table whose Arn the grant above names.
    assert _ce_props(synth)["TABLE_NAME"] == {
        "Fn::ImportValue": "cms-test-storage:ExportsOutputRefvehicles9004C116DB9E6CC3"}
