"""Synth tests for the fleetwise stack's DecoderManifestFetchFailed alarm and the removed
fwe-config/ grant (spec 2026-12-07-retire-cms-fleet-model D4, D15).

- The alarm publishes to the flink stack's `cms-<stage>-flink-alarms` topic (customer-managed
  key, FLINK_ALARM_EMAIL subscribed), referenced by a literal ARN; the stack owns no SNS topic
  (the old `fwe-manifest-alarms` topic used alias/aws/sns, which CloudWatch can't publish to,
  issues/2026-10-04-cms-flink-alarm-topic-cannot-deliver).
- The Flink campaign-sync policy no longer reads `fwe-config/*`.

These tests build the stack alone in a fresh App(), so they can't see an app.py-level
dependency on the flink stack; the synthesized app's manifest check in tasks.md T7.11 covers
that.

Run:
  cd deployment && .venv/bin/python -m pytest -q -p no:cacheprovider \\
      stacks/tests/test_fwe_telemetry_stack_manifest_alarm.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

aws_cdk = pytest.importorskip("aws_cdk")
from aws_cdk import App, Environment  # noqa: E402
from aws_cdk.assertions import Template  # noqa: E402

from stacks.fwe_telemetry_stack import FweTelemetryStack  # noqa: E402

ACCOUNT = "123456789012"
REGION = "us-west-2"
STAGE = "test"
FLINK_ALARMS_ARN = f"arn:aws:sns:{REGION}:{ACCOUNT}:cms-{STAGE}-flink-alarms"


@pytest.fixture(scope="module")
def template() -> Template:
    app = App()
    stack = FweTelemetryStack(
        app, f"cms-{STAGE}-fwe-telemetry",
        env=Environment(account=ACCOUNT, region=REGION),
    )
    return Template.from_stack(stack)


def _manifest_alarm(template: Template) -> dict:
    alarms = [a for a in template.find_resources("AWS::CloudWatch::Alarm").values()
              if a["Properties"].get("MetricName") == "DecoderManifestFetchFailed"]
    assert len(alarms) == 1, alarms
    return alarms[0]["Properties"]


def test_alarm_action_is_the_literal_flink_alarms_topic_arn(template: Template) -> None:
    assert _manifest_alarm(template)["AlarmActions"] == [FLINK_ALARMS_ARN]


def test_stack_owns_no_sns_topic(template: Template) -> None:
    assert template.find_resources("AWS::SNS::Topic") == {}
    assert "fwe-manifest-alarms" not in json.dumps(template.to_json())


def test_alarm_description_names_unresolved_cars_not_the_legacy_binary(template: Template) -> None:
    desc = _manifest_alarm(template)["AlarmDescription"]
    assert "DecoderManifest.bin" not in desc
    assert "fwe.config.bucket" not in desc
    assert "resolve" in desc and "broken build" in desc


def test_no_grant_reads_fwe_config(template: Template) -> None:
    policies = template.find_resources("AWS::IAM::ManagedPolicy")
    policies.update(template.find_resources("AWS::IAM::Policy"))
    assert "fwe-config" not in json.dumps(policies)
