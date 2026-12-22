# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for the vehicle-groundings table on cms-{stage}-storage.

Spec: 2026-10-05-fi-recall-warranty-stage-c § G6-8.

What this file pins
-------------------
* ``cms-{stage}-storage-vehicle-groundings``
  PK vehicleId (S), SK actionId (S).  PITR.  RemovalPolicy RETAIN.
  Encryption AWS_MANAGED.
  Sparse GSI ``open-groundings-index`` (pk openFleetId S, sk groundedAt S,
  projection ALL).

Mutation targets:
  1. Drop PITR                     → test_groundings_table_has_pitr
  2. RETAIN→DESTROY                → test_groundings_table_is_retained
  3. Drop encryption=AWS_MANAGED   → test_groundings_table_is_encrypted
  4. Drop the GSI                  → test_groundings_table_has_open_groundings_gsi
  5. Wrong PK name                 → test_groundings_table_key_schema
  6. Wrong GSI pk                  → test_groundings_table_has_open_groundings_gsi

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_storage_stack_fi_groundings.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

import pytest

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_STORAGE_STACK = f"cms-{_STAGE}-storage"
_GROUNDINGS_TABLE = f"{_STORAGE_STACK}-vehicle-groundings"


@pytest.fixture(scope="module")
def template() -> dict:
    from aws_cdk import App, Environment
    from stacks.storage_stack import StorageStack  # noqa: PLC0415

    saved = {}
    overrides = {"DEPLOYMENT_STAGE": _STAGE, "AWS_REGION": _REGION}
    for k, v in overrides.items():
        saved[k] = os.environ.get(k)
        os.environ[k] = v
    try:
        app = App()
        StorageStack(app, _STORAGE_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(_STORAGE_STACK).template))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _require_table(template: dict, table_name: str) -> dict:
    for resource in template["Resources"].values():
        if resource.get("Type") == "AWS::DynamoDB::Table":
            if resource["Properties"].get("TableName") == table_name:
                return resource
    tables = [
        r["Properties"].get("TableName")
        for r in template["Resources"].values()
        if r.get("Type") == "AWS::DynamoDB::Table"
    ]
    assert False, (
        f"Table {table_name!r} not found. Present: {sorted(t for t in tables if isinstance(t, str))}"
    )


def test_groundings_table_exists(template) -> None:
    """Mutation: remove GroundingsTable from storage_stack.py → fails here."""
    _require_table(template, _GROUNDINGS_TABLE)


def test_groundings_table_key_schema(template) -> None:
    """PK vehicleId (S), SK actionId (S) — § G6-8.

    Mutation: rename pk to vehicleId2 → schema assertion fails.
    """
    resource = _require_table(template, _GROUNDINGS_TABLE)
    props = resource["Properties"]
    schema = {k["AttributeName"]: k["KeyType"] for k in props["KeySchema"]}
    assert schema == {"vehicleId": "HASH", "actionId": "RANGE"}, (
        f"key schema is {schema!r}; expected vehicleId (HASH) and actionId (RANGE)"
    )
    attr_types = {a["AttributeName"]: a["AttributeType"] for a in props["AttributeDefinitions"]}
    assert attr_types.get("vehicleId") == "S", "vehicleId must be type S"
    assert attr_types.get("actionId") == "S", "actionId must be type S"


def test_groundings_table_has_pitr(template) -> None:
    """Mutation: disable PITR → PointInTimeRecoveryEnabled becomes False."""
    resource = _require_table(template, _GROUNDINGS_TABLE)
    pitr = resource["Properties"].get("PointInTimeRecoverySpecification", {})
    assert pitr.get("PointInTimeRecoveryEnabled") is True, (
        f"PointInTimeRecoveryEnabled is {pitr.get('PointInTimeRecoveryEnabled')!r}; expected True"
    )


def test_groundings_table_is_retained(template) -> None:
    """Mutation: RemovalPolicy=DESTROY → DeletionPolicy becomes 'Delete'."""
    resource = _require_table(template, _GROUNDINGS_TABLE)
    assert resource.get("DeletionPolicy") == "Retain", (
        f"DeletionPolicy is {resource.get('DeletionPolicy')!r}; expected 'Retain'"
    )
    assert resource.get("UpdateReplacePolicy") == "Retain"


def test_groundings_table_is_encrypted(template) -> None:
    """Mutation: drop encryption=AWS_MANAGED → SSEEnabled absent/False."""
    resource = _require_table(template, _GROUNDINGS_TABLE)
    sse = resource["Properties"].get("SSESpecification", {})
    assert sse.get("SSEEnabled") is True, (
        f"SSESpecification is {sse!r}; expected SSEEnabled True (TableEncryption.AWS_MANAGED)"
    )
    assert sse.get("SSEType", "KMS") == "KMS"
    assert "KMSMasterKeyId" not in sse, "spec uses AWS-managed key, not a customer key"


def test_groundings_table_has_open_groundings_gsi(template) -> None:
    """Sparse GSI open-groundings-index: pk openFleetId (S), sk groundedAt (S), ALL.

    Mutation: remove the GSI → GlobalSecondaryIndexes absent → fails here.
    Mutation: wrong pk name → schema assertion fails.
    """
    resource = _require_table(template, _GROUNDINGS_TABLE)
    gsis = resource["Properties"].get("GlobalSecondaryIndexes", [])
    names = [g["IndexName"] for g in gsis]
    assert "open-groundings-index" in names, (
        f"GSI open-groundings-index not found; GSIs: {names}"
    )
    gsi = next(g for g in gsis if g["IndexName"] == "open-groundings-index")
    gsi_schema = {k["AttributeName"]: k["KeyType"] for k in gsi["KeySchema"]}
    assert gsi_schema.get("openFleetId") == "HASH", f"GSI schema: {gsi_schema!r}"
    assert gsi_schema.get("groundedAt") == "RANGE", f"GSI schema: {gsi_schema!r}"
    assert gsi.get("Projection", {}).get("ProjectionType") == "ALL", (
        f"projection is {gsi.get('Projection')!r}; expected ALL"
    )



def test_groundings_table_streams_new_and_old_images(template) -> None:
    """Stage C 6.6 (carried from FI stage E): ADP cms_ingest replicates the table from its stream.

    Stage E's "never move a grounded vehicle" reads groundings through ADP, and a return to
    service is an update, so ADP needs both images (as for CMS's other replicated tables).
    Mutations: drop `stream=` → no StreamSpecification; KEYS_ONLY / NEW_IMAGE → wrong view.
    """
    resource = _require_table(template, _GROUNDINGS_TABLE)
    assert resource["Properties"].get("StreamSpecification") == {
        "StreamViewType": "NEW_AND_OLD_IMAGES"
    }


def test_no_cms_stack_resource_reads_the_groundings_stream(template) -> None:
    """The stream exists for ADP only; nothing in the storage stack maps it."""
    lids = [
        lid for lid, r in template["Resources"].items()
        if r.get("Type") == "AWS::DynamoDB::Table"
        and r["Properties"].get("TableName") == _GROUNDINGS_TABLE
    ]
    assert len(lids) == 1
    readers = [
        lid for lid, r in template["Resources"].items()
        if r.get("Type") == "AWS::Lambda::EventSourceMapping"
        and lids[0] in json.dumps(r["Properties"].get("EventSourceArn"))
    ]
    assert readers == []



# ── Who may write the groundings table (stage C 6.6 security review cycle 1 W1) ──
# Flink's `table/cms-*-storage-*` statement and the simulation and predictive roles'
# wildcard statements match this table's name. The table's resource policy denies every
# data write unless the caller is the Fleet Intelligence role.

import fnmatch  # noqa: E402

_WRITE_ACTIONS = {
    "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem",
    "dynamodb:PartiQLInsert", "dynamodb:PartiQLUpdate", "dynamodb:PartiQLDelete",
}
_UI_STACK = f"cms-{_STAGE}-ui"


def _sub(node) -> str:
    """Resolve a plain or Fn::Sub string with this test's account/region/partition."""
    s = node["Fn::Sub"] if isinstance(node, dict) else node
    assert isinstance(s, str), node
    return (s.replace("${AWS::Partition}", "aws").replace("${AWS::AccountId}", _ACCOUNT)
            .replace("${AWS::Region}", _REGION))


def _rp_statements(template) -> list:
    props = _require_table(template, _GROUNDINGS_TABLE)["Properties"]
    return props.get("ResourcePolicy", {}).get("PolicyDocument", {}).get("Statement", [])


def _write_denied(template, principal_arn: str, action: str = "dynamodb:PutItem") -> bool:
    """Does the table's resource policy explicitly deny `action` on the table for this principal?"""
    table_arn = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_GROUNDINGS_TABLE}"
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


def _role(name: str) -> str:
    return f"arn:aws:iam::{_ACCOUNT}:role/{name}"


# A CloudFormation-generated name for the ui stack's FI role (live staging's has this shape:
# cms-staging-ui-FleetIntelligenceRole18594AC3-2bC21ilVPEkD).
_FI_ROLE = _role(f"{_UI_STACK}-FleetIntelligenceRole18594AC3-AbCdEf123456")


def test_groundings_resource_policy_is_exactly_one_deny_on_writes(template) -> None:
    statements = _rp_statements(template)
    assert len(statements) == 1, statements
    st = statements[0]
    assert st["Effect"] == "Deny"
    assert st["Principal"] in ({"AWS": "*"}, "*")
    assert set(st["Action"]) == _WRITE_ACTIONS
    assert [_sub(r) for r in (st["Resource"] if isinstance(st["Resource"], list) else [st["Resource"]])] == [
        f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_GROUNDINGS_TABLE}"
    ]
    assert {k: _sub(v) for k, v in st["Condition"]["ArnNotLike"].items()} == {
        "aws:PrincipalArn": _role(f"{_UI_STACK}-FleetIntelligenceRole*"),
    }


@pytest.mark.parametrize("action", sorted(_WRITE_ACTIONS))
def test_the_fleet_intelligence_role_is_not_denied(template, action) -> None:
    assert not _write_denied(template, _FI_ROLE, action)


@pytest.mark.parametrize("principal", [
    _role(f"cms-{_STAGE}-flink-FlinkRole1234ABCD-AbCdEf123456"),
    _role(f"cms-{_STAGE}-simulation-SimWorkerTaskRole1234ABCD-AbCdEf123456"),
    _role(f"cms-{_STAGE}-simulation-SimulationLambdaRole1234-AbCdEf123456"),
    _role(f"cms-{_STAGE}-predictive-agent-PredictiveRole1234-AbCdEf123456"),
    _role(f"{_UI_STACK}-FleetAPIFunctionServiceRole1234-AbCdEf123456"),
    _role(f"cms-prod-ui-FleetIntelligenceRole18594AC3-AbCdEf123456"),
    _role("AmazonBedrockAgentCoreSDKRuntime-us-west-2-staging"),
    f"arn:aws:iam::{_ACCOUNT}:user/operator",
    f"arn:aws:iam::{_ACCOUNT}:root",
])
@pytest.mark.parametrize("action", ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
                                    "dynamodb:BatchWriteItem", "dynamodb:PartiQLUpdate"])
def test_every_other_principal_is_denied_writes(template, principal, action) -> None:
    assert _write_denied(template, principal, action)


def test_reads_are_not_denied(template) -> None:
    other = _role(f"cms-{_STAGE}-flink-FlinkRole1234ABCD-AbCdEf123456")
    for action in ("dynamodb:GetItem", "dynamodb:Query", "dynamodb:DescribeTable"):
        assert not _write_denied(template, other, action)


@pytest.fixture(scope="module")
def ui_template() -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    saved = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "DRIVER_SELF_GUARD_ENABLED")}
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    try:
        app = App(context={})
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(_UI_STACK).template))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_the_admitted_pattern_names_exactly_the_ui_stacks_writer(template, ui_template) -> None:
    """Cross-stack: the one ui-stack role the policy admits is the role that writes the table.

    CloudFormation names an unnamed role `<stack>-<logicalId>-<random>`, so the ui stack's
    roles whose generated names the pattern admits are those whose logical id starts with
    `FleetIntelligenceRole`. Exactly one, it has no explicit RoleName, and it is the role every
    write grant on the groundings table belongs to.
    """
    # The pattern the storage stack actually deploys, not a copy of it.
    (st,) = _rp_statements(template)
    pattern = _sub(st["Condition"]["ArnNotLike"]["aws:PrincipalArn"])
    roles = {lid: r for lid, r in ui_template["Resources"].items() if r["Type"] == "AWS::IAM::Role"}
    admitted = [lid for lid, r in roles.items()
                if "RoleName" not in r["Properties"]
                and fnmatch.fnmatchcase(_role(f"{_UI_STACK}-{lid}-AbCdEf123456"), pattern)]
    assert len(admitted) == 1, admitted
    named = [r["Properties"]["RoleName"] for r in roles.values() if isinstance(r["Properties"].get("RoleName"), str)]
    assert not [n for n in named if fnmatch.fnmatchcase(_role(n), pattern)], named

    writers = set()
    for r in ui_template["Resources"].values():
        if r["Type"] not in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            continue
        for st in r["Properties"]["PolicyDocument"]["Statement"]:
            actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
            if st.get("Effect", "Allow") != "Allow" or not (set(actions) & _WRITE_ACTIONS | {"dynamodb:*"} & set(actions)):
                continue
            if _GROUNDINGS_TABLE not in json.dumps(st["Resource"]):
                continue
            for role_ref in r["Properties"].get("Roles", []):
                writers.add(role_ref["Ref"])
    assert writers == set(admitted), (writers, admitted)
