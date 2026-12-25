"""Synth guards for the FI simulated-fleet-operator return-to-service infrastructure.

Spec: .kiro/specs/2026-11-02-fi-ground-book-return D5 (task 3.2).

What this file pins, against the synthesised ``cms-staging-ui`` template:

1. ``SimOperatorReturnRule`` — hourly at ``cron(55 * * * ? *)``, input
   ``{"fleetIntelligenceTask": "sim-operator-return"}``, zero retries.
2. ``SIM_OPERATOR_FLEET_IDS`` FI Lambda env var — the four staging demo fleet IDs.
3. ``SimOperatorErrorsAlarm`` — reads ``SimOperatorErrors`` from ``CMS/FleetIntelligence``
   with dimension ``Stage=<stage>``, threshold 0 (> 0), period 1 h,
   NOT_BREACHING on missing data, ALARM+OK actions on the operator SNS topic.

Mutants these tests must catch (run on git-archive copies):
- Wrong task input (``"sim-operator-wrong"``) → test_rule_has_correct_task_input fails
- Alarm with no action                         → test_alarm_and_ok_actions_are_operator_topic fails
- Wrong alarm threshold (1 instead of 0)       → test_alarm_threshold_is_zero fails
- Wrong comparison operator (GTE instead of GT)→ test_alarm_operator_is_greater_than fails
- Missing SIM_OPERATOR_FLEET_IDS env var       → test_fi_lambda_has_sim_operator_fleet_ids fails

Run from deployment/:
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_sim_operator.py -q
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_UI_STACK = f"cms-{_STAGE}-ui"
_SIM_OPERATOR_INPUT = {"fleetIntelligenceTask": "sim-operator-return"}
_ALARM_NAME = f"{_UI_STACK}-sim-operator-errors"
_NAMESPACE = "CMS/FleetIntelligence"
_METRIC_NAME = "SimOperatorErrors"
_TOPIC_NAME = f"{_UI_STACK}-security-operators"

# The four demo fleet IDs the stand-in processes (spec D5, setting script target).
_DEMO_FLEET_IDS = frozenset({
    "demo-lastmile-delivery",
    "demo-field-service",
    "demo-city-public",
    "demo-rental-carshare",
})


@pytest.fixture(scope="module")
def ui_template() -> dict:
    from aws_cdk import App, Environment

    from stacks.ui_stack import UIStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    app = App(context={})
    UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region="us-west-2"))
    raw = app.synth().get_stack_by_name(_UI_STACK).template
    return json.loads(json.dumps(raw))


def _of_type(template: dict, cfn_type: str) -> dict:
    return {k: v for k, v in template["Resources"].items() if v["Type"] == cfn_type}


def _sim_operator_rule(template: dict) -> dict:
    """The single EventBridge rule that carries the sim-operator-return input."""
    matching = [
        v["Properties"]
        for v in _of_type(template, "AWS::Events::Rule").values()
        if any(
            json.loads(t.get("Input", "{}")) == _SIM_OPERATOR_INPUT
            for t in v["Properties"].get("Targets", [])
        )
    ]
    assert len(matching) == 1, (
        f"expected exactly one EventBridge rule with input {_SIM_OPERATOR_INPUT}, "
        f"got {len(matching)}. Rule does not exist yet (red phase)."
    )
    return matching[0]


def _sim_operator_alarm(template: dict) -> dict:
    """The CloudWatch alarm for SimOperatorErrors."""
    matching = [
        v["Properties"]
        for v in _of_type(template, "AWS::CloudWatch::Alarm").values()
        if v["Properties"].get("AlarmName") == _ALARM_NAME
    ]
    assert len(matching) == 1, (
        f"expected exactly one alarm named {_ALARM_NAME!r}, "
        f"got {len(matching)}. Alarm does not exist yet (red phase)."
    )
    return matching[0]


def _operator_topic_id(template: dict) -> str:
    topics = [
        k for k, v in _of_type(template, "AWS::SNS::Topic").items()
        if v["Properties"].get("TopicName") == _TOPIC_NAME
    ]
    assert len(topics) == 1, f"expected one {_TOPIC_NAME} topic, got {len(topics)}"
    return topics[0]


def _fi_function_env(template: dict) -> dict:
    fns = [
        v["Properties"]
        for k, v in _of_type(template, "AWS::Lambda::Function").items()
        if k.startswith("FleetIntelligenceFunction")
    ]
    assert len(fns) == 1
    return fns[0]["Environment"]["Variables"]


# ---------------------------------------------------------------------------
# 1. EventBridge rule
# ---------------------------------------------------------------------------

def test_rule_is_hourly_cron_minute_55(ui_template) -> None:
    """cron(55 * * * ? *): hourly, after the :47 health refresh and :52 population refresh."""
    props = _sim_operator_rule(ui_template)
    assert props["ScheduleExpression"] == "cron(55 * * * ? *)", (
        f"SimOperatorReturnRule must fire at minute 55; "
        f"got {props['ScheduleExpression']!r}"
    )


def test_rule_has_correct_task_input(ui_template) -> None:
    """The rule must carry exactly the sim-operator-return task input."""
    props = _sim_operator_rule(ui_template)
    targets = props["Targets"]
    assert len(targets) == 1, f"expected one target, got {len(targets)}"
    actual_input = json.loads(targets[0]["Input"])
    assert actual_input == _SIM_OPERATOR_INPUT, (
        f"rule target input must be {_SIM_OPERATOR_INPUT!r}; got {actual_input!r}. "
        "Wrong task key would invoke a different handler (or no handler at all)."
    )


def test_rule_has_zero_retry_attempts(ui_template) -> None:
    """A failed run waits for the next hourly tick; no Lambda async retries."""
    props = _sim_operator_rule(ui_template)
    (target,) = props["Targets"]
    retry = target.get("RetryPolicy", {}).get("MaximumRetryAttempts", -1)
    assert retry == 0, (
        f"SimOperatorReturnRule must have MaximumRetryAttempts=0; got {retry!r}. "
        "A retry would double-process eligible vehicles on a transient failure."
    )


# ---------------------------------------------------------------------------
# 2. FI Lambda environment variable
# ---------------------------------------------------------------------------

def test_fi_lambda_has_sim_operator_fleet_ids(ui_template) -> None:
    """SIM_OPERATOR_FLEET_IDS must be present and contain all four demo fleet IDs."""
    env = _fi_function_env(ui_template)
    assert "SIM_OPERATOR_FLEET_IDS" in env, (
        "FI Lambda must carry SIM_OPERATOR_FLEET_IDS; "
        "the sim-operator-return handler reads it to know which fleets to process."
    )
    ids = frozenset(s.strip() for s in env["SIM_OPERATOR_FLEET_IDS"].split(",") if s.strip())
    assert ids == _DEMO_FLEET_IDS, (
        f"SIM_OPERATOR_FLEET_IDS must be exactly {sorted(_DEMO_FLEET_IDS)!r}; "
        f"got {sorted(ids)!r}"
    )


def test_fi_lambda_fleet_ids_env_is_comma_separated_string(ui_template) -> None:
    """The value must be a comma-separated string (not a list or JSON)."""
    env = _fi_function_env(ui_template)
    val = env.get("SIM_OPERATOR_FLEET_IDS", "")
    assert isinstance(val, str), f"SIM_OPERATOR_FLEET_IDS must be a string, got {type(val)}"
    # Four IDs → three commas.
    assert val.count(",") == len(_DEMO_FLEET_IDS) - 1, (
        f"expected {len(_DEMO_FLEET_IDS) - 1} commas in SIM_OPERATOR_FLEET_IDS; "
        f"got {val!r}"
    )


# ---------------------------------------------------------------------------
# 3. SimOperatorErrors alarm
# ---------------------------------------------------------------------------

def test_alarm_reads_sim_operator_errors_metric(ui_template) -> None:
    props = _sim_operator_alarm(ui_template)
    assert props["MetricName"] == _METRIC_NAME, (
        f"alarm must read {_METRIC_NAME!r}; got {props['MetricName']!r}"
    )
    assert props["Namespace"] == _NAMESPACE, (
        f"alarm namespace must be {_NAMESPACE!r}; got {props['Namespace']!r}"
    )


def test_alarm_dimension_is_stage(ui_template) -> None:
    """Dimension Stage=<stage> matches the EMF record the handler writes."""
    props = _sim_operator_alarm(ui_template)
    dims = {d["Name"]: d["Value"] for d in props.get("Dimensions", [])}
    assert dims == {"Stage": _STAGE}, (
        f"alarm dimension must be {{Stage: {_STAGE!r}}}; got {dims!r}"
    )


def test_alarm_stage_dimension_matches_fi_lambda_adp_stage(ui_template) -> None:
    """The handler stamps Stage=ADP_STAGE; the alarm must filter on the same value."""
    env = _fi_function_env(ui_template)
    props = _sim_operator_alarm(ui_template)
    dims = {d["Name"]: d["Value"] for d in props.get("Dimensions", [])}
    assert dims.get("Stage") == env["ADP_STAGE"], (
        f"alarm Stage dimension {dims.get('Stage')!r} must equal the Lambda's "
        f"ADP_STAGE {env['ADP_STAGE']!r}"
    )


def test_alarm_threshold_is_zero(ui_template) -> None:
    """Fires when SimOperatorErrors > 0 (any error is significant)."""
    props = _sim_operator_alarm(ui_template)
    assert props["Threshold"] == 0, (
        f"SimOperatorErrors alarm threshold must be 0 (fires on > 0); "
        f"got {props['Threshold']!r}"
    )


def test_alarm_operator_is_greater_than(ui_template) -> None:
    """Comparison is GREATER_THAN_THRESHOLD so any error (count ≥ 1) fires."""
    props = _sim_operator_alarm(ui_template)
    assert props["ComparisonOperator"] == "GreaterThanThreshold", (
        f"alarm must use GreaterThanThreshold; got {props['ComparisonOperator']!r}"
    )


def test_alarm_period_is_one_hour(ui_template) -> None:
    """Period 3600 s (1 h) matches the hourly schedule."""
    props = _sim_operator_alarm(ui_template)
    assert props["Period"] == 3600, (
        f"alarm period must be 3600 s (1 h); got {props['Period']!r}"
    )


def test_alarm_evaluation_periods_and_datapoints(ui_template) -> None:
    """Single evaluation period: one bad run fires the alarm immediately."""
    props = _sim_operator_alarm(ui_template)
    assert props["EvaluationPeriods"] == 1
    assert props["DatapointsToAlarm"] == 1


def test_alarm_missing_data_is_not_breaching(ui_template) -> None:
    """Missing metric (job hasn't run this hour) is not an alarm state."""
    props = _sim_operator_alarm(ui_template)
    assert props["TreatMissingData"] == "notBreaching", (
        f"SimOperatorErrors: missing data must be notBreaching (no run = no errors); "
        f"got {props['TreatMissingData']!r}"
    )


def test_alarm_statistic_is_sum(ui_template) -> None:
    props = _sim_operator_alarm(ui_template)
    assert props.get("Statistic") == "Sum", (
        f"alarm must use Sum statistic; got {props.get('Statistic')!r}"
    )


def test_alarm_and_ok_actions_are_operator_topic(ui_template) -> None:
    """Both ALARM and OK transitions notify the security-operators topic.

    Mutant: remove add_alarm_action → AlarmActions is empty → this test fails.
    """
    topic_id = _operator_topic_id(ui_template)
    props = _sim_operator_alarm(ui_template)
    assert props.get("AlarmActions") == [{"Ref": topic_id}], (
        f"AlarmActions must be exactly [{{Ref: {topic_id!r}}}]; "
        f"got {props.get('AlarmActions')!r}"
    )
    assert props.get("OKActions") == [{"Ref": topic_id}], (
        f"OKActions must be exactly [{{Ref: {topic_id!r}}}]; "
        f"got {props.get('OKActions')!r}"
    )
    assert "InsufficientDataActions" not in props
