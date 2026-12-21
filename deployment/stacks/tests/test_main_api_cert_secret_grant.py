# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Test skeleton: main_api LambdaExecutionRole gets exactly the right Secrets Manager
statements for vehicle-cert key delivery — spec § IAM, T1.5 main_api half (red phase).

Asserts:
  - Exactly one statement with actions {CreateSecret, PutSecretValue, DescribeSecret,
    TagResource} on resource arn:aws:secretsmanager:<region>:<account>:secret:cms/staging/vehicle-cert/*
  - No statement anywhere in the role grants GetSecretValue on the vehicle-cert prefix.
  - No statement grants secretsmanager:* (wildcard action).

These assertions are exact-set (not 'in') — a mutation that widens the action set or the
resource string must FAIL this test.

Run from deployment/:
    .venv/bin/python -m pytest -q stacks/tests/test_main_api_cert_secret_grant.py

Expected to FAIL until T2.1 adds the statements to ui_stack.py (red phase).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent    # deployment/stacks/tests/
_STACKS = _HERE.parent                     # deployment/stacks/
_DEPLOYMENT = _STACKS.parent               # deployment/

for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

_STAGE = "staging"
_ACCOUNT = "123456789012"   # AWS docs placeholder — never a real account id
_REGION = "us-west-2"

_EXPECTED_WRITER_ACTIONS = frozenset({
    "secretsmanager:CreateSecret",
    "secretsmanager:PutSecretValue",
    "secretsmanager:DescribeSecret",
    "secretsmanager:TagResource",
})

_EXPECTED_RESOURCE = (
    f"arn:aws:secretsmanager:{_REGION}:{_ACCOUNT}:secret:cms/{_STAGE}/vehicle-cert/*"
)

# GetSecretValue must NOT appear on the main_api role for the vehicle-cert prefix.
_FORBIDDEN_ACTION = "secretsmanager:GetSecretValue"
_FORBIDDEN_WILDCARD = "secretsmanager:*"


# ---------------------------------------------------------------------------
# Synth helper
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def ui_template() -> dict:
    # UIStack resolves Lambda assets relative to deployment/ ("../modules/..."), so
    # synth from there regardless of where pytest was started, and restore the
    # working directory and environment afterwards so other modules see neither.
    deploy_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    saved_cwd = os.getcwd()
    saved_env = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "DRIVER_SELF_GUARD_ENABLED")}
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    os.chdir(deploy_dir)
    try:
        from aws_cdk import App, Environment
        from stacks.ui_stack import UIStack  # noqa: PLC0415

        app = App(context={})
        UIStack(
            app,
            f"cms-{_STAGE}-ui",
            env=Environment(account=_ACCOUNT, region=_REGION),
        )
        raw = app.synth().get_stack_by_name(f"cms-{_STAGE}-ui").template
    finally:
        os.chdir(saved_cwd)
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return json.loads(json.dumps(raw))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _resolve(node):
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if set(node) == {"Ref"} and node["Ref"] == "AWS::Partition":
            return "aws"
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(_resolve(p) for p in parts)
        return node
    if isinstance(node, list):
        return [_resolve(p) for p in node]
    return node


def _as_set(node) -> set:
    resolved = _resolve(node)
    if isinstance(resolved, str):
        return {resolved}
    return set(resolved)


def _lambda_role_statements(template: dict) -> list[dict]:
    """Return all IAM statements attached (inline or policy) to the LambdaExecutionRole."""
    # Find the LambdaExecutionRole logical id
    role_ids = [
        k for k, v in template["Resources"].items()
        if v["Type"] == "AWS::IAM::Role" and "LambdaExecutionRole" in k
    ]
    assert role_ids, "LambdaExecutionRole not found in template"

    statements = []

    # Inline policies on the role
    for rid in role_ids:
        role_props = template["Resources"][rid]["Properties"]
        for pol in role_props.get("Policies", []):
            statements.extend(pol["PolicyDocument"]["Statement"])

    # Separate IAM::Policy resources attached to the role
    for k, v in template["Resources"].items():
        if v["Type"] == "AWS::IAM::Policy":
            refs = json.dumps(v["Properties"].get("Roles", []))
            if any(rid in refs for rid in role_ids):
                statements.extend(v["Properties"]["PolicyDocument"]["Statement"])

    return statements


def _action_resource_statements(statements, target_action):
    """Return statements whose Action set contains target_action."""
    return [
        s for s in statements
        if target_action in _as_set(s.get("Action", []))
    ]


# ---------------------------------------------------------------------------
# T1.5 main_api half: exactly one writer statement with exact action set + resource
# ---------------------------------------------------------------------------

class TestMainApiCertSecretGrant:
    def test_exactly_one_writer_statement(self, ui_template):
        """Exactly one statement must carry the writer action set."""
        stmts = _lambda_role_statements(ui_template)
        # Find statements that contain CreateSecret
        create_stmts = _action_resource_statements(stmts, "secretsmanager:CreateSecret")
        assert len(create_stmts) == 1, (
            f"expected exactly one statement with secretsmanager:CreateSecret, "
            f"found {len(create_stmts)}"
        )

    def test_writer_statement_has_exact_action_set(self, ui_template):
        """The writer statement must have exactly the four actions — no more, no less."""
        stmts = _lambda_role_statements(ui_template)
        create_stmts = _action_resource_statements(stmts, "secretsmanager:CreateSecret")
        assert len(create_stmts) == 1, "need exactly one CreateSecret statement"
        actions = _as_set(create_stmts[0]["Action"])
        assert actions == _EXPECTED_WRITER_ACTIONS, (
            f"expected actions {sorted(_EXPECTED_WRITER_ACTIONS)}, got {sorted(actions)}"
        )

    def test_writer_statement_has_exact_resource(self, ui_template):
        """The writer statement resource must be the vehicle-cert prefix, not '*'."""
        stmts = _lambda_role_statements(ui_template)
        create_stmts = _action_resource_statements(stmts, "secretsmanager:CreateSecret")
        assert len(create_stmts) == 1
        resources = _as_set(create_stmts[0]["Resource"])
        assert resources == {_EXPECTED_RESOURCE}, (
            f"expected resource {{{_EXPECTED_RESOURCE!r}}}, got {resources}"
        )

    def test_no_get_secret_value_on_vehicle_cert_prefix(self, ui_template):
        """main_api role must not have GetSecretValue matching a real vehicle-cert ARN.

        Uses fnmatch so overly-broad patterns (e.g. ``secret:cms/*``) are caught
        even when the substring "vehicle-cert" is absent from the resource string.
        W3 fix (review g2-cycle1.md): replacing the weaker substring check.
        """
        from fnmatch import fnmatch as _fnmatch
        stmts = _lambda_role_statements(ui_template)
        get_stmts = _action_resource_statements(stmts, _FORBIDDEN_ACTION)
        _SAMPLE_ARN = (
            f"arn:aws:secretsmanager:{_REGION}:{_ACCOUNT}:secret:"
            f"cms/{_STAGE}/vehicle-cert/VEH-X-abcdef-XXXXXX"
        )
        for s in get_stmts:
            resources = _as_set(s.get("Resource", []))
            for r in resources:
                assert not _fnmatch(_SAMPLE_ARN, r), (
                    f"GetSecretValue resource {r!r} matches vehicle-cert secret ARN "
                    f"{_SAMPLE_ARN!r}; main_api must not read vehicle-cert secrets. "
                    "Evaluate resource patterns with fnmatch, not substring search."
                )

    def test_no_wildcard_secretsmanager_action(self, ui_template):
        """No statement may use secretsmanager:* wildcard."""
        stmts = _lambda_role_statements(ui_template)
        wildcard_stmts = _action_resource_statements(stmts, _FORBIDDEN_WILDCARD)
        assert len(wildcard_stmts) == 0, (
            f"secretsmanager:* wildcard found in {len(wildcard_stmts)} statement(s)"
        )



# ---------------------------------------------------------------------------
# W2 failing test (review g2-cycle1.md): stage must come from construct_id
# ---------------------------------------------------------------------------


def test_writer_stage_from_construct_id_not_os_environ():
    """W2: vehicle-cert writer resource stage must come from construct_id, not os.environ.

    Synths cms-dev-ui with DEPLOYMENT_STAGE=staging and asserts the writer
    resource contains cms/dev/ — not cms/staging/.  A hardcoded 'staging' string
    would pass the staging synth (both agree) but fails the dev synth because the
    construct_id-derived stage is 'dev' while os.environ has 'staging'.

    Before fix (source-text check): a hardcoded 'staging' survives because the
    fixture sets DEPLOYMENT_STAGE=staging and the exact-resource assertion passes.
    After fix (synth check with dev construct_id): hardcoded 'staging' produces
    cms/staging/vehicle-cert/*, which mismatches the expected cms/dev/vehicle-cert/*.
    """
    deploy_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    saved_cwd = os.getcwd()
    saved_env = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "DRIVER_SELF_GUARD_ENABLED")}
    # Deliberately set DEPLOYMENT_STAGE=staging while using a dev construct_id.
    # The stage for the writer resource should derive from the construct_id, not
    # from DEPLOYMENT_STAGE.
    os.environ["DEPLOYMENT_STAGE"] = _STAGE   # still 'staging'
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    os.chdir(deploy_dir)
    try:
        from aws_cdk import App, Environment
        from stacks.ui_stack import UIStack  # noqa: PLC0415

        _DEV_STAGE = "dev"
        app = App(context={})
        UIStack(
            app,
            f"cms-{_DEV_STAGE}-ui",   # construct_id uses 'dev'
            env=Environment(account=_ACCOUNT, region=_REGION),
        )
        raw = app.synth().get_stack_by_name(f"cms-{_DEV_STAGE}-ui").template
    finally:
        os.chdir(saved_cwd)
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    template_dev = json.loads(json.dumps(raw))
    stmts = _lambda_role_statements(template_dev)
    create_stmts = _action_resource_statements(stmts, "secretsmanager:CreateSecret")
    assert len(create_stmts) == 1, "no CreateSecret statement in dev-stage synth"
    resources = _as_set(create_stmts[0]["Resource"])
    _EXPECTED_DEV_RESOURCE = (
        f"arn:aws:secretsmanager:{_REGION}:{_ACCOUNT}:secret:cms/{_DEV_STAGE}/vehicle-cert/*"
    )
    assert resources == {_EXPECTED_DEV_RESOURCE}, (
        f"W2: writer resource must use the construct_id-derived stage ('dev'), not "
        f"DEPLOYMENT_STAGE ('staging').  Expected resource:\n  {_EXPECTED_DEV_RESOURCE}\n"
        f"got: {resources}\n\n"
        "A hardcoded 'staging' in the f-string would produce cms/staging/vehicle-cert/* "
        "here and fail this assertion."
    )


def test_no_wildcard_get_action_matches_get_secret_value(ui_template):
    """W4.3: no statement may grant a wildcard action that matches GetSecretValue.

    test_no_wildcard_secretsmanager_action checks for 'secretsmanager:*' only.
    An action like 'secretsmanager:Get*' also covers GetSecretValue but was not
    caught by that test.  This test uses fnmatch so such wildcards are detected.

    Surviving mutation: extra statement granting secretsmanager:Get* on
    secret:cms/* — the old test only rejected 'secretsmanager:*'.
    """
    from fnmatch import fnmatchcase as _fnm
    stmts = _lambda_role_statements(ui_template)
    _VICTIM = "secretsmanager:GetSecretValue"
    for s in stmts:
        actions = _as_set(s.get("Action", []))
        for a in actions:
            # fnmatch is case-insensitive against the lower-cased action so
            # secretsmanager:Get* matches secretsmanager:getsecretvalue.
            if a == _VICTIM:
                continue  # literal GetSecretValue: already rejected elsewhere
            if _fnm(_VICTIM.lower(), a.lower()):
                pytest.fail(
                    f"W4.3: action {a!r} is a wildcard that matches {_VICTIM!r}; "
                    "main_api must not be able to read vehicle-cert secrets. "
                    "Use an exact action set, not a wildcard."
                )


# ---------------------------------------------------------------------------
# Vehicle DELETE: exactly one DeleteSecret statement, on the vehicle-cert prefix
# (issues/2026-10-05-vehicle-delete-leaves-iot-keys)
# ---------------------------------------------------------------------------


def test_delete_secret_is_one_exact_statement_on_the_vehicle_cert_prefix(ui_template):
    """The route force-deletes ``cms/{stage}/vehicle-cert/{vehicleId}``. The grant
    must be DeleteSecret alone, on that prefix alone: a wider resource would let the
    public API role delete other CMS secrets (Federate, Connected Services)."""
    stmts = _lambda_role_statements(ui_template)
    delete_stmts = _action_resource_statements(stmts, "secretsmanager:DeleteSecret")
    assert len(delete_stmts) == 1, (
        f"expected exactly one statement with secretsmanager:DeleteSecret, found {len(delete_stmts)}"
    )
    assert _as_set(delete_stmts[0]["Action"]) == {"secretsmanager:DeleteSecret"}
    assert _as_set(delete_stmts[0]["Resource"]) == {_EXPECTED_RESOURCE}
