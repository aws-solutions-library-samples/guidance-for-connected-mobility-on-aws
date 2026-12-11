"""Synth guards for the FI internal groundings route (spec 2026-11-02-fi-ground-book-return
D10f, D10g, task 11.6b).

What this file pins, against the synthesized ``cms-staging-ui`` template:

1. The resource policy's single DENY names exactly {auto-approver ARN, sim-operator ARN}
   (order-insensitive), no Allow statement.
2. The internal API carries exactly two IAM-authorized POST methods: moves and groundings.
   Lambda permissions name only those two routes.
3. The FI Lambda env carries ``AVX_SIM_OPERATOR_ROLE_ARN`` ending
   ``:role/vsa-<stage>-avx-sim-operator-<region>``.
4. ``SimOperatorStaleAlarm``: FILL(m, 0) math expression, period 10800 s, threshold 1,
   LessThanThreshold, BREACHING on missing data, ``SimOperatorRunCompleted`` metric, same
   namespace/dimension/actions as the errors alarm.

Mutants caught here:
- P1 add a third ARN to the condition   → test_policy_condition_arns_exact fails
- P2 condition back to auto-approver alone → test_policy_condition_arns_exact fails
- P3 groundings method AuthorizationType NONE → test_groundings_method_is_iam_authorized fails
- P4 stale alarm NOT_BREACHING → test_stale_alarm_missing_data_is_breaching fails

Run from deployment/:
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_internal_groundings.py -q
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

_AUTO_APPROVER_ARN = f"arn:aws:iam::{_ACCOUNT}:role/vsa-{_STAGE}-avx-auto-approver-{_REGION}"
_SIM_OP_ARN = f"arn:aws:iam::{_ACCOUNT}:role/vsa-{_STAGE}-avx-sim-operator-{_REGION}"
_MOVES_PATH = "/api/v1/fleet-intelligence/internal/moves"
_GROUNDINGS_PATH = "/api/v1/fleet-intelligence/internal/groundings"
_STALE_ALARM_NAME = f"{_UI_STACK}-sim-operator-stale"
_ERRORS_ALARM_NAME = f"{_UI_STACK}-sim-operator-errors"


@pytest.fixture(scope="module")
def tpl() -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    app = App(context={})
    UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
    raw = app.synth().get_stack_by_name(_UI_STACK).template
    return json.loads(json.dumps(raw))


def _of_type(t: dict, cfn_type: str) -> dict:
    return {k: v for k, v in t["Resources"].items() if v["Type"] == cfn_type}


def _apis(t: dict) -> dict:
    return {v["Properties"]["Name"]: (k, v) for k, v in _of_type(t, "AWS::ApiGateway::RestApi").items()}


def _internal(t: dict) -> tuple:
    apis = _apis(t)
    assert f"{_UI_STACK}-fi-internal-api" in apis, sorted(apis)
    return apis[f"{_UI_STACK}-fi-internal-api"]


def _path_of(t: dict, resource_id: str, api_id: str) -> str:
    parts = []
    res = t["Resources"]
    node = resource_id
    while True:
        r = res[node]["Properties"]
        parts.append(r["PathPart"])
        parent = r["ParentId"]
        if isinstance(parent, dict) and "Fn::GetAtt" in parent and parent["Fn::GetAtt"][0] == api_id:
            break
        node = parent["Ref"]
    return "/" + "/".join(reversed(parts))


def _methods_of(t: dict, api_id: str) -> list:
    return [m for m in _of_type(t, "AWS::ApiGateway::Method").values()
            if m["Properties"]["RestApiId"] == {"Ref": api_id}]


def _fi_function_id(t: dict) -> str:
    (fi,) = [k for k, v in _of_type(t, "AWS::Lambda::Function").items()
             if "AVX_ACTIONS_TABLE_NAME" in v["Properties"].get("Environment", {}).get("Variables", {})]
    return fi


def _fi_env(t: dict) -> dict:
    fi = _fi_function_id(t)
    return t["Resources"][fi]["Properties"]["Environment"]["Variables"]


def _alarm(t: dict, name: str) -> dict:
    matching = [v["Properties"] for v in _of_type(t, "AWS::CloudWatch::Alarm").values()
                if v["Properties"].get("AlarmName") == name]
    assert len(matching) == 1, f"expected one alarm {name!r}, got {len(matching)}"
    return matching[0]


def _operator_topic_ref(t: dict) -> dict:
    topic_name = f"{_UI_STACK}-security-operators"
    topics = [k for k, v in _of_type(t, "AWS::SNS::Topic").items()
              if v["Properties"].get("TopicName") == topic_name]
    assert len(topics) == 1, f"expected one {topic_name} topic, got {len(topics)}"
    return {"Ref": topics[0]}


# ---------------------------------------------------------------------------
# 1. Resource policy
# ---------------------------------------------------------------------------

def test_policy_condition_arns_exact(tpl):
    """Condition ARN list equals exactly {auto-approver, sim-operator} — order-insensitive.

    P1 (add third ARN) and P2 (condition back to auto-approver alone) caught here.
    """
    _, api = _internal(tpl)
    stmts = api["Properties"]["Policy"]["Statement"]
    assert len(stmts) == 1, stmts
    arns = stmts[0]["Condition"]["StringNotEquals"]["aws:PrincipalArn"]
    # Spec 2026-11-10-quality-agent-sovd-reads D1 adds the AVX Tier 2 role.
    assert set(arns) == {_AUTO_APPROVER_ARN, _SIM_OP_ARN, f"arn:aws:iam::{_ACCOUNT}:role/vsa-{_STAGE}-tier2-scheduler-{_REGION}"}, (
        f"expected exactly {{{_AUTO_APPROVER_ARN!r}, {_SIM_OP_ARN!r}}}; got {set(arns)!r}"
    )


def test_policy_has_no_allow_statement(tpl):
    """Only a DENY; no Allow admission (resource policy mechanics: Deny wins, no Allow needed)."""
    _, api = _internal(tpl)
    for stmt in api["Properties"]["Policy"]["Statement"]:
        assert stmt["Effect"] != "Allow", f"unexpected Allow statement: {stmt}"


def test_policy_sid_is_renamed(tpl):
    """Sid must be DenyEveryoneButTheAvxInternalCallers (not the old auto-approver-only name)."""
    _, api = _internal(tpl)
    (stmt,) = api["Properties"]["Policy"]["Statement"]
    assert stmt["Sid"] == "DenyEveryoneButTheAvxInternalCallers", stmt["Sid"]


# ---------------------------------------------------------------------------
# 2. Methods and Lambda permissions
# ---------------------------------------------------------------------------

def test_groundings_method_is_iam_authorized(tpl):
    """POST /api/v1/fleet-intelligence/internal/groundings exists with AuthorizationType AWS_IAM.

    P3 (AuthorizationType NONE on groundings) caught here.
    """
    api_id, _ = _internal(tpl)
    methods = [m for m in _methods_of(tpl, api_id) if m["Properties"]["HttpMethod"] != "OPTIONS"]
    paths = {_path_of(tpl, m["Properties"]["ResourceId"]["Ref"], api_id): m for m in methods}
    assert _GROUNDINGS_PATH in paths, (
        f"expected groundings at {_GROUNDINGS_PATH!r}; found paths: {sorted(paths)}"
    )
    props = paths[_GROUNDINGS_PATH]["Properties"]
    assert props["AuthorizationType"] == "AWS_IAM", (
        f"groundings method must be AWS_IAM; got {props['AuthorizationType']!r}"
    )


def test_internal_api_has_exactly_moves_and_groundings(tpl):
    """Exactly two IAM POST methods on the internal API: moves and groundings."""
    api_id, _ = _internal(tpl)
    methods = [m for m in _methods_of(tpl, api_id) if m["Properties"]["HttpMethod"] != "OPTIONS"]
    paths = {_path_of(tpl, m["Properties"]["ResourceId"]["Ref"], api_id) for m in methods}
    # Spec 2026-11-10-quality-agent-sovd-reads D1 adds the two diagnostic-reads routes.
    assert paths == {_MOVES_PATH, _GROUNDINGS_PATH, "/api/v1/fleet-intelligence/internal/diagnostic-reads", "/api/v1/fleet-intelligence/internal/diagnostic-reads/results"}, (
        f"internal API methods mismatch: {sorted(paths)}"
    )


def test_lambda_permissions_name_exactly_moves_and_groundings(tpl):
    """Exactly two Lambda permissions on the FI function for the internal API,
    one for each route. No wildcard, no test-invoke."""
    api_id, _ = _internal(tpl)
    perms = [v["Properties"] for v in _of_type(tpl, "AWS::Lambda::Permission").values()
             if api_id in json.dumps(v["Properties"].get("SourceArn"))]
    # Spec 2026-11-10-quality-agent-sovd-reads D1 adds the two diagnostic-reads routes.
    assert len(perms) == 4, (
        f"expected 2 Lambda permissions for internal API; got {len(perms)}: {perms}"
    )
    fi = _fi_function_id(tpl)
    path_tails = set()
    for perm in perms:
        assert perm["FunctionName"]["Fn::GetAtt"][0] == fi
        parts = perm["SourceArn"]["Fn::Join"][1]
        path_tails.add(parts[-1])
        assert "*" not in "".join(p for p in parts if isinstance(p, str)).split(":execute-api:")[-1]
    assert path_tails == {f"/POST{_MOVES_PATH}", f"/POST{_GROUNDINGS_PATH}",
                          "/POST" + "/api/v1/fleet-intelligence/internal/diagnostic-reads", "/POST" + "/api/v1/fleet-intelligence/internal/diagnostic-reads/results"}, path_tails


# ---------------------------------------------------------------------------
# 3. FI Lambda env
# ---------------------------------------------------------------------------

def test_fi_lambda_has_avx_sim_operator_role_arn(tpl):
    """AVX_SIM_OPERATOR_ROLE_ARN must be in the FI Lambda env, ending with the expected shape."""
    env = _fi_env(tpl)
    assert "AVX_SIM_OPERATOR_ROLE_ARN" in env, (
        "FI Lambda must carry AVX_SIM_OPERATOR_ROLE_ARN; "
        "internal_groundings.py reads it to check the caller."
    )
    arn = env["AVX_SIM_OPERATOR_ROLE_ARN"]
    suffix = f":role/vsa-{_STAGE}-avx-sim-operator-{_REGION}"
    assert arn.endswith(suffix), (
        f"AVX_SIM_OPERATOR_ROLE_ARN must end with {suffix!r}; got {arn!r}"
    )


def test_avx_sim_operator_role_arn_matches_expected(tpl):
    """Env value equals exactly the expected ARN (not just has the suffix)."""
    env = _fi_env(tpl)
    assert env["AVX_SIM_OPERATOR_ROLE_ARN"] == _SIM_OP_ARN, (
        f"expected {_SIM_OP_ARN!r}; got {env['AVX_SIM_OPERATOR_ROLE_ARN']!r}"
    )


# ---------------------------------------------------------------------------
# 4. SimOperatorStaleAlarm (D10g)
# ---------------------------------------------------------------------------

def test_stale_alarm_exists(tpl):
    _alarm(tpl, _STALE_ALARM_NAME)


def test_stale_alarm_metric_name_is_run_completed(tpl):
    props = _alarm(tpl, _STALE_ALARM_NAME)
    # The metric is behind FILL(m, 0), so it is in Metrics[].MetricStat.
    stats = [m["MetricStat"] for m in props.get("Metrics", []) if "MetricStat" in m]
    assert stats, "stale alarm must use a math expression (FILL)"
    (stat,) = stats
    assert stat["Metric"]["MetricName"] == "SimOperatorRunCompleted", (
        f"stale alarm must read SimOperatorRunCompleted; got {stat['Metric']['MetricName']!r}"
    )


def test_stale_alarm_period_is_three_hours(tpl):
    """Period 10800 s (3 h) in the MetricStat of the FILL expression's underlying metric."""
    props = _alarm(tpl, _STALE_ALARM_NAME)
    exprs = [m for m in props.get("Metrics", []) if "Expression" in m]
    assert exprs, "stale alarm must use a math expression"
    stats = [m["MetricStat"] for m in props.get("Metrics", []) if "MetricStat" in m]
    assert stats, "stale alarm must have a MetricStat entry inside Metrics"
    (stat,) = stats
    assert stat["Period"] == 10800, (
        f"stale alarm period must be 10800 s; got {stat['Period']!r}"
    )


def test_stale_alarm_threshold_and_operator(tpl):
    props = _alarm(tpl, _STALE_ALARM_NAME)
    assert props["Threshold"] == 1, props["Threshold"]
    assert props["ComparisonOperator"] == "LessThanThreshold", props["ComparisonOperator"]


def test_stale_alarm_missing_data_is_breaching(tpl):
    """P4 guard: NOT_BREACHING would silence the alarm when the job stops running."""
    props = _alarm(tpl, _STALE_ALARM_NAME)
    assert props["TreatMissingData"] == "breaching", (
        f"stale alarm must BREACH on missing data; got {props['TreatMissingData']!r}"
    )


def test_stale_alarm_namespace_and_dimension_match_errors_alarm(tpl):
    """Namespace and Stage dimension must equal the errors alarm's (both from _fi_refresh_metric)."""
    stale = _alarm(tpl, _STALE_ALARM_NAME)
    errors = _alarm(tpl, _ERRORS_ALARM_NAME)
    # Errors alarm has a plain metric; stale has FILL(m, 0) — extract from MetricStat.
    stale_stats = [m["MetricStat"] for m in stale.get("Metrics", []) if "MetricStat" in m]
    assert stale_stats
    stale_metric = stale_stats[0]["Metric"]
    assert stale_metric["Namespace"] == errors["Namespace"], (
        f"stale alarm namespace {stale_metric['Namespace']!r} != errors alarm {errors['Namespace']!r}"
    )
    stale_dims = {d["Name"]: d["Value"] for d in stale_metric.get("Dimensions", [])}
    errors_dims = {d["Name"]: d["Value"] for d in errors.get("Dimensions", [])}
    assert stale_dims == errors_dims, (
        f"stale alarm dimensions {stale_dims!r} != errors alarm dimensions {errors_dims!r}"
    )


def test_stale_alarm_actions_match_errors_alarm(tpl):
    """AlarmActions and OKActions must equal the errors alarm's (both notify operator topic)."""
    stale = _alarm(tpl, _STALE_ALARM_NAME)
    errors = _alarm(tpl, _ERRORS_ALARM_NAME)
    assert stale.get("AlarmActions") == errors.get("AlarmActions"), (
        f"stale AlarmActions {stale.get('AlarmActions')!r} != errors {errors.get('AlarmActions')!r}"
    )
    assert stale.get("OKActions") == errors.get("OKActions"), (
        f"stale OKActions {stale.get('OKActions')!r} != errors {errors.get('OKActions')!r}"
    )
    topic_ref = _operator_topic_ref(tpl)
    assert stale.get("AlarmActions") == [topic_ref]
    assert stale.get("OKActions") == [topic_ref]


# ---------------------------------------------------------------------------
# 4b. Additional stale alarm pins (W2: survived mutations before these tests)
# ---------------------------------------------------------------------------

def test_stale_alarm_fill_expression_is_fill_m_0(tpl):
    """FILL(m, 0), not FILL(m, 1). Mutation to FILL(m, 1) survived all three synth files.

    A Lambda timeout writes no metric; FILL(m, 0) counts it as a zero (not-completed run),
    keeping the stale alarm accurate. FILL(m, 1) would hide timeouts.
    """
    props = _alarm(tpl, _STALE_ALARM_NAME)
    exprs = [m for m in props.get("Metrics", []) if "Expression" in m]
    assert exprs, "stale alarm must use a FILL math expression (Metrics list with Expression key)"
    (expr,) = exprs
    assert expr["Expression"] == "FILL(m, 0)", (
        f"stale alarm FILL expression must be 'FILL(m, 0)'; got {expr['Expression']!r}. "
        "FILL(m, 1) would count Lambda timeouts (no metric written) as completed runs."
    )


def test_stale_alarm_inner_stat_is_sum(tpl):
    """Inner MetricStat Stat must be Sum (matches the EMF record's SimOperatorRunCompleted=0/1)."""
    props = _alarm(tpl, _STALE_ALARM_NAME)
    stats = [m["MetricStat"] for m in props.get("Metrics", []) if "MetricStat" in m]
    assert stats, "stale alarm must have a MetricStat entry inside Metrics"
    (stat,) = stats
    assert stat["Stat"] == "Sum", (
        f"stale alarm inner MetricStat must use Stat=Sum; got {stat['Stat']!r}"
    )


def test_stale_alarm_evaluation_periods_and_datapoints(tpl):
    """EvaluationPeriods=1 and DatapointsToAlarm=1: one missed period fires immediately."""
    props = _alarm(tpl, _STALE_ALARM_NAME)
    assert props.get("EvaluationPeriods") == 1, (
        f"stale alarm EvaluationPeriods must be 1; got {props.get('EvaluationPeriods')!r}"
    )
    assert props.get("DatapointsToAlarm") == 1, (
        f"stale alarm DatapointsToAlarm must be 1; got {props.get('DatapointsToAlarm')!r}"
    )
