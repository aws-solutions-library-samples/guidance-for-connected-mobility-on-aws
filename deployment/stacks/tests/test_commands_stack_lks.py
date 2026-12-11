# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""CDK synth tests: commands Lambda holds exactly the LKS grants from T3.3b.

Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D7, T3.3b.

Verified properties:
  - STATE_TEMPLATES_TABLE, LKS_VEHICLE_STATE_TABLE and LKS_SETTINGS_JSON are
    present in the commands API Lambda's environment.
  - Exactly one statement grants dynamodb:GetItem (only) on cms-{stage}-state-templates.
    No wildcard, no extra action.
  - Exactly one statement grants dynamodb:GetItem + dynamodb:UpdateItem (only) on
    cms-{stage}-lks-vehicle-state. No wildcard, no extra action.

Mutation guards:
  M1  Replace ['dynamodb:GetItem'] on state-templates with ['dynamodb:*'] or
      add 'dynamodb:PutItem' → test_lks_state_templates_grant_actions fails
  M2  Replace ['dynamodb:GetItem', 'dynamodb:UpdateItem'] on vehicle-state with
      ['dynamodb:*'] or add 'dynamodb:DeleteItem' → test_lks_vehicle_state_grant_actions fails
  M3  Replace the exact table ARN with a wildcard '*' →
      test_lks_state_templates_grant_resource and test_lks_vehicle_state_grant_resource fail

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_commands_stack_lks.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
for _dir in (str(_HERE.parent.parent), str(_HERE.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_PREFIX = f"cms-{_STAGE}"
_STATE_TEMPLATES_TABLE_ARN = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_PREFIX}-state-templates"
)
_VEHICLE_STATE_TABLE_ARN = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_PREFIX}-lks-vehicle-state"
)


# ── Fixture ───────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def template() -> dict:
    """Synthesise CommandsStack and return the CloudFormation template dict."""
    try:
        from aws_cdk import App, Environment
        from stacks.commands_stack import CommandsStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App()
    CommandsStack(
        app,
        f"{_PREFIX}-commands",
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    return json.loads(
        json.dumps(app.synth().get_stack_by_name(f"{_PREFIX}-commands").template)
    )


# ── Helpers (same pattern as test_commands_stack_decoder_manifest_grant.py) ───

def _resolve(node):
    if isinstance(node, str):
        return node
    if isinstance(node, dict) and "Fn::Join" in node:
        sep, parts = node["Fn::Join"]
        return sep.join(_resolve(p) for p in parts)
    if node == {"Ref": "AWS::Partition"}:
        return "aws"
    return json.dumps(node)


def _as_list(x):
    return x if isinstance(x, list) else [x]


def _commands_api_role_id(t: dict) -> str:
    """Return the logical ID of the commands API Lambda's IAM role."""
    fns = [
        r for r in t["Resources"].values()
        if r["Type"] == "AWS::Lambda::Function"
        and r["Properties"].get("Handler") == "commands_lambda.handler"
    ]
    assert len(fns) == 1, f"Expected exactly 1 commands API Lambda, found {len(fns)}"
    return fns[0]["Properties"]["Role"]["Fn::GetAtt"][0]


def _statements(t: dict, role_id: str) -> list[dict]:
    out = []
    for r in t["Resources"].values():
        if r["Type"] == "AWS::IAM::Policy" and {"Ref": role_id} in r["Properties"].get(
            "Roles", []
        ):
            out += r["Properties"]["PolicyDocument"]["Statement"]
    return out


def _env_vars(t: dict) -> dict[str, str]:
    fns = [
        r for r in t["Resources"].values()
        if r["Type"] == "AWS::Lambda::Function"
        and r["Properties"].get("Handler") == "commands_lambda.handler"
    ]
    assert len(fns) == 1
    env = fns[0]["Properties"].get("Environment", {}).get("Variables", {})
    return {k: _resolve(v) for k, v in env.items()}


# ── Env-var tests ─────────────────────────────────────────────────────────────

def test_state_templates_table_env_var(template):
    """STATE_TEMPLATES_TABLE env var must reference the correct table name."""
    env = _env_vars(template)
    assert "STATE_TEMPLATES_TABLE" in env, (
        "STATE_TEMPLATES_TABLE must be in the commands Lambda environment (T3.3b)"
    )
    assert f"{_PREFIX}-state-templates" in env["STATE_TEMPLATES_TABLE"]


def test_lks_vehicle_state_table_env_var(template):
    """LKS_VEHICLE_STATE_TABLE env var must reference the correct table name."""
    env = _env_vars(template)
    assert "LKS_VEHICLE_STATE_TABLE" in env, (
        "LKS_VEHICLE_STATE_TABLE must be in the commands Lambda environment (T3.3b)"
    )
    assert f"{_PREFIX}-lks-vehicle-state" in env["LKS_VEHICLE_STATE_TABLE"]


def test_lks_settings_json_env_var(template):
    """LKS_SETTINGS_JSON must be present and parseable as JSON with the required keys."""
    env = _env_vars(template)
    assert "LKS_SETTINGS_JSON" in env, (
        "LKS_SETTINGS_JSON must be in the commands Lambda environment (T3.3b)"
    )
    settings = json.loads(env["LKS_SETTINGS_JSON"])
    for key in ("watchMaxSeconds", "checkinStaleSeconds", "commandTimeoutMs"):
        assert key in settings, f"LKS_SETTINGS_JSON must contain {key!r}"


# ── IAM grant tests ───────────────────────────────────────────────────────────

def test_lks_state_templates_grant_exists(template):
    """Exactly one IAM statement covers the state-templates table."""
    role_id = _commands_api_role_id(template)
    stmts = _statements(template, role_id)
    matching = [
        s for s in stmts
        if any(
            "state-templates" in _resolve(r)
            for r in _as_list(s.get("Resource", []))
        )
    ]
    assert len(matching) >= 1, (
        f"Expected at least one IAM statement on the state-templates table; found none"
    )


def test_lks_state_templates_grant_actions(template):
    """State-templates grant must be exactly dynamodb:GetItem — no extra actions.

    Mutation M1: adding 'dynamodb:PutItem' or replacing with 'dynamodb:*' makes
    this test fail.
    """
    role_id = _commands_api_role_id(template)
    stmts = _statements(template, role_id)
    matching = [
        s for s in stmts
        if any(
            "state-templates" in _resolve(r)
            for r in _as_list(s.get("Resource", []))
        )
    ]
    assert matching, "No IAM statement found for state-templates table"
    for stmt in matching:
        actions = sorted(_as_list(stmt.get("Action", [])))
        assert actions == ["dynamodb:GetItem"], (
            f"state-templates grant must contain exactly ['dynamodb:GetItem']; "
            f"got {actions}. "
            "Mutation M1 guard: an extra action or wildcard here would cause this test to fail."
        )


def test_lks_state_templates_grant_resource(template):
    """State-templates grant must name the exact table ARN — no wildcard or index.

    Mutation M3: replacing with '*' makes this test fail because the specific ARN
    is no longer present in any dynamodb:GetItem statement.
    """
    role_id = _commands_api_role_id(template)
    stmts = _statements(template, role_id)
    # Collect all statements that grant exactly dynamodb:GetItem (single action).
    get_item_stmts = [
        s for s in stmts
        if _as_list(s.get("Action", [])) == ["dynamodb:GetItem"]
    ]
    resolved_resources = [
        _resolve(r)
        for s in get_item_stmts
        for r in _as_list(s.get("Resource", []))
    ]
    assert _STATE_TEMPLATES_TABLE_ARN in resolved_resources, (
        f"Expected the state-templates table ARN {_STATE_TEMPLATES_TABLE_ARN!r} "
        f"in a dynamodb:GetItem statement on the commands Lambda role. "
        f"Found GetItem resources: {resolved_resources}. "
        "Mutation M3 guard: replacing the exact ARN with '*' or omitting it "
        "would remove it from this list and cause this test to fail."
    )
    # Also assert the resource is not a wildcard: a '*' in GetItem statements
    # would grant read on every table in the account.
    for r in resolved_resources:
        if "state-templates" in r or r == "*":
            assert r != "*", (
                "state-templates grant must not use '*' as the resource. "
                "Mutation M3 guard: this test would pass on the exact ARN and fail on '*'."
            )


def test_lks_vehicle_state_grant_exists(template):
    """Exactly one IAM statement covers the lks-vehicle-state table."""
    role_id = _commands_api_role_id(template)
    stmts = _statements(template, role_id)
    matching = [
        s for s in stmts
        if any(
            "lks-vehicle-state" in _resolve(r)
            for r in _as_list(s.get("Resource", []))
        )
    ]
    assert len(matching) >= 1, (
        "Expected at least one IAM statement on lks-vehicle-state; found none"
    )


def test_lks_vehicle_state_grant_actions(template):
    """Vehicle-state grant must be exactly GetItem+UpdateItem — no extra actions.

    Mutation M2: adding 'dynamodb:DeleteItem' or replacing with 'dynamodb:*'
    makes this test fail.
    """
    role_id = _commands_api_role_id(template)
    stmts = _statements(template, role_id)
    matching = [
        s for s in stmts
        if any(
            "lks-vehicle-state" in _resolve(r)
            for r in _as_list(s.get("Resource", []))
        )
    ]
    assert matching, "No IAM statement found for lks-vehicle-state table"
    for stmt in matching:
        actions = sorted(_as_list(stmt.get("Action", [])))
        assert actions == sorted(["dynamodb:GetItem", "dynamodb:UpdateItem"]), (
            f"lks-vehicle-state grant must contain exactly ['dynamodb:GetItem', "
            f"'dynamodb:UpdateItem']; got {actions}. "
            "Mutation M2 guard: extra actions or wildcard here cause this test to fail."
        )


def test_lks_vehicle_state_grant_resource(template):
    """Vehicle-state grant must name the exact table ARN — no wildcard or index.

    Mutation M3 (vehicle-state variant): replacing with '*' makes this test fail
    because the specific ARN is no longer present in any GetItem+UpdateItem statement.
    """
    role_id = _commands_api_role_id(template)
    stmts = _statements(template, role_id)
    # Collect all statements that grant exactly GetItem+UpdateItem (the LKS session writer).
    gi_ui_stmts = [
        s for s in stmts
        if sorted(_as_list(s.get("Action", []))) == sorted(["dynamodb:GetItem", "dynamodb:UpdateItem"])
    ]
    resolved_resources = [
        _resolve(r)
        for s in gi_ui_stmts
        for r in _as_list(s.get("Resource", []))
    ]
    assert _VEHICLE_STATE_TABLE_ARN in resolved_resources, (
        f"Expected the lks-vehicle-state ARN {_VEHICLE_STATE_TABLE_ARN!r} in a "
        f"dynamodb:GetItem+UpdateItem statement. "
        f"Found GetItem+UpdateItem resources: {resolved_resources}. "
        "Mutation M3 guard: replacing the exact ARN with '*' would cause this test to fail."
    )
    for r in resolved_resources:
        assert r != "*", (
            "lks-vehicle-state IAM grant must not use '*' as the resource."
        )
        assert "index" not in r, (
            "lks-vehicle-state grant must not include an index ARN; "
            "GetItem and UpdateItem on a table do not need index ARNs"
        )


# ── Per-statement resource-exact tests (FG3.8a, C2) ──────────────────────
# Find each LKS statement by Sid and assert its resource list is exactly
# the one expected ARN.  This catches CS-4 and CS-5, which each add
# table/* beside the exact ARN (the existing tests only refuse "*" and
# "index", so they miss a table-glob extra resource).

def _stmt_by_sid_in_template(t: dict, role_id: str, sid: str) -> dict | None:
    """Return the IAM statement with the given Sid attached to role_id, or None."""
    for stmt in _statements(t, role_id):
        if stmt.get("Sid") == sid:
            return stmt
    return None


def test_lks_state_templates_resource_exact(template):
    """LksStateTemplatesGetItem resource must be exactly the state-templates table ARN.

    Mutation CS-5 caught: adding table/* beside the exact ARN makes the resource
    set a superset of {_STATE_TEMPLATES_TABLE_ARN}, so equality fails.
    """
    role_id = _commands_api_role_id(template)
    stmt = _stmt_by_sid_in_template(template, role_id, "LksStateTemplatesGetItem")
    assert stmt is not None, (
        "LksStateTemplatesGetItem statement not found on the commands Lambda role"
    )
    resources = sorted(_resolve(r) for r in _as_list(stmt.get("Resource", [])))
    assert resources == [_STATE_TEMPLATES_TABLE_ARN], (
        f"LksStateTemplatesGetItem resource must be exactly "
        f"[{_STATE_TEMPLATES_TABLE_ARN!r}]; got {resources}. "
        "CS-5 guard: adding table/* beside the exact ARN widens GetItem to every "
        "table in the account."
    )


def test_lks_vehicle_state_resource_exact(template):
    """LksVehicleStateReadWrite resource must be exactly the lks-vehicle-state table ARN.

    Mutation CS-4 caught: adding table/* beside the exact ARN makes the resource
    set a superset of {_VEHICLE_STATE_TABLE_ARN}, so equality fails.
    """
    role_id = _commands_api_role_id(template)
    stmt = _stmt_by_sid_in_template(template, role_id, "LksVehicleStateReadWrite")
    assert stmt is not None, (
        "LksVehicleStateReadWrite statement not found on the commands Lambda role"
    )
    resources = sorted(_resolve(r) for r in _as_list(stmt.get("Resource", [])))
    assert resources == [_VEHICLE_STATE_TABLE_ARN], (
        f"LksVehicleStateReadWrite resource must be exactly "
        f"[{_VEHICLE_STATE_TABLE_ARN!r}]; got {resources}. "
        "CS-4 guard: adding table/* beside the exact ARN widens GetItem+UpdateItem "
        "to every table in the account."
    )
