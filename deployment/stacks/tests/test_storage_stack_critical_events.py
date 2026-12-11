# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guard for critical-events tables, seeder role, and SSM parameters.

Spec 2026-12-08-critical-events-engine, task T2.3 (§ D6, S1, S2).

Run (from deployment/):
    ../.venv/bin/python -m pytest stacks/tests/test_storage_stack_critical_events.py -q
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
for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

_STAGE   = "staging"
_ACCOUNT = "123456789012"   # AWS documentation placeholder
_REGION  = "us-west-2"
_STACK   = f"cms-{_STAGE}-storage"

_EPISODES_TABLE = f"cms-{_STAGE}-critical-events"
_RULES_TABLE    = f"cms-{_STAGE}-critical-event-rules"
_SEEDER_ROLE    = f"cms-{_STAGE}-critical-event-rules-seeder-{_REGION}"
_ENGINE_ROLE    = f"cms-{_STAGE}-critical-event-engine-{_REGION}"

# 7 write actions. A transaction (the engine's episode + OPEN marker write) is authorised
# per item as PutItem/UpdateItem/DeleteItem/ConditionCheckItem, so these cover it.
# TransactWriteItems is not an IAM action and DynamoDB rejects it in a resource policy
# (issue 2026-12-10-ce-table-resource-policy-invalid-action).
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


# ── helpers ───────────────────────────────────────────────────────────────────

def _tables(template: dict) -> dict[str, dict]:
    return {
        r["Properties"]["TableName"]: r
        for r in template["Resources"].values()
        if r.get("Type") == "AWS::DynamoDB::Table"
        and isinstance(r["Properties"].get("TableName"), str)
    }


def _sub(node) -> str:
    s = node["Fn::Sub"] if isinstance(node, dict) and "Fn::Sub" in node else node
    if isinstance(node, dict) and "Fn::Join" in node:
        _, parts = node["Fn::Join"]
        return "".join(
            _sub(p) if isinstance(p, dict) else p for p in parts
        )
    if isinstance(node, dict) and "Ref" in node:
        return {"AWS::Partition": "aws", "AWS::AccountId": _ACCOUNT,
                "AWS::Region": _REGION}.get(node["Ref"], node["Ref"])
    assert isinstance(s, str), node
    return (s.replace("${AWS::Partition}", "aws")
              .replace("${AWS::AccountId}", _ACCOUNT)
              .replace("${AWS::Region}", _REGION))


def _rp_statements(template: dict, table_name: str) -> list:
    props = _tables(template)[table_name]["Properties"]
    return props.get("ResourcePolicy", {}).get("PolicyDocument", {}).get("Statement", [])


def _write_denied(template: dict, table_name: str, principal_arn: str,
                  action: str = "dynamodb:PutItem") -> bool:
    """Return True only if the policy explicitly Denies `action` to `principal_arn`
    with a Condition this function can fully evaluate (ArnNotLike only).

    Any unrecognised condition operator → return False (cannot prove denial).
    This prevents a mutation that ANDs in an extra key (e.g. Bool/aws:ViaAWSService)
    from silently looking "denied" when the extra clause would prevent the Deny
    from firing for direct SDK writes.
    """
    table_arn = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{table_name}"
    for st in _rp_statements(template, table_name):
        if st.get("Effect") != "Deny":
            continue
        actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
        if not any(fnmatch.fnmatchcase(action, a) for a in actions):
            continue
        resources = st["Resource"] if isinstance(st["Resource"], list) else [st["Resource"]]
        if not any(fnmatch.fnmatchcase(table_arn, _sub(r)) for r in resources):
            continue
        cond = st.get("Condition", {})
        if any(op for op in cond if op != "ArnNotLike"):
            return False  # unknown operator — cannot prove denial
        patterns = cond.get("ArnNotLike", {}).get("aws:PrincipalArn")
        if patterns is None:
            return True
        patterns = patterns if isinstance(patterns, list) else [patterns]
        if not any(fnmatch.fnmatchcase(principal_arn, _sub(p)) for p in patterns):
            return True
    return False


def _resolve_condition(cond: dict) -> dict:
    """Resolve all Fn::Sub/Ref intrinsics inside a Condition dict (one level deep)."""
    out = {}
    for op, kv in cond.items():
        out[op] = {}
        for key, vals in kv.items():
            vals = vals if isinstance(vals, list) else [vals]
            out[op][key] = [_sub(v) for v in vals]
    return out


def _iam_roles(template: dict) -> dict[str, dict]:
    return {
        k: v for k, v in template["Resources"].items()
        if v.get("Type") == "AWS::IAM::Role"
    }


def _ssm_params(template: dict) -> dict[str, dict]:
    return {
        r["Properties"]["Name"]: r
        for r in template["Resources"].values()
        if r.get("Type") == "AWS::SSM::Parameter"
    }


# ── episodes table ────────────────────────────────────────────────────────────

def test_episodes_table_name_no_storage_prefix(template: dict) -> None:
    """Name must NOT match cms-*-storage-*: shared Flink write wildcard must miss.

    MUTATION CAUGHT: naming the table cms-staging-storage-critical-events
    causes this test to fail because the template name now matches cms-*-storage-*.
    """
    assert _EPISODES_TABLE in _tables(template), f"{_EPISODES_TABLE} not found"
    actual_name = _tables(template)[_EPISODES_TABLE]["Properties"]["TableName"]
    assert not fnmatch.fnmatchcase(actual_name, "cms-*-storage-*"), (
        f"Episodes table name must not match cms-*-storage-*; got {actual_name!r}"
    )


def test_episodes_table_keys(template: dict) -> None:
    props = _tables(template)[_EPISODES_TABLE]["Properties"]
    key_schema = {k["AttributeName"]: k["KeyType"] for k in props["KeySchema"]}
    assert key_schema == {"vehicleId": "HASH", "episodeKey": "RANGE"}
    attr_defs = {a["AttributeName"]: a["AttributeType"] for a in props["AttributeDefinitions"]}
    assert attr_defs == {"vehicleId": "S", "episodeKey": "S"}


def test_episodes_table_pitr_retain_sse_deletion_protection(template: dict) -> None:
    r = _tables(template)[_EPISODES_TABLE]
    props = r["Properties"]
    assert props.get("PointInTimeRecoverySpecification", {}).get("PointInTimeRecoveryEnabled") is True
    assert props.get("DeletionProtectionEnabled") is True
    assert props.get("SSESpecification", {}).get("SSEEnabled") is True
    assert r.get("UpdateReplacePolicy") == "Retain"
    assert r.get("DeletionPolicy") == "Retain"


def test_episodes_table_stream_new_image(template: dict) -> None:
    props = _tables(template)[_EPISODES_TABLE]["Properties"]
    assert props.get("StreamSpecification", {}).get("StreamViewType") == "NEW_IMAGE", (
        "episodes table must use NEW_IMAGE stream (AVX episode consumer)"
    )


def test_episodes_policy_exact_actions(template: dict) -> None:
    """Mutation: drop any one of the 7 write actions, or add one → this test fails."""
    (st,) = _rp_statements(template, _EPISODES_TABLE)
    assert set(st["Action"]) == _WRITE_ACTIONS, (
        f"Action mismatch.\nExpected: {sorted(_WRITE_ACTIONS)}\nGot: {sorted(st['Action'])}"
    )


def test_episodes_policy_only_engine_role_excepted(template: dict) -> None:
    """Mutation: add flink_role or main_api role to the ArnNotLike exception list.

    If a second role is added to the exception list, this test fails because the
    list length no longer matches the expected single-entry list.
    """
    (st,) = _rp_statements(template, _EPISODES_TABLE)
    patterns = st["Condition"]["ArnNotLike"]["aws:PrincipalArn"]
    patterns = patterns if isinstance(patterns, list) else [patterns]
    resolved = [_sub(p) for p in patterns]
    expected = [f"arn:aws:iam::{_ACCOUNT}:role/{_ENGINE_ROLE}"]
    assert resolved == expected, (
        f"Exception list must be exactly the engine role; got {resolved!r}"
    )


def test_episodes_policy_effect_and_principal(template: dict) -> None:
    (st,) = _rp_statements(template, _EPISODES_TABLE)
    assert st["Effect"] == "Deny"
    assert st["Principal"] in ({"AWS": "*"}, "*")


def test_episodes_policy_exact_condition(template: dict) -> None:
    """Condition must be exactly ArnNotLike on the engine role — nothing else.

    MUTATION CAUGHT: adding Bool/aws:ViaAWSService alongside ArnNotLike ANDs in
    a clause no direct SDK write carries, so the Deny never fires; this test
    fails directly on the extra key, and _write_denied returns False so
    test_other_roles_denied_episodes also fails.
    """
    (st,) = _rp_statements(template, _EPISODES_TABLE)
    expected = {"ArnNotLike": {"aws:PrincipalArn": [
        f"arn:aws:iam::{_ACCOUNT}:role/{_ENGINE_ROLE}"
    ]}}
    assert _resolve_condition(st.get("Condition", {})) == expected, (
        f"Exact Condition mismatch; got {st.get('Condition')!r}"
    )


def test_engine_role_is_not_denied_episodes(template: dict) -> None:
    """Mutation: remove engine role from the ArnNotLike list → engine is Denied → fails."""
    engine_arn = f"arn:aws:iam::{_ACCOUNT}:role/{_ENGINE_ROLE}"
    for action in sorted(_WRITE_ACTIONS):
        assert not _write_denied(template, _EPISODES_TABLE, engine_arn, action), (
            f"Engine role must NOT be denied {action!r} on episodes table"
        )


@pytest.mark.parametrize("principal", [
    f"arn:aws:iam::{_ACCOUNT}:role/cms-{_STAGE}-flink-FlinkRole1234ABCD-AbCdEf123456",
    f"arn:aws:iam::{_ACCOUNT}:role/cms-{_STAGE}-main-api-MainApiRole1234ABCD-AbCdEf",
    f"arn:aws:iam::{_ACCOUNT}:root",
    # prod engine must not match staging policy
    f"arn:aws:iam::{_ACCOUNT}:role/cms-prod-critical-event-engine-{_REGION}",
    # a different region's engine must not match
    f"arn:aws:iam::{_ACCOUNT}:role/cms-{_STAGE}-critical-event-engine-ap-northeast-1",
])
@pytest.mark.parametrize("action", sorted(_WRITE_ACTIONS))
def test_other_roles_denied_episodes(template, principal, action) -> None:
    """Mutation: widen ArnNotLike to '*' → all denied → test fails."""
    assert _write_denied(template, _EPISODES_TABLE, principal, action), (
        f"{principal!r} must be denied {action!r} on episodes table"
    )


# ── rules table ───────────────────────────────────────────────────────────────

def test_rules_table_pk_only(template: dict) -> None:
    """Rules table has only a PK (event_id); no SK."""
    props = _tables(template)[_RULES_TABLE]["Properties"]
    key_schema = {k["AttributeName"]: k["KeyType"] for k in props["KeySchema"]}
    assert key_schema == {"event_id": "HASH"}
    assert len(props["KeySchema"]) == 1


def test_rules_table_pitr_retain_sse(template: dict) -> None:
    r = _tables(template)[_RULES_TABLE]
    props = r["Properties"]
    assert props.get("DeletionProtectionEnabled") is True
    assert props.get("PointInTimeRecoverySpecification", {}).get("PointInTimeRecoveryEnabled") is True
    assert props.get("SSESpecification", {}).get("SSEEnabled") is True
    assert r.get("UpdateReplacePolicy") == "Retain"
    assert r.get("DeletionPolicy") == "Retain"


def test_rules_table_no_stream(template: dict) -> None:
    props = _tables(template)[_RULES_TABLE]["Properties"]
    assert "StreamSpecification" not in props, "Rules table must not have a stream"


def test_rules_policy_exact_actions(template: dict) -> None:
    """Mutation: drop any one write action → fails."""
    (st,) = _rp_statements(template, _RULES_TABLE)
    assert set(st["Action"]) == _WRITE_ACTIONS, (
        f"Action mismatch.\nExpected: {sorted(_WRITE_ACTIONS)}\nGot: {sorted(st['Action'])}"
    )


def test_rules_policy_only_seeder_role_excepted(template: dict) -> None:
    """Mutation: add flink_role or main_api role to ArnNotLike → fails."""
    (st,) = _rp_statements(template, _RULES_TABLE)
    patterns = st["Condition"]["ArnNotLike"]["aws:PrincipalArn"]
    patterns = patterns if isinstance(patterns, list) else [patterns]
    resolved = [_sub(p) for p in patterns]
    expected = [f"arn:aws:iam::{_ACCOUNT}:role/{_SEEDER_ROLE}"]
    assert resolved == expected, (
        f"Exception list must be exactly the seeder role; got {resolved!r}"
    )


def test_rules_policy_exact_condition(template: dict) -> None:
    """Condition must be exactly ArnNotLike on the seeder role — nothing else.

    MUTATION CAUGHT: adding Bool/aws:ViaAWSService alongside ArnNotLike ANDs in
    a clause no direct SDK write carries, so the Deny never fires; this test
    fails directly on the extra key.
    """
    (st,) = _rp_statements(template, _RULES_TABLE)
    expected = {"ArnNotLike": {"aws:PrincipalArn": [
        f"arn:aws:iam::{_ACCOUNT}:role/{_SEEDER_ROLE}"
    ]}}
    assert _resolve_condition(st.get("Condition", {})) == expected, (
        f"Exact Condition mismatch; got {st.get('Condition')!r}"
    )


def test_seeder_role_is_not_denied_rules(template: dict) -> None:
    """Mutation: remove seeder from ArnNotLike → seeder denied → fails."""
    seeder_arn = f"arn:aws:iam::{_ACCOUNT}:role/{_SEEDER_ROLE}"
    for action in sorted(_WRITE_ACTIONS):
        assert not _write_denied(template, _RULES_TABLE, seeder_arn, action), (
            f"Seeder role must NOT be denied {action!r} on rules table"
        )


@pytest.mark.parametrize("principal", [
    f"arn:aws:iam::{_ACCOUNT}:role/cms-{_STAGE}-flink-FlinkRole1234ABCD-AbCdEf123456",
    f"arn:aws:iam::{_ACCOUNT}:root",
])
@pytest.mark.parametrize("action", sorted(_WRITE_ACTIONS))
def test_other_roles_denied_rules(template, principal, action) -> None:
    """Mutation: widen ArnNotLike to '*' → all pass → fails."""
    assert _write_denied(template, _RULES_TABLE, principal, action), (
        f"{principal!r} must be denied {action!r} on rules table"
    )


# ── seeder role ───────────────────────────────────────────────────────────────

def _seeder_role_resource(template: dict) -> dict:
    for v in _iam_roles(template).values():
        role_name = v["Properties"].get("RoleName")
        if isinstance(role_name, dict) and "Fn::Sub" in role_name:
            resolved = _sub(role_name)
            if resolved == _SEEDER_ROLE:
                return v
    pytest.fail(f"Seeder role {_SEEDER_ROLE!r} not found in template")


def _seeder_inline_policy(template: dict) -> dict:
    seeder_lid = next(
        k for k, v in _iam_roles(template).items()
        if isinstance(v["Properties"].get("RoleName"), dict)
        and _sub(v["Properties"]["RoleName"]) == _SEEDER_ROLE
    )
    for v in template["Resources"].values():
        if v.get("Type") != "AWS::IAM::Policy":
            continue
        roles = v["Properties"].get("Roles", [])
        if any(isinstance(r, dict) and r.get("Ref") == seeder_lid for r in roles):
            return v["Properties"]["PolicyDocument"]
    pytest.fail("Seeder role inline policy not found")


def test_seeder_role_name_region_suffixed(template: dict) -> None:
    """Role name ends in -{region}; avoids collision on multi-region deploy."""
    _seeder_role_resource(template)  # fails if not found


def test_seeder_role_trust_account_principal(template: dict) -> None:
    """Trust policy: account root principal with ArnLike operator condition.

    Mutation: drop the Condition → any principal with sts:AssumeRole allow can
    assume this role, not just human operators → this test fails on empty arns.
    """
    r = _seeder_role_resource(template)
    stmts = r["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    account_root = f"arn:aws:iam::{_ACCOUNT}:root"
    matching = [
        s for s in stmts
        if "Principal" in s and _sub(s["Principal"]["AWS"]) == account_root
    ]
    assert len(matching) == 1, f"Expected exactly one trust statement; got {matching!r}"
    st = matching[0]
    cond = st.get("Condition", {})
    raw_arns = cond.get("ArnLike", {}).get("aws:PrincipalArn", [])
    if not isinstance(raw_arns, list):
        raw_arns = [raw_arns]
    resolved_arns = [_sub(p) for p in raw_arns]
    # SSO roles only (user's decision 2026-12-09, prompt 93): no IAM users.
    expected_arns = [
        f"arn:aws:iam::{_ACCOUNT}:role/aws-reserved/sso.amazonaws.com/*",
    ]
    assert resolved_arns == expected_arns, (
        f"Seeder trust Condition must restrict to SSO operator roles; got {resolved_arns!r}"
    )
    assert not any(":user/" in a for a in resolved_arns)


def test_seeder_no_managed_policies(template: dict) -> None:
    r = _seeder_role_resource(template)
    assert not r["Properties"].get("ManagedPolicyArns"), (
        "Seeder role must have no managed policies"
    )


def test_seeder_rules_exact_actions(template: dict) -> None:
    """Seeder inline policy has exactly PutItem, UpdateItem, GetItem, Scan on the rules table."""
    policy = _seeder_inline_policy(template)
    rules_arn = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_RULES_TABLE}"
    rules_stmts = [
        st for st in policy["Statement"]
        if _sub(st["Resource"]) == rules_arn
    ]
    assert len(rules_stmts) == 1, f"Expected 1 statement on rules table; got {rules_stmts}"
    actions = set(rules_stmts[0]["Action"] if isinstance(rules_stmts[0]["Action"], list)
                  else [rules_stmts[0]["Action"]])
    expected = {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:GetItem", "dynamodb:Scan"}
    assert actions == expected, f"Expected {expected}; got {actions}"


def test_seeder_rules_resource_exact(template: dict) -> None:
    """Mutation: Resource: * → all DDB resources accessible → fails here.

    The resource must be pinned to exactly the rules table ARN.
    """
    policy = _seeder_inline_policy(template)
    rules_arn = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_RULES_TABLE}"
    for st in policy["Statement"]:
        actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
        if "dynamodb:PutItem" in actions:
            resource = _sub(st["Resource"])
            assert resource == rules_arn, (
                f"Seeder PutItem resource must be exactly the rules table ARN; got {resource!r}"
            )


def test_seeder_signal_catalog_scan_only(template: dict) -> None:
    """Signal catalog grant is Scan-only on the signal catalog table."""
    policy = _seeder_inline_policy(template)
    catalog_arn = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-signal-catalog"
    catalog_stmts = [
        st for st in policy["Statement"]
        if _sub(st["Resource"]) == catalog_arn
    ]
    assert len(catalog_stmts) == 1, (
        f"Expected 1 statement on signal-catalog table; got {len(catalog_stmts)}"
    )
    actions = set(catalog_stmts[0]["Action"] if isinstance(catalog_stmts[0]["Action"], list)
                  else [catalog_stmts[0]["Action"]])
    assert actions == {"dynamodb:Scan"}, (
        f"Signal catalog grant must be Scan only; got {actions}"
    )


# ── SSM parameters ────────────────────────────────────────────────────────────

def test_ssm_table_name_parameter(template: dict) -> None:
    params = _ssm_params(template)
    name = f"/cms/{_STAGE}/critical-events/table-name"
    assert name in params, f"SSM parameter {name!r} not found"
    assert params[name]["Properties"]["Value"] == _EPISODES_TABLE


def test_ssm_stream_arn_parameter(template: dict) -> None:
    """SSM stream-arn value must be Fn::GetAtt on the episodes table's StreamArn.

    Mutation: use table_name string instead of table_stream_arn → value is a
    plain string, not a Fn::GetAtt → this test fails.
    """
    params = _ssm_params(template)
    name = f"/cms/{_STAGE}/critical-events/stream-arn"
    assert name in params, f"SSM parameter {name!r} not found"
    value = params[name]["Properties"]["Value"]
    assert isinstance(value, dict) and value.get("Fn::GetAtt", [None, None])[1] == "StreamArn", (
        f"SSM stream-arn value must be Fn::GetAtt[..., StreamArn]; got {value!r}"
    )
    table_lid = value["Fn::GetAtt"][0]
    table_name = template["Resources"][table_lid]["Properties"]["TableName"]
    assert table_name == _EPISODES_TABLE, (
        f"SSM stream-arn must reference {_EPISODES_TABLE!r}; references {table_name!r}"
    )


def test_no_table_resource_policy_names_a_non_iam_action(template: dict) -> None:
    """No DynamoDB table resource policy in the storage stack names a known non-IAM API operation.

    DynamoDB validates resource-policy action names at table creation (synth and cdk-nag
    don't): the 2026-12-10 staging deploy rolled back on "dynamodb:TransactWriteItems"
    (issue 2026-12-10-ce-table-resource-policy-invalid-action). TransactWriteItems and
    TransactGetItems are API operations, not IAM actions (transactions authorise per item).
    Mutant: put TransactWriteItems back in _ce_write_actions -> this test fails.
    """
    # API operation names that are not IAM actions (IAM Access Analyzer validate-policy reports each as
    # INVALID_ACTION; review g6-storage-tx cycle 1).
    not_iam_actions = {
        "dynamodb:TransactWriteItems", "dynamodb:TransactGetItems",
        "dynamodb:ExecuteStatement", "dynamodb:ExecuteTransaction", "dynamodb:BatchExecuteStatement",
    }
    checked = 0
    for res in template["Resources"].values():
        if res["Type"] != "AWS::DynamoDB::Table":
            continue
        doc = (res["Properties"].get("ResourcePolicy") or {}).get("PolicyDocument")
        if not doc:
            continue
        for st in doc["Statement"]:
            actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
            checked += 1
            bad = not_iam_actions & set(actions)
            assert not bad, f"{res['Properties'].get('TableName')}: non-IAM action(s) {sorted(bad)}"
    assert checked >= 2, "expected at least the two critical-events table policies"
