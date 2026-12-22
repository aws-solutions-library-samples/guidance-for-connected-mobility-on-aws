# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""OTA API function's non-HTTP triggers (review G5 cycle 1, ota-api Critical 2): the ``ota-control`` MSK mapping
that opens later waves (D27 W1, D28 W1) and the 15-minute late-joiner schedule (Design "Cohort membership").
Both use the OTA API function and role, so the signer set does not grow (D27).

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_ota_control_consumer.py -v
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE), str(_DEPLOYMENT.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from services.ota import control  # noqa: E402
from stacks import ota_detection as det  # noqa: E402
from stacks import ota_stack as ota  # noqa: E402
from test_ota_policy_helpers import role_statements  # noqa: E402
from test_ota_stack_resources import _ACCOUNT, _CLUSTER_ARN, _of_type, _synth  # noqa: E402

_BASE = f"arn:aws:kafka:us-west-2:{_ACCOUNT}"
_TOPIC = f"{_BASE}:topic/cms-staging-msk/abcd-1234/{ota.CONTROL_TOPIC}"
_GROUP = f"{_BASE}:group/cms-staging-msk/abcd-1234/cms-staging-ota-api-control"


@pytest.fixture(scope="module")
def tpl() -> dict:
    return _synth(msk_cluster_arn=_CLUSTER_ARN, critical_events_enabled=True)


def _api_fn_logical(tpl: dict) -> str:
    (lid,) = [k for k, v in _of_type(tpl, "AWS::Lambda::Function").items()
              if v["Properties"].get("FunctionName") == ota.api_function_name("staging")]
    return lid


def _api_stmts(tpl: dict) -> list[dict]:
    roles = role_statements({ota.stack_name("staging"): tpl})
    return [st for st in roles[ota.api_role_name("staging", "us-west-2")] if st["Effect"] == "Allow"]


def _acts(st) -> list[str]:
    a = st.get("Action", [])
    return a if isinstance(a, list) else [a]


def _res(st) -> list[str]:
    r = st.get("Resource", [])
    return r if isinstance(r, list) else [r]


def _control_mapping(tpl: dict) -> dict:
    fn = _api_fn_logical(tpl)
    hits = [v["Properties"] for v in _of_type(tpl, "AWS::Lambda::EventSourceMapping").values()
            if v["Properties"].get("FunctionName") == {"Ref": fn}]
    assert len(hits) == 1, f"expected one mapping on the OTA API function, got {hits}"
    return hits[0]


# ---------------------------------------------------------------- ota-control mapping

def test_api_function_consumes_ota_control_from_the_cluster_with_its_own_group(tpl):
    m = _control_mapping(tpl)
    assert m["EventSourceArn"] == _CLUSTER_ARN
    assert m["Topics"] == [ota.CONTROL_TOPIC]
    assert m["AmazonManagedKafkaEventSourceConfig"] == {"ConsumerGroupId": ota.api_control_group_id("staging")}
    assert m["StartingPosition"] == "TRIM_HORIZON"


def test_control_mapping_waits_for_the_topic_provisioner(tpl):
    """Topic auto-create is on: a poll before OtaTopics would leave an uncompacted ota-control (review
    ota-first-deploy cycle 1 W1)."""
    (topics_lid,) = [k for k, v in tpl["Resources"].items()
                     if v["Type"] in ("AWS::CloudFormation::CustomResource", "Custom::AWS")
                     and k.startswith("OtaTopics")]
    (mapping,) = [v for k, v in _of_type(tpl, "AWS::Lambda::EventSourceMapping").items()
                  if k.startswith("OtaApiControlMapping")]
    deps = mapping.get("DependsOn", [])
    assert topics_lid in (deps if isinstance(deps, list) else [deps]), deps


def test_control_mapping_never_drops_a_record(tpl):
    """No retry cap, record-age cap or failure destination: an unprocessable record blocks, it is not skipped."""
    m = _control_mapping(tpl)
    for k in ("MaximumRetryAttempts", "MaximumRecordAgeInSeconds", "DestinationConfig", "BisectBatchOnFunctionError"):
        assert k not in m, (k, m)


def test_no_mapping_or_schedule_without_cluster_arn():
    tpl = _synth()
    assert not _of_type(tpl, "AWS::Lambda::EventSourceMapping")
    assert ota.late_joiner_rule_name("staging") not in json.dumps(tpl)


def test_api_role_reads_only_ota_control_with_only_its_own_group(tpl):
    stmts = _api_stmts(tpl)
    reads = {r for st in stmts if "kafka-cluster:ReadData" in _acts(st) for r in _res(st)}
    assert reads == {_TOPIC}
    groups = {r for st in stmts if {"kafka-cluster:DescribeGroup", "kafka-cluster:AlterGroup"} & set(_acts(st))
              for r in _res(st)}
    assert groups == {_GROUP}
    for st in stmts:
        if {"kafka-cluster:DescribeGroup", "kafka-cluster:AlterGroup"} & set(_acts(st)):
            assert set(_acts(st)) == {"kafka-cluster:DescribeGroup", "kafka-cluster:AlterGroup"}, st
    cluster = [st for st in stmts if any(a.startswith("kafka:") for a in _acts(st))]
    assert len(cluster) == 1 and set(_acts(cluster[0])) == {"kafka:DescribeClusterV2", "kafka:GetBootstrapBrokers"}
    assert _res(cluster[0]) == [_CLUSTER_ARN]


def test_api_role_can_describe_the_msk_vpc_for_its_mapping(tpl):
    """Lambda checks the cluster's VPC and security groups when it creates an MSK mapping; the first staging create
    failed without these (issue 2026-12-12-ota-stack-first-deploy-rollback). Exactly the two read-only actions."""
    stmts = [st for st in _api_stmts(tpl) if any(a.startswith("ec2:Describe") for a in _acts(st))]
    # role_statements expands AWSLambdaVPCAccessExecutionRole as a superset that includes these two (a superset
    # only over-reports for its Deny checks), so look for the role's own statement, not the expanded union.
    vpc_describe = [st for st in stmts if set(_acts(st)) == {"ec2:DescribeVpcs", "ec2:DescribeSecurityGroups"}]
    assert len(vpc_describe) == 1, stmts
    assert _res(vpc_describe[0]) == ["*"]


def test_no_vpc_describe_grant_without_cluster_arn():
    tpl = _synth()
    roles = role_statements({ota.stack_name("staging"): tpl})
    stmts = roles.get(ota.api_role_name("staging", "us-west-2"), [])
    assert not [st for st in stmts if set(_acts(st)) == {"ec2:DescribeVpcs", "ec2:DescribeSecurityGroups"}]


# ---------------------------------------------------------------- late-joiner schedule

def _schedule(tpl: dict) -> dict:
    hits = [v["Properties"] for v in _of_type(tpl, "AWS::Events::Rule").values()
            if v["Properties"].get("Name") == ota.late_joiner_rule_name("staging")]
    assert len(hits) == 1, hits
    return hits[0]


def test_late_joiner_schedule_runs_every_15_minutes_with_the_job_marker(tpl):
    rule = _schedule(tpl)
    assert rule["ScheduleExpression"] == "rate(15 minutes)"
    (target,) = rule["Targets"]
    assert target["Arn"] == {"Fn::GetAtt": [_api_fn_logical(tpl), "Arn"]}
    marker = json.loads(target["Input"])
    assert marker == ota.LATE_JOINER_JOB_INPUT == {control.JOB_MARKER_KEY: control.LATE_JOINER_JOB}
    assert control.is_late_joiner_job(marker)
    assert "RoleArn" not in target, "the schedule must not add a role (invoke via resource permission)"


def test_events_invoke_permission_is_scoped_to_the_schedule(tpl):
    rule_lid = next(k for k, v in _of_type(tpl, "AWS::Events::Rule").items()
                    if v["Properties"].get("Name") == ota.late_joiner_rule_name("staging"))
    perms = [v["Properties"] for v in _of_type(tpl, "AWS::Lambda::Permission").values()
             if v["Properties"].get("Principal") == "events.amazonaws.com"]
    assert perms == [{"Action": "lambda:InvokeFunction", "FunctionName": {"Fn::GetAtt": [_api_fn_logical(tpl), "Arn"]},
                      "Principal": "events.amazonaws.com", "SourceArn": {"Fn::GetAtt": [rule_lid, "Arn"]}}], perms


def test_no_role_trusts_events_or_scheduler(tpl):
    for v in _of_type(tpl, "AWS::IAM::Role").values():
        trust = json.dumps(v["Properties"]["AssumeRolePolicyDocument"])
        assert "scheduler.amazonaws.com" not in trust and "events.amazonaws.com" not in trust, trust


def test_campaigns_status_index_and_api_query_grant_on_it_only(tpl):
    (t,) = [v["Properties"] for v in _of_type(tpl, "AWS::DynamoDB::Table").values()
            if v["Properties"]["TableName"] == ota.campaigns_table_name("staging")]
    (gsi,) = t["GlobalSecondaryIndexes"]
    assert gsi["IndexName"] == ota.CAMPAIGN_STATUS_INDEX == control.CAMPAIGN_STATUS_INDEX
    assert gsi["KeySchema"] == [{"AttributeName": "status", "KeyType": "HASH"}]
    idx = [st for st in _api_stmts(tpl) if any(f"/index/{ota.CAMPAIGN_STATUS_INDEX}" in r for r in _res(st))]
    assert len(idx) == 1 and _acts(idx[0]) == ["dynamodb:Query"], idx


# ---------------------------------------------------------------- ControlRefused alarm (F1d)

def _control_refused_alarms(tpl: dict) -> list[dict]:
    name = det.control_refused_alarm_name(ota.api_function_name("staging"))
    return [v["Properties"] for v in _of_type(tpl, "AWS::CloudWatch::Alarm").values()
            if v["Properties"].get("AlarmName") == name]


def test_control_refused_alarm_fires_on_any_refusal_to_the_ota_alarm_topic(tpl):
    """``ControlRefused`` is the EMF metric ``services/ota/control.py`` writes for an acknowledged terminal
    refusal (no dimensions); any datapoint above 0 in 5 minutes alarms to the OTA alarm topic, and the topic's
    publish statement admits this alarm."""
    assert (det.CONTROL_REFUSED_NAMESPACE, det.CONTROL_REFUSED_METRIC) == (
        control.METRIC_NAMESPACE, control.CONTROL_REFUSED_METRIC)
    (a,) = _control_refused_alarms(tpl)
    assert (a["Namespace"], a["MetricName"], a["Statistic"], a["Period"]) == ("CMS/Ota", "ControlRefused", "Sum", 300)
    assert "Dimensions" not in a
    assert a["Threshold"] == 0 and a["ComparisonOperator"] == "GreaterThanThreshold"
    assert a["EvaluationPeriods"] == 1 and a["TreatMissingData"] == "notBreaching"
    (topic,) = _of_type(tpl, "AWS::SNS::Topic")
    assert a.get("AlarmActions") == [{"Ref": topic}]
    assert a.get("ActionsEnabled", True) is True
    (alarm_id,) = [k for k, v in _of_type(tpl, "AWS::CloudWatch::Alarm").items() if v["Properties"] is a]
    (pol,) = [v["Properties"] for v in _of_type(tpl, "AWS::SNS::TopicPolicy").values()]
    (st,) = [s for s in pol["PolicyDocument"]["Statement"] if s.get("Sid") == "OtaAlarmsPublish"]
    assert {"Fn::GetAtt": [alarm_id, "Arn"]} in st["Condition"]["ArnEquals"]["aws:SourceArn"]


def test_no_control_refused_alarm_without_cluster_arn():
    assert _control_refused_alarms(_synth()) == []


# ---------------------------------------------------------------- LateJoinerRefused alarm (review G5 cycle 2)

def _late_joiner_refused_alarms(tpl: dict) -> list[dict]:
    name = ota.late_joiner_refused_alarm_name(ota.api_function_name("staging"))
    return [v["Properties"] for v in _of_type(tpl, "AWS::CloudWatch::Alarm").values()
            if v["Properties"].get("AlarmName") == name]


def test_late_joiner_refused_alarm_fires_on_any_refusal_to_the_ota_alarm_topic(tpl):
    """``LateJoinerRefused`` is the EMF metric the late-joiner job writes for a refused campaign (no dimensions);
    any datapoint above 0 in 5 minutes alarms to the OTA alarm topic, and the topic's publish statement admits it.
    Mutation recorded: dropping the alarm's SNS action fails the AlarmActions assertion."""
    assert (det.CONTROL_REFUSED_NAMESPACE, ota.LATE_JOINER_REFUSED_METRIC) == (
        control.METRIC_NAMESPACE, control.LATE_JOINER_REFUSED_METRIC)
    (a,) = _late_joiner_refused_alarms(tpl)
    assert (a["Namespace"], a["MetricName"], a["Statistic"], a["Period"]) == (
        "CMS/Ota", "LateJoinerRefused", "Sum", 300)
    assert "Dimensions" not in a
    assert a["Threshold"] == 0 and a["ComparisonOperator"] == "GreaterThanThreshold"
    assert a["EvaluationPeriods"] == 1 and a["TreatMissingData"] == "notBreaching"
    (topic,) = _of_type(tpl, "AWS::SNS::Topic")
    assert a.get("AlarmActions") == [{"Ref": topic}]
    assert a.get("ActionsEnabled", True) is True
    (alarm_id,) = [k for k, v in _of_type(tpl, "AWS::CloudWatch::Alarm").items() if v["Properties"] is a]
    (pol,) = [v["Properties"] for v in _of_type(tpl, "AWS::SNS::TopicPolicy").values()]
    (st,) = [s for s in pol["PolicyDocument"]["Statement"] if s.get("Sid") == "OtaAlarmsPublish"]
    assert {"Fn::GetAtt": [alarm_id, "Arn"]} in st["Condition"]["ArnEquals"]["aws:SourceArn"]


def test_no_late_joiner_refused_alarm_without_cluster_arn():
    assert _late_joiner_refused_alarms(_synth()) == []
