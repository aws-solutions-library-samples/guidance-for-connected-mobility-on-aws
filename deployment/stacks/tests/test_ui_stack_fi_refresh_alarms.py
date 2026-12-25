"""Synth guards for the Fleet Intelligence refresh alarms and the topic they notify.

Issue: issues/2026-10-06-fi-refresh-has-no-alarm/.

What this file pins, against the synthesized ``cms-staging-ui`` template:

1. The refresh alarms read the refresh's EMF records: lifecycle refresh failing (2+ failed
   runs in 3 h), scopes not computed (any in 2 h), views going stale (no success in 2.5 h,
   on FILL(m, 0) with missing data BREACHING, so a run that never writes a record still
   alarms); recall and warranty refresh failing (2+ in 3 h) and each of those caches going
   stale (no success in 2.5 h, same FILL/BREACHING shape; issue
   2026-10-16-recall-cache-no-staleness-alarm); ADP rollup refresh failing and going stale
   (spec 2026-10-27-fi-sweep-cms-backend T1.2b: two alarms with the same FILL/BREACHING shape,
   threshold 1 fail in 3 h for failures and 2.5 h for staleness); the recall campaign index
   failing (2+ in 3 h, SDV OTA D-223a).
   Every field CloudWatch evaluates is pinned exactly. The periods follow the
   hourly schedule (issue 2026-10-08-fi-lifecycle-refresh-athena-load;
   test_ui_stack_fi_refresh_cadence.py checks them against it).
2. The namespace, metric names and ``Stage`` dimension are written out here and,
   independently, for the handler, in services/fleet_intelligence/tests/test_refresh_metrics.py
   (lifecycle) and test_recall_refresh_metrics.py (recall and warranty). Neither file imports the other side's constants, so renaming
   one side alone fails a test. The dimension value must equal the FI function's
   ``ADP_STAGE``, which is what the handler stamps.
3. Each alarm's ALARM and OK actions are exactly the operator topic.
4. The operator topic can actually receive them: it is encrypted with a key in
   this stack (never the AWS-managed ``alias/aws/sns``, which CloudWatch cannot
   use), that key's policy lets cloudwatch.amazonaws.com Decrypt and
   GenerateDataKey for this account only, and no topic policy replaces the
   default one (a policy holding only a TLS Deny blocks CloudWatch).

All identifiers are synthetic; the account is the AWS-documentation placeholder.

Run from deployment/:
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_refresh_alarms.py -q
"""
from __future__ import annotations

import json
import os
import re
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

_NAMESPACE = "CMS/FleetIntelligence"
_TOPIC_NAME = f"{_UI_STACK}-security-operators"

# The handler's `_METRIC_*` string constants (index.py), as a rule rather than a count:
# main's set (stage C: lifecycle, recall, warranty) ...
_MAIN_EMITTED_METRICS = frozenset({
    "LifecycleRefreshSucceeded", "LifecycleRefreshFailed", "LifecycleScopesNotComputed",
    "LifecycleRefreshSeconds", "RecallRefreshSucceeded", "RecallRefreshFailed",
    "WarrantyRefreshSucceeded", "WarrantyRefreshFailed",
})
# ... plus exactly stage D's named additions: fleet health (Group 7) and vehicle population
# (Group 8).
_STAGE_D_EMITTED_METRICS = frozenset({
    "HealthRefreshSucceeded", "HealthRefreshFailed",
    "PopulationRefreshSucceeded", "PopulationRefreshFailed",
})
# ... plus exactly stage E's named additions: ADP rollup (spec 2026-10-27 D4 / T1.2b).
# RebalanceRefresh* are assigned from rebalance_refresh constants (attribute access, not
# string literal) so the AST extractor skips them; they are not listed here.
_STAGE_E_EMITTED_METRICS = frozenset({
    "AdpRollupRefreshSucceeded", "AdpRollupRefreshFailed",
})
# ... plus exactly SDV OTA D-223a's addition: the recall campaign index outcome (review p223
# cycle 1). Emitted in the recall refresh's record only when the index build or put ran.
_OTA_RECALL_INDEX_EMITTED_METRICS = frozenset({"RecallIndexFailed"})

# alarm name -> (metric, period s, threshold, operator, missing-data treatment)
_EXPECTED_ALARMS = {
    f"{_UI_STACK}-fi-lifecycle-refresh-failing": (
        "LifecycleRefreshFailed", 10800, 2, "GreaterThanOrEqualToThreshold", "notBreaching",
    ),
    f"{_UI_STACK}-fi-lifecycle-scopes-not-computed": (
        "LifecycleScopesNotComputed", 7200, 1, "GreaterThanOrEqualToThreshold", "notBreaching",
    ),
    f"{_UI_STACK}-fi-lifecycle-views-stale": (
        "LifecycleRefreshSucceeded", 9000, 1, "LessThanThreshold", "breaching",
    ),
    # Spec 2026-10-05-fi-recall-warranty-stage-c § G6-1: recall and warranty refresh alarms.
    # Period 10800 s (3 h); threshold 2 failures; same notBreaching treatment as lifecycle.
    f"{_UI_STACK}-fi-recall-refresh-failing": (
        "RecallRefreshFailed", 10800, 2, "GreaterThanOrEqualToThreshold", "notBreaching",
    ),
    f"{_UI_STACK}-fi-warranty-refresh-failing": (
        "WarrantyRefreshFailed", 10800, 2, "GreaterThanOrEqualToThreshold", "notBreaching",
    ),
    # SDV OTA D-223a (review p223 cycle 1): recall campaign index build/put failing, same
    # shape as the recall refresh alarm. notBreaching: a run that skipped the index (recall
    # publish failed) emits no RecallIndexFailed and is already counted by the recall alarm.
    f"{_UI_STACK}-fi-recall-index-failing": (
        "RecallIndexFailed", 10800, 2, "GreaterThanOrEqualToThreshold", "notBreaching",
    ),
    # Backlog row "Recall cache staleness alarm" (issue 2026-10-16-recall-cache-no-staleness-alarm):
    # no successful refresh of that cache in 2.5 h, on FILL(m, 0) with missing data breaching.
    f"{_UI_STACK}-fi-recall-cache-stale": (
        "RecallRefreshSucceeded", 9000, 1, "LessThanThreshold", "breaching",
    ),
    f"{_UI_STACK}-fi-warranty-cache-stale": (
        "WarrantyRefreshSucceeded", 9000, 1, "LessThanThreshold", "breaching",
    ),
    # Spec 2026-10-27 D4 / T1.2b: ADP rollup refresh alarms.
    # Hourly schedule → 2 failures in 3 h (3 runs). Stale: no success in 3 h (artifact
    # usable for 26 h = ADP_ROLLUP_MAX_AGE_SECONDS; this fires ~23 h before 503).
    f"{_UI_STACK}-fi-adp-rollup-refresh-failing": (
        "AdpRollupRefreshFailed", 10800, 2, "GreaterThanOrEqualToThreshold", "notBreaching",
    ),
    f"{_UI_STACK}-fi-adp-rollup-views-stale": (
        "AdpRollupRefreshSucceeded", 10800, 1, "LessThanThreshold", "breaching",
    ),
}

# Alarms that must read their metric through FILL(m, 0): a run that writes no record has
# to count as zero successes, not as missing data the alarm evaluates around.
_STALE_ALARMS = sorted(n for n, spec in _EXPECTED_ALARMS.items() if spec[4] == "breaching")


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


def _fi_alarms(template: dict) -> dict[str, dict]:
    return {
        v["Properties"]["AlarmName"]: v["Properties"]
        for v in _of_type(template, "AWS::CloudWatch::Alarm").values()
        if isinstance(v["Properties"].get("AlarmName"), str)
        and re.search(r"-fi-(lifecycle|recall|warranty|adp-rollup)-", v["Properties"]["AlarmName"])
    }


def _stat(props: dict) -> dict:
    """The metric an alarm reads, whether plain or behind one math expression.

    Returns {Namespace, MetricName, Dimensions, Stat, Period}. The stale alarm reads
    its metric through FILL(m, 0) (issue 2026-10-08-fi-lifecycle-refresh-athena-load),
    so its metric sits in ``Metrics`` instead of the alarm's top level.
    """
    if "Metrics" not in props:
        return {"Namespace": props["Namespace"], "MetricName": props["MetricName"],
                "Dimensions": props["Dimensions"], "Stat": props["Statistic"],
                "Period": props["Period"]}
    stats = [m["MetricStat"] for m in props["Metrics"] if "MetricStat" in m]
    assert len(stats) == 1, props["Metrics"]
    (stat,) = stats
    return {**stat["Metric"], "Stat": stat["Stat"], "Period": stat["Period"]}


def _operator_topic(template: dict) -> tuple[str, dict]:
    topics = [
        (k, v) for k, v in _of_type(template, "AWS::SNS::Topic").items()
        if v["Properties"].get("TopicName") == _TOPIC_NAME
    ]
    assert len(topics) == 1, f"expected one {_TOPIC_NAME} topic, got {len(topics)}"
    return topics[0]


def _fi_function_env(template: dict) -> dict:
    fns = [
        v for k, v in _of_type(template, "AWS::Lambda::Function").items()
        if k.startswith("FleetIntelligenceFunction")
    ]
    assert len(fns) == 1
    return fns[0]["Properties"]["Environment"]["Variables"]


# --------------------------------------------------------------------------- #
# 1-2. The alarms and what they read
# --------------------------------------------------------------------------- #
def test_exactly_the_expected_refresh_alarms_exist(ui_template) -> None:
    assert set(_fi_alarms(ui_template)) == set(_EXPECTED_ALARMS)


def test_every_fi_cache_has_a_stale_alarm(ui_template) -> None:
    """Each cache the FI function refreshes on a schedule (lifecycle, recall, warranty,
    adp-rollup) has a staleness alarm; the failing alarms alone page nobody when a run
    writes no record."""
    stale = {n for n, p in _fi_alarms(ui_template).items() if p["TreatMissingData"] == "breaching"}
    assert stale == {
        f"{_UI_STACK}-fi-lifecycle-views-stale",
        f"{_UI_STACK}-fi-recall-cache-stale",
        f"{_UI_STACK}-fi-warranty-cache-stale",
        f"{_UI_STACK}-fi-adp-rollup-views-stale",
    }


@pytest.mark.parametrize("alarm_name", sorted(_EXPECTED_ALARMS))
def test_alarm_reads_the_refresh_metric_with_the_pinned_evaluation(ui_template, alarm_name) -> None:
    metric, period, threshold, operator, missing = _EXPECTED_ALARMS[alarm_name]
    props = _fi_alarms(ui_template)[alarm_name]
    stat = _stat(props)
    assert stat["Namespace"] == _NAMESPACE
    assert stat["MetricName"] == metric
    assert stat["Dimensions"] == [{"Name": "Stage", "Value": _STAGE}]
    assert stat["Stat"] == "Sum"
    assert stat["Period"] == period
    assert props["Threshold"] == threshold
    assert props["ComparisonOperator"] == operator
    assert props["EvaluationPeriods"] == 1
    assert props["DatapointsToAlarm"] == 1
    assert props["TreatMissingData"] == missing
    assert props.get("ActionsEnabled", True) is True


def test_alarm_stage_dimension_is_the_stage_the_handler_stamps(ui_template) -> None:
    """The handler's EMF record carries Stage = ADP_STAGE; the alarms filter on it."""
    assert _fi_function_env(ui_template)["ADP_STAGE"] == _STAGE
    for props in _fi_alarms(ui_template).values():
        assert _stat(props)["Dimensions"] == [
            {"Name": "Stage", "Value": _fi_function_env(ui_template)["ADP_STAGE"]}
        ]


def test_alarm_metrics_are_ones_the_handler_emits(ui_template) -> None:
    """Cross-boundary pin: read the handler's constants out of index.py (by AST,
    without importing it) so renaming a metric on one side and updating only that
    side's own test still fails here. The literal checks above stay, so a rename
    on both sides at once is still a deliberate two-file change.

    The emitted set is a rule, not a count: main's metrics plus exactly stage D's
    named additions and the ADP rollup pair (spec 2026-10-27-fi-sweep-cms-backend T1.2b;
    user answer, 2026-10-14 and 2026-10-27). Dropping a metric or adding an
    unnamed one fails."""
    import ast  # noqa: PLC0415

    src = (_DEPLOYMENT.parent / "services" / "fleet_intelligence" / "index.py").read_text()
    consts = {
        node.targets[0].id: node.value.value
        for node in ast.parse(src).body
        if isinstance(node, ast.Assign) and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
    }
    emitted = {v for k, v in consts.items() if k.startswith("_METRIC_")}
    assert consts["_METRICS_NAMESPACE"] == _NAMESPACE
    expected = (_MAIN_EMITTED_METRICS | _STAGE_D_EMITTED_METRICS | _STAGE_E_EMITTED_METRICS
                | _OTA_RECALL_INDEX_EMITTED_METRICS)
    assert emitted == expected, {"missing": sorted(expected - emitted), "unnamed": sorted(emitted - expected)}
    for name, props in _fi_alarms(ui_template).items():
        stat = _stat(props)
        assert stat["Namespace"] == consts["_METRICS_NAMESPACE"], name
        assert stat["MetricName"] in emitted, (name, stat["MetricName"], emitted)


@pytest.mark.parametrize("alarm_name", _STALE_ALARMS)
def test_stale_alarm_counts_a_missing_record_as_zero(ui_template, alarm_name) -> None:
    """FILL(m, 0), not a plain metric: with a plain one, CloudWatch evaluates on the last
    real datapoint in its wider evaluation range and ignores missing-data=breaching, so a
    schedule that stopped writing records could alarm only after the pages answer 503."""
    props = _fi_alarms(ui_template)[alarm_name]
    assert "MetricName" not in props
    expressions = [m for m in props["Metrics"] if "Expression" in m]
    assert len(expressions) == 1 and len(props["Metrics"]) == 2, props["Metrics"]
    (expr,) = expressions
    assert expr["Expression"] == "FILL(m, 0)" and expr["ReturnData"] is True
    (inner,) = [m for m in props["Metrics"] if "MetricStat" in m]
    assert inner["Id"] == "m" and inner["ReturnData"] is False


# --------------------------------------------------------------------------- #
# 3. Actions
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("alarm_name", sorted(_EXPECTED_ALARMS))
def test_alarm_and_ok_actions_are_exactly_the_operator_topic(ui_template, alarm_name) -> None:
    topic_id, _ = _operator_topic(ui_template)
    props = _fi_alarms(ui_template)[alarm_name]
    assert props.get("AlarmActions") == [{"Ref": topic_id}]
    assert props.get("OKActions") == [{"Ref": topic_id}]
    assert "InsufficientDataActions" not in props


# --------------------------------------------------------------------------- #
# 4. The topic can receive CloudWatch alarm actions
# --------------------------------------------------------------------------- #
def test_operator_topic_uses_a_key_in_this_stack_not_the_aws_managed_key(ui_template) -> None:
    _, topic = _operator_topic(ui_template)
    key_ref = topic["Properties"]["KmsMasterKeyId"]
    assert "alias/aws/sns" not in json.dumps(key_ref)
    assert isinstance(key_ref, dict) and set(key_ref) == {"Fn::GetAtt"}, key_ref
    key_id, attr = key_ref["Fn::GetAtt"]
    assert attr == "Arn"
    assert ui_template["Resources"][key_id]["Type"] == "AWS::KMS::Key"


def test_operator_topic_key_lets_cloudwatch_use_it_for_this_account_only(ui_template) -> None:
    _, topic = _operator_topic(ui_template)
    key = ui_template["Resources"][topic["Properties"]["KmsMasterKeyId"]["Fn::GetAtt"][0]]
    assert key["Properties"]["EnableKeyRotation"] is True
    statements = key["Properties"]["KeyPolicy"]["Statement"]
    cw = [s for s in statements if s.get("Principal") == {"Service": "cloudwatch.amazonaws.com"}]
    assert len(cw) == 1, cw
    stmt = cw[0]
    assert stmt["Effect"] == "Allow"
    actions = stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]]
    assert sorted(actions) == ["kms:Decrypt", "kms:GenerateDataKey*"]
    assert stmt["Resource"] == "*"
    assert stmt["Condition"] == {"StringEquals": {"aws:SourceAccount": _ACCOUNT}}


def test_no_topic_policy_replaces_the_default_on_the_operator_topic(ui_template) -> None:
    """A TopicPolicy REPLACES the default policy; one holding only a TLS Deny (what
    ``enforce_ssl=True`` or a bare ``add_to_resource_policy`` produce) blocks
    CloudWatch from publishing. If a policy is ever needed here it must carry an
    Allow for cloudwatch.amazonaws.com sns:Publish, and this test must be changed
    deliberately to check that instead."""
    topic_id, _ = _operator_topic(ui_template)
    for policy in _of_type(ui_template, "AWS::SNS::TopicPolicy").values():
        assert {"Ref": topic_id} not in policy["Properties"]["Topics"], (
            "a topic policy now replaces the operator topic's default policy"
        )
