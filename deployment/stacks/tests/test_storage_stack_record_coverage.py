# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guard for ``cms-{stage}-storage-record-coverage`` (task 3.1).

ADP spec ``2026-10-04-cms-adp-convergence-stage2`` § D4. The whole resource is
compared, not selected fields, so a changed key, a dropped stream, a lost PITR
or RETAIN, or an added index or TTL each fail ``test_record_coverage_table_resource``.

Changed assertions (security-review G10 W1)
--------------------------------------------
``test_record_coverage_table_resource`` — The original version expected no
``ResourcePolicy``.  After the G10 W1 fix the table carries an
``OnlyAuthorisedWritersWriteRecordCoverage`` Deny policy, so the expected dict
is updated to include it.

New tests (G10 W1)
-------------------
Policy-shape and mutation-catching tests modelled on
``test_storage_stack_live_plan.py`` (Fix B1).  The mutation suite covers:

M1  Drop the policy statement → _rp_statements returns [].
M2  Flip Effect to "Allow" → effect check fails.
M3  Widen actions to "dynamodb:*" → action-set check fails.
M4  Drop the ArnNotLike condition → _write_denied returns True for every role.
M5  Replace ArnNotLike with ArnLike → roles in the list get Denied; check fails.
M6  Widen resource to "table/*" → resource check fails.
M7  Remove TopupLambdaRole pattern → topup role gets Denied.
M8  Remove IAM-user pattern → operator user gets Denied.
M9  Remove SSO-role pattern → SSO operator gets Denied.

Run (from deployment/):
    ../.venv/bin/python -m pytest stacks/tests/test_storage_stack_record_coverage.py -q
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
_TABLE = f"{_STACK}-record-coverage"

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
        if r.get("Type") == "AWS::DynamoDB::Table" and isinstance(r["Properties"].get("TableName"), str)
    }


def _sub(node) -> str:
    """Resolve a plain or Fn::Sub string with this test's account/region/partition."""
    s = node["Fn::Sub"] if isinstance(node, dict) else node
    assert isinstance(s, str), node
    return (s.replace("${AWS::Partition}", "aws")
              .replace("${AWS::AccountId}", _ACCOUNT)
              .replace("${AWS::Region}", _REGION))


def _rp_statements(template: dict) -> list:
    props = _tables(template)[_TABLE]["Properties"]
    return props.get("ResourcePolicy", {}).get("PolicyDocument", {}).get("Statement", [])


# ── Updated full-resource pin (now includes ResourcePolicy) ──────────────────

def test_record_coverage_table_resource(template):
    """Pin the complete resource dict including the G10-W1 resource policy.

    CHANGED by G10 W1: ``ResourcePolicy`` is now expected in the Properties dict.
    The original assertion checked for the absence of a policy; after W1 the table
    carries ``OnlyAuthorisedWritersWriteRecordCoverage`` — updated to match.
    """
    assert _tables(template)[_TABLE] == {
        "Type": "AWS::DynamoDB::Table",
        "Properties": {
            "AttributeDefinitions": [
                {"AttributeName": "vehicleId", "AttributeType": "S"},
                {"AttributeName": "coverageKey", "AttributeType": "S"},
            ],
            "BillingMode": "PAY_PER_REQUEST",
            "KeySchema": [
                {"AttributeName": "vehicleId", "KeyType": "HASH"},
                {"AttributeName": "coverageKey", "KeyType": "RANGE"},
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
                                        {
                                            "Fn::Sub": (
                                                "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/"
                                                f"cms-{_STAGE}-managed-history-TopupLambdaRole*"
                                            )
                                        },
                                        {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:user/*"},
                                        {
                                            "Fn::Sub": (
                                                "arn:${AWS::Partition}:iam::${AWS::AccountId}"
                                                ":role/aws-reserved/sso.amazonaws.com/*"
                                            )
                                        },
                                    ]
                                }
                            },
                            "Effect": "Deny",
                            "Principal": {"AWS": "*"},
                            "Resource": {
                                "Fn::Sub": (
                                    "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/"
                                    + _TABLE
                                )
                            },
                            "Sid": "OnlyAuthorisedWritersWriteRecordCoverage",
                        }
                    ],
                    "Version": "2012-10-17",
                }
            },
            "SSESpecification": {"SSEEnabled": True},
            "StreamSpecification": {"StreamViewType": "NEW_AND_OLD_IMAGES"},
            "TableName": _TABLE,
        },
        "UpdateReplacePolicy": "Retain",
        "DeletionPolicy": "Retain",
    }


def test_record_coverage_table_is_not_shared_through_the_tables_dict(template):
    """Every `tables` entry is exported and granted to the Flink role; this table
    is neither, so the storage deploy adds one table and one stream and nothing
    else (task 3.1 Verify 2), and no other stack imports it."""
    from aws_cdk import App, Environment
    from stacks.storage_stack import StorageStack  # noqa: PLC0415

    saved = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "AWS_REGION")}
    os.environ.update({"DEPLOYMENT_STAGE": _STAGE, "AWS_REGION": _REGION})
    try:
        stack = StorageStack(App(), _STACK, env=Environment(account=_ACCOUNT, region=_REGION))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    assert stack.record_coverage_table not in stack.tables.values()
    assert not any("record-coverage" in (o.get("Export", {}).get("Name") or "")
                   for o in template["Outputs"].values())
    lid = next(k for k, r in template["Resources"].items()
               if r.get("Type") == "AWS::DynamoDB::Table" and r["Properties"].get("TableName") == _TABLE)
    assert lid not in json.dumps(template.get("Outputs", {}))


def test_no_lambda_reads_the_record_coverage_stream_in_cms(template):
    """CMS writes coverage and never reads its stream; ADP's transformer is its one reader."""
    table_ids = {
        lid for lid, r in template["Resources"].items()
        if r.get("Type") == "AWS::DynamoDB::Table" and r["Properties"].get("TableName") == _TABLE
    }
    for r in template["Resources"].values():
        if r.get("Type") != "AWS::Lambda::EventSourceMapping":
            continue
        arn = r["Properties"].get("EventSourceArn")
        assert not (isinstance(arn, dict) and arn.get("Fn::GetAtt", [None])[0] in table_ids)


# ── G10 W1: resource policy shape and mutation-catching tests ─────────────────

def test_record_coverage_policy_is_exactly_one_deny_on_writes(template: dict) -> None:
    """M1/M2/M3/M6: one statement, Deny, all write actions, table ARN by name.

    Mutants caught:
      M1 — drop the statement → len assertion fails.
      M2 — flip Effect to Allow → effect check fails.
      M3 — widen actions to dynamodb:* → action-set check fails.
      M6 — widen resource to table/* → resolved ARN check fails.
    """
    statements = _rp_statements(template)
    assert len(statements) == 1, f"Expected 1 statement; got {statements}"
    st = statements[0]
    assert st["Effect"] == "Deny", f"Expected Deny; got {st.get('Effect')!r}"
    assert st["Principal"] in ({"AWS": "*"}, "*"), (
        f"Expected AnyPrincipal; got {st.get('Principal')!r}"
    )
    assert set(st["Action"]) == _WRITE_ACTIONS, (
        f"Action mismatch.\nExpected: {sorted(_WRITE_ACTIONS)}\nGot: {sorted(st['Action'])}"
    )
    # Resource must be the table ARN built by name, not a Ref.
    resources = st["Resource"] if isinstance(st["Resource"], list) else [st["Resource"]]
    resolved = [_sub(r) for r in resources]
    expected_arn = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_TABLE}"
    assert resolved == [expected_arn], (
        f"Resource must be the table ARN by name; got {resolved!r}"
    )


def test_record_coverage_policy_no_control_plane_or_read_actions(template: dict) -> None:
    """Control-plane and read actions must NOT be in the Deny.

    Denying DescribeTable would break health checks; denying GetItem would
    break the planner/dispatcher reads.
    """
    (st,) = _rp_statements(template)
    control_plane = {"dynamodb:DescribeTable", "dynamodb:ListTables", "dynamodb:CreateTable"}
    read_actions = {"dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan", "dynamodb:BatchGetItem"}
    disallowed = set(st["Action"]) & (control_plane | read_actions)
    assert not disallowed, (
        f"Deny must not include control-plane or read actions; found: {disallowed}"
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
            # No ArnNotLike → Deny applies to everyone.
            return True
        patterns = patterns if isinstance(patterns, list) else [patterns]
        if not any(fnmatch.fnmatchcase(principal_arn, _sub(p)) for p in patterns):
            return True
    return False


def _role(name: str) -> str:
    return f"arn:aws:iam::{_ACCOUNT}:role/{name}"


# M4: drop the ArnNotLike condition → every principal gets Denied.
# M5: replace ArnNotLike with ArnLike → allowed roles get Denied (inverse).
# M7: remove the TopupLambdaRole pattern → topup role gets Denied.

_TOPUP_ROLE = _role(f"cms-{_STAGE}-managed-history-TopupLambdaRoleABCD1234-EFGH5678")


def test_topup_lambda_role_is_not_denied(template: dict) -> None:
    """M7: removing the TopupLambdaRole pattern → topup role gets Denied → fails here."""
    assert not _write_denied(template, _TOPUP_ROLE), (
        "TopupLambdaRole must not be denied writes to the record-coverage table"
    )


@pytest.mark.parametrize("action", sorted(_WRITE_ACTIONS))
def test_topup_role_is_not_denied_for_every_write_action(template: dict, action: str) -> None:
    """M7 × all actions: each write action individually."""
    assert not _write_denied(template, _TOPUP_ROLE, action), (
        f"TopupLambdaRole must not be denied {action!r}"
    )


def test_human_operator_user_is_not_denied(template: dict) -> None:
    """M8: removing the IAM-user pattern → operator user gets Denied → fails here."""
    user = f"arn:aws:iam::{_ACCOUNT}:user/operator"
    assert not _write_denied(template, user), (
        "IAM users (operator scripts) must not be denied writes to the record-coverage table"
    )


def test_sso_role_is_not_denied(template: dict) -> None:
    """M9: removing the SSO-role pattern → SSO operator gets Denied → fails here."""
    sso_role = _role("aws-reserved/sso.amazonaws.com/AWSReservedSSO_AdministratorAccess_abc123")
    assert not _write_denied(template, sso_role), (
        "SSO roles must not be denied writes to the record-coverage table"
    )


@pytest.mark.parametrize("principal", [
    # Flink role: wildcard cms-*-storage-* would normally reach here but the
    # Deny adds a second gate.
    _role(f"cms-{_STAGE}-storage-FlinkRole1234ABCD-AbCdEf123456"),
    # Simulation stack planner (reads only, but the Deny must not admit it).
    _role(f"cms-{_STAGE}-simulation-LiveTierPlannerRole1234-AbCdEf"),
    # Simulation stack dispatcher (reads only).
    _role(f"cms-{_STAGE}-simulation-LiveTierDispatcherRole1234-AbCd"),
    # Bedrock AgentCore runtime.
    _role("AmazonBedrockAgentCoreSDKRuntime-us-west-2-staging"),
    # prod topup role must not match staging's exception (wrong stage).
    _role(f"cms-prod-managed-history-TopupLambdaRoleABCD1234-EFGH5678"),
    # Account root.
    f"arn:aws:iam::{_ACCOUNT}:root",
])
@pytest.mark.parametrize("action", ["dynamodb:PutItem", "dynamodb:UpdateItem",
                                     "dynamodb:DeleteItem", "dynamodb:BatchWriteItem"])
def test_every_other_role_is_denied_writes(template: dict, principal: str, action: str) -> None:
    """M4/M5: drop/invert the condition → allowed list effectively disappears →
    every role passes through → _write_denied returns False for all → this fails."""
    assert _write_denied(template, principal, action), (
        f"Principal {principal!r} should be denied {action!r}"
    )


def test_reads_are_not_denied(template: dict) -> None:
    """Read actions must not appear in the Deny — planner/dispatcher use GetItem/Query."""
    other = _role(f"cms-{_STAGE}-storage-FlinkRole1234ABCD-AbCdEf123456")
    for action in ("dynamodb:GetItem", "dynamodb:Query", "dynamodb:DescribeTable"):
        assert not _write_denied(template, other, action), (
            f"Read action {action!r} must not be denied by the record-coverage resource policy"
        )


def test_policy_condition_uses_arnotlike_not_arnlike(template: dict) -> None:
    """M5: ArnLike instead of ArnNotLike inverts the allowlist (allowed → denied).

    Checks that the condition key is exactly 'ArnNotLike', not 'ArnLike'.
    """
    (st,) = _rp_statements(template)
    cond = st.get("Condition", {})
    assert "ArnNotLike" in cond, (
        f"Condition must use ArnNotLike (allowlist); got: {list(cond.keys())}"
    )
    assert "ArnLike" not in cond, (
        "ArnLike must not appear in the condition (it would invert the allowlist)"
    )
