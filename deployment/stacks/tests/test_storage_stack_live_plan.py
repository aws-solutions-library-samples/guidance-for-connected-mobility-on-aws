# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guard for ``cms-{stage}-storage-live-plan`` (task 6.2, storage half).

ADP spec ``2026-10-04-cms-adp-convergence-stage2`` § 6.2 and Fix B1 (resource
policy on live-plan writes).

Changed assertions (Fix B1)
---------------------------
``test_live_plan_table_resource`` — The original version pinned the complete
resource dict including the absence of any ResourcePolicy.  After Fix B1 the
table carries an ``OnlyLiveTierWritesLivePlan`` Deny policy, so the expected
dict is updated to include it.  This is the correct change per the architect's
authorisation: "a test that expects … that a live-plan table has no resource
policy" must be updated when the rule makes it wrong.

Run (from deployment/):
    ../.venv/bin/python -m pytest stacks/tests/test_storage_stack_live_plan.py -q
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
_ACCOUNT = "123456789012"  # AWS documentation placeholder
_REGION = "us-west-2"
_STACK = f"cms-{_STAGE}-storage"
_TABLE = f"{_STACK}-live-plan"

_WRITE_ACTIONS = {
    "dynamodb:PutItem",
    "dynamodb:UpdateItem",
    "dynamodb:DeleteItem",
    "dynamodb:BatchWriteItem",
    "dynamodb:PartiQLInsert",
    "dynamodb:PartiQLUpdate",
    "dynamodb:PartiQLDelete",
}


@pytest.fixture(scope="module")
def template() -> dict:
    from aws_cdk import App, Environment
    from stacks.storage_stack import StorageStack  # noqa: PLC0415

    saved = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "AWS_REGION")}
    os.environ.update({"DEPLOYMENT_STAGE": _STAGE, "AWS_REGION": _REGION})
    try:
        app = App()
        StorageStack(app, _STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(_STACK).template))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _tables(template: dict) -> dict[str, dict]:
    return {
        r["Properties"]["TableName"]: r
        for r in template["Resources"].values()
        if r.get("Type") == "AWS::DynamoDB::Table"
        and isinstance(r["Properties"].get("TableName"), str)
    }


def _sub(node) -> str:
    """Resolve a plain or Fn::Sub string with this test's account/region/partition."""
    s = node["Fn::Sub"] if isinstance(node, dict) else node
    assert isinstance(s, str), node
    return (s.replace("${AWS::Partition}", "aws")
              .replace("${AWS::AccountId}", _ACCOUNT)
              .replace("${AWS::Region}", _REGION))


def _role(name: str) -> str:
    return f"arn:aws:iam::{_ACCOUNT}:role/{name}"


def _rp_statements(template: dict) -> list:
    props = _tables(template)[_TABLE]["Properties"]
    return props.get("ResourcePolicy", {}).get("PolicyDocument", {}).get("Statement", [])


# ── updated pinning test (Fix B1 — now includes the resource policy) ──────────

def test_live_plan_table_resource(template: dict) -> None:
    """Pin the complete resource dict: keys, billing, TTL, no stream, encryption, policy.

    CHANGED by Fix B1: ``ResourcePolicy`` is now expected in the Properties dict.
    The original assertion checked for absence of a policy; after B1 the table
    carries ``OnlyLiveTierWritesLivePlan`` — updated to match the new rule.
    """
    assert _tables(template)[_TABLE] == {
        "Type": "AWS::DynamoDB::Table",
        "Properties": {
            "AttributeDefinitions": [
                {"AttributeName": "planDate", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            "BillingMode": "PAY_PER_REQUEST",
            "KeySchema": [
                {"AttributeName": "planDate", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": True},
            "ResourcePolicy": {
                "PolicyDocument": {
                    "Statement": [
                        {
                            "Action": [
                                "dynamodb:PutItem",
                                "dynamodb:UpdateItem",
                                "dynamodb:DeleteItem",
                                "dynamodb:BatchWriteItem",
                                "dynamodb:PartiQLInsert",
                                "dynamodb:PartiQLUpdate",
                                "dynamodb:PartiQLDelete",
                            ],
                            "Condition": {
                                "ArnNotLike": {
                                    "aws:PrincipalArn": [
                                        {"Fn::Sub": f"arn:${{AWS::Partition}}:iam::${{AWS::AccountId}}:role/cms-{_STAGE}-live-tier-planner-${{AWS::Region}}"},
                                        {"Fn::Sub": f"arn:${{AWS::Partition}}:iam::${{AWS::AccountId}}:role/cms-{_STAGE}-live-tier-dispatcher-${{AWS::Region}}"},
                                        {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:user/*"},
                                        {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/aws-reserved/sso.amazonaws.com/*"},
                                    ]
                                }
                            },
                            "Effect": "Deny",
                            "Principal": {"AWS": "*"},
                            "Resource": {"Fn::Sub": f"arn:${{AWS::Partition}}:dynamodb:${{AWS::Region}}:${{AWS::AccountId}}:table/{_TABLE}"},
                            "Sid": "OnlyLiveTierWritesLivePlan",
                        }
                    ],
                    "Version": "2012-10-17",
                }
            },
            "SSESpecification": {"SSEEnabled": True},
            "TableName": _TABLE,
            "TimeToLiveSpecification": {
                "AttributeName": "ttl",
                "Enabled": True,
            },
        },
        "UpdateReplacePolicy": "Retain",
        "DeletionPolicy": "Retain",
    }


def test_live_plan_table_has_no_stream(template: dict) -> None:
    """No StreamSpecification: Flink must not be able to consume it via stream."""
    props = _tables(template)[_TABLE]["Properties"]
    assert "StreamSpecification" not in props


def test_live_plan_table_not_in_stack_tables(template: dict) -> None:
    """The table is outside self.tables so no Output names it and Flink gets no grant."""
    from aws_cdk import App, Environment
    from stacks.storage_stack import StorageStack  # noqa: PLC0415

    saved = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "AWS_REGION")}
    os.environ.update({"DEPLOYMENT_STAGE": _STAGE, "AWS_REGION": _REGION})
    try:
        stack = StorageStack(
            App(), _STACK, env=Environment(account=_ACCOUNT, region=_REGION)
        )
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    assert stack.live_plan_table not in stack.tables.values()


def test_no_output_names_live_plan_table(template: dict) -> None:
    """No CloudFormation Output should reference the live-plan table."""
    lid = next(
        (
            k
            for k, r in template["Resources"].items()
            if r.get("Type") == "AWS::DynamoDB::Table"
            and r["Properties"].get("TableName") == _TABLE
        ),
        None,
    )
    assert lid is not None, f"{_TABLE} not found in Resources"
    outputs = json.dumps(template.get("Outputs", {}))
    assert lid not in outputs
    assert "live-plan" not in outputs


# ── B1: resource policy tests ─────────────────────────────────────────────────

def test_live_plan_resource_policy_is_exactly_one_deny_on_writes(template: dict) -> None:
    """Mutation: drop the statement, flip effect, or widen actions → fails here.

    Verifies the statement count, effect, principal, action set, and resource.
    """
    statements = _rp_statements(template)
    assert len(statements) == 1, f"Expected 1 statement; got {statements}"
    st = statements[0]
    assert st["Effect"] == "Deny", f"Expected Deny; got {st.get('Effect')!r}"
    assert st["Principal"] in ({"AWS": "*"}, "*"), f"Expected AnyPrincipal; got {st.get('Principal')!r}"
    assert set(st["Action"]) == _WRITE_ACTIONS, (
        f"Action mismatch.\nExpected: {sorted(_WRITE_ACTIONS)}\nGot: {sorted(st['Action'])}"
    )
    # Resource must be the table ARN built by name, not a Ref
    resources = st["Resource"] if isinstance(st["Resource"], list) else [st["Resource"]]
    resolved = [_sub(r) for r in resources]
    assert resolved == [f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_TABLE}"], (
        f"Resource must be the table ARN by name; got {resolved!r}"
    )


def test_live_plan_policy_no_control_plane_actions(template: dict) -> None:
    """Mutation: add dynamodb:DescribeTable to Deny → fails this test.

    Control-plane and read actions must NOT be in the Deny: they have no write
    impact and denying DescribeTable would break health checks.
    """
    (st,) = _rp_statements(template)
    control_plane = {"dynamodb:DescribeTable", "dynamodb:ListTables", "dynamodb:CreateTable"}
    read_actions = {"dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan", "dynamodb:BatchGetItem"}
    disallowed = (set(st["Action"]) & (control_plane | read_actions))
    assert not disallowed, (
        f"Deny statement must not include control-plane or read actions; found: {disallowed}"
    )


def _write_denied(template: dict, principal_arn: str, action: str = "dynamodb:PutItem") -> bool:
    """Return True if the policy explicitly denies ``action`` to ``principal_arn``."""
    table_arn = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_TABLE}"
    for st in _rp_statements(template):
        if st.get("Effect") != "Deny" or st.get("Principal") not in ({"AWS": "*"}, "*"):
            continue
        actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
        if not any(fnmatch.fnmatchcase(action, a) for a in actions):
            continue
        resources = st["Resource"] if isinstance(st["Resource"], list) else [st["Resource"]]
        if not any(fnmatch.fnmatchcase(table_arn, _sub(r)) for r in resources):
            continue
        cond = st.get("Condition", {})
        assert set(cond) <= {"ArnNotLike"}, cond
        patterns = cond.get("ArnNotLike", {}).get("aws:PrincipalArn")
        if patterns is None:
            return True
        patterns = patterns if isinstance(patterns, list) else [patterns]
        if not any(fnmatch.fnmatchcase(principal_arn, _sub(p)) for p in patterns):
            return True
    return False


# Planner and dispatcher roles are the non-denied writers.
_PLANNER_ROLE  = _role(f"cms-{_STAGE}-live-tier-planner-{_REGION}")
_DISPATCHER_ROLE = _role(f"cms-{_STAGE}-live-tier-dispatcher-{_REGION}")


@pytest.mark.parametrize("action", sorted(_WRITE_ACTIONS))
def test_planner_role_is_not_denied(template, action) -> None:
    """Mutation: remove planner from the ArnNotLike list → planner gets Denied → fails."""
    assert not _write_denied(template, _PLANNER_ROLE, action), (
        f"Planner role should NOT be denied {action!r}"
    )


@pytest.mark.parametrize("action", sorted(_WRITE_ACTIONS))
def test_dispatcher_role_is_not_denied(template, action) -> None:
    """Mutation: remove dispatcher from the ArnNotLike list → dispatcher gets Denied → fails."""
    assert not _write_denied(template, _DISPATCHER_ROLE, action), (
        f"Dispatcher role should NOT be denied {action!r}"
    )


@pytest.mark.parametrize("principal", [
    _role(f"cms-{_STAGE}-flink-FlinkRole1234ABCD-AbCdEf123456"),
    _role(f"cms-{_STAGE}-simulation-SimWorkerTaskRole1234ABCD-AbCdEf123456"),
    _role(f"cms-{_STAGE}-simulation-SimulationLambdaRole1234-AbCdEf123456"),
    _role(f"cms-{_STAGE}-predictive-agent-PredictiveRole1234-AbCdEf123456"),
    # prod planner role must not match staging's policy exemption
    _role(f"cms-prod-live-tier-planner-{_REGION}"),
    # A planner role in a different region must not match (per region-suffix discipline)
    _role(f"cms-{_STAGE}-live-tier-planner-ap-northeast-1"),
    _role("AmazonBedrockAgentCoreSDKRuntime-us-west-2-staging"),
    f"arn:aws:iam::{_ACCOUNT}:root",
])
@pytest.mark.parametrize("action", ["dynamodb:PutItem", "dynamodb:UpdateItem",
                                     "dynamodb:DeleteItem", "dynamodb:BatchWriteItem"])
def test_every_other_role_is_denied_writes(template, principal, action) -> None:
    """Mutation: widen ArnNotLike to '*' → all principals exempted → _write_denied returns False."""
    assert _write_denied(template, principal, action), (
        f"Principal {principal!r} should be denied {action!r}"
    )


def test_human_operator_user_is_not_denied(template: dict) -> None:
    """IAM users (roster --apply operators) must not be denied writes."""
    user = f"arn:aws:iam::{_ACCOUNT}:user/operator"
    assert not _write_denied(template, user, "dynamodb:PutItem"), (
        "IAM users (roster operators) must not be denied writes to the live-plan table"
    )


def test_sso_role_is_not_denied(template: dict) -> None:
    """SSO-assumed roles (roster --apply operators) must not be denied writes."""
    sso_role = _role("aws-reserved/sso.amazonaws.com/AWSReservedSSO_AdministratorAccess_abc123")
    assert not _write_denied(template, sso_role, "dynamodb:PutItem"), (
        "SSO roles must not be denied writes to the live-plan table"
    )


def test_reads_are_not_denied(template: dict) -> None:
    """Read actions must not appear in the Deny — health checks use GetItem/Query."""
    other = _role(f"cms-{_STAGE}-flink-FlinkRole1234ABCD-AbCdEf123456")
    for action in ("dynamodb:GetItem", "dynamodb:Query", "dynamodb:DescribeTable"):
        assert not _write_denied(template, other, action), (
            f"Read action {action!r} must not be denied by the live-plan resource policy"
        )


# ── B2: cross-stack and name-budget tests ─────────────────────────────────────

def test_policy_arn_patterns_match_simulation_stack_role_names(template: dict) -> None:
    """Cross-stack: the ARN patterns in the policy exactly match the role names
    that simulation_stack.py creates via _live_tier_naming.

    Mutation: change _live_tier_naming.planner_role_name() → either the policy
    pattern or the role name changes, and this test catches the drift.
    """
    from stacks._live_tier_naming import planner_role_name, dispatcher_role_name  # noqa: PLC0415

    (st,) = _rp_statements(template)
    patterns = st["Condition"]["ArnNotLike"]["aws:PrincipalArn"]
    resolved = [_sub(p) for p in patterns]

    expected_planner    = f"arn:aws:iam::{_ACCOUNT}:role/{planner_role_name(_STAGE, _REGION)}"
    expected_dispatcher = f"arn:aws:iam::{_ACCOUNT}:role/{dispatcher_role_name(_STAGE, _REGION)}"

    assert expected_planner in resolved, (
        f"Planner role ARN {expected_planner!r} not in policy patterns {resolved!r}"
    )
    assert expected_dispatcher in resolved, (
        f"Dispatcher role ARN {expected_dispatcher!r} not in policy patterns {resolved!r}"
    )


def test_role_name_fits_64_char_iam_limit_at_longest_region(template: dict) -> None:
    """Budget: name stays ≤64 chars when region is 14 chars (e.g. ap-northeast-1).

    Mutation: lengthen the name template in _live_tier_naming → budget check fails.
    """
    from stacks._live_tier_naming import planner_role_name, dispatcher_role_name  # noqa: PLC0415

    longest_region = "ap-northeast-1"  # 14 chars, the current maximum
    planner_name    = planner_role_name(_STAGE, longest_region)
    dispatcher_name = dispatcher_role_name(_STAGE, longest_region)

    assert len(planner_name) <= 64, (
        f"planner role name too long ({len(planner_name)} chars): {planner_name!r}"
    )
    assert len(dispatcher_name) <= 64, (
        f"dispatcher role name too long ({len(dispatcher_name)} chars): {dispatcher_name!r}"
    )


@pytest.fixture(scope="module")
def sim_template() -> dict:
    """Synthesize the simulation stack to check that role names match."""
    try:
        from aws_cdk import App, Environment
        from stacks.simulation_stack import SimulationStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk or SimulationStack unavailable: {exc}")

    saved = {}
    for k in ("DEPLOYMENT_STAGE", "SIM_IMAGE_MODE_CMS_SIM_SERVICE",
              "SIM_IMAGE_ALLOW_STALE", "DEPLOY_SIMULATION"):
        saved[k] = os.environ.get(k)
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ["SIM_IMAGE_MODE_CMS_SIM_SERVICE"] = "asset"
    os.environ["SIM_IMAGE_ALLOW_STALE"] = "1"
    os.environ.setdefault("DEPLOY_SIMULATION", "true")
    try:
        app = App()
        SimulationStack(app, f"cms-{_STAGE}-simulation",
                        env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(
            app.synth().get_stack_by_name(f"cms-{_STAGE}-simulation").template
        ))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_policy_role_arns_equal_sim_stack_rolenames(template: dict, sim_template: dict) -> None:
    """Cross-stack: the exact ARN of each live-tier role in the simulation stack
    equals the ARN the storage stack's policy allows.

    Mutation: change a role_name= kwarg in simulation_stack.py without updating
    _live_tier_naming → the policy admits the new name but this test fails because
    the resolved ARN no longer matches the role's RoleName.
    """
    # Resolve the policy's ArnNotLike patterns at this test's account/region.
    (st,) = _rp_statements(template)
    patterns = st["Condition"]["ArnNotLike"]["aws:PrincipalArn"]
    resolved_patterns = {_sub(p) for p in patterns}

    # Find the two live-tier roles in the simulation template by their logical IDs.
    roles = {
        lid: r for lid, r in sim_template["Resources"].items()
        if r["Type"] == "AWS::IAM::Role"
    }
    planner_role_ids    = [lid for lid in roles if "LiveTierPlannerRole" in lid]
    dispatcher_role_ids = [lid for lid in roles if "LiveTierDispatcherRole" in lid]
    assert len(planner_role_ids)    == 1, f"Expected 1 planner role; found: {planner_role_ids}"
    assert len(dispatcher_role_ids) == 1, f"Expected 1 dispatcher role; found: {dispatcher_role_ids}"

    def _arn_from_role(lid: str) -> str:
        role_name = roles[lid]["Properties"].get("RoleName")
        assert isinstance(role_name, str) and role_name, (
            f"Role {lid!r} has no explicit RoleName — B2 requires a region-suffixed name"
        )
        return f"arn:aws:iam::{_ACCOUNT}:role/{role_name}"

    planner_arn    = _arn_from_role(planner_role_ids[0])
    dispatcher_arn = _arn_from_role(dispatcher_role_ids[0])

    assert planner_arn in resolved_patterns, (
        f"Simulation stack's planner ARN {planner_arn!r} is not in the "
        f"storage policy's allowed set {sorted(resolved_patterns)}"
    )
    assert dispatcher_arn in resolved_patterns, (
        f"Simulation stack's dispatcher ARN {dispatcher_arn!r} is not in the "
        f"storage policy's allowed set {sorted(resolved_patterns)}"
    )
