"""DtcClearAlertCompletionFailedAlarm is exactly one, with correct properties.

spec: .kiro/specs/2026-11-12-alert-completion-followons/spec.md  Decision 3
task: B2

Pinned exactly:
  - Exactly one AWS::CloudWatch::Alarm in the stack
  - Namespace == ALERT_COMPLETION_METRIC_NAMESPACE from main_api/dtc_clear.py (by AST)
  - MetricName == ALERT_COMPLETION_METRIC_NAME from main_api/dtc_clear.py (by AST)
  - Dimension: {'Stage': stage}
  - Statistic: Sum, Period: 300 s (5 min), Threshold: 1
  - ComparisonOperator: GreaterThanOrEqualToThreshold
  - EvaluationPeriods: 1, DatapointsToAlarm: 1
  - TreatMissingData: notBreaching
  - AlarmActions == OKActions == exactly [arn:aws:sns:{region}:{account}:cms-{stage}-simulation-alarms]
  - Stack creates no SNS::Topic, SNS::Subscription, Logs::MetricFilter

Mutants each caught by the named test:
  - wrong namespace          → test_namespace_matches_dtc_clear_constant
  - no Stage dimension       → test_has_stage_dimension
  - threshold 2              → test_threshold_is_one
  - treat missing as breach  → test_treat_missing_not_breaching
  - no OK action             → test_ok_action_matches_alarm_action
  - topic another name       → test_actions_target_simulation_alarms_topic
  - a second alarm           → test_exactly_one_alarm

Run with:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_commands_stack_alert_completion_alarm.py -v
"""
from __future__ import annotations

import ast
import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
for _dir in (str(_HERE.parent.parent), str(_HERE.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE   = "staging"
_ACCOUNT = "123456789012"   # AWS documentation placeholder
_REGION  = "us-west-2"
_TOPIC_ARN = f"arn:aws:sns:{_REGION}:{_ACCOUNT}:cms-{_STAGE}-simulation-alarms"


# ── AST extraction of constants from dtc_clear.py ────────────────────────────
# No import: main_api lives outside the CDK venv; reading by AST avoids import-side-effects
# and makes the test robust to main_api's transitive dependencies not being installed here.

def _dtc_clear_path() -> Path:
    # deployment/stacks/tests → parents[2] = repo root
    return (_HERE.parents[2] /
            "modules" / "cms_ui" / "source" / "handlers" / "main_api" / "dtc_clear.py")


def _read_constant(name: str) -> str:
    """Extract a module-level string constant from dtc_clear.py without importing it."""
    source = _dtc_clear_path().read_text()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                        return node.value.value
    raise ValueError(f"String constant {name!r} not found in dtc_clear.py")


_NAMESPACE   = _read_constant("ALERT_COMPLETION_METRIC_NAMESPACE")
_METRIC_NAME = _read_constant("ALERT_COMPLETION_METRIC_NAME")


# ── Synth ─────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def template() -> dict:
    from aws_cdk import App, Environment
    from stacks.commands_stack import CommandsStack
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App()
    CommandsStack(app, f"cms-{_STAGE}-commands",
                  env=Environment(account=_ACCOUNT, region=_REGION))
    return json.loads(
        json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-commands").template)
    )


# ── Helpers ───────────────────────────────────────────────────────────────────

def _resolve(node):
    """Recursively resolve CloudFormation intrinsics to plain strings for assertion."""
    if isinstance(node, str):
        return node
    if isinstance(node, dict) and "Fn::Join" in node:
        sep, parts = node["Fn::Join"]
        return sep.join(_resolve(p) for p in parts)
    if node == {"Ref": "AWS::Partition"}:
        return "aws"
    if node == {"Ref": "AWS::Region"}:
        return _REGION
    if node == {"Ref": "AWS::AccountId"}:
        return _ACCOUNT
    return json.dumps(node)


def _alarms(t: dict) -> list[dict]:
    # Scoped to this metric's namespace: the stack also carries the command
    # rate-limiter alarm (test_commands_stack_rate_limit.py).
    return [r for r in t["Resources"].values()
            if r["Type"] == "AWS::CloudWatch::Alarm"
            and r["Properties"].get("Namespace") == _NAMESPACE]


def _alarm_props(t: dict) -> dict:
    al = _alarms(t)
    assert len(al) == 1, f"Expected 1 alarm, got {len(al)}"
    return al[0]["Properties"]


# ── Tests ─────────────────────────────────────────────────────────────────────

def test_exactly_one_alarm(template):
    """Catches mutant: a second alarm added."""
    assert len(_alarms(template)) == 1, (
        f"Expected exactly 1 AWS::CloudWatch::Alarm, got {len(_alarms(template))}"
    )


def test_namespace_matches_dtc_clear_constant(template):
    """Catches mutant: wrong namespace.

    Namespace read from main_api/dtc_clear.py by AST — currently 'CMS/DtcClear'.
    """
    props = _alarm_props(template)
    assert props["Namespace"] == _NAMESPACE, (
        f"Expected namespace {_NAMESPACE!r} (from dtc_clear.py), got {props['Namespace']!r}"
    )


def test_metric_name_matches_dtc_clear_constant(template):
    """MetricName read from main_api/dtc_clear.py by AST — currently 'AlertCompletionFailed'."""
    props = _alarm_props(template)
    assert props["MetricName"] == _METRIC_NAME, (
        f"Expected metric name {_METRIC_NAME!r} (from dtc_clear.py), got {props['MetricName']!r}"
    )


def test_has_stage_dimension(template):
    """Catches mutants: Stage dimension missing, or an extra dimension (an alarm with
    another dimension never matches the emitters' [['Stage']] records; review cycle 1, W4)."""
    props = _alarm_props(template)
    assert props.get("Dimensions") == [{"Name": "Stage", "Value": _STAGE}]


def test_statistic_is_sum(template):
    props = _alarm_props(template)
    assert props.get("Statistic") == "Sum"


def test_period_is_five_minutes(template):
    props = _alarm_props(template)
    assert props.get("Period") == 300, (
        f"Expected 300 s (5 min), got {props.get('Period')}"
    )


def test_threshold_is_one(template):
    """Catches mutant: threshold 2."""
    props = _alarm_props(template)
    assert props.get("Threshold") == 1, (
        f"Expected threshold 1, got {props.get('Threshold')}"
    )


def test_comparison_operator_gte(template):
    props = _alarm_props(template)
    assert props.get("ComparisonOperator") == "GreaterThanOrEqualToThreshold"


def test_evaluation_periods_one(template):
    props = _alarm_props(template)
    assert props.get("EvaluationPeriods") == 1


def test_datapoints_to_alarm_one(template):
    props = _alarm_props(template)
    assert props.get("DatapointsToAlarm") == 1


def test_treat_missing_not_breaching(template):
    """Catches mutant: treat missing data as breaching."""
    props = _alarm_props(template)
    assert props.get("TreatMissingData") == "notBreaching", (
        f"Expected notBreaching, got {props.get('TreatMissingData')!r}"
    )


def test_actions_target_simulation_alarms_topic(template):
    """Catches mutant: topic with another name.

    Both AlarmActions and OKActions must point to cms-{stage}-simulation-alarms.
    """
    props = _alarm_props(template)
    alarm_actions = [_resolve(a) for a in props.get("AlarmActions", [])]
    ok_actions    = [_resolve(a) for a in props.get("OKActions", [])]
    assert alarm_actions == [_TOPIC_ARN], (
        f"Expected AlarmActions == [{_TOPIC_ARN!r}], got {alarm_actions}"
    )
    assert ok_actions == [_TOPIC_ARN], (
        f"Expected OKActions == [{_TOPIC_ARN!r}], got {ok_actions}"
    )


def test_ok_action_matches_alarm_action(template):
    """Catches mutant: no OK action (OKActions absent or empty)."""
    props = _alarm_props(template)
    alarm_actions = [_resolve(a) for a in props.get("AlarmActions", [])]
    ok_actions    = [_resolve(a) for a in props.get("OKActions", [])]
    assert len(ok_actions) == 1, f"Expected exactly 1 OK action, got {ok_actions}"
    assert ok_actions == alarm_actions, (
        f"OKActions {ok_actions} != AlarmActions {alarm_actions}"
    )


def test_alarm_name(template):
    """Alarm name follows the cms-{stage}-dtc-clear-alert-completion-failed pattern."""
    props = _alarm_props(template)
    expected = f"cms-{_STAGE}-dtc-clear-alert-completion-failed"
    assert props.get("AlarmName") == expected, (
        f"Expected alarm name {expected!r}, got {props.get('AlarmName')!r}"
    )


def test_no_sns_topic_created(template):
    """Stack creates no AWS::SNS::Topic (topic imported via from_topic_arn)."""
    topics = [r for r in template["Resources"].values()
              if r["Type"] == "AWS::SNS::Topic"]
    assert len(topics) == 0, f"Expected no SNS::Topic resource, got {len(topics)}"


def test_no_sns_subscription_created(template):
    """Stack creates no AWS::SNS::Subscription."""
    subs = [r for r in template["Resources"].values()
            if r["Type"] == "AWS::SNS::Subscription"]
    assert len(subs) == 0, f"Expected no SNS::Subscription, got {len(subs)}"


def test_no_metric_filter_created(template):
    """No AWS::Logs::MetricFilter feeds this alarm's metric (it is EMF-emitted)."""
    filters = [r for r in template["Resources"].values()
               if r["Type"] == "AWS::Logs::MetricFilter"
               and any(m.get("MetricNamespace") == _NAMESPACE
                       for m in r["Properties"].get("MetricTransformations", []))]
    assert len(filters) == 0, f"Expected no Logs::MetricFilter, got {len(filters)}"


def test_description_is_ascii_and_names_the_routes(template):
    """CloudFormation stores non-ASCII description characters as '?', and cdk diff then
    reports 'mangled' changes on every deploy; keep it ASCII. It names the real retry route."""
    desc = _alarm_props(template)["AlarmDescription"]
    assert desc.isascii()
    assert "DTC_CLEAR_ALERT_COMPLETION_FAILED" in desc
    assert "/api/v1/vehicles/{vehicleId}/dtcs/{dtcId}" in desc
    assert f"cms-{_STAGE}-command-response-handler" in desc
