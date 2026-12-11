# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for the vehicle-snapshot read IAM statement and env var.

Spec: cms/.kiro/specs/2026-10-22-vehicle-data-consistency/ task 5.1 Stage B

Guards:
  1. ``VEHICLE_SNAPSHOT_TABLE_NAME`` is set on the main_api Lambda, value
     ``cms-{stage}-storage-vehicle-snapshot``.
  2. A statement with Sid ``VehicleSnapshotRead`` exists on the Lambda's role
     with EXACTLY ``dynamodb:GetItem`` and ``dynamodb:BatchGetItem``.
  3. The resource is the vehicle-snapshot table ARN only — no ``/index/*`` ARN.
  4. The table is NOT added to ``_main_api_tables`` (that list grants writes).

Mutation guards:
  - Widening actions is caught by the exact-action test.
  - Adding ``/index/*`` is caught by the resource test.
  - Using ``table/*`` is caught by the resource test.

Synthetic identifiers only (``123456789012`` AWS-documentation placeholder).

Run (from deployment/)::
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_vehicle_snapshot_iam.py -v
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
_REPO_ROOT = _DEPLOYMENT.parent

for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"

_SID = "VehicleSnapshotRead"
_EXPECTED_TABLE = f"cms-{_STAGE}-storage-vehicle-snapshot"
_EXPECTED_TABLE_ARN = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_EXPECTED_TABLE}"
)
_EXPECTED_ACTIONS = {"dynamodb:GetItem", "dynamodb:BatchGetItem"}

if not (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").is_dir():
    pytest.skip(
        "synth needs modules/cms_ui/source/frontend/build (yarn build)",
        allow_module_level=True,
    )


# ── Synth helpers ─────────────────────────────────────────────────────────────

def _resolve(node) -> str:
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
    if isinstance(node, list):
        return {_resolve(p) for p in node}
    return {_resolve(node)}


def _synth() -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    saved: dict = {}
    overrides = {"DEPLOYMENT_STAGE": _STAGE, "DRIVER_SELF_GUARD_ENABLED": "true"}
    for key, value in overrides.items():
        saved[key] = os.environ.get(key)
        os.environ[key] = value
    try:
        app = App(context={})
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(_UI_STACK).template))
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@pytest.fixture(scope="module")
def template() -> dict:
    return _synth()


def _main_api_lambda_props(template: dict) -> dict:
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
    props = _main_api_lambda_props(template)
    role_ref = props.get("Role", {})
    assert "Fn::GetAtt" in role_ref
    return role_ref["Fn::GetAtt"][0]


def _main_api_env(template: dict) -> dict:
    return (_main_api_lambda_props(template).get("Environment") or {}).get("Variables") or {}


def _role_statements(template: dict) -> list[dict]:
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


def _statement_by_sid(statements: list[dict], sid: str) -> dict:
    matching = [s for s in statements if s.get("Sid") == sid]
    assert len(matching) == 1, (
        f"expected one statement Sid={sid!r}, found {len(matching)}"
    )
    return matching[0]


# ── Premise ───────────────────────────────────────────────────────────────────

def test_premise_main_api_lambda_findable(template) -> None:
    assert "FLEETS_TABLE_NAME" in _main_api_env(template)


# ── Env-var wiring ────────────────────────────────────────────────────────────

def test_vehicle_snapshot_table_name_env_var_present(template) -> None:
    """VEHICLE_SNAPSHOT_TABLE_NAME is set on the main_api Lambda."""
    env = _main_api_env(template)
    assert "VEHICLE_SNAPSHOT_TABLE_NAME" in env, (
        "VEHICLE_SNAPSHOT_TABLE_NAME missing from main_api Lambda environment; "
        "the route falls back to an empty string and logs 'not set' on every request"
    )


def test_vehicle_snapshot_table_name_env_var_value(template) -> None:
    """VEHICLE_SNAPSHOT_TABLE_NAME resolves to cms-{stage}-storage-vehicle-snapshot."""
    env = _main_api_env(template)
    assert "VEHICLE_SNAPSHOT_TABLE_NAME" in env
    resolved = _resolve(env["VEHICLE_SNAPSHOT_TABLE_NAME"])
    assert resolved == _EXPECTED_TABLE, (
        f"expected {_EXPECTED_TABLE!r}, got {resolved!r}"
    )


# ── IAM statement ─────────────────────────────────────────────────────────────

def test_vehicle_snapshot_read_statement_present(template) -> None:
    """Statement with Sid=VehicleSnapshotRead exists on the main_api role."""
    statements = _role_statements(template)
    sids = [s.get("Sid") for s in statements if s.get("Sid")]
    assert _SID in sids, (
        f"Sid {_SID!r} not found on main_api role; present sids: {sids}"
    )


def test_vehicle_snapshot_read_actions_exact(template) -> None:
    """Statement allows EXACTLY dynamodb:GetItem and dynamodb:BatchGetItem."""
    stmt = _statement_by_sid(_role_statements(template), _SID)
    actions = _as_set(stmt.get("Action", []))
    assert actions == _EXPECTED_ACTIONS, (
        f"expected exactly {_EXPECTED_ACTIONS}, got {actions!r} — "
        "do not add Scan, Query, or write actions to the snapshot statement"
    )


def test_vehicle_snapshot_read_resource_is_table_arn_only(template) -> None:
    """Statement resource is the table ARN only — no /index/* suffix."""
    stmt = _statement_by_sid(_role_statements(template), _SID)
    resources = _as_set(stmt.get("Resource", []))
    assert resources == {_EXPECTED_TABLE_ARN}, (
        f"expected exactly {{{_EXPECTED_TABLE_ARN!r}}}, got {resources!r} — "
        "no index ARN; BatchGetItem does not use indexes"
    )


def test_vehicle_snapshot_table_not_in_main_api_tables(template) -> None:
    """Vehicle-snapshot table ARN is NOT in the MainApiTablePolicy managed policy.

    That policy grants writes (PutItem, UpdateItem, DeleteItem).  The snapshot
    table is read-only; keep it in its own statement.
    """
    resources_under_managed = []
    role_id = _main_api_role_id(template)
    for resource in template.get("Resources", {}).values():
        props = resource.get("Properties", {})
        if resource.get("Type") == "AWS::IAM::ManagedPolicy":
            for stmt in (props.get("PolicyDocument") or {}).get("Statement", []):
                sid = stmt.get("Sid", "")
                if sid and sid.startswith("MainApi"):
                    for r in _as_set(stmt.get("Resource", [])):
                        if _EXPECTED_TABLE in r:
                            resources_under_managed.append(r)
    assert not resources_under_managed, (
        f"vehicle-snapshot table found in MainApiTablePolicy — this grants writes: "
        f"{resources_under_managed}"
    )
