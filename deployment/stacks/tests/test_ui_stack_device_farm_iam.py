# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for the Device Farm iOS viewer's env vars + IAM scope.

Closes `issues/2026-09-29-device-farm-viewer-config-not-in-cdk/`. Six Lambda
environment variables and one inline IAM policy (``CmsDeviceFarmViewer``, 4
statements) used to live only on the deployed staging Lambda / role, set by
hand. The next ``cdk deploy cms-{stage}-ui`` replaced Environment.Variables
wholesale and every /api/v1/device-farm/* route returned 503 until the values
were re-patched — the same drift class as CS_PRODUCER_API_ENDPOINT and
DRIVER_SELF_GUARD_ENABLED.

This file pins:

1. The six env vars land on the main_api Lambda when the six ``deviceFarm*``
   context flags are supplied.
2. The six env vars remain empty / defaulted when NO context is supplied — so a
   fresh external deploy that has not opted in gets a 503, not a stack failure.
3. The four ``CmsDeviceFarmViewer`` statements are present, each with:
      * exact-set actions (Sid identity, not a superset);
      * exact-set resources (project id, bucket name, secret basename come from
        context; wildcards where the live policy uses them, and only there);
      * no widening to region-wildcard or bucket-wildcard scope.
4. Mutation guards — anti-widening properties are asserted **separately** from
   the exact-set tests. An exact-set assertion also fails on a harmless
   reordering, so the mutation guard exists to catch the widening class
   specifically (see ``~/.kiro/steering/testing.md`` § "Mutation testing at
   the green boundary").

The assertions are made against the **synthesized template**, never source text:
a grep proves a line exists, not that CloudFormation receives it.

All identifiers below are synthetic — the AWS-documentation account placeholder
``123456789012`` and a fictional project UUID. The real account id must never
appear in this file, which is not publish-excluded.

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_device_farm_iam.py -v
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

for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_MAIN_API = (
    _REPO_ROOT / "modules" / "cms_ui" / "source" / "handlers" / "main_api"
)
if str(_MAIN_API) not in sys.path:
    sys.path.insert(0, str(_MAIN_API))

_STAGE = "staging"
_ACCOUNT = "123456789012"   # AWS-documentation placeholder — never a real account
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"

# Synthetic values used by the "configured" synth path. Shaped like real ARNs so
# the code's `.rsplit(':', 1)[-1]` extraction produces a plausible id, without
# matching any real Device Farm resource.
_TEST_PROJECT_ID = "00000000-0000-4000-8000-000000000000"
_TEST_PROJECT_ARN = (
    f"arn:aws:devicefarm:{_REGION}:{_ACCOUNT}:project:{_TEST_PROJECT_ID}"
)
_TEST_DEVICE_ARN = (
    f"arn:aws:devicefarm:{_REGION}::device:00000000000000000000000000000000"
)
_TEST_IPA_BUCKET = f"cms-{_STAGE}-device-farm-ipa-{_ACCOUNT}"
_TEST_IPA_KEY = "ios/MeridianMotorsCompanion.ipa"
_TEST_IPA_UPLOAD_ARN = (
    f"arn:aws:devicefarm:{_REGION}:{_ACCOUNT}:project:"
    f"{_TEST_PROJECT_ID}/00000000-0000-4000-8000-000000000001"
)

_CONFIGURED_CTX = {
    "deviceFarmEnabled": "true",
    "deviceFarmProjectArn": _TEST_PROJECT_ARN,
    "deviceFarmDeviceArn": _TEST_DEVICE_ARN,
    "deviceFarmIpaBucket": _TEST_IPA_BUCKET,
    "deviceFarmIpaKey": _TEST_IPA_KEY,
    "deviceFarmIpaUploadArn": _TEST_IPA_UPLOAD_ARN,
}

# Env-var names, restated independently of the stack (mirror of
# test_ui_stack_connected_services_consumer.py's approach — a rename on one side
# must fail here rather than at runtime).
_ENV_KEYS = (
    "DEVICE_FARM_ENABLED",
    "DEVICE_FARM_PROJECT_ARN",
    "DEVICE_FARM_DEVICE_ARN",
    "DEVICE_FARM_IPA_S3_BUCKET",
    "DEVICE_FARM_IPA_S3_KEY",
    "DEVICE_FARM_IPA_UPLOAD_ARN",
)

# The four Sids as they must appear in the synthesized policy.
_SID_SESSION = "DeviceFarmSession"
_SID_REMOTE_DRIVER = "DeviceFarmRemoteDriverEndpoint"
_SID_IPA_BUCKET = "IpaBucketRead"
_SID_DEMO_SECRET = "DemoPasswordRead"


# ── Synth helpers (adapted from test_ui_stack_connected_services_consumer.py) ─

def _resolve(node):
    """Collapse a synthesized ARN node to a plain string where possible."""
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if set(node) == {"Ref"} and node["Ref"] == "AWS::Partition":
            return "aws"
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(_resolve(p) for p in parts)
        if "Fn::ImportValue" in node:
            return f"IMPORT:{_resolve(node['Fn::ImportValue'])}"
        return node
    if isinstance(node, list):
        return [_resolve(p) for p in node]
    return node


def _as_set(node) -> set:
    resolved = _resolve(node)
    if isinstance(resolved, str):
        return {resolved}
    return set(resolved)


def _synth(context: dict | None = None, env_overrides: dict | None = None) -> dict:
    from aws_cdk import App, Environment

    from stacks.ui_stack import UIStack  # noqa: PLC0415

    saved: dict[str, str | None] = {}
    overrides = {"DEPLOYMENT_STAGE": _STAGE, "DRIVER_SELF_GUARD_ENABLED": "true"}
    overrides.update(env_overrides or {})
    for key, value in overrides.items():
        saved[key] = os.environ.get(key)
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    try:
        app = App(context=context or {})
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        raw = app.synth().get_stack_by_name(_UI_STACK).template
        return json.loads(json.dumps(raw))
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _main_api_env(template: dict) -> dict:
    """Return the main_api Lambda's Environment.Variables map.

    Same selector as test_ui_stack_connected_services_consumer.py — Handler
    plus main_api-only FLEET_ENROLLMENT_TABLE_NAME. Logical-id matching would
    break on any unrelated reordering because CDK derives the id from the
    construct path with a hash suffix.
    """
    candidates = []
    for logical_id, resource in template.get("Resources", {}).items():
        if resource.get("Type") != "AWS::Lambda::Function":
            continue
        props = resource.get("Properties", {})
        if props.get("Handler") != "index.handler":
            continue
        env = (props.get("Environment") or {}).get("Variables") or {}
        if "FLEET_ENROLLMENT_TABLE_NAME" in env:
            candidates.append((logical_id, env))
    assert len(candidates) == 1, (
        f"expected exactly one main_api Lambda in {_UI_STACK}, found "
        f"{[c[0] for c in candidates]} — the selector below is measuring the "
        "wrong resource"
    )
    return candidates[0][1]


def _role_statements(template: dict) -> list[dict]:
    """Every inline-policy statement on the main_api execution role.

    Covers both the ``AWS::IAM::Role`` inline ``Policies`` block AND every
    ``AWS::IAM::Policy`` CDK attaches separately via ``role.add_to_policy()``.
    All four Device Farm statements land in the latter shape, so a test that
    only read the former would silently miss them.
    """
    statements: list[dict] = []
    for resource in template.get("Resources", {}).values():
        rtype = resource.get("Type")
        props = resource.get("Properties", {})
        if rtype == "AWS::IAM::Role":
            for policy in props.get("Policies", []) or []:
                statements.extend(
                    (policy.get("PolicyDocument") or {}).get("Statement", []) or []
                )
        elif rtype == "AWS::IAM::Policy":
            statements.extend(
                (props.get("PolicyDocument") or {}).get("Statement", []) or []
            )
    return statements


def _statement_by_sid(statements: list[dict], sid: str) -> dict:
    matching = [s for s in statements if s.get("Sid") == sid]
    assert len(matching) == 1, (
        f"expected exactly one statement with Sid {sid!r}, found "
        f"{len(matching)}: {[s.get('Sid') for s in statements if s.get('Sid')]}"
    )
    return matching[0]


# ── Premise guards ──────────────────────────────────────────────────────────
#
# Every assertion below reduces to "the template contains X". An extractor that
# returns nothing makes every downstream test pass vacuously. Assert the
# extractors are non-trivial on their own.

def test_premise_main_api_lambda_is_findable() -> None:
    template = _synth(context=_CONFIGURED_CTX)
    env = _main_api_env(template)
    assert "FLEETS_TABLE_NAME" in env
    assert "USER_POOL_ID" in env


def test_premise_role_statements_include_appaccess_and_at_least_one_from_add_to_policy() -> None:
    template = _synth(context=_CONFIGURED_CTX)
    statements = _role_statements(template)
    sids = {s.get("Sid") for s in statements if s.get("Sid")}
    # AppAccess statements typically have no Sid, so we check both shapes are
    # represented: at least ONE Sid'd statement (the add_to_policy path is
    # producing an AWS::IAM::Policy) AND at least one DynamoDB action from the
    # inline AppAccess block (proving the AWS::IAM::Role inline shape is also
    # being read).
    assert sids, (
        "no Sid'd statements found — either no AWS::IAM::Policy was attached, "
        "or the extractor is not reading them"
    )
    all_actions = [
        action
        for s in statements
        for action in _as_set(s.get("Action", []))
    ]
    assert any("dynamodb:" in action for action in all_actions), (
        "no dynamodb: action found — the AppAccess inline Policies block on "
        "the Role is not being read"
    )


# ── Env-var wiring ──────────────────────────────────────────────────────────

def test_all_six_env_vars_land_on_the_lambda_when_context_is_supplied() -> None:
    env = _main_api_env(_synth(context=_CONFIGURED_CTX))
    for key in _ENV_KEYS:
        assert key in env, (
            f"{key} is not set on the main_api Lambda — every "
            "/api/v1/device-farm/* route would 503 (feature off), which is "
            "indistinguishable from an intentionally unconfigured stage"
        )


@pytest.mark.parametrize(
    "key,expected",
    [
        ("DEVICE_FARM_ENABLED", "true"),
        ("DEVICE_FARM_PROJECT_ARN", _TEST_PROJECT_ARN),
        ("DEVICE_FARM_DEVICE_ARN", _TEST_DEVICE_ARN),
        ("DEVICE_FARM_IPA_S3_BUCKET", _TEST_IPA_BUCKET),
        ("DEVICE_FARM_IPA_S3_KEY", _TEST_IPA_KEY),
        ("DEVICE_FARM_IPA_UPLOAD_ARN", _TEST_IPA_UPLOAD_ARN),
    ],
)
def test_each_env_var_carries_the_context_value(key: str, expected: str) -> None:
    """Not just present — the value must round-trip verbatim from context."""
    env = _main_api_env(_synth(context=_CONFIGURED_CTX))
    assert _resolve(env[key]) == expected, (
        f"{key} = {_resolve(env[key])!r}; expected {expected!r} — a rename "
        "on either side has broken the wiring silently"
    )


def test_env_vars_default_to_empty_when_no_context_is_supplied() -> None:
    """Absent context must NOT synth-fail, and must give the handler ''.

    ``DEVICE_FARM_ENABLED`` unset means the handler's `in ('1', 'true', 'yes')`
    check fails and the route returns 503 with an explanation — exactly today's
    behaviour on stages that have not opted in. A fresh external deploy still
    works.
    """
    # Clear env fallbacks too, so we exercise the "no context, no env" path.
    env_overrides = {k: None for k in _ENV_KEYS}
    env = _main_api_env(_synth(context={}, env_overrides=env_overrides))
    for key in _ENV_KEYS:
        value = _resolve(env[key])
        if key == "DEVICE_FARM_IPA_S3_KEY":
            # Sole exception: this one has a real default so the handler's
            # `os.environ.get('DEVICE_FARM_IPA_S3_KEY', 'ios/...')` fallback
            # stays intact even when the operator only sets the enable flag.
            assert value == "ios/MeridianMotorsCompanion.ipa"
        else:
            assert value == "", (
                f"{key} is {value!r} when no context is supplied; expected ''"
            )


# ── IAM: DeviceFarmSession (7 actions, project-scoped + wildcards) ──────────

_SESSION_EXPECTED_ACTIONS = {
    "devicefarm:CreateRemoteAccessSession",
    "devicefarm:GetRemoteAccessSession",
    "devicefarm:StopRemoteAccessSession",
    "devicefarm:CreateUpload",
    "devicefarm:GetUpload",
    "devicefarm:InstallToRemoteAccessSession",
    "devicefarm:ListDevices",
}

# The six resource ARNs the live policy grants. Wildcards on upload/session/
# remoteaccesssession types are load-bearing: Device Farm hands those resources
# out per session with server-assigned UUIDs that cannot be pre-declared.
_SESSION_EXPECTED_RESOURCES = {
    f"arn:aws:devicefarm:{_REGION}:{_ACCOUNT}:project:{_TEST_PROJECT_ID}",
    f"arn:aws:devicefarm:{_REGION}:{_ACCOUNT}:project:{_TEST_PROJECT_ID}/*",
    f"arn:aws:devicefarm:{_REGION}::device:*",
    f"arn:aws:devicefarm:{_REGION}:{_ACCOUNT}:upload:*",
    f"arn:aws:devicefarm:{_REGION}:{_ACCOUNT}:session:*",
    f"arn:aws:devicefarm:{_REGION}:{_ACCOUNT}:remoteaccesssession:*",
}


def test_device_farm_session_actions_are_exactly_the_seven_needed() -> None:
    statements = _role_statements(_synth(context=_CONFIGURED_CTX))
    statement = _statement_by_sid(statements, _SID_SESSION)
    assert statement.get("Effect") == "Allow"
    assert _as_set(statement["Action"]) == _SESSION_EXPECTED_ACTIONS, (
        f"DeviceFarmSession actions drifted: got {_as_set(statement['Action'])}, "
        f"expected {_SESSION_EXPECTED_ACTIONS}"
    )


def test_device_farm_session_resources_are_scoped_to_this_project() -> None:
    statements = _role_statements(_synth(context=_CONFIGURED_CTX))
    statement = _statement_by_sid(statements, _SID_SESSION)
    resolved = {_resolve(r) for r in _as_set(statement["Resource"])}
    assert resolved == _SESSION_EXPECTED_RESOURCES, (
        f"DeviceFarmSession resources drifted: got {resolved}, "
        f"expected {_SESSION_EXPECTED_RESOURCES}"
    )


def test_device_farm_session_resources_do_not_widen_to_project_wildcard() -> None:
    """Mutation guard.

    A widening to ``arn:aws:devicefarm:{region}:{account}:project:*`` would
    grant the seven session/upload actions on **every** Device Farm project in
    the account. Asserted separately from the exact-set test above so a failure
    here names the property that failed, not "the set does not match".
    """
    statements = _role_statements(_synth(context=_CONFIGURED_CTX))
    statement = _statement_by_sid(statements, _SID_SESSION)
    project_scoped_ok = f":project:{_TEST_PROJECT_ID}"
    project_scoped_children_ok = f":project:{_TEST_PROJECT_ID}/*"
    project_literal_session_ok = ":project:session"  # only the RemoteDriver Sid uses this
    for resource in _as_set(statement["Resource"]):
        resolved = _resolve(resource)
        if ":project:" not in resolved:
            continue
        assert (
            project_scoped_ok in resolved
            or project_scoped_children_ok in resolved
            or resolved.endswith(project_literal_session_ok)
        ), (
            f"DeviceFarmSession includes a project-scoped resource that is "
            f"neither the pinned project nor its children: {resolved!r}. "
            "A project-wildcard grant would authorise session actions on every "
            "Device Farm project in the account."
        )


def test_device_farm_session_resources_do_not_widen_to_region_wildcard() -> None:
    """Mutation guard against ``arn:aws:devicefarm:*:...`` widening."""
    statements = _role_statements(_synth(context=_CONFIGURED_CTX))
    statement = _statement_by_sid(statements, _SID_SESSION)
    for resource in _as_set(statement["Resource"]):
        resolved = _resolve(resource)
        assert not resolved.startswith("arn:aws:devicefarm:*"), (
            f"DeviceFarmSession includes a region-wildcard resource: {resolved!r}"
        )


# ── IAM: DeviceFarmRemoteDriverEndpoint (literal project:session ARN) ───────

def test_remote_driver_endpoint_statement_is_the_literal_project_session_arn() -> None:
    """Exotic scope from the live policy — not a typo. See the issue report."""
    statements = _role_statements(_synth(context=_CONFIGURED_CTX))
    statement = _statement_by_sid(statements, _SID_REMOTE_DRIVER)
    assert statement.get("Effect") == "Allow"
    assert _as_set(statement["Action"]) == {"devicefarm:GetRemoteAccessSession"}
    resolved = {_resolve(r) for r in _as_set(statement["Resource"])}
    assert resolved == {
        f"arn:aws:devicefarm:{_REGION}:{_ACCOUNT}:project:session"
    }, (
        f"DeviceFarmRemoteDriverEndpoint resource drifted from the literal "
        f"'project:session' shape: got {resolved}"
    )


# ── IAM: IpaBucketRead (single bucket, single prefix) ────────────────────────

def test_ipa_bucket_read_is_scoped_to_the_configured_bucket_and_ios_prefix() -> None:
    statements = _role_statements(_synth(context=_CONFIGURED_CTX))
    statement = _statement_by_sid(statements, _SID_IPA_BUCKET)
    assert statement.get("Effect") == "Allow"
    assert _as_set(statement["Action"]) == {"s3:GetObject"}
    resolved = {_resolve(r) for r in _as_set(statement["Resource"])}
    assert resolved == {f"arn:aws:s3:::{_TEST_IPA_BUCKET}/ios/*"}, (
        f"IpaBucketRead resource drifted: {resolved}"
    )


def test_ipa_bucket_read_does_not_widen_to_all_objects_in_bucket() -> None:
    """Mutation guard against ``arn:aws:s3:::<bucket>/*`` widening.

    The IPA bucket also stores install-manifest sidecars and per-build metadata
    under other prefixes; ``ios/*`` is the ONE prefix the viewer reads. A
    ``/*`` widening would give read access to those siblings.
    """
    statements = _role_statements(_synth(context=_CONFIGURED_CTX))
    statement = _statement_by_sid(statements, _SID_IPA_BUCKET)
    for resource in _as_set(statement["Resource"]):
        resolved = _resolve(resource)
        assert resolved.endswith("/ios/*"), (
            f"IpaBucketRead widened: {resolved!r} does not end in '/ios/*'"
        )


def test_ipa_bucket_read_does_not_widen_to_all_buckets() -> None:
    """Mutation guard against ``arn:aws:s3:::*/*`` widening."""
    statements = _role_statements(_synth(context=_CONFIGURED_CTX))
    statement = _statement_by_sid(statements, _SID_IPA_BUCKET)
    for resource in _as_set(statement["Resource"]):
        resolved = _resolve(resource)
        assert not resolved.startswith("arn:aws:s3:::*"), (
            f"IpaBucketRead widened to bucket wildcard: {resolved!r}"
        )


# ── IAM: DemoPasswordRead (one secret basename, suffix-wildcard scope) ──────

def test_demo_password_read_is_scoped_to_the_one_demo_secret() -> None:
    statements = _role_statements(_synth(context=_CONFIGURED_CTX))
    statement = _statement_by_sid(statements, _SID_DEMO_SECRET)
    assert statement.get("Effect") == "Allow"
    assert _as_set(statement["Action"]) == {"secretsmanager:GetSecretValue"}
    resolved = {_resolve(r) for r in _as_set(statement["Resource"])}
    expected = {
        f"arn:aws:secretsmanager:{_REGION}:{_ACCOUNT}:secret:"
        f"cms-{_STAGE}-demo-user-password-??????"
    }
    assert resolved == expected, (
        f"DemoPasswordRead resource drifted: got {resolved}, expected {expected}"
    )


def test_demo_password_read_does_not_widen_to_a_prefix_wildcard() -> None:
    """Mutation guard.

    ``secret:cms-{stage}-*`` would read every CMS secret on the stage — the
    Federate OIDC client secret, the fleet-driver join code, the connected
    services subscriber credential, etc. Suffix wildcard (``-??????``) is
    idiomatic for Secrets Manager and rotation-tolerant; a prefix wildcard is
    not.
    """
    statements = _role_statements(_synth(context=_CONFIGURED_CTX))
    statement = _statement_by_sid(statements, _SID_DEMO_SECRET)
    for resource in _as_set(statement["Resource"]):
        resolved = _resolve(resource)
        assert resolved.endswith("-??????"), (
            f"DemoPasswordRead resource {resolved!r} does not end in the "
            "6-character suffix wildcard — either the grant authorises nothing "
            "(suffix-less), or it has been widened to a prefix wildcard"
        )
        # A prefix wildcard would show up before the suffix marker.
        without_suffix = resolved.replace("-??????", "")
        assert "*" not in without_suffix, (
            f"DemoPasswordRead resource {resolved!r} contains a prefix "
            "wildcard — that would grant read on unrelated CMS secrets"
        )


# ── Counts: exactly one of each Sid, no extras ─────────────────────────────

@pytest.mark.parametrize(
    "sid",
    [_SID_SESSION, _SID_REMOTE_DRIVER, _SID_IPA_BUCKET, _SID_DEMO_SECRET],
)
def test_each_device_farm_sid_appears_exactly_once(sid: str) -> None:
    """Guard against a Sid drifting or being attached twice — either shape is a
    real defect: a Sid attached to two policies is a bookkeeping error, not
    valid deduplication.
    """
    statements = _role_statements(_synth(context=_CONFIGURED_CTX))
    matching = [s for s in statements if s.get("Sid") == sid]
    assert len(matching) == 1, (
        f"expected exactly one statement with Sid {sid!r}, found "
        f"{len(matching)}"
    )


# ── Unconfigured stage: the Sids ARE still present but their scopes are inert
#     (attach-unconditionally posture, matching the live inline policy today).

def test_iam_statements_are_attached_even_when_no_context_is_supplied() -> None:
    """Attachment posture matches today: the CmsDeviceFarmViewer inline policy
    exists whether or not the feature is opted in, so the CDK-attached
    statements are also present on every synth.

    The scopes on an unconfigured synth are inert:
      * project id defaults to the ``unconfigured`` sentinel, so no real project
        matches the resource ARN;
      * bucket defaults to ``cms-<stage>-device-farm-ipa-<account>``, which does
        not exist on stages that never opted in.

    An IAM statement pointing at a resource that does not exist authorises
    nothing at runtime, which is exactly the "attach unconditionally, gate the
    feature on env" contract.
    """
    env_overrides = {k: None for k in _ENV_KEYS}
    template = _synth(context={}, env_overrides=env_overrides)
    statements = _role_statements(template)
    sids = {s.get("Sid") for s in statements if s.get("Sid")}
    for expected_sid in (
        _SID_SESSION, _SID_REMOTE_DRIVER, _SID_IPA_BUCKET, _SID_DEMO_SECRET,
    ):
        assert expected_sid in sids, (
            f"{expected_sid} missing from unconfigured synth — the attach-"
            "unconditionally posture has been changed; if that is intentional, "
            "update this test to match, but check first that unconfigured "
            "stages still resolve to inert (nonexistent) resources rather than "
            "no grant at all"
        )
