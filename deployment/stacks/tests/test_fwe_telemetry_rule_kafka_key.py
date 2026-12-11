"""Guard: the FWE telemetry IoT rule keys every MSK record by VIN.

Without a key, the IoT rule's Kafka action spreads one vehicle's records
across all partitions of fw-telemetry-raw, so nothing downstream can rely on
per-vehicle ordering. The VIN is the fourth MQTT topic segment
(cms/fleetwise/vehicles/<VIN>/signals), which the rule SQL already projects as
vehicleId via topic(4); the key must use the same segment.

AWS docs: the Kafka action's `key` supports substitution templates.
  https://docs.aws.amazon.com/iot/latest/developerguide/apache-kafka-rule-action.html

Run:
  deployment/.venv/bin/python -m pytest deployment/stacks/tests/test_fwe_telemetry_rule_kafka_key.py -v
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

aws_cdk = pytest.importorskip("aws_cdk")
from aws_cdk import App, Environment  # noqa: E402
from aws_cdk.assertions import Template  # noqa: E402

from stacks.fwe_telemetry_stack import FweTelemetryStack  # noqa: E402


@pytest.fixture(scope="module")
def fw_rule() -> dict:
    app = App()
    stack = FweTelemetryStack(
        app, "cms-test-fwe-telemetry",
        env=Environment(account="123456789012", region="us-west-2"),
    )
    rules = Template.from_stack(stack).find_resources("AWS::IoT::TopicRule")
    matches = [r for r in rules.values()
               if "cms/fleetwise/vehicles/+/signals" in r["Properties"]["TopicRulePayload"]["Sql"]]
    assert len(matches) == 1, f"expected exactly one FWE telemetry rule, found {len(matches)}"
    return matches[0]["Properties"]["TopicRulePayload"]


def _kafka_actions(payload: dict) -> list[dict]:
    return [a["Kafka"] for a in payload["Actions"] if "Kafka" in a]


def test_every_kafka_action_is_keyed_by_the_vin_topic_segment(fw_rule):
    actions = _kafka_actions(fw_rule)
    assert actions, "FWE telemetry rule has no Kafka action"
    for action in actions:
        assert action.get("Key") == "${topic(4)}", (
            f"Kafka action to {action.get('Topic')} must set Key='${{topic(4)}}' (the VIN); got {action.get('Key')!r}"
        )


def test_key_segment_is_the_segment_the_sql_calls_vehicle_id(fw_rule):
    # If the topic shape or SQL changes, the key must move with it.
    m = re.search(r"topic\((\d+)\)\s+AS\s+vehicleId", fw_rule["Sql"])
    assert m, "rule SQL no longer projects vehicleId from a topic segment"
    for action in _kafka_actions(fw_rule):
        assert action["Key"] == f"${{topic({m.group(1)})}}"
