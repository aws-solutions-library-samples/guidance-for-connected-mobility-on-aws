"""Maker diagnostic reads on the FI internal API (spec 2026-11-10-quality-agent-sovd-reads D1, D5).

Pins, against the synthesized ``cms-staging-ui`` template:

1. ``POST .../internal/diagnostic-reads`` and ``POST .../internal/diagnostic-reads/results`` exist on
   the internal API, both ``AWS_IAM``, both integrated with the FI Lambda.
2. The internal API's resource-policy DENY exempts the AVX Tier 2 role
   (``vsa-<stage>-tier2-scheduler-<region>``).
3. The FI Lambda env carries ``AVX_TIER2_ROLE_ARN`` (exact) and ``COMMANDS_TABLE_NAME`` (exact).
4. ``FleetIntelligenceDiagnosticReadsPolicy`` holds exactly two statements: ``iot:Publish`` on the SOVD
   request topic only, and GetItem/PutItem/UpdateItem on the commands table only (no index, no
   wildcard, no other action).

Mutants caught here (run 2026-11-10, recorded in the spec's decisions.md):
- widen the publish resource to ``topic/cms/*``      -> test_publish_is_the_sovd_request_topic_only
- drop the Tier 2 role from the policy's ARN list   -> test_tier2_role_is_exempt_from_the_deny
- add ``dynamodb:Scan`` to the commands statement   -> test_commands_table_actions_exact
- results method AuthorizationType NONE             -> test_both_methods_are_iam

Run from deployment/:
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_internal_diagnostic_reads.py -q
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
_TIER2_ARN = f"arn:aws:iam::{_ACCOUNT}:role/vsa-{_STAGE}-tier2-scheduler-{_REGION}"
_READS_PATH = "/api/v1/fleet-intelligence/internal/diagnostic-reads"
_RESULTS_PATH = "/api/v1/fleet-intelligence/internal/diagnostic-reads/results"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"
_SOVD_REQUEST_TOPIC = (
    f"arn:aws:iot:{_REGION}:{_ACCOUNT}:topic/cms/commands/things/*/executions/*/sovd/request"
)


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


def _internal(t: dict) -> tuple:
    apis = {v["Properties"]["Name"]: (k, v) for k, v in _of_type(t, "AWS::ApiGateway::RestApi").items()}
    return apis[f"{_UI_STACK}-fi-internal-api"]


def _path_of(t: dict, resource_id: str, api_id: str) -> str:
    parts, node = [], resource_id
    while True:
        r = t["Resources"][node]["Properties"]
        parts.append(r["PathPart"])
        parent = r["ParentId"]
        if isinstance(parent, dict) and "Fn::GetAtt" in parent and parent["Fn::GetAtt"][0] == api_id:
            break
        node = parent["Ref"]
    return "/" + "/".join(reversed(parts))


def _fi_function_id(t: dict) -> str:
    (fi,) = [k for k, v in _of_type(t, "AWS::Lambda::Function").items()
             if "AVX_ACTIONS_TABLE_NAME" in v["Properties"].get("Environment", {}).get("Variables", {})]
    return fi


def _methods_by_path(t: dict) -> dict:
    api_id, _ = _internal(t)
    methods = [m for m in _of_type(t, "AWS::ApiGateway::Method").values()
               if m["Properties"]["RestApiId"] == {"Ref": api_id}
               and m["Properties"]["HttpMethod"] != "OPTIONS"]
    return {_path_of(t, m["Properties"]["ResourceId"]["Ref"], api_id): m for m in methods}


def _reads_policy_statements(t: dict) -> list:
    pols = [v for k, v in _of_type(t, "AWS::IAM::ManagedPolicy").items()
            if k.startswith("FleetIntelligenceDiagnosticReadsPolicy")]
    assert len(pols) == 1, f"expected one FleetIntelligenceDiagnosticReadsPolicy, got {len(pols)}"
    return pols[0]["Properties"]["PolicyDocument"]["Statement"]


def _resolve(value, t: dict):
    """Render a Fn::Join of literal strings and pseudo-parameter refs (test account/region)."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and "Fn::Join" in value:
        sep, parts = value["Fn::Join"]
        return sep.join(_resolve(p, t) for p in parts)
    if isinstance(value, dict) and value.get("Ref") == "AWS::Partition":
        return "aws"
    if isinstance(value, dict) and value.get("Ref") == "AWS::AccountId":
        return _ACCOUNT
    if isinstance(value, dict) and value.get("Ref") == "AWS::Region":
        return _REGION
    return json.dumps(value)


# ---------------------------------------------------------------------------
# 1. Methods
# ---------------------------------------------------------------------------

def test_both_routes_exist(tpl):
    paths = _methods_by_path(tpl)
    assert _READS_PATH in paths and _RESULTS_PATH in paths, sorted(paths)


def test_both_methods_are_iam(tpl):
    paths = _methods_by_path(tpl)
    for p in (_READS_PATH, _RESULTS_PATH):
        props = paths[p]["Properties"]
        assert props["HttpMethod"] == "POST"
        assert props["AuthorizationType"] == "AWS_IAM", (p, props["AuthorizationType"])
        assert "AuthorizerId" not in props


def test_both_methods_invoke_the_fi_lambda(tpl):
    paths = _methods_by_path(tpl)
    fi = _fi_function_id(tpl)
    for p in (_READS_PATH, _RESULTS_PATH):
        integ = paths[p]["Properties"]["Integration"]
        assert integ["Type"] == "AWS_PROXY"
        assert {"Fn::GetAtt": [fi, "Arn"]} in integ["Uri"]["Fn::Join"][1], integ["Uri"]


# ---------------------------------------------------------------------------
# 2. Resource policy
# ---------------------------------------------------------------------------

def test_tier2_role_is_exempt_from_the_deny(tpl):
    _, api = _internal(tpl)
    (stmt,) = api["Properties"]["Policy"]["Statement"]
    assert stmt["Effect"] == "Deny"
    assert _TIER2_ARN in stmt["Condition"]["StringNotEquals"]["aws:PrincipalArn"]


# ---------------------------------------------------------------------------
# 3. FI Lambda env
# ---------------------------------------------------------------------------

def test_fi_env_names_the_tier2_role_and_commands_table(tpl):
    env = tpl["Resources"][_fi_function_id(tpl)]["Properties"]["Environment"]["Variables"]
    assert env["AVX_TIER2_ROLE_ARN"] == _TIER2_ARN
    assert env["COMMANDS_TABLE_NAME"] == _COMMANDS_TABLE


# ---------------------------------------------------------------------------
# 4. Grants
# ---------------------------------------------------------------------------

def test_reads_policy_is_attached_to_the_fi_role_only(tpl):
    pols = [v for k, v in _of_type(tpl, "AWS::IAM::ManagedPolicy").items()
            if k.startswith("FleetIntelligenceDiagnosticReadsPolicy")]
    (pol,) = pols
    roles = pol["Properties"]["Roles"]
    assert len(roles) == 1 and roles[0]["Ref"].startswith("FleetIntelligenceRole"), roles


def test_reads_policy_has_exactly_two_statements(tpl):
    sids = sorted(s["Sid"] for s in _reads_policy_statements(tpl))
    assert sids == ["FiMakerReadsCommandsTable", "FiMakerReadsPublish"], sids


def test_publish_is_the_sovd_request_topic_only(tpl):
    (stmt,) = [s for s in _reads_policy_statements(tpl) if s["Sid"] == "FiMakerReadsPublish"]
    assert stmt["Effect"] == "Allow"
    assert stmt["Action"] == "iot:Publish"
    resources = stmt["Resource"] if isinstance(stmt["Resource"], list) else [stmt["Resource"]]
    assert [_resolve(r, tpl) for r in resources] == [_SOVD_REQUEST_TOPIC], resources


def test_commands_table_actions_exact(tpl):
    (stmt,) = [s for s in _reads_policy_statements(tpl) if s["Sid"] == "FiMakerReadsCommandsTable"]
    assert stmt["Effect"] == "Allow"
    assert sorted(stmt["Action"]) == ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"]
    resources = stmt["Resource"] if isinstance(stmt["Resource"], list) else [stmt["Resource"]]
    rendered = [_resolve(r, tpl) for r in resources]
    assert rendered == [f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_COMMANDS_TABLE}"], rendered


def test_no_other_fi_statement_grants_iot_publish(tpl):
    """Only the reads policy may let the FI role publish to IoT."""
    fi_role_ids = [k for k in _of_type(tpl, "AWS::IAM::Role") if k.startswith("FleetIntelligenceRole")]
    hits = []
    for kind in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
        for k, v in _of_type(tpl, kind).items():
            roles = v["Properties"].get("Roles") or []
            if not any(isinstance(r, dict) and r.get("Ref") in fi_role_ids for r in roles):
                continue
            for s in v["Properties"]["PolicyDocument"]["Statement"]:
                acts = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
                if any(a.startswith("iot:") or a == "*" for a in acts):
                    hits.append((k, s.get("Sid")))
    assert len(hits) == 1 and hits[0][1] == "FiMakerReadsPublish", hits
