"""Synth guards for the DashboardAggregates refresher Lambda, rule, role, and alarms.

Pins:
1. The role has exactly two DynamoDB statements: Scan on five tables (no index),
   GetItem/PutItem/DeleteItem on the cache table with a LeadingKeys condition.
2. No statement grants on a resource ending ``/index/*`` or ``table/*``.
3. The function's handler, runtime (python3.12), timeout (840 s, below the
   15-minute schedule), memory (1024 MB), and the seven env keys and their values.
4. The EventBridge rule fires every 15 minutes and targets the function.
5. Three alarms — refresh-failing, scopes-not-computed, stale — with exact
   metric/45-minute window/threshold/missing-data and AlarmActions/OKActions on
   the operator topic.

All identifiers are synthetic; the account is the AWS-documentation placeholder.

Run from deployment/:
    ../.venv/bin/python -m pytest stacks/tests/test_ui_stack_dashboard_aggregates.py -q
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
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"
_NAMESPACE = "CMS/DashboardAggregates"
_HANDLER = "dashboard_aggregates.refresh_handler"
_TOPIC_NAME = f"{_UI_STACK}-security-operators"
_TABLE_PFX = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/"

_EXPECTED_SCAN_TABLES = {
    f"cms-{_STAGE}-storage-vehicles",
    f"cms-{_STAGE}-storage-fleets",
    f"cms-{_STAGE}-storage-safety-events",
    f"cms-{_STAGE}-storage-maintenance-alerts",
}
_EXPECTED_CACHE_TABLE = f"cms-{_STAGE}-storage-dashboard-metrics-cache"

# alarm name -> (metric, period_s, threshold, operator, missing)
# Windows are 45 minutes = three runs of the 15-minute schedule (user decision
# 2026-10-07); the stale alarm fires 45 minutes before the 90-minute MAX_AGE_S.
_EXPECTED_ALARMS = {
    f"{_UI_STACK}-dashboard-aggregates-refresh-failing": (
        "RefreshFailed", 2700, 2, "GreaterThanOrEqualToThreshold", "notBreaching",
    ),
    f"{_UI_STACK}-dashboard-aggregates-scopes-not-computed": (
        "ScopesNotComputed", 2700, 1, "GreaterThanOrEqualToThreshold", "notBreaching",
    ),
    f"{_UI_STACK}-dashboard-aggregates-stale": (
        "RefreshSucceeded", 2700, 1, "LessThanThreshold", "breaching",
    ),
}


def _resolve(node):
    if isinstance(node, str):
        return node
    if isinstance(node, dict) and "Fn::Join" in node:
        sep, parts = node["Fn::Join"]
        return sep.join(_resolve(p) for p in parts)
    if node == {"Ref": "AWS::Partition"}:
        return "aws"
    return json.dumps(node)


def _as_list(v):
    return v if isinstance(v, list) else [v]


@pytest.fixture(scope="module")
def ui_template() -> dict:
    from aws_cdk import App, Environment

    from stacks.ui_stack import UIStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    app = App(context={})
    UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
    raw = app.synth().get_stack_by_name(_UI_STACK).template
    return json.loads(json.dumps(raw))


def _of_type(template: dict, cfn_type: str) -> dict:
    return {k: v for k, v in template["Resources"].items() if v["Type"] == cfn_type}


def _da_fn(template: dict) -> tuple[str, dict]:
    fns = [
        (k, v) for k, v in _of_type(template, "AWS::Lambda::Function").items()
        if v["Properties"].get("Handler") == _HANDLER
    ]
    assert len(fns) == 1, f"expected one function with handler {_HANDLER!r}, got {len(fns)}"
    return fns[0]


def _da_role_statements(template: dict) -> list[dict]:
    """All statements from the AWS::IAM::Policy attached to the DA role."""
    _, fn = _da_fn(template)
    role_id = fn["Properties"]["Role"]["Fn::GetAtt"][0]
    policies = [
        v for v in _of_type(template, "AWS::IAM::Policy").values()
        if any(
            isinstance(r, dict) and r.get("Ref") == role_id
            for r in v["Properties"].get("Roles", [])
        )
    ]
    stmts: list[dict] = []
    for p in policies:
        stmts.extend(p["Properties"]["PolicyDocument"]["Statement"])
    return stmts


def _da_alarms(template: dict) -> dict[str, dict]:
    return {
        v["Properties"]["AlarmName"]: v["Properties"]
        for v in _of_type(template, "AWS::CloudWatch::Alarm").values()
        if isinstance(v["Properties"].get("AlarmName"), str)
        and "-dashboard-aggregates-" in v["Properties"]["AlarmName"]
    }


def _operator_topic(template: dict) -> tuple[str, dict]:
    topics = [
        (k, v) for k, v in _of_type(template, "AWS::SNS::Topic").items()
        if v["Properties"].get("TopicName") == _TOPIC_NAME
    ]
    assert len(topics) == 1, f"expected one {_TOPIC_NAME} topic, got {len(topics)}"
    return topics[0]


# ---------------------------------------------------------------------------
# 1. Role DynamoDB statements
# ---------------------------------------------------------------------------

def test_role_has_exactly_three_dynamodb_statements(ui_template: dict) -> None:
    stmts = _da_role_statements(ui_template)
    ddb = [s for s in stmts if any(
        "dynamodb:" in a for a in _as_list(s.get("Action", ""))
    )]
    assert len(ddb) == 3, [s.get("Action") for s in ddb]


_TRIPS_TABLE = f"cms-{_STAGE}-storage-trips"
_TRIPS_TOTALS_INDEX = "vehicleId-tripTotals-index"


def test_trips_read_is_query_on_totals_index_only(ui_template: dict) -> None:
    """F1 (spec 2026-12-19-cost-defects-f1-f2): the role reads trips only by
    dynamodb:Query on the thin totals index. No statement grants any action on the
    trips table itself, so the ~350M-units-a-week Scan can't come back.

    Mutants caught: "trips" back in the Scan list; Query on the table ARN or
    index/*; Scan added to the Query statement; Query on another trips index.
    """
    stmts = _da_role_statements(ui_template)
    trips_stmts = [s for s in stmts
                   if any(_TRIPS_TABLE in _resolve(r) for r in _as_list(s.get("Resource", "")))]
    assert len(trips_stmts) == 1, trips_stmts
    (q,) = trips_stmts
    assert set(_as_list(q["Action"])) == {"dynamodb:Query"}, q["Action"]
    assert q.get("Effect", "Allow") == "Allow"
    assert {_resolve(r) for r in _as_list(q["Resource"])} == {
        f"{_TABLE_PFX}{_TRIPS_TABLE}/index/{_TRIPS_TOTALS_INDEX}"}


def test_reader_projects_exactly_the_index_attributes() -> None:
    """The refresher's ProjectionExpression names exactly the totals index's keys and
    INCLUDE list: a field outside the index would read as absent (0 miles)."""
    import importlib.util
    from pathlib import Path
    from stacks._trips_indexes import TRIPS_TOTALS_ATTRIBUTES  # noqa: PLC0415

    main_api = Path(__file__).resolve().parents[3] / "modules/cms_ui/source/handlers/main_api"
    sys.path.insert(0, str(main_api))
    try:
        spec = importlib.util.spec_from_file_location("_da_names", main_api / "dashboard_aggregates.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(main_api))
    assert set(mod._TRIP_NAMES.values()) == {"vehicleId", *TRIPS_TOTALS_ATTRIBUTES}
    src = (main_api / "dashboard_aggregates.py").read_text()
    assert "_os.environ['TRIPS_TOTALS_INDEX_NAME']" in src   # no default index name


def test_function_env_names_the_totals_index(ui_template: dict) -> None:
    _, fn = _da_fn(ui_template)
    env = fn["Properties"]["Environment"]["Variables"]
    assert env["TRIPS_TOTALS_INDEX_NAME"] == _TRIPS_TOTALS_INDEX
    assert env["TRIPS_TABLE_NAME"] == _TRIPS_TABLE


def test_scan_statement_actions_and_resources(ui_template: dict) -> None:
    stmts = _da_role_statements(ui_template)
    scan = next(
        (s for s in stmts if set(_as_list(s.get("Action", ""))) == {"dynamodb:Scan"}),
        None,
    )
    assert scan is not None, "no Scan-only statement found"
    resources = {_resolve(r) for r in _as_list(scan["Resource"])}
    assert resources == {_TABLE_PFX + t for t in _EXPECTED_SCAN_TABLES}, (
        f"scan resources mismatch:\n  got:  {resources}\n"
        f"  want: {{{', '.join(_TABLE_PFX + t for t in sorted(_EXPECTED_SCAN_TABLES))}}}"
    )


def test_cache_statement_actions_resource_and_condition(ui_template: dict) -> None:
    stmts = _da_role_statements(ui_template)
    want_actions = {"dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"}
    cache = next(
        (s for s in stmts if set(_as_list(s.get("Action", ""))) == want_actions),
        None,
    )
    assert cache is not None, f"no statement with actions {want_actions}"
    resources = {_resolve(r) for r in _as_list(cache["Resource"])}
    assert resources == {_TABLE_PFX + _EXPECTED_CACHE_TABLE}, resources
    cond = cache.get("Condition", {})
    leading = cond.get("ForAllValues:StringLike", {}).get("dynamodb:LeadingKeys")
    assert leading == ["dashboard_metrics_manifest", "dashboard_metrics#*"], leading


def test_no_role_statement_has_index_or_wildcard_table_resource(
    ui_template: dict,
) -> None:
    for stmt in _da_role_statements(ui_template):
        for r in _as_list(stmt.get("Resource", "")):
            r_str = _resolve(r)
            assert "/index/*" not in r_str, f"index wildcard in resource: {r_str}"
            assert not r_str.endswith("table/*"), f"wildcard table in resource: {r_str}"


# ---------------------------------------------------------------------------
# 2. Function
# ---------------------------------------------------------------------------

def test_function_handler_and_runtime(ui_template: dict) -> None:
    _, fn = _da_fn(ui_template)
    props = fn["Properties"]
    assert props["Handler"] == _HANDLER
    assert props["Runtime"] == "python3.12"


def test_function_timeout_and_memory(ui_template: dict) -> None:
    _, fn = _da_fn(ui_template)
    props = fn["Properties"]
    # Strictly below the 15-minute (900 s) schedule, so runs cannot overlap.
    assert props["Timeout"] == 840
    assert props["Timeout"] < 15 * 60
    assert props["MemorySize"] == 1024


def test_function_env_has_all_required_keys(ui_template: dict) -> None:
    _, fn = _da_fn(ui_template)
    env = fn["Properties"]["Environment"]["Variables"]
    required = {
        "VEHICLES_TABLE_NAME",
        "FLEETS_TABLE_NAME",
        "TRIPS_TABLE_NAME",
        "SAFETY_EVENTS_TABLE_NAME",
        "MAINTENANCE_ALERTS_TABLE_NAME",
        "DASHBOARD_METRICS_CACHE_TABLE",
        "DEPLOYMENT_STAGE",
    }
    missing = required - env.keys()
    assert not missing, f"env keys missing: {missing}"


def test_function_env_values_name_the_right_tables(ui_template: dict) -> None:
    """Each env var names its own table. Key presence alone let the maintenance
    variable point at the safety-events table with every IAM test still green
    (review cycle 1, area A W4, mutant r5)."""
    _, fn = _da_fn(ui_template)
    env = fn["Properties"]["Environment"]["Variables"]
    assert env["VEHICLES_TABLE_NAME"] == f"cms-{_STAGE}-storage-vehicles"
    assert env["FLEETS_TABLE_NAME"] == f"cms-{_STAGE}-storage-fleets"
    assert env["TRIPS_TABLE_NAME"] == f"cms-{_STAGE}-storage-trips"
    assert env["SAFETY_EVENTS_TABLE_NAME"] == f"cms-{_STAGE}-storage-safety-events"
    assert env["MAINTENANCE_ALERTS_TABLE_NAME"] == f"cms-{_STAGE}-storage-maintenance-alerts"
    assert env["DASHBOARD_METRICS_CACHE_TABLE"] == _EXPECTED_CACHE_TABLE


def test_function_deployment_stage_matches_stage(ui_template: dict) -> None:
    _, fn = _da_fn(ui_template)
    env = fn["Properties"]["Environment"]["Variables"]
    assert env["DEPLOYMENT_STAGE"] == _STAGE


# ---------------------------------------------------------------------------
# 3. EventBridge rule
# ---------------------------------------------------------------------------

def test_rule_targets_function_on_a_15_minute_schedule(ui_template: dict) -> None:
    fn_id, _ = _da_fn(ui_template)
    fn_arn = {"Fn::GetAtt": [fn_id, "Arn"]}
    matching = [
        r for r in _of_type(ui_template, "AWS::Events::Rule").values()
        if any(t.get("Arn") == fn_arn for t in r["Properties"].get("Targets", []))
    ]
    assert len(matching) == 1, f"expected one rule targeting {fn_id}, got {len(matching)}"
    assert matching[0]["Properties"]["ScheduleExpression"] == "rate(15 minutes)"


# ---------------------------------------------------------------------------
# 4. Alarms
# ---------------------------------------------------------------------------

def test_exactly_three_dashboard_alarms_exist(ui_template: dict) -> None:
    assert set(_da_alarms(ui_template)) == set(_EXPECTED_ALARMS)


@pytest.mark.parametrize("alarm_name", sorted(_EXPECTED_ALARMS))
def test_alarm_metric_and_evaluation(ui_template: dict, alarm_name: str) -> None:
    metric, period, threshold, operator, missing = _EXPECTED_ALARMS[alarm_name]
    props = _da_alarms(ui_template)[alarm_name]
    assert props["Namespace"] == _NAMESPACE, alarm_name
    assert props["MetricName"] == metric, alarm_name
    assert props["Dimensions"] == [{"Name": "Stage", "Value": _STAGE}], alarm_name
    assert props["Statistic"] == "Sum", alarm_name
    assert props["Period"] == period, alarm_name
    assert props["Threshold"] == threshold, alarm_name
    assert props["ComparisonOperator"] == operator, alarm_name
    assert props["EvaluationPeriods"] == 1, alarm_name
    assert props["DatapointsToAlarm"] == 1, alarm_name
    assert props["TreatMissingData"] == missing, alarm_name


@pytest.mark.parametrize("alarm_name", sorted(_EXPECTED_ALARMS))
def test_alarm_actions_are_exactly_the_operator_topic(
    ui_template: dict, alarm_name: str
) -> None:
    topic_id, _ = _operator_topic(ui_template)
    props = _da_alarms(ui_template)[alarm_name]
    assert props["AlarmActions"] == [{"Ref": topic_id}], alarm_name
    assert props["OKActions"] == [{"Ref": topic_id}], alarm_name
    assert "InsufficientDataActions" not in props, alarm_name



# ---------------------------------------------------------------------------
# 5. EMF constants cross-check (step 1)
# ---------------------------------------------------------------------------

def test_refresher_alarm_namespace_and_metric_names_equal_da_constants(
    ui_template: dict,
) -> None:
    """Each refresher alarm's Namespace and MetricName must equal the constants
    in dashboard_aggregates.py, loaded by file path so no package import is needed.
    """
    import importlib.util as _ilu

    _da_path = (
        Path(__file__).resolve().parents[3]
        / "modules/cms_ui/source/handlers/main_api/dashboard_aggregates.py"
    )
    # dashboard_aggregates.py imports trip_units at module level; add the handler
    # dir to sys.path so that import resolves without installing the package.
    _handler_dir = str(_da_path.parent)
    if _handler_dir not in sys.path:
        sys.path.insert(0, _handler_dir)
    _spec = _ilu.spec_from_file_location("_da_consts", _da_path)
    _da = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_da)

    alarms = _da_alarms(ui_template)
    for alarm_name, props in alarms.items():
        assert props["Namespace"] == _da._EMF_NAMESPACE, (
            f"{alarm_name}: Namespace {props['Namespace']!r} != "
            f"_EMF_NAMESPACE {_da._EMF_NAMESPACE!r}"
        )
        # C2(a): each alarm's dimension name must equal _METRIC_DIMENSION.
        assert props["Dimensions"][0]["Name"] == _da._METRIC_DIMENSION, (
            f"{alarm_name}: Dimensions[0]['Name'] {props['Dimensions'][0]['Name']!r} != "
            f"_METRIC_DIMENSION {_da._METRIC_DIMENSION!r}"
        )

    alarm_metrics = {props["MetricName"] for props in alarms.values()}
    assert alarm_metrics == {
        _da._METRIC_REFRESH_SUCCEEDED,
        _da._METRIC_REFRESH_FAILED,
        _da._METRIC_SCOPES_NOT_COMPUTED,
    }, f"alarm metrics {alarm_metrics!r} differ from DA constants"
