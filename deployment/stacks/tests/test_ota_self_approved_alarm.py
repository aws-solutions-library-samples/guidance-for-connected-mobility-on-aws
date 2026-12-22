# SPDX-License-Identifier: Apache-2.0
"""OTA self-approval alarm (security g7a c1 S1 / c3 S3, prompt 255 item 2): ``SelfApproved`` (the EMF metric the OTA
API prints when a platform admin approves their own request) > 0 in 5 minutes alarms to ``cms-<stage>-ota-alarms``,
whose email subscriber comes from SSM ``/cms/<stage>/ota/alarm-email``. Built on every path (MSK or not).

Mutations this file catches (prompt 255, recorded in the issue summary):
  M9   rename the metric on one side only          -> test_metric_matches_the_api
  M10  drop the alarm's SNS action                 -> test_self_approved_alarm_sends_to_the_ota_alarm_topic
  M11  leave the alarm out of the topic policy     -> test_topic_policy_admits_the_alarm
  M12  threshold 1 / GreaterThanOrEqual 2 etc.     -> test_self_approved_alarm_sends_to_the_ota_alarm_topic

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_ota_self_approved_alarm.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE), str(_DEPLOYMENT.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from services.ota import api, control  # noqa: E402
from stacks import ota_detection as det  # noqa: E402
from stacks import ota_stack as ota  # noqa: E402
from test_ota_stack_resources import _CLUSTER_ARN, _of_type, _synth  # noqa: E402


@pytest.fixture(scope="module", params=["no-msk", "msk"])
def tpl(request) -> dict:
    return _synth() if request.param == "no-msk" else _synth(msk_cluster_arn=_CLUSTER_ARN)


def _alarm(tpl: dict) -> tuple[str, dict]:
    name = ota.self_approved_alarm_name(ota.api_function_name("staging"))
    (found,) = [(k, v["Properties"]) for k, v in _of_type(tpl, "AWS::CloudWatch::Alarm").items()
                if v["Properties"].get("AlarmName") == name]
    return found


def test_metric_matches_the_api():
    assert (ota.SELF_APPROVED_METRIC, det.CONTROL_REFUSED_NAMESPACE) == (api.SELF_APPROVED_METRIC,
                                                                         control.METRIC_NAMESPACE)


def test_self_approved_alarm_sends_to_the_ota_alarm_topic(tpl):
    _, a = _alarm(tpl)
    assert a["AlarmName"] == "cms-staging-ota-api-self-approved"
    assert (a["Namespace"], a["MetricName"], a["Statistic"], a["Period"]) == ("CMS/Ota", "SelfApproved", "Sum", 300)
    assert "Dimensions" not in a
    assert a["Threshold"] == 0 and a["ComparisonOperator"] == "GreaterThanThreshold"
    assert a["EvaluationPeriods"] == 1 and a["DatapointsToAlarm"] == 1 and a["TreatMissingData"] == "notBreaching"
    assert a.get("ActionsEnabled", True) is True
    (topic,) = _of_type(tpl, "AWS::SNS::Topic")
    assert a.get("AlarmActions") == [{"Ref": topic}]
    topic_props = _of_type(tpl, "AWS::SNS::Topic")[topic]["Properties"]
    assert topic_props["TopicName"] == det.alarm_topic_name("staging") == "cms-staging-ota-alarms"


def test_topic_has_its_email_subscription(tpl):
    (topic,) = _of_type(tpl, "AWS::SNS::Topic")
    subs = [v["Properties"] for v in _of_type(tpl, "AWS::SNS::Subscription").values()
            if v["Properties"].get("TopicArn") == {"Ref": topic}]
    assert [s["Protocol"] for s in subs] == ["email"]


def test_topic_policy_admits_the_alarm(tpl):
    alarm_id, _ = _alarm(tpl)
    (pol,) = [v["Properties"] for v in _of_type(tpl, "AWS::SNS::TopicPolicy").values()]
    (st,) = [s for s in pol["PolicyDocument"]["Statement"] if s.get("Sid") == "OtaAlarmsPublish"]
    assert {"Fn::GetAtt": [alarm_id, "Arn"]} in st["Condition"]["ArnEquals"]["aws:SourceArn"]
