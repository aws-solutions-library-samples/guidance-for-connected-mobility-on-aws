"""
Synth test: FWTelemetryProcessor app property "late.upload.threshold.seconds".

Asserts that the synthesised CloudFormation template for the Flink stack sets
``late.upload.threshold.seconds`` in the FWTelemetryProcessor application's
``consumer.config.0`` PropertyGroup, matching the value in
``deployment/config/fwe_lake.yaml`` key ``late_upload_threshold_seconds``.

Also asserts the parity constraint (spec D6a):
  late_upload_threshold_seconds ≥ POST_TRIGGER_COLLECTION_DURATION_CAP_S + MIN_MARGIN_S
where POST_TRIGGER_COLLECTION_DURATION_CAP_S = 600 (maximum 2a postTriggerCollectionDuration
in seconds) and MIN_MARGIN_S = 300 (5 minute minimum margin for late-upload tolerance).

Mutation guards (F11.1b):
- Change fwe_lake.yaml late_upload_threshold_seconds → flink_stack.py cfg['late_upload...']
  raises KeyError → flink synth fails → test cannot run (typo rename caught).
- Remove "late.upload.threshold.seconds" from flink_stack.py → property absent → FAIL ✓
- Change fwe_lake.yaml late_upload_threshold_seconds to 800 → parity bound fails → FAIL ✓

Mutation M-LATE-KEY-TYPO: rename to late_upload_threshold_secs in fwe_lake.yaml →
  cfg['late_upload_threshold_seconds'] raises KeyError → synth fails → FAIL ✓

spec: 2026-12-01-fwe-every-sample-stored T7.2 D6a, review G6-8 cycle 1 Warning 3
"""
import json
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

# D6a parity bound constants (spec 2026-12-01-fwe-every-sample-stored D6a).
# FWTelemetryProcessor drops uploads older than late_upload_threshold_seconds from
# the live path.  The threshold must be large enough to accommodate a valid
# postTriggerCollectionDuration upload from stage 2a.
# postTriggerCollectionDuration cap (2a): 600 s (10 minutes; stage 2a stores
# the max as POST_TRIGGER_COLLECTION_DURATION_MAX_MS = 600_000 ms).
# MIN_MARGIN_S: an additional 5 minutes to tolerate edge-case latency.
_POST_TRIGGER_COLLECTION_DURATION_CAP_S = 600   # 2a cap in seconds
_MIN_MARGIN_S = 300                              # 5-minute margin
_PARITY_MINIMUM_S = _POST_TRIGGER_COLLECTION_DURATION_CAP_S + _MIN_MARGIN_S  # = 900 s


def _fwe_lake_yaml_path() -> Path:
    return Path(__file__).resolve().parent.parent.parent / "config" / "fwe_lake.yaml"


def _fwe_lake_cfg() -> dict:
    with open(_fwe_lake_yaml_path()) as fh:
        return yaml.safe_load(fh)


@pytest.fixture(scope="module")
def flink_template():
    app = App()
    net = Stack(app, "cms-test-msk-luth", env=ENV)
    vpc = ec2.Vpc(net, "Vpc", max_azs=2)
    sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
    storage = Stack(app, "cms-test-storage-luth", env=ENV)
    pk = dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING)
    tables = {
        k: dynamodb.Table(storage, k, table_name=f"cms-test-storage-{k}", partition_key=pk)
        for k in ("vehicles", "fleet_enrollment", "maintenance_events",
                  "safety_events", "telemetry", "trips")
    }
    flink = FlinkStack(
        app, "cms-test-flink-luth",
        storage_tables=tables,
        msk_stack=SimpleNamespace(vpc=vpc, msk_security_group=sg, redis_endpoint="redis.test:6379"),
        env=ENV,
    )
    return Template.from_stack(flink)


def _fw_telemetry_property_map(template):
    """Return the PropertyMap for FWTelemetryProcessor's consumer.config.0 group."""
    apps = template.find_resources("AWS::KinesisAnalyticsV2::Application")
    for logical_id, resource in apps.items():
        props = resource["Properties"]
        if props.get("ApplicationDescription", "").startswith("FleetWise protobuf decoder"):
            env_props = (
                props.get("ApplicationConfiguration", {})
                     .get("EnvironmentProperties", {})
                     .get("PropertyGroups", [])
            )
            for group in env_props:
                if group.get("PropertyGroupId") == "consumer.config.0":
                    return group.get("PropertyMap", {})
    return None


def test_fw_telemetry_app_has_late_upload_threshold_property(flink_template):
    """
    FWTelemetryProcessor must have late.upload.threshold.seconds in its
    consumer.config.0 PropertyGroup.

    Mutation M-LATE-KEY-TYPO (F11.1b): rename fwe_lake.yaml key to
    late_upload_threshold_secs → cfg['late_upload_threshold_seconds'] raises KeyError →
    flink_stack.py synth fails → this test cannot run → FAIL ✓ caught.
    """
    prop_map = _fw_telemetry_property_map(flink_template)
    assert prop_map is not None, (
        "Could not find FWTelemetryProcessor (FleetWise protobuf decoder) in the template. "
        "Check the ApplicationDescription."
    )
    assert "late.upload.threshold.seconds" in prop_map, (
        "FWTelemetryProcessor must have late.upload.threshold.seconds in consumer.config.0. "
        "It is set by flink_stack.py from deployment/config/fwe_lake.yaml "
        "key late_upload_threshold_seconds. Property is absent."
    )


def test_fw_telemetry_late_upload_threshold_matches_yaml(flink_template):
    """
    late.upload.threshold.seconds in the synthesised template must equal
    deployment/config/fwe_lake.yaml key late_upload_threshold_seconds.

    Mutation M-LATE-KEY-TYPO (F11.1b): change flink_stack.py to .get('...', 900) instead
    of cfg['...'] → a renamed key silently falls back to 900, the template shows "900"
    but YAML has the new name → YAML value ≠ synthesised value → FAIL ✓ caught.
    """
    prop_map = _fw_telemetry_property_map(flink_template)
    assert prop_map is not None, "FWTelemetryProcessor not found"
    actual = prop_map.get("late.upload.threshold.seconds")
    cfg = _fwe_lake_cfg()
    expected = str(cfg["late_upload_threshold_seconds"])
    assert actual == expected, (
        f"late.upload.threshold.seconds {actual!r} != "
        f"fwe_lake.yaml late_upload_threshold_seconds {expected!r}. "
        "flink_stack.py must read this key with cfg['late_upload_threshold_seconds'] "
        "(KeyError on rename) not cfg.get(..., default)."
    )


def test_late_upload_threshold_yaml_satisfies_parity_bound():
    """
    deployment/config/fwe_lake.yaml late_upload_threshold_seconds must be ≥ 900 s
    (2a postTriggerCollectionDuration cap 600 s + 5-minute margin 300 s, spec D6a).

    This test reads the YAML value directly so it fails even when the synthesised
    template isn't available (e.g. a CI step that only runs YAML validation).

    Mutation: set fwe_lake.yaml late_upload_threshold_seconds to 800 →
      800 < 900 → FAIL ✓ caught.
    """
    cfg = _fwe_lake_cfg()
    threshold_s = cfg["late_upload_threshold_seconds"]
    assert threshold_s >= _PARITY_MINIMUM_S, (
        f"fwe_lake.yaml late_upload_threshold_seconds {threshold_s} < "
        f"{_PARITY_MINIMUM_S} s (= postTriggerCollectionDuration cap "
        f"{_POST_TRIGGER_COLLECTION_DURATION_CAP_S} s + margin {_MIN_MARGIN_S} s, "
        "spec D6a). "
        "FWTelemetryProcessor would drop uploads that are within a valid "
        "postTriggerCollectionDuration window."
    )
