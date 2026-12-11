# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for the live-plan roster read IAM statement and env var.

Issue: issues/2026-10-21-vehicle-page-no-tire-pressure/report.md

Guards:
  1. LIVE_PLAN_TABLE_NAME is set on the main_api Lambda, value
     ``cms-{stage}-storage-live-plan``.
  2. A statement with Sid ``LivePlanRosterRead`` exists on the Lambda's role
     with EXACTLY ``dynamodb:GetItem`` and no other actions.
  3. The resource is the live-plan table ARN only — no index ARN (``/index/*``).
  4. The statement carries a ``Condition`` of
     ``ForAllValues:StringEquals`` → ``dynamodb:LeadingKeys: ["roster"]``.
  5. No other role in the template grants access to the live-plan table ARN
     (guards MB1: moving the statement to authenticated_role).

Mutation guards (properties asserted separately from the exact-set checks):
  - Widening the action list (adding Query, Scan, etc.) is caught by the
    exact-action test.
  - Dropping the condition is caught by the condition test.
  - Adding ``/index/*`` is caught by the resource test.
  - Moving the statement to a different role is caught by guard 5.

All identifiers are synthetic (``123456789012`` AWS-documentation placeholder).

Run (from deployment/)::
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_live_plan_roster_read.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent          # deployment/stacks/tests/
_STACKS = _HERE.parent                           # deployment/stacks/
_DEPLOYMENT = _STACKS.parent                     # deployment/
_REPO_ROOT = _DEPLOYMENT.parent

for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

_MAIN_API = _REPO_ROOT / "modules" / "cms_ui" / "source" / "handlers" / "main_api"
if str(_MAIN_API) not in sys.path:
    sys.path.insert(0, str(_MAIN_API))

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"

_SID = "LivePlanRosterRead"
_EXPECTED_TABLE = f"cms-{_STAGE}-storage-live-plan"
_EXPECTED_TABLE_ARN = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_EXPECTED_TABLE}"
)

if not (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").is_dir():
    pytest.skip(
        "synth needs modules/cms_ui/source/frontend/build (yarn build)",
        allow_module_level=True,
    )


# ── Synth helpers ────────────────────────────────────────────────────────────

def _resolve(node) -> str:
    """Collapse a synthesized ARN / value node to a plain string.

    Mirrors test_main_api_table_grant._resolve: unresolvable sub-nodes fall
    back to their JSON encoding so that str.join always receives strings.
    """
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if node == {"Ref": "AWS::Partition"}:
            return "aws"
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(_resolve(p) for p in parts)
        if "Fn::ImportValue" in node:
            return f"IMPORT:{_resolve(node['Fn::ImportValue'])}"
        return json.dumps(node)
    if isinstance(node, list):
        return json.dumps([_resolve(p) for p in node])
    return json.dumps(node)


def _as_set(node) -> set:
    """Resolve an IAM Action/Resource value to a set of strings."""
    if isinstance(node, list):
        return {_resolve(p) for p in node}
    return {_resolve(node)}


def _synth() -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    saved = {}
    overrides = {
        "DEPLOYMENT_STAGE": _STAGE,
        "DRIVER_SELF_GUARD_ENABLED": "true",
    }
    for key, value in overrides.items():
        saved[key] = os.environ.get(key)
        os.environ[key] = value
    try:
        app = App(context={})
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        raw = app.synth().get_stack_by_name(_UI_STACK).template
        return json.loads(json.dumps(raw))
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@pytest.fixture(scope="module")
def template():
    """Synthesize the UI stack once per test module (not once per test)."""
    return _synth()


def _main_api_lambda_props(template: dict) -> dict:
    """Properties of the main_api Lambda (FleetAPIFunction)."""
    candidates = []
    for logical_id, resource in template.get("Resources", {}).items():
        if resource.get("Type") != "AWS::Lambda::Function":
            continue
        props = resource.get("Properties", {})
        if props.get("Handler") != "index.handler":
            continue
        env = (props.get("Environment") or {}).get("Variables") or {}
        if "FLEET_ENROLLMENT_TABLE_NAME" in env:
            candidates.append((logical_id, props))
    assert len(candidates) == 1, (
        f"expected 1 main_api Lambda, found {[c[0] for c in candidates]}"
    )
    return candidates[0][1]


def _main_api_role_id(template: dict) -> str:
    """Logical ID of the main_api Lambda's execution role."""
    props = _main_api_lambda_props(template)
    role_ref = props.get("Role", {})
    assert "Fn::GetAtt" in role_ref, (
        f"main_api Lambda Role is not a Fn::GetAtt reference: {role_ref!r}"
    )
    return role_ref["Fn::GetAtt"][0]


def _main_api_env(template: dict) -> dict:
    """Environment.Variables of the main_api Lambda."""
    return (_main_api_lambda_props(template).get("Environment") or {}).get("Variables") or {}


def _role_statements(template: dict) -> list[dict]:
    """IAM statements on the main_api Lambda's execution role only.

    Collects inline Policies from the role resource AND any
    AWS::IAM::Policy resources whose Roles list contains the role's logical ID.
    Does NOT include statements from other roles (e.g. authenticated_role).
    """
    role_id = _main_api_role_id(template)
    role = template["Resources"][role_id]["Properties"]
    statements: list[dict] = []
    for policy in role.get("Policies", []) or []:
        statements.extend(
            (policy.get("PolicyDocument") or {}).get("Statement", []) or []
        )
    for resource in template.get("Resources", {}).values():
        rtype = resource.get("Type")
        props = resource.get("Properties", {})
        if rtype == "AWS::IAM::Policy" and {"Ref": role_id} in (props.get("Roles") or []):
            statements.extend(
                (props.get("PolicyDocument") or {}).get("Statement", []) or []
            )
    return statements


def _fi_lambda_role_id(template: dict) -> str:
    """Logical ID of the FleetIntelligence Lambda's execution role."""
    for res_id, resource in template.get("Resources", {}).items():
        if (resource.get("Type") == "AWS::Lambda::Function"
                and "FleetIntelligenceFunction" in res_id):
            role_ref = resource.get("Properties", {}).get("Role", {})
            assert "Fn::GetAtt" in role_ref, (
                f"FI Lambda Role is not a Fn::GetAtt reference: {role_ref!r}"
            )
            return role_ref["Fn::GetAtt"][0]
    raise KeyError("FleetIntelligenceFunction not found in template")


def _statement_by_sid(statements: list[dict], sid: str) -> dict:
    matching = [s for s in statements if s.get("Sid") == sid]
    assert len(matching) == 1, (
        f"expected exactly one statement Sid={sid!r}, "
        f"found {len(matching)}: {[s.get('Sid') for s in statements]}"
    )
    return matching[0]


# ── Premise ─────────────────────────────────────────────────────────────────

def test_premise_main_api_lambda_findable(template) -> None:
    """Extractor is working — a live test against the deployed account is not needed."""
    env = _main_api_env(template)
    assert "FLEETS_TABLE_NAME" in env


def test_premise_role_statements_nonempty(template) -> None:
    statements = _role_statements(template)
    assert statements, "no IAM statements found on main_api role — extractor may be broken"


# ── Env-var wiring ───────────────────────────────────────────────────────────

def test_live_plan_table_name_env_var_present(template) -> None:
    """LIVE_PLAN_TABLE_NAME is set on the main_api Lambda."""
    env = _main_api_env(template)
    assert "LIVE_PLAN_TABLE_NAME" in env, (
        "LIVE_PLAN_TABLE_NAME missing from main_api Lambda env; the handler "
        "falls back to the default table name which does not exist"
    )


def test_live_plan_table_name_env_var_value(template) -> None:
    """LIVE_PLAN_TABLE_NAME resolves to cms-{stage}-storage-live-plan."""
    env = _main_api_env(template)
    assert "LIVE_PLAN_TABLE_NAME" in env, "pre-condition: env var must be present"
    resolved = _resolve(env["LIVE_PLAN_TABLE_NAME"])
    assert isinstance(resolved, str), f"value did not resolve to a string: {resolved!r}"
    assert resolved == _EXPECTED_TABLE, (
        f"expected {_EXPECTED_TABLE!r}, got {resolved!r}"
    )


# ── IAM statement (on the main_api role) ─────────────────────────────────────

def test_live_plan_roster_read_statement_present(template) -> None:
    """Statement with Sid=LivePlanRosterRead exists on the main_api Lambda's role."""
    statements = _role_statements(template)
    sids = [s.get("Sid") for s in statements if s.get("Sid")]
    assert _SID in sids, (
        f"Sid {_SID!r} not found on main_api role; present sids: {sids}"
    )


def test_live_plan_roster_read_action_is_get_item_only(template) -> None:
    """Statement allows EXACTLY dynamodb:GetItem — no other actions."""
    stmt = _statement_by_sid(_role_statements(template), _SID)
    actions = _as_set(stmt.get("Action", []))
    assert actions == {"dynamodb:GetItem"}, (
        f"expected exactly {{'dynamodb:GetItem'}}, got {actions!r} — "
        "the roster read must not grant Query, Scan, or write actions"
    )


def test_live_plan_roster_read_resource_is_table_arn_only(template) -> None:
    """Statement resource is the table ARN only — no /index/* suffix."""
    stmt = _statement_by_sid(_role_statements(template), _SID)
    resources = _as_set(stmt.get("Resource", []))
    assert resources == {_EXPECTED_TABLE_ARN}, (
        f"expected exactly {{{_EXPECTED_TABLE_ARN!r}}}, got {resources!r} — "
        "the roster read must not grant access to indexes or other tables"
    )


def test_live_plan_roster_read_condition_leading_keys(template) -> None:
    """Statement has ForAllValues:StringEquals condition on dynamodb:LeadingKeys=['roster']."""
    stmt = _statement_by_sid(_role_statements(template), _SID)
    condition = stmt.get("Condition") or {}
    assert "ForAllValues:StringEquals" in condition, (
        f"Condition is missing ForAllValues:StringEquals: {condition!r}"
    )
    fave = condition["ForAllValues:StringEquals"]
    assert "dynamodb:LeadingKeys" in fave, (
        f"ForAllValues:StringEquals does not name dynamodb:LeadingKeys: {fave!r}"
    )
    leading = fave["dynamodb:LeadingKeys"]
    # The value may be a list (CDK) or a bare string — normalise.
    if isinstance(leading, str):
        leading = [leading]
    assert list(leading) == ["roster"], (
        f"dynamodb:LeadingKeys must be [\"roster\"], got {leading!r}"
    )


def test_live_plan_table_arn_not_on_any_other_role(template) -> None:
    """Exactly two admitted principals for the live-plan table:
      1. main_api's role (existing LivePlanRosterRead statement).
      2. The FI Lambda role via FleetIntelligenceVehicleRecordPolicy,
         Sid=LivePlanRosterGetItem, ONLY when:
           action is exactly dynamodb:GetItem (not Query/Scan),
           resource is the table ARN (no /index/*), and
           condition is ForAllValues:StringEquals LeadingKeys=["roster"].

    Mutants caught (each must fail):
      MB1 / M-auth: statement copied to authenticated_role inline policy →
        outer rtype is AWS::IAM::Role, not ManagedPolicy → violation.
      M-query: action widened to include Query →
        _as_set(Action) != {"dynamodb:GetItem"} → violation.
      M-cond: condition dropped →
        stmt.get("Condition") != _EXACT_CONDITION → violation.
      M-auth-attach: FI managed policy also attached to authenticated_role →
        policy Roles != {fi_role_id} → violation.
    """
    _EXACT_CONDITION = {
        "ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["roster"]}
    }
    role_id = _main_api_role_id(template)
    fi_role_id = _fi_lambda_role_id(template)
    resources = template.get("Resources", {})
    violations = []

    managed_on_other_roles: set[str] = set()
    for res_id, resource in resources.items():
        # Roles, Groups and Users all attach managed policies through ManagedPolicyArns
        # (review 8.1 cycle 3 S1: a Group's list was not read).
        if (resource.get("Type") in ("AWS::IAM::Role", "AWS::IAM::Group", "AWS::IAM::User")
                and res_id != role_id):
            for arn in resource.get("Properties", {}).get("ManagedPolicyArns", []) or []:
                if isinstance(arn, dict) and "Ref" in arn:
                    managed_on_other_roles.add(arn["Ref"])

    for res_id, resource in resources.items():
        rtype = resource.get("Type")
        props = resource.get("Properties", {})
        stmts: list[dict] = []

        if rtype == "AWS::IAM::Role" and res_id != role_id:
            for policy in props.get("Policies", []) or []:
                stmts.extend(
                    (policy.get("PolicyDocument") or {}).get("Statement", []) or []
                )
        elif rtype in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            principals = (
                list(props.get("Roles") or [])
                + list(props.get("Users") or [])
                + list(props.get("Groups") or [])
            )
            others = [p for p in principals if p != {"Ref": role_id}]
            if others or res_id in managed_on_other_roles:
                stmts.extend(
                    (props.get("PolicyDocument") or {}).get("Statement", []) or []
                )

        for stmt in stmts:
            for r in _as_set(stmt.get("Resource", [])):
                if not (isinstance(r, str) and _EXPECTED_TABLE in r):
                    continue
                # Admitted: FI Lambda role only, via VehicleRecord ManagedPolicy,
                # Sid=LivePlanRosterGetItem, exact action / resource / condition.
                if (rtype == "AWS::IAM::ManagedPolicy"
                        and "VehicleRecord" in res_id
                        and stmt.get("Sid") == "LivePlanRosterGetItem"
                        and {p.get("Ref") for p in (props.get("Roles") or [])
                             if isinstance(p, dict) and "Ref" in p} == {fi_role_id}
                        and len(props.get("Roles") or []) == 1
                        # No other path to a principal (review 8.1 cycle 2 W1): no
                        # Users/Groups, and no other role's ManagedPolicyArns names it.
                        and not (props.get("Users") or [])
                        and not (props.get("Groups") or [])
                        and res_id not in managed_on_other_roles
                        and _as_set(stmt.get("Action", [])) == {"dynamodb:GetItem"}
                        and _as_set(stmt.get("Resource", [])) == {_EXPECTED_TABLE_ARN}
                        and (stmt.get("Condition") or {}) == _EXACT_CONDITION):
                    continue
                violations.append({
                    "resource": res_id, "sid": stmt.get("Sid"), "arn": r,
                })

    assert not violations, (
        f"live-plan table ARN on unexpected principal (only main_api + FI "
        f"LivePlanRosterGetItem with exact shape are admitted): {violations!r}"
    )


def test_every_live_plan_grant_on_main_api_is_the_roster_read(template) -> None:
    """Every Allow on main_api's role that names the live-plan table is the roster read.

    Security review cycle 1 S1: the tests above check the ``LivePlanRosterRead`` Sid
    alone, so a sibling statement granting GetItem on the table with no LeadingKeys
    condition would pass them. Any statement that names the table must carry exactly
    this Sid's action and condition.
    """
    found = []
    for stmt in _role_statements(template):
        if stmt.get("Effect") != "Allow":
            continue
        resources = _as_set(stmt.get("Resource", []))
        if not any(isinstance(r, str) and _EXPECTED_TABLE in r for r in resources):
            continue
        found.append(stmt.get("Sid"))
        assert _as_set(stmt.get("Action", [])) == {"dynamodb:GetItem"}, stmt
        assert (stmt.get("Condition") or {}) == {
            "ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["roster"]}
        }, stmt
    assert found == [_SID], f"expected only {_SID!r} to name the live-plan table, found {found!r}"
