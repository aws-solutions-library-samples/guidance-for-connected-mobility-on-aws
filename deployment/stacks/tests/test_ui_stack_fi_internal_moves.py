"""Synth guards for the internal move route (stage E task 8.2, U6).

AVX spec `2026-10-06-fi-rebalancing-stage-e`, `group8-notes.md` G8-D1 (its own REST API),
G8-D2 (one explicit Deny naming only the AVX auto-approver role, no Allow), G8-D3..D5 (the
FI Lambda's env and its two new reads). Against the synthesized ``cms-staging-ui`` template.

Run from deployment/:
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_internal_moves.py -q
"""
from __future__ import annotations

import fnmatch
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

# Expected values, written out (never read from ui_stack.py).
_AVX_ROLE_ARN = f"arn:aws:iam::{_ACCOUNT}:role/vsa-{_STAGE}-avx-auto-approver-{_REGION}"
_SIM_OP_ROLE_ARN = f"arn:aws:iam::{_ACCOUNT}:role/vsa-{_STAGE}-avx-sim-operator-{_REGION}"
_RULES_TABLE = f"vsa-{_STAGE}-avx-approval-rules"
_RULES_TABLE_ARN = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_RULES_TABLE}"
_BOUNDS_PARAM = f"/vsa/{_STAGE}/avx/fi-rebalancing/auto-approval-bounds"
_BOUNDS_PARAM_ARN = f"arn:aws:ssm:{_REGION}:{_ACCOUNT}:parameter{_BOUNDS_PARAM}"
_INTERNAL_PATH = "/api/v1/fleet-intelligence/internal/moves"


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


def _resolve(node):
    """Render intrinsics to strings: AWS::Partition → aws, any other Ref/GetAtt → '*'."""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return [_resolve(n) for n in node]
    if isinstance(node, dict):
        if node == {"Ref": "AWS::Partition"}:
            return "aws"
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(str(_resolve(p)) for p in parts)
        return "*"
    return node


def _apis(t: dict) -> dict:
    return {v["Properties"]["Name"]: (k, v) for k, v in _of_type(t, "AWS::ApiGateway::RestApi").items()}


def _internal(t: dict) -> tuple:
    apis = _apis(t)
    assert f"{_UI_STACK}-fi-internal-api" in apis, sorted(apis)
    return apis[f"{_UI_STACK}-fi-internal-api"]


def _path_of(t: dict, resource_id: str, api_id: str) -> str:
    """Walk AWS::ApiGateway::Resource parents up to the API root."""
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


# ---------------------------------------------------------------------------
# G8-D1 / G8-D2: the API and its resource policy
# ---------------------------------------------------------------------------

def test_the_resource_policy_is_exactly_one_deny_naming_only_the_avx_role(tpl):
    _, api = _internal(tpl)
    policy = api["Properties"]["Policy"]
    # Order-insensitive ARN list: convert condition value to a set for comparison.
    stmts = policy["Statement"]
    assert len(stmts) == 1, stmts
    stmt = stmts[0]
    condition_arns = stmt["Condition"]["StringNotEquals"]["aws:PrincipalArn"]
    # Spec 2026-11-10-quality-agent-sovd-reads D1 adds the AVX Tier 2 role.
    assert set(condition_arns) == {_AVX_ROLE_ARN, _SIM_OP_ROLE_ARN, f"arn:aws:iam::{_ACCOUNT}:role/vsa-{_STAGE}-tier2-scheduler-{_REGION}"}, condition_arns
    assert stmt == {
        "Sid": "DenyEveryoneButTheAvxInternalCallers",
        "Effect": "Deny",
        "Principal": {"AWS": "*"},
        "Action": "execute-api:Invoke",
        "Resource": "execute-api:/*",
        "Condition": {"StringNotEquals": {"aws:PrincipalArn": condition_arns}},
    }


def test_cmsapi_carries_no_resource_policy(tpl):
    """A policy on CMSAPI would gate every Cognito route on the public surface (G8-D1)."""
    apis = _apis(tpl)
    _, cmsapi = apis[f"{_UI_STACK}-api"]
    assert "Policy" not in cmsapi["Properties"]


def test_the_internal_api_has_one_method_post_moves_with_iam_authorization(tpl):
    api_id, _ = _internal(tpl)
    methods = [m for m in _methods_of(tpl, api_id) if m["Properties"]["HttpMethod"] != "OPTIONS"]
    # Moves and groundings: two POST methods, both IAM.
    # Spec 2026-11-10-quality-agent-sovd-reads D1 adds the two diagnostic-reads routes.
    assert len(methods) == 4, [m["Properties"].get("HttpMethod") for m in methods]
    for m in methods:
        assert m["Properties"]["HttpMethod"] == "POST"
        assert m["Properties"]["AuthorizationType"] == "AWS_IAM"
        assert "AuthorizerId" not in m["Properties"]
    paths = {_path_of(tpl, m["Properties"]["ResourceId"]["Ref"], api_id) for m in methods}
    assert paths == {_INTERNAL_PATH, "/api/v1/fleet-intelligence/internal/groundings", "/api/v1/fleet-intelligence/internal/diagnostic-reads", "/api/v1/fleet-intelligence/internal/diagnostic-reads/results"}


def _fi_function_id(tpl: dict) -> str:
    (fi,) = [k for k, v in _of_type(tpl, "AWS::Lambda::Function").items()
             if "AVX_ACTIONS_TABLE_NAME" in v["Properties"].get("Environment", {}).get("Variables", {})]
    return fi


def test_the_internal_method_invokes_the_fi_lambda(tpl):
    api_id, _ = _internal(tpl)
    (method,) = [m for m in _methods_of(tpl, api_id)
                 if m["Properties"]["HttpMethod"] == "POST"
                 and _path_of(tpl, m["Properties"]["ResourceId"]["Ref"], api_id) == _INTERNAL_PATH]
    integ = method["Properties"]["Integration"]
    assert integ["Type"] == "AWS_PROXY"
    assert integ["Uri"] == {"Fn::Join": ["", [
        "arn:", {"Ref": "AWS::Partition"}, ":apigateway:us-west-2:lambda:path/2015-03-31/functions/",
        {"Fn::GetAtt": [_fi_function_id(tpl), "Arn"]}, "/invocations"]]}


def test_api_gateway_may_invoke_the_fi_lambda_only_for_that_one_route(tpl):
    """The internal API reaches the FI Lambda through exactly two Lambda::Permissions:
    one for the move route and one for the groundings route. No test-invoke grant,
    no wildcard method or path."""
    api_id, _ = _internal(tpl)
    perms = [v["Properties"] for v in _of_type(tpl, "AWS::Lambda::Permission").values()
             if api_id in json.dumps(v["Properties"].get("SourceArn"))]
    # Spec 2026-11-10-quality-agent-sovd-reads D1 adds the two diagnostic-reads routes.
    assert len(perms) == 4, perms
    fi = [k for k, v in _of_type(tpl, "AWS::Lambda::Function").items()
          if "AVX_ACTIONS_TABLE_NAME" in v["Properties"].get("Environment", {}).get("Variables", {})]
    paths_seen = set()
    for perm in perms:
        assert perm["Action"] == "lambda:InvokeFunction"
        assert perm["Principal"] == "apigateway.amazonaws.com"
        fn = perm["FunctionName"]["Fn::GetAtt"][0]
        assert [fn] == fi
        parts = perm["SourceArn"]["Fn::Join"][1]
        route_tail = "".join(p for p in parts if isinstance(p, str)).split("/")[-1]
        paths_seen.add(parts[-1])
        assert parts[3] == {"Ref": api_id}
        stage_ref = parts[5]
        assert isinstance(stage_ref, dict) and "Ref" in stage_ref
        assert tpl["Resources"][stage_ref["Ref"]]["Type"] == "AWS::ApiGateway::Stage"
        assert "*" not in "".join(p for p in parts if isinstance(p, str)).split(":execute-api:")[-1]
    assert paths_seen == {f"/POST{_INTERNAL_PATH}", "/POST/api/v1/fleet-intelligence/internal/groundings",
                          "/POST/api/v1/fleet-intelligence/internal/diagnostic-reads",
                          "/POST/api/v1/fleet-intelligence/internal/diagnostic-reads/results"}


def test_no_cmsapi_method_is_iam_authorized(tpl):
    """The route lives on the internal API only; CMSAPI stays Cognito (and its OPTIONS)."""
    cms_id, _ = _apis(tpl)[f"{_UI_STACK}-api"]
    assert [m for m in _methods_of(tpl, cms_id)
            if m["Properties"].get("AuthorizationType") == "AWS_IAM"] == []


def test_the_internal_stage_is_throttled(tpl):
    api_id, _ = _internal(tpl)
    stages = [s for s in _of_type(tpl, "AWS::ApiGateway::Stage").values()
              if s["Properties"]["RestApiId"] == {"Ref": api_id}]
    (stage,) = stages
    (setting,) = stage["Properties"]["MethodSettings"]
    assert setting["ThrottlingRateLimit"] == 5
    assert setting["ThrottlingBurstLimit"] == 10


def test_the_endpoint_output_is_the_internal_apis_url(tpl):
    """8.4 seeds AVX's /cvx/<stage>/cms-fi-internal-api-endpoint from this output, and AVX's
    grant takes the API id and stage from it: it must be the internal API's URL, not CMSAPI's."""
    api_id, _ = _internal(tpl)
    stages = [k for k, s in _of_type(tpl, "AWS::ApiGateway::Stage").items()
              if s["Properties"]["RestApiId"] == {"Ref": api_id}]
    assert len(stages) == 1
    assert tpl["Outputs"]["FiInternalApiEndpoint"]["Value"] == {"Fn::Join": ["", [
        "https://", {"Ref": api_id}, f".execute-api.{_REGION}.", {"Ref": "AWS::URLSuffix"},
        "/", {"Ref": stages[0]}, "/"]]}


# ---------------------------------------------------------------------------
# G8-D3..D5: the FI Lambda's env and its two new reads
# ---------------------------------------------------------------------------

def _fi_env(tpl: dict) -> dict:
    envs = [v["Properties"]["Environment"]["Variables"]
            for v in _of_type(tpl, "AWS::Lambda::Function").values()
            if "AVX_ACTIONS_TABLE_NAME" in v["Properties"].get("Environment", {}).get("Variables", {})]
    assert len(envs) == 1
    return envs[0]


def test_the_fi_lambda_names_the_role_the_rules_table_and_the_bounds(tpl):
    env = _fi_env(tpl)
    assert env["AVX_AUTO_APPROVER_ROLE_ARN"] == _AVX_ROLE_ARN
    assert env["AVX_APPROVAL_RULES_TABLE_NAME"] == _RULES_TABLE
    assert env["AVX_AUTO_APPROVAL_BOUNDS_PARAM"] == _BOUNDS_PARAM


def _fi_role(tpl: dict) -> str:
    fns = [v for v in _of_type(tpl, "AWS::Lambda::Function").values()
           if "AVX_ACTIONS_TABLE_NAME" in v["Properties"].get("Environment", {}).get("Variables", {})]
    (fn,) = fns
    return fn["Properties"]["Role"]["Fn::GetAtt"][0]


def _statements(tpl: dict) -> list:
    """Every Allow statement in every inline and managed policy on the FI Lambda's role."""
    role = {"Ref": _fi_role(tpl)}
    out = []
    for cfn_type in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
        for k, v in _of_type(tpl, cfn_type).items():
            if role not in v["Properties"].get("Roles", []):
                continue
            for s in v["Properties"]["PolicyDocument"]["Statement"]:
                if s.get("Effect") == "Allow":
                    out.append((k, s))
    assert out, "no policy found on the FI role"
    return out


def _as_list(x):
    return x if isinstance(x, list) else [x]


def _reaches(stmt: dict, action: str, arn: str) -> bool:
    actions = _as_list(stmt.get("Action", []))
    resources = [str(_resolve(r)) for r in _as_list(stmt.get("Resource", []))]
    return (any(fnmatch.fnmatchcase(action, a) for a in actions)
            and any(fnmatch.fnmatchcase(arn, r) for r in resources))


def _names(stmt: dict, *arns: str) -> bool:
    """The statement's Resource could match any of ``arns`` (by glob either way)."""
    resources = [str(_resolve(r)) for r in _as_list(stmt.get("Resource", []))]
    return any(fnmatch.fnmatchcase(arn, r) or fnmatch.fnmatchcase(r, arn)
               for r in resources for arn in arns)


def test_only_one_statement_reads_the_rules_table_and_only_getitem(tpl):
    # By resource, whatever the action or Sid: the table, its indexes, or a wildcard over them.
    by_resource = [s for _, s in _statements(tpl)
                   if _names(s, _RULES_TABLE_ARN, _RULES_TABLE_ARN + "/index/x")
                   and any(str(a).startswith("dynamodb:") or a == "*" for a in _as_list(s["Action"]))]
    assert [s.get("Sid") for s in by_resource] == ["FiAvxApprovalRulesGetItem"], by_resource
    hits = [(k, s) for k, s in _statements(tpl)
            if any(_reaches(s, a, _RULES_TABLE_ARN) for a in ("dynamodb:GetItem", "dynamodb:Query",
                                                              "dynamodb:Scan", "dynamodb:PutItem",
                                                              "dynamodb:UpdateItem"))]
    assert [s.get("Sid") for _, s in hits] == ["FiAvxApprovalRulesGetItem"]
    (_, stmt), = hits
    assert _as_list(stmt["Action"]) == ["dynamodb:GetItem"]
    assert [str(_resolve(r)) for r in _as_list(stmt["Resource"])] == [_RULES_TABLE_ARN]


def test_only_one_statement_reads_the_bounds_parameter(tpl):
    parents = [_BOUNDS_PARAM_ARN] + [
        f"arn:aws:ssm:{_REGION}:{_ACCOUNT}:parameter" + "/".join(_BOUNDS_PARAM.split("/")[:i])
        for i in range(2, len(_BOUNDS_PARAM.split("/")))]
    by_resource = [s for _, s in _statements(tpl)
                   if _names(s, *parents)
                   and any(str(a).startswith("ssm:") or a == "*" for a in _as_list(s["Action"]))]
    assert [s.get("Sid") for s in by_resource] == ["FiAutoApprovalBoundsRead"], by_resource
    hits = [(k, s) for k, s in _statements(tpl)
            if any(_reaches(s, a, _BOUNDS_PARAM_ARN) for a in ("ssm:GetParameter", "ssm:PutParameter",
                                                               "ssm:GetParameters"))]
    assert [s.get("Sid") for _, s in hits] == ["FiAutoApprovalBoundsRead"]
    (_, stmt), = hits
    assert _as_list(stmt["Action"]) == ["ssm:GetParameter"]
    assert [str(_resolve(r)) for r in _as_list(stmt["Resource"])] == [_BOUNDS_PARAM_ARN]
