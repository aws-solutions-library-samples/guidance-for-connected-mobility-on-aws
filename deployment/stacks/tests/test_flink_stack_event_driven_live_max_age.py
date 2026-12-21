"""
Synth test: EventDrivenTelemetryProcessor app property "live.max.age.seconds".

Asserts that the synthesised CloudFormation template for the Flink stack sets
``live.max.age.seconds`` in the EventDrivenTelemetryProcessor application's
``consumer.config.0`` PropertyGroup, matching the value in
``deployment/config/fwe_lake.yaml`` key ``live_max_age_seconds``.

Mutation guards (F11.1b):
- Change fwe_lake.yaml live_max_age_seconds → flink_stack.py cfg['live_max_age_seconds']
  raises KeyError → flink synth fails → test cannot run (typo rename caught).
- Remove "live.max.age.seconds" from flink_stack.py → property absent → FAIL ✓
- Change fwe_lake.yaml live_max_age_seconds to 86400 → "86400" ≠ YAML value → FAIL ✓

Mutation M-LIVE-KEY-TYPO (F11.1b): rename to live_max_age_secs in fwe_lake.yaml →
  cfg['live_max_age_seconds'] raises KeyError → synth fails → FAIL ✓

spec: 2026-12-01-fwe-every-sample-stored T8.1 D6, review G6-8 cycle 1 Warning 3
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from aws_cdk import App, Environment, Stack  # noqa: E402
from aws_cdk import aws_dynamodb as dynamodb  # noqa: E402
from aws_cdk import aws_ec2 as ec2  # noqa: E402
from aws_cdk.assertions import Template  # noqa: E402

from stacks.flink_stack import FlinkStack  # noqa: E402

ENV = Environment(account="123456789012", region="us-west-2")


def _fwe_lake_yaml_path() -> Path:
    return Path(__file__).resolve().parent.parent.parent / "config" / "fwe_lake.yaml"


def _fwe_lake_cfg() -> dict:
    with open(_fwe_lake_yaml_path()) as fh:
        return yaml.safe_load(fh)


@pytest.fixture(scope="module")
def flink_template():
    app = App()
    net = Stack(app, "cms-test-msk-livemaxage", env=ENV)
    vpc = ec2.Vpc(net, "Vpc", max_azs=2)
    sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
    storage = Stack(app, "cms-test-storage-livemaxage", env=ENV)
    pk = dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING)
    tables = {
        k: dynamodb.Table(storage, k, table_name=f"cms-test-storage-{k}", partition_key=pk)
        for k in ("vehicles", "fleet_enrollment", "maintenance_events",
                  "safety_events", "telemetry", "trips")
    }
    flink = FlinkStack(
        app, "cms-test-flink-livemaxage",
        storage_tables=tables,
        msk_stack=SimpleNamespace(
            vpc=vpc, msk_security_group=sg, redis_endpoint="redis.test:6379"
        ),
        env=ENV,
    )
    return Template.from_stack(flink)


def _event_driven_property_map(template):
    """Return the PropertyMap for EventDrivenTelemetryProcessor's consumer.config.0 group."""
    apps = template.find_resources("AWS::KinesisAnalyticsV2::Application")
    for _logical_id, resource in apps.items():
        props = resource["Properties"]
        app_name = props.get("ApplicationName", "")
        if "event-driven-telemetry-processor" not in app_name:
            continue
        env_props = (
            props.get("ApplicationConfiguration", {})
                 .get("EnvironmentProperties", {})
                 .get("PropertyGroups", [])
        )
        for group in env_props:
            if group.get("PropertyGroupId") == "consumer.config.0":
                return group.get("PropertyMap", {})
    return None


def test_event_driven_app_has_live_max_age_property(flink_template):
    """
    EventDrivenTelemetryProcessor must have live.max.age.seconds in its
    consumer.config.0 PropertyGroup.

    Mutation M-LIVE-KEY-TYPO (F11.1b): rename fwe_lake.yaml key to live_max_age_secs →
    cfg['live_max_age_seconds'] raises KeyError → synth fails → FAIL ✓ caught.
    """
    prop_map = _event_driven_property_map(flink_template)
    assert prop_map is not None, (
        "Could not find EventDrivenTelemetryProcessor (event-driven-telemetry-processor) "
        "in the synthesised template.  Check the application_name in flink_stack.py."
    )
    assert "live.max.age.seconds" in prop_map, (
        "EventDrivenTelemetryProcessor must have live.max.age.seconds in consumer.config.0. "
        "It is set by flink_stack.py from deployment/config/fwe_lake.yaml "
        "key live_max_age_seconds (spec T8.1 D6).  Property is absent."
    )


def test_event_driven_live_max_age_matches_yaml(flink_template):
    """
    live.max.age.seconds in the synthesised template must equal
    deployment/config/fwe_lake.yaml key live_max_age_seconds.

    Mutation M-LIVE-KEY-TYPO (F11.1b): change flink_stack.py to .get('...', 172800) →
    renamed key silently falls back to 172800, template shows "172800" but YAML has
    new name → YAML value ≠ synthesised value → FAIL ✓ caught.
    """
    prop_map = _event_driven_property_map(flink_template)
    assert prop_map is not None, "EventDrivenTelemetryProcessor not found"
    actual = prop_map.get("live.max.age.seconds")
    cfg = _fwe_lake_cfg()
    expected = str(cfg["live_max_age_seconds"])
    assert actual == expected, (
        f"live.max.age.seconds {actual!r} != "
        f"fwe_lake.yaml live_max_age_seconds {expected!r}. "
        "flink_stack.py must read this key with cfg['live_max_age_seconds'] "
        "(KeyError on rename) not cfg.get(..., default)."
    )
