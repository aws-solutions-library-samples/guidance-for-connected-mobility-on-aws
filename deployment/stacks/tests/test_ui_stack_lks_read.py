# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth tests for LKS vehicle-state read wiring in cms-{stage}-ui (spec T4.1).

What this file pins
-------------------
1. LKS_VEHICLE_STATE_TABLE_NAME env var is set to cms-{stage}-lks-vehicle-state.
2. ``LksVehicleStateQuery`` IAM statement exists on the main_api role with:
   - Effect: Allow
   - Action: exactly ["dynamodb:Query"]
   - Resource: exactly one ARN — arn:aws:dynamodb:{region}:{account}:table/cms-{stage}-lks-vehicle-state
   - No /index/* ARN (the route queries by PK only).
   - No wildcard resource (table/* must fail).

Mutations verified before commit (each edit-and-revert cycle):
  MUT3: grant actions widened to ["dynamodb:Query","dynamodb:GetItem"]
        → test_grant_action_set_exact FAIL
  MUT3b: resource widened to "table/*" or "*"
         → test_grant_resource_exact FAIL
  MUT3c: statement removed entirely
         → test_grant_sid_present FAIL

Run (from deployment/)::
    .venv/bin/python -m pytest -q stacks/tests/test_ui_stack_lks_read.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent     # deployment/stacks/tests/
_STACKS = _HERE.parent                      # deployment/stacks/
_DEPLOYMENT = _STACKS.parent               # deployment/

for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

_STAGE = 'staging'
_ACCOUNT = '123456789012'
_REGION = 'us-west-2'
_UI_STACK = f'cms-{_STAGE}-ui'

_LKS_TABLE = f'cms-{_STAGE}-lks-vehicle-state'
_LKS_TABLE_ARN = (
    f'arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_LKS_TABLE}'
)

if not ((_DEPLOYMENT.parent) / 'modules/cms_ui/source/frontend/build').is_dir():
    pytest.skip(
        'synth needs modules/cms_ui/source/frontend/build (yarn build)',
        allow_module_level=True,
    )


# ---------------------------------------------------------------------------
# Synth helpers (same pattern as test_ui_stack_connectivity_platform.py)
# ---------------------------------------------------------------------------

def _synth(env_overrides: dict | None = None) -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    overrides = {
        'DEPLOYMENT_STAGE': _STAGE,
        'DRIVER_SELF_GUARD_ENABLED': 'true',
        'CONNECTIVITY_PLATFORM_URL': None,
    }
    overrides.update(env_overrides or {})
    saved = {k: os.environ.get(k) for k in overrides}
    for key, val in overrides.items():
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val
    try:
        app = App()
        UIStack(app, _UI_STACK, env=__import__('aws_cdk').Environment(
            account=_ACCOUNT, region=_REGION
        ))
        return json.loads(json.dumps(app.synth().get_stack_by_name(_UI_STACK).template))
    finally:
        for key, val in saved.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val


def _main_api_props(template: dict) -> dict:
    found = [
        r['Properties'] for r in template['Resources'].values()
        if r.get('Type') == 'AWS::Lambda::Function'
        and r['Properties'].get('Handler') == 'index.handler'
        and 'FLEET_ENROLLMENT_TABLE_NAME' in (
            (r['Properties'].get('Environment') or {}).get('Variables') or {}
        )
    ]
    assert len(found) == 1
    return found[0]


def _main_api_env(template: dict) -> dict:
    return (
        (_main_api_props(template).get('Environment') or {}).get('Variables') or {}
    )


def _main_api_role_id(template: dict) -> str:
    role_ref = _main_api_props(template).get('Role', {})
    assert 'Fn::GetAtt' in role_ref
    return role_ref['Fn::GetAtt'][0]


def _resolve(node) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if node == {'Ref': 'AWS::Partition'}:
            return 'aws'
        if 'Fn::Join' in node:
            sep, parts = node['Fn::Join']
            return sep.join(_resolve(p) for p in parts)
    return json.dumps(node)


def _role_statements(template: dict, role_id: str) -> list[dict]:
    role_props = template['Resources'][role_id]['Properties']
    stmts: list[dict] = []
    for pol in role_props.get('Policies', []) or []:
        stmts.extend((pol.get('PolicyDocument') or {}).get('Statement', []) or [])
    for res in template['Resources'].values():
        props = res.get('Properties', {})
        if res.get('Type') == 'AWS::IAM::Policy' and {
            'Ref': role_id
        } in (props.get('Roles') or []):
            stmts.extend(
                (props.get('PolicyDocument') or {}).get('Statement', []) or []
            )
    return stmts


def _lks_query_stmts(stmts: list[dict]) -> list[dict]:
    return [
        s for s in stmts
        if s.get('Effect') == 'Allow'
        and s.get('Sid') == 'LksVehicleStateQuery'
    ]


# ---------------------------------------------------------------------------
# Shared fixture
# ---------------------------------------------------------------------------

@pytest.fixture(scope='module')
def template() -> dict:
    return _synth()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_premise_extractor(template):
    """Premise: main_api Lambda and role are findable."""
    env = _main_api_env(template)
    assert 'FLEET_ENROLLMENT_TABLE_NAME' in env, (
        'premise: extractor broken — FLEET_ENROLLMENT_TABLE_NAME absent'
    )


def test_env_var_set(template):
    """LKS_VEHICLE_STATE_TABLE_NAME env var is set to cms-{stage}-lks-vehicle-state."""
    env = _main_api_env(template)
    val = env.get('LKS_VEHICLE_STATE_TABLE_NAME')
    assert val == _LKS_TABLE, (
        f'property: LKS_VEHICLE_STATE_TABLE_NAME must be {_LKS_TABLE!r}; got {val!r}'
    )


def test_grant_sid_present(template):
    """LksVehicleStateQuery statement exists on the main_api role."""
    role_id = _main_api_role_id(template)
    stmts = _role_statements(template, role_id)
    lks_stmts = _lks_query_stmts(stmts)
    assert lks_stmts, (
        'property: LksVehicleStateQuery statement not found on main_api role'
    )


def test_grant_action_set_exact(template):
    """LksVehicleStateQuery allows exactly dynamodb:Query, nothing else."""
    role_id = _main_api_role_id(template)
    stmts = _lks_query_stmts(_role_statements(template, role_id))
    assert stmts
    for s in stmts:
        actions = s.get('Action', [])
        if isinstance(actions, str):
            actions = [actions]
        assert actions == ['dynamodb:Query'], (
            f'property: LksVehicleStateQuery must allow exactly '
            f'["dynamodb:Query"]; got {actions!r}'
        )


def test_grant_resource_exact(template):
    """LksVehicleStateQuery resource is exactly the table ARN (no wildcards, no index)."""
    role_id = _main_api_role_id(template)
    stmts = _lks_query_stmts(_role_statements(template, role_id))
    assert stmts
    for s in stmts:
        resources = s.get('Resource', [])
        if isinstance(resources, str):
            resources = [resources]
        resolved = [_resolve(r) for r in resources]
        assert resolved == [_LKS_TABLE_ARN], (
            f'property: LksVehicleStateQuery resource must be exactly '
            f'[{_LKS_TABLE_ARN!r}]; got {resolved!r}'
        )


def test_grant_no_wildcard_resource(template):
    """LksVehicleStateQuery must NOT grant table/* or * as a resource."""
    role_id = _main_api_role_id(template)
    stmts = _lks_query_stmts(_role_statements(template, role_id))
    for s in stmts:
        resources = s.get('Resource', [])
        if isinstance(resources, str):
            resources = [resources]
        for r in resources:
            resolved = _resolve(r)
            assert not resolved.endswith('/*') and resolved != '*', (
                f'property: LksVehicleStateQuery must not grant wildcard resource; '
                f'found {resolved!r}'
            )


# ---------------------------------------------------------------------------
# T8: LksStateTemplatesRead statement and STATE_TEMPLATES_TABLE_NAME env var (C5)
# ---------------------------------------------------------------------------

_TEMPLATES_TABLE = f'cms-{_STAGE}-state-templates'
_TEMPLATES_TABLE_ARN = (
    f'arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_TEMPLATES_TABLE}'
)


def _lks_templates_stmts(stmts: list[dict]) -> list[dict]:
    return [
        s for s in stmts
        if s.get('Effect') == 'Allow'
        and s.get('Sid') == 'LksStateTemplatesRead'
    ]


def test_t8_state_templates_env_var_set(template):
    """T8: STATE_TEMPLATES_TABLE_NAME is set to cms-{stage}-state-templates."""
    env = _main_api_env(template)
    val = env.get('STATE_TEMPLATES_TABLE_NAME')
    assert val == _TEMPLATES_TABLE, (
        f'T8: STATE_TEMPLATES_TABLE_NAME must be {_TEMPLATES_TABLE!r}; got {val!r}'
    )


def test_t8_lks_state_templates_read_sid_present(template):
    """T8: LksStateTemplatesRead statement exists on the main_api role."""
    role_id = _main_api_role_id(template)
    stmts = _role_statements(template, role_id)
    tpl_stmts = _lks_templates_stmts(stmts)
    assert tpl_stmts, (
        'T8: LksStateTemplatesRead statement not found on main_api role'
    )


def test_t8_lks_state_templates_read_action_exact(template):
    """T8: LksStateTemplatesRead allows exactly ["dynamodb:GetItem"]."""
    role_id = _main_api_role_id(template)
    stmts = _lks_templates_stmts(_role_statements(template, role_id))
    assert stmts
    for s in stmts:
        actions = s.get('Action', [])
        if isinstance(actions, str):
            actions = [actions]
        assert actions == ['dynamodb:GetItem'], (
            f'T8: LksStateTemplatesRead must allow exactly ["dynamodb:GetItem"]; got {actions!r}'
        )


def test_t8_lks_state_templates_read_resource_exact(template):
    """T8: LksStateTemplatesRead resource is exactly the state-templates table ARN (no index, no wildcard)."""
    role_id = _main_api_role_id(template)
    stmts = _lks_templates_stmts(_role_statements(template, role_id))
    assert stmts
    for s in stmts:
        resources = s.get('Resource', [])
        if isinstance(resources, str):
            resources = [resources]
        resolved = [_resolve(r) for r in resources]
        assert resolved == [_TEMPLATES_TABLE_ARN], (
            f'T8: LksStateTemplatesRead resource must be exactly [{_TEMPLATES_TABLE_ARN!r}]; got {resolved!r}'
        )


def test_t8_no_other_statement_names_templates_table(template):
    """T8: no statement OTHER than LksStateTemplatesRead names the state-templates table ARN."""
    role_id = _main_api_role_id(template)
    stmts = _role_statements(template, role_id)
    offenders = [
        s.get('Sid') for s in stmts
        if s.get('Sid') != 'LksStateTemplatesRead'
        and any(
            _resolve(r) == _TEMPLATES_TABLE_ARN
            or _resolve(r).startswith(_TEMPLATES_TABLE_ARN + '/')
            for r in (s.get('Resource', []) if isinstance(s.get('Resource'), list) else [s.get('Resource', '')])
        )
    ]
    assert not offenders, (
        f'T8: statements {offenders} also name the state-templates table; only LksStateTemplatesRead should'
    )
