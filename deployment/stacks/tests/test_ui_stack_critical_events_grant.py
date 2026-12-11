# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""main_api gets exactly Query+GetItem+Scan on the episodes table and Scan on the rules table.

spec 2026-12-08-critical-events-engine, T4.5, IAM bullet:
  - CriticalEventsRead: exactly dynamodb:Query + GetItem + Scan on the episodes
    table ARN (no index ARN — per-vehicle queries are on PK only; spec S2 reads).
  - CriticalEventRulesRead: exactly dynamodb:Scan on the rules table ARN (spec D11,
    platform-admin and viewer route).

Both tables are in _BESPOKE_GRANTS in test_main_api_table_grant.py so they are NOT
in MainApiTables (which grants writes).

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_critical_events_grant.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parent.parent
for _dir in (str(_DEPLOYMENT), str(_HERE.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"
_TABLE_ARN = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/"

if not (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").is_dir():
    pytest.skip("synth needs modules/cms_ui/source/frontend/build", allow_module_level=True)


def _synth() -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    overrides = {"DEPLOYMENT_STAGE": _STAGE, "DRIVER_SELF_GUARD_ENABLED": "true"}
    saved = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    try:
        app = App()
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(_UI_STACK).template))
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _resolve(node) -> str:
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


def _role_statements(template: dict) -> list[dict]:
    """All IAM statements attached to the main_api Lambda's role."""
    fns = [r["Properties"] for r in template["Resources"].values()
           if r.get("Type") == "AWS::Lambda::Function"
           and r["Properties"].get("Handler") == "index.handler"
           and "FLEET_ENROLLMENT_TABLE_NAME" in ((r["Properties"].get("Environment") or {}).get("Variables") or {})]
    assert len(fns) == 1, f"expected one main_api Lambda, found {len(fns)}"
    fn = fns[0]
    role_id = fn["Role"]["Fn::GetAtt"][0]
    role = template["Resources"][role_id]["Properties"]
    statements = []
    for p in role.get("Policies") or []:
        statements += [dict(s, _policy=p["PolicyName"]) for s in p["PolicyDocument"]["Statement"]]
    managed_refs = {m["Ref"] for m in role.get("ManagedPolicyArns") or [] if isinstance(m, dict) and "Ref" in m}
    for rid, r in template["Resources"].items():
        props = r.get("Properties", {})
        if r.get("Type") == "AWS::IAM::Policy" and {"Ref": role_id} in props.get("Roles", []):
            statements += [dict(s, _policy="attached") for s in props["PolicyDocument"]["Statement"]]
        if r.get("Type") == "AWS::IAM::ManagedPolicy" and (
                rid in managed_refs or {"Ref": role_id} in props.get("Roles", [])):
            statements += [dict(s, _policy=f"managed:{rid}") for s in props["PolicyDocument"]["Statement"]]
    return statements


def _by_sid(statements: list[dict], sid: str) -> dict:
    found = [s for s in statements if s.get("Sid") == sid]
    assert len(found) == 1, f"expected exactly one {sid!r} statement, found {len(found)}"
    return found[0]


@pytest.fixture(scope="module")
def statements():
    tmpl = _synth()
    return _role_statements(tmpl)


# ── CriticalEventsRead ────────────────────────────────────────────────────────

def test_critical_events_read_actions_are_exactly_query_get_item_scan(statements):
    """Mutation guard: a write action or dynamodb:* must fail here. Scan serves the coverage
    route's single filtered scan (decisions.md "Group 4")."""
    stmt = _by_sid(statements, "CriticalEventsRead")
    assert stmt.get("Effect") == "Allow"
    assert set(_as_list(stmt["Action"])) == {"dynamodb:Query", "dynamodb:GetItem", "dynamodb:Scan"}, (
        f"CriticalEventsRead must have exactly Query+GetItem+Scan, "
        f"got {set(_as_list(stmt['Action']))}"
    )


def test_critical_events_read_resource_is_table_arn_only(statements):
    """Mutation guard: 'table/*' or any index ARN must fail here."""
    stmt = _by_sid(statements, "CriticalEventsRead")
    resources = {_resolve(r) for r in _as_list(stmt["Resource"])}
    expected_table = f"cms-{_STAGE}-critical-events"
    expected_arn = f"{_TABLE_ARN}{expected_table}"
    assert resources == {expected_arn}, (
        f"CriticalEventsRead resource must be exactly {{{expected_arn!r}}}, got {resources}"
    )
    # No wildcard, no /index/
    for r in resources:
        assert "*" not in r, f"wildcard in CriticalEventsRead resource: {r}"
        assert "/index/" not in r, f"index ARN in CriticalEventsRead resource: {r}"


def test_critical_events_read_is_not_in_main_api_tables(statements):
    """The episodes table must NOT appear in MainApiTables (which grants writes)."""
    stmt = _by_sid(statements, "MainApiTables")
    resources = {_resolve(r) for r in _as_list(stmt["Resource"])}
    episodes_table_arn = f"{_TABLE_ARN}cms-{_STAGE}-critical-events"
    assert episodes_table_arn not in resources, (
        f"Episodes table {episodes_table_arn!r} must NOT be in MainApiTables "
        f"(which grants writes); it has its own CriticalEventsRead statement."
    )


# ── CriticalEventRulesRead ────────────────────────────────────────────────────

def test_critical_event_rules_read_action_is_exactly_scan(statements):
    """Mutation guard: widening to Query+Scan or dynamodb:* must fail here."""
    stmt = _by_sid(statements, "CriticalEventRulesRead")
    assert stmt.get("Effect") == "Allow"
    assert set(_as_list(stmt["Action"])) == {"dynamodb:Scan"}, (
        f"CriticalEventRulesRead must have exactly Scan, "
        f"got {set(_as_list(stmt['Action']))}"
    )


def test_critical_event_rules_read_resource_is_table_arn_only(statements):
    """Mutation guard: 'table/*' must fail here."""
    stmt = _by_sid(statements, "CriticalEventRulesRead")
    resources = {_resolve(r) for r in _as_list(stmt["Resource"])}
    expected_table = f"cms-{_STAGE}-critical-event-rules"
    expected_arn = f"{_TABLE_ARN}{expected_table}"
    assert resources == {expected_arn}, (
        f"CriticalEventRulesRead resource must be exactly {{{expected_arn!r}}}, got {resources}"
    )
    for r in resources:
        assert "*" not in r, f"wildcard in CriticalEventRulesRead resource: {r}"


def test_critical_event_rules_read_is_not_in_main_api_tables(statements):
    """The rules table must NOT appear in MainApiTables (which grants writes)."""
    stmt = _by_sid(statements, "MainApiTables")
    resources = {_resolve(r) for r in _as_list(stmt["Resource"])}
    rules_table_arn = f"{_TABLE_ARN}cms-{_STAGE}-critical-event-rules"
    assert rules_table_arn not in resources, (
        f"Rules table {rules_table_arn!r} must NOT be in MainApiTables "
        f"(which grants writes); it has its own CriticalEventRulesRead statement."
    )
