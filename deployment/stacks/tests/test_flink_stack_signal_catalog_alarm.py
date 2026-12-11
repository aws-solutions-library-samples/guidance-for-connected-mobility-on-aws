"""Synth tests for the signal-catalog-load-failed MetricFilter + Alarm (B1).

Issue: 2026-12-08-signal-catalog-load-failure-no-alarm
  When SignalCatalogLoader cannot load the catalog, EventDrivenTelemetryProcessor
  decodes nothing; live state goes stale with no page to an operator. The fix adds
  a MetricFilter on the event-driven log group and a Sum >= 1 alarm on that metric.

Mutations verified before commit:
  pattern changed to 'Signal catalog loaded'   → test_metric_filter_pattern FAIL
  filter on OEM log group                       → test_metric_filter_on_event_driven_log_group FAIL
  alarm metric name differs from filter's       → test_alarm_metric_matches_filter FAIL
  alarm action removed                          → test_alarm_action_is_flink_alarms_topic FAIL
  threshold 0 with GreaterThanThreshold         → test_alarm_properties FAIL
  evaluation_periods 3                          → test_alarm_properties FAIL
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

_HERE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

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
    flink = FlinkStack(
        app, "cms-test-flink",
        storage_tables=tables,
        msk_stack=SimpleNamespace(vpc=vpc, msk_security_group=sg, redis_endpoint="redis.test:6379"),
        env=ENV,
    )
    return Template.from_stack(flink)


def _resources(template, kind):
    return template.find_resources(kind)


# ---------------------------------------------------------------------------
# MetricFilter assertions
# ---------------------------------------------------------------------------

def test_exactly_one_signal_catalog_metric_filter(synth):
    """Exactly one MetricFilter watches for the signal-catalog load failure."""
    filters = _resources(synth, "AWS::Logs::MetricFilter")
    catalog_filters = [
        v for v in filters.values()
        if v["Properties"].get("FilterPattern") == '"Failed to load signal catalog"'
    ]
    assert len(catalog_filters) == 1, catalog_filters


def test_metric_filter_pattern(synth):
    """FilterPattern must be the exact quoted literal from the Java log line."""
    filters = _resources(synth, "AWS::Logs::MetricFilter")
    catalog_filters = [
        v for v in filters.values()
        if '"Failed to load signal catalog"' in str(v["Properties"].get("FilterPattern", ""))
    ]
    assert len(catalog_filters) == 1
    assert catalog_filters[0]["Properties"]["FilterPattern"] == '"Failed to load signal catalog"'


def test_metric_filter_on_event_driven_log_group(synth):
    """The filter must target the event-driven-telemetry-processor log group, not OEM or any other."""
    template_dict = synth.to_json()
    filters = _resources(synth, "AWS::Logs::MetricFilter")
    log_groups = _resources(synth, "AWS::Logs::LogGroup")

    # Find the event-driven log group resource id
    event_driven_lg_id = None
    for lg_id, lg in log_groups.items():
        name = lg["Properties"].get("LogGroupName", "")
        if isinstance(name, str) and name.endswith("-event-driven-telemetry-processor"):
            event_driven_lg_id = lg_id
            break
    assert event_driven_lg_id is not None, "event-driven log group not found"

    # Find the signal-catalog filter and check its LogGroupName resolves to that log group
    catalog_filters = [
        v for v in filters.values()
        if v["Properties"].get("FilterPattern") == '"Failed to load signal catalog"'
    ]
    assert len(catalog_filters) == 1
    lg_ref = catalog_filters[0]["Properties"]["LogGroupName"]
    # CDK emits {"Ref": "<LogGroupId>"} for log_group= parameter
    assert isinstance(lg_ref, dict) and "Ref" in lg_ref, lg_ref
    assert lg_ref["Ref"] == event_driven_lg_id, (
        f"Filter references {lg_ref['Ref']!r}, expected {event_driven_lg_id!r} (event-driven log group)"
    )


def test_metric_filter_namespace_and_value(synth):
    """The filter must write to CMS/Flink namespace with value '1' and default 0."""
    filters = _resources(synth, "AWS::Logs::MetricFilter")
    catalog_filters = [
        v for v in filters.values()
        if v["Properties"].get("FilterPattern") == '"Failed to load signal catalog"'
    ]
    assert len(catalog_filters) == 1
    xforms = catalog_filters[0]["Properties"]["MetricTransformations"]
    assert len(xforms) == 1
    x = xforms[0]
    assert x["MetricNamespace"] == "CMS/Flink"
    assert x["MetricValue"] == "1"
    assert x["DefaultValue"] == 0


# ---------------------------------------------------------------------------
# Alarm assertions
# ---------------------------------------------------------------------------

def _catalog_filter_metric_name(synth) -> str:
    filters = _resources(synth, "AWS::Logs::MetricFilter")
    for v in filters.values():
        if v["Properties"].get("FilterPattern") == '"Failed to load signal catalog"':
            return v["Properties"]["MetricTransformations"][0]["MetricName"]
    raise AssertionError("signal-catalog MetricFilter not found")


def test_alarm_metric_matches_filter(synth):
    """The alarm's MetricName and Namespace must equal those of the MetricFilter."""
    filter_metric_name = _catalog_filter_metric_name(synth)
    alarms = _resources(synth, "AWS::CloudWatch::Alarm")
    catalog_alarms = [
        v["Properties"] for v in alarms.values()
        if v["Properties"].get("MetricName") == filter_metric_name
        and v["Properties"].get("Namespace") == "CMS/Flink"
    ]
    assert len(catalog_alarms) == 1, (
        f"Expected 1 alarm on metric {filter_metric_name!r}/CMS/Flink, got {len(catalog_alarms)}"
    )


def test_alarm_properties(synth):
    """Statistic Sum, Period 300, Threshold 1, GTE, EvaluationPeriods 1, notBreaching."""
    filter_metric_name = _catalog_filter_metric_name(synth)
    alarms = _resources(synth, "AWS::CloudWatch::Alarm")
    catalog_alarms = [
        v["Properties"] for v in alarms.values()
        if v["Properties"].get("MetricName") == filter_metric_name
        and v["Properties"].get("Namespace") == "CMS/Flink"
    ]
    assert len(catalog_alarms) == 1
    p = catalog_alarms[0]
    assert p["Statistic"] == "Sum"
    assert p["Period"] == 300
    assert p["Threshold"] == 1
    assert p["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    assert p["EvaluationPeriods"] == 1
    assert p["TreatMissingData"] == "notBreaching"


def test_alarm_action_is_flink_alarms_topic(synth):
    """The alarm action must be exactly the -flink-alarms SNS topic Ref."""
    filter_metric_name = _catalog_filter_metric_name(synth)
    alarms = _resources(synth, "AWS::CloudWatch::Alarm")
    catalog_alarms = [
        v["Properties"] for v in alarms.values()
        if v["Properties"].get("MetricName") == filter_metric_name
        and v["Properties"].get("Namespace") == "CMS/Flink"
    ]
    assert len(catalog_alarms) == 1
    topic_ids = [
        k for k, t in _resources(synth, "AWS::SNS::Topic").items()
        if str(t["Properties"].get("TopicName", "")).endswith("-flink-alarms")
    ]
    assert len(topic_ids) == 1
    assert catalog_alarms[0].get("AlarmActions") == [{"Ref": topic_ids[0]}]
