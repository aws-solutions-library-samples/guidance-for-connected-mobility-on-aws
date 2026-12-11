# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for the carmaker's connectivity platform wiring on cms-{stage}-ui.

Spec: 2026-10-26-fleet-connectivity-panel T1.4

Guards (all RED until T3.2 ships the context reader, env var, and grant):

1. No connectivityPlatformUrl context → CONNECTIVITY_PLATFORM_URL absent or empty,
   no execute-api:Invoke grant.
2. Context set to a valid execute-api URL → CONNECTIVITY_PLATFORM_URL env var equals
   the value AND exactly one execute-api:Invoke statement covering
   arn:aws:execute-api:<region>:<account>:<api>/<stage>/GET/fleet/v1/vehicles/*/connectivity.
3. A URL that is not an execute-api.amazonaws.com host fails synth.
4. phase1 in deployment/Makefile passes ``-c connectivityPlatformUrl=<...>``
   so the value reaches cdk deploy (prevents silent empty env var at deploy time).

Mutation targets (for the implementor, not run here):
  - Remove the Condition from the grant → guard 1b catches an unconditional grant.
  - Use a wildcard ARN → guard 2b catches the wrong resource.
  - Drop the context read → guard 2a catches the missing env var.

All identifiers are synthetic (123456789012 per the AWS-documentation convention).

Run from deployment/::
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_connectivity_platform.py -v
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

_HERE       = Path(__file__).resolve().parent    # deployment/stacks/tests/
_STACKS     = _HERE.parent                        # deployment/stacks/
_DEPLOYMENT = _STACKS.parent                      # deployment/
_REPO_ROOT  = _DEPLOYMENT.parent

for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

_STAGE    = 'staging'
_ACCOUNT  = '123456789012'
_REGION   = 'us-west-2'
_UI_STACK = f'cms-{_STAGE}-ui'

# A valid execute-api URL for the stack region. Region in the URL must match
# the stack region so the ARN resolves consistently.
_VALID_URL = (
    f'https://abc123defg.execute-api.{_REGION}.amazonaws.com/{_STAGE}'
)

# A URL that fails the execute-api host requirement — no execute-api segment.
_MALFORMED_URL = 'https://not-an-execute-api-host.example.com/staging'

if not (_REPO_ROOT / 'modules/cms_ui/source/frontend/build').is_dir():
    pytest.skip(
        'synth needs modules/cms_ui/source/frontend/build (yarn build)',
        allow_module_level=True,
    )


# ── Synth / extraction helpers ────────────────────────────────────────────────

def _synth(context: dict | None = None, env_overrides: dict | None = None) -> dict:
    """Synthesise cms-{stage}-ui and return its template as a plain dict."""
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    overrides = {
        'DEPLOYMENT_STAGE':            _STAGE,
        'DRIVER_SELF_GUARD_ENABLED':   'true',
        'CONNECTIVITY_PLATFORM_URL':   None,  # ensure absent by default
    }
    overrides.update(env_overrides or {})
    saved = {k: os.environ.get(k) for k in overrides}
    for key, val in overrides.items():
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val
    try:
        app = App(context=context or {})
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        raw = app.synth().get_stack_by_name(_UI_STACK).template
        return json.loads(json.dumps(raw))
    finally:
        for key, val in saved.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val


def _main_api_props(template: dict) -> dict:
    """Properties dict of the main_api Lambda (FleetAPIFunction)."""
    found = [
        r['Properties'] for r in template['Resources'].values()
        if r.get('Type') == 'AWS::Lambda::Function'
        and r['Properties'].get('Handler') == 'index.handler'
        and 'FLEET_ENROLLMENT_TABLE_NAME' in (
            (r['Properties'].get('Environment') or {}).get('Variables') or {}
        )
    ]
    assert len(found) == 1, f'expected one main_api Lambda, found {len(found)}'
    return found[0]


def _main_api_env(template: dict) -> dict:
    """Environment.Variables of the main_api Lambda."""
    return (
        (_main_api_props(template).get('Environment') or {}).get('Variables') or {}
    )


def _main_api_role_id(template: dict) -> str:
    """Logical resource ID of main_api's execution role."""
    role_ref = _main_api_props(template).get('Role', {})
    assert 'Fn::GetAtt' in role_ref, f'unexpected role reference: {role_ref!r}'
    return role_ref['Fn::GetAtt'][0]


def _resolve(node) -> str:
    """Collapse a synthesised ARN/value node to a plain string."""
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
    """All IAM statements on main_api's execution role (inline + managed policies)."""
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


def _execute_api_invoke_stmts(stmts: list[dict]) -> list[dict]:
    """Filter to Allow statements that include execute-api:Invoke."""
    result = []
    for s in stmts:
        if s.get('Effect') != 'Allow':
            continue
        actions = s['Action'] if isinstance(s['Action'], list) else [s['Action']]
        if 'execute-api:Invoke' in actions:
            result.append(s)
    return result


# ── Premise: extractor is non-vacuous ─────────────────────────────────────────

@pytest.fixture(scope='module')
def no_context_template() -> dict:
    return _synth()


@pytest.fixture(scope='module')
def configured_template() -> dict:
    return _synth(context={'connectivityPlatformUrl': _VALID_URL})


def test_premise_main_api_findable(no_context_template):
    """Extractor works — FLEET_ENROLLMENT_TABLE_NAME present on main_api Lambda."""
    env = _main_api_env(no_context_template)
    assert 'FLEET_ENROLLMENT_TABLE_NAME' in env, (
        'premise: _main_api_env extractor broken — FLEET_ENROLLMENT_TABLE_NAME absent'
    )


def test_premise_role_statements_nonempty(no_context_template):
    """Role statements extractor returns at least one statement."""
    role_id = _main_api_role_id(no_context_template)
    stmts = _role_statements(no_context_template, role_id)
    assert stmts, 'premise: role statements extractor returned nothing'


# ── Guard 1a: no context → env var absent or empty ───────────────────────────

def test_no_context_no_env_var(no_context_template):
    """Guard 1a: without connectivityPlatformUrl context the env var must be absent."""
    env = _main_api_env(no_context_template)
    val = env.get('CONNECTIVITY_PLATFORM_URL')
    assert not val, (
        'property: no connectivityPlatformUrl context → CONNECTIVITY_PLATFORM_URL '
        f'must be absent or empty; got {val!r}'
    )


# ── Guard 1b: no context → no execute-api:Invoke grant ───────────────────────

def test_no_context_no_execute_api_grant(no_context_template):
    """Guard 1b: without context there must be no execute-api:Invoke grant on the role."""
    role_id = _main_api_role_id(no_context_template)
    violating = _execute_api_invoke_stmts(
        _role_statements(no_context_template, role_id)
    )
    assert not violating, (
        'property: no connectivityPlatformUrl context → no execute-api:Invoke grant '
        f'expected; found: {violating!r}'
    )


# ── Guard 2a: context set → env var present and correct ──────────────────────

def test_context_sets_env_var(configured_template):
    """Guard 2a: connectivityPlatformUrl context → CONNECTIVITY_PLATFORM_URL on Lambda."""
    env = _main_api_env(configured_template)
    assert 'CONNECTIVITY_PLATFORM_URL' in env, (
        'property: connectivityPlatformUrl context → CONNECTIVITY_PLATFORM_URL '
        'missing from main_api Lambda env (T3.2 not built yet)'
    )
    resolved = _resolve(env['CONNECTIVITY_PLATFORM_URL'])
    assert resolved == _VALID_URL, (
        f'property: CONNECTIVITY_PLATFORM_URL must equal {_VALID_URL!r}, '
        f'got {resolved!r}'
    )


# ── Guard 2b: context set → exactly one execute-api:Invoke on the right ARN ──

def test_context_sets_execute_api_grant(configured_template):
    """Guard 2b: context set → exactly one execute-api:Invoke on the correct ARN."""
    role_id = _main_api_role_id(configured_template)
    invoke_stmts = _execute_api_invoke_stmts(
        _role_statements(configured_template, role_id)
    )
    assert len(invoke_stmts) == 1, (
        f'property: exactly one execute-api:Invoke statement expected, '
        f'found {len(invoke_stmts)} (T3.2 not built yet): {invoke_stmts!r}'
    )

    # Build the expected ARN from the URL's api-id, region, and stage.
    # URL format: https://{api-id}.execute-api.{region}.amazonaws.com/{stage}
    m = re.match(
        r'https://([^.]+)\.execute-api\.([\w-]+)\.amazonaws\.com/([^/]+)',
        _VALID_URL,
    )
    assert m, f'test fixture: could not parse execute-api URL {_VALID_URL!r}'
    api_id, url_region, stage = m.groups()
    expected_arn = (
        f'arn:aws:execute-api:{url_region}:{_ACCOUNT}:{api_id}/{stage}'
        '/GET/fleet/v1/vehicles/*/connectivity'
    )

    resources = invoke_stmts[0].get('Resource', [])
    if isinstance(resources, str):
        resources = [resources]
    resolved_set = {_resolve(r) for r in resources}

    assert resolved_set == {expected_arn}, (
        f'property: execute-api:Invoke resource must be exactly '
        f'{{{expected_arn!r}}}; got {resolved_set!r}'
    )


# ── Guard 3: malformed URL fails synth ───────────────────────────────────────

def test_malformed_url_fails_synth():
    """Guard 3: a non execute-api.amazonaws.com URL must fail synth (T3.2 validates)."""
    with pytest.raises(
        Exception,
        match=r'connectivityPlatformUrl|execute-api|invalid|malformed',
    ):
        _synth(context={'connectivityPlatformUrl': _MALFORMED_URL})


# ── Guard 4: Makefile phase1 threads the context key ─────────────────────────

def test_phase1_threads_connectivity_platform_url():
    """Guard 4: phase1 Makefile recipe passes -c connectivityPlatformUrl=<value>."""
    makefile_text = (_DEPLOYMENT / 'Makefile').read_text(encoding='utf-8')
    # Split Makefile into target→recipe body pairs (same logic as
    # test_cdk_context_key_threading.py's _target_bodies()).
    bodies: dict[str, list[str]] = {}
    current: str | None = None
    for line in makefile_text.splitlines(keepends=True):
        m = re.match(r'^([A-Za-z0-9_.\-]+)\s*:(?!=)', line)
        if m:
            current = m.group(1)
            bodies.setdefault(current, [])
        elif line.startswith('\t') and current:
            bodies[current].append(line)
        elif line.strip() and not line.startswith('\t'):
            current = None
    phase1_body = ''.join(bodies.get('phase1', []))
    # Must contain -c connectivityPlatformUrl=<non-empty non-single-dollar value>.
    has_threading = bool(
        re.search(r'-c\s+connectivityPlatformUrl=(\$\$[A-Za-z_(]|\S[^$])', phase1_body)
    )
    assert has_threading, (
        'property: phase1 does not pass -c connectivityPlatformUrl=... to cdk deploy. '
        'T3.2 must add this key to the Makefile recipe so the value is not silently '
        'empty at deploy time. Pattern required: -c connectivityPlatformUrl=$$VAR'
    )
