"""Synth guards for the FI lifecycle refresh cadence and the alarms sized to it.

Issue: issues/2026-10-08-fi-lifecycle-refresh-athena-load/.

The refresh ran every 10 minutes: 95% of the account's Athena queries, 2.2 TB of scans
a day, and runs near the top of the hour waited minutes in Athena's (regional) queue.
It now runs hourly at a fixed minute away from the busy windows. What this file pins,
against the synthesized ``cms-staging-ui`` template:

1. The rule is ``cron(50 * * * ? *)``: hourly, at a minute outside the start of the hour
   (:00-:14) and half past (:28-:34), where AWS says Athena's queue is busiest and
   where every long wait measured on 2026-10-08 fell.
2. Runs can't overlap: the interval is longer than the function timeout.
3. Each refresh alarm's period spans a run interval plus the function timeout, so no
   period is empty while the schedule runs (an empty period flaps an alarm to OK, or
   falsely to stale).
4. The stale alarm fires with at least one run interval to spare before the pages
   answer 503 (``lifecycle_cache.MAX_AGE_SECONDS``), and one failed run between two
   successes can't trip it.
5. The failing alarm still means "2 of about 3 runs failed".
6. The 503 message tells the reader the real cadence.

Run from deployment/:
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_refresh_cadence.py -q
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
_REPO = _DEPLOYMENT.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS), str(_REPO)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_UI_STACK = f"cms-{_STAGE}-ui"
_REFRESH_INPUT = {"fleetIntelligenceTask": "refresh-lifecycle-cache"}
_FAILING = f"{_UI_STACK}-fi-lifecycle-refresh-failing"
_SCOPES = f"{_UI_STACK}-fi-lifecycle-scopes-not-computed"
_STALE = f"{_UI_STACK}-fi-lifecycle-views-stale"

# Busy windows of the hour (minutes, inclusive): the start of the hour and half past.
_BUSY_MINUTES = [range(0, 15), range(28, 35)]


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


def _refresh_rule(template: dict) -> dict:
    rules = [
        v["Properties"] for v in _of_type(template, "AWS::Events::Rule").values()
        if any(json.loads(t.get("Input", "{}")) == _REFRESH_INPUT
               for t in v["Properties"].get("Targets", []))
    ]
    assert len(rules) == 1, f"expected one lifecycle refresh rule, got {len(rules)}"
    return rules[0]


def _interval_seconds(expression: str) -> int:
    """Seconds between runs for an hourly cron or a rate() expression; else fail."""
    m = re.fullmatch(r"cron\((\d{1,2}) \* \* \* \? \*\)", expression)
    if m:
        return 3600
    m = re.fullmatch(r"rate\((\d+) (minute|minutes|hour|hours)\)", expression)
    assert m, f"unrecognised schedule {expression!r}"
    return int(m.group(1)) * (60 if m.group(2).startswith("minute") else 3600)


def _alarms(template: dict) -> dict[str, dict]:
    return {
        v["Properties"]["AlarmName"]: v["Properties"]
        for v in _of_type(template, "AWS::CloudWatch::Alarm").values()
        if isinstance(v["Properties"].get("AlarmName"), str)
        and "-fi-lifecycle-" in v["Properties"]["AlarmName"]
    }


def _period(props: dict) -> int:
    """An alarm's period, plain or behind a math expression (the stale alarm's FILL)."""
    if "Period" in props:
        return props["Period"]
    (stat,) = [m["MetricStat"] for m in props["Metrics"] if "MetricStat" in m]
    return stat["Period"]


def _fi_function(template: dict) -> dict:
    fns = [v["Properties"] for k, v in _of_type(template, "AWS::Lambda::Function").items()
           if k.startswith("FleetIntelligenceFunction")]
    assert len(fns) == 1
    return fns[0]


def test_lifecycle_refresh_runs_hourly_at_minute_50(ui_template) -> None:
    assert _refresh_rule(ui_template)["ScheduleExpression"] == "cron(50 * * * ? *)"


def test_refresh_minute_is_fixed_and_outside_the_busy_windows(ui_template) -> None:
    expression = _refresh_rule(ui_template)["ScheduleExpression"]
    m = re.fullmatch(r"cron\((\d{1,2}) \* \* \* \? \*\)", expression)
    assert m, f"a rate() starts at whatever minute the rule was created: {expression!r}"
    minute = int(m.group(1))
    assert not any(minute in window for window in _BUSY_MINUTES), minute


def test_runs_cannot_overlap(ui_template) -> None:
    interval = _interval_seconds(_refresh_rule(ui_template)["ScheduleExpression"])
    assert interval > _fi_function(ui_template)["Timeout"]


@pytest.mark.parametrize("name", [_FAILING, _SCOPES, _STALE])
def test_each_refresh_alarm_period_spans_a_run_interval(ui_template, name) -> None:
    """No period can be empty while the schedule runs.

    A run's record is stamped when it ends, up to the function timeout after it starts,
    so two records can be as much as the interval plus the timeout apart. A window
    shorter than that can hold no record: the stale alarm then fires falsely and the
    not-breaching ones flap to OK.
    """
    interval = _interval_seconds(_refresh_rule(ui_template)["ScheduleExpression"])
    timeout = _fi_function(ui_template)["Timeout"]
    props = _alarms(ui_template)[name]
    assert _period(props) * props["EvaluationPeriods"] >= interval + timeout, _period(props)


def test_stale_alarm_fires_a_run_before_the_pages_go_dark(ui_template) -> None:
    from services.fleet_intelligence import lifecycle_cache  # noqa: PLC0415

    interval = _interval_seconds(_refresh_rule(ui_template)["ScheduleExpression"])
    stale = _alarms(ui_template)[_STALE]
    # Worst case the alarm sees its window only one period after the last success.
    alarm_after = _period(stale) * stale["EvaluationPeriods"] + interval
    assert alarm_after <= lifecycle_cache.MAX_AGE_SECONDS - interval
    assert stale["TreatMissingData"] == "breaching"


def test_one_failed_run_cannot_trip_the_stale_alarm(ui_template) -> None:
    """Around one failed run the two successes are two intervals apart plus up to a
    run's length (and ingestion). The stale window must be longer, or a single failed
    run pages ALARM then OK (review cycle 2, S1)."""
    interval = _interval_seconds(_refresh_rule(ui_template)["ScheduleExpression"])
    timeout = _fi_function(ui_template)["Timeout"]
    stale = _alarms(ui_template)[_STALE]
    assert _period(stale) * stale["EvaluationPeriods"] >= 2 * interval + timeout


def test_failing_alarm_means_two_of_about_three_runs(ui_template) -> None:
    interval = _interval_seconds(_refresh_rule(ui_template)["ScheduleExpression"])
    failing = _alarms(ui_template)[_FAILING]
    assert _period(failing) // interval == 3 and failing["Threshold"] == 2


def test_unavailable_message_states_the_real_cadence() -> None:
    from services.fleet_intelligence import index  # noqa: PLC0415

    assert "every hour" in index._UNAVAILABLE_MESSAGE
    assert "10 minutes" not in index._UNAVAILABLE_MESSAGE



# --------------------------------------------------------------------------- #
# Recall / warranty cache staleness (issue 2026-10-16-recall-cache-no-staleness-alarm)
# --------------------------------------------------------------------------- #
_RECALL_INPUT = {"fleetIntelligenceTask": "refresh-recall-cache"}
_RECALL_STALE = (f"{_UI_STACK}-fi-recall-cache-stale", f"{_UI_STACK}-fi-warranty-cache-stale")


def _recall_rule(template: dict) -> dict:
    rules = [
        v["Properties"] for v in _of_type(template, "AWS::Events::Rule").values()
        if any(json.loads(t.get("Input", "{}")) == _RECALL_INPUT
               for t in v["Properties"].get("Targets", []))
    ]
    assert len(rules) == 1, f"expected one recall refresh rule, got {len(rules)}"
    return rules[0]


def _all_alarms(template: dict) -> dict[str, dict]:
    return {
        v["Properties"]["AlarmName"]: v["Properties"]
        for v in _of_type(template, "AWS::CloudWatch::Alarm").values()
        if isinstance(v["Properties"].get("AlarmName"), str)
    }


@pytest.mark.parametrize("name", _RECALL_STALE)
def test_one_failed_recall_run_cannot_trip_its_stale_alarm(ui_template, name) -> None:
    interval = _interval_seconds(_recall_rule(ui_template)["ScheduleExpression"])
    timeout = _fi_function(ui_template)["Timeout"]
    stale = _all_alarms(ui_template)[name]
    assert _period(stale) * stale["EvaluationPeriods"] >= 2 * interval + timeout


@pytest.mark.parametrize("name", _RECALL_STALE)
def test_recall_stale_alarm_fires_a_run_before_the_pages_go_dark(ui_template, name) -> None:
    from services.fleet_intelligence import recall_source  # noqa: PLC0415

    interval = _interval_seconds(_recall_rule(ui_template)["ScheduleExpression"])
    stale = _all_alarms(ui_template)[name]
    alarm_after = _period(stale) * stale["EvaluationPeriods"] + interval
    assert alarm_after <= recall_source.RECALL_MAX_AGE_SECONDS - interval
    assert stale["TreatMissingData"] == "breaching"
