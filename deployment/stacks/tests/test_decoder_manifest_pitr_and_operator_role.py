"""Synth tests for decoder-manifest PITR + operator role (B2).

Issue: 2026-12-08-decoder-manifest-table-pitr-operator-role
  - cms-<stage>-decoder-manifest table now has PITR enabled
  - DecoderManifestOperatorRole: least-privilege role for generate_decoder_manifest.py
    covering all modes including pointer publish/rollback/unpublish (review cycle 1 W2)

Mutations verified before commit (each edit-and-revert):
  table resource widened to table/cms-<stage>-*     → test_role_actions_and_resources FAIL
  dynamodb:BatchWriteItem added                      → test_role_actions_and_resources FAIL
  S3 resource fwe-manifests/* widened to *           → test_role_actions_and_resources FAIL
  grant_read_write_data(role) added on catalog       → test_role_no_managed_policies_exactly_one_inline FAIL
  trust widened to iam.AnyPrincipal()                → test_role_trust_policy_account_root_only FAIL
  region suffix dropped from role name               → test_role_name_ends_with_region FAIL
  PITR removed                                       → test_decoder_manifest_table_pitr_enabled FAIL
  -- W2 guard-table mutations (task D, review cycle 1) --
  guard table widened to table/cms-<stage>-storage-* → test_role_actions_and_resources FAIL
  dynamodb:PutItem added to guard table              → test_role_actions_and_resources FAIL
  ecs:DescribeTasks widened to *                     → test_role_actions_and_resources + ecs_describe FAIL
  one guard statement removed                        → test_role_actions_and_resources FAIL
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_HERE = Path(__file__).resolve().parent     # deployment/stacks/tests/
_STACKS = _HERE.parent                      # deployment/stacks/
_DEPLOYMENT = _STACKS.parent               # deployment/

for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

from aws_cdk import App, Environment, Stack  # noqa: E402
from aws_cdk import aws_dynamodb as dynamodb  # noqa: E402
from aws_cdk import aws_ec2 as ec2  # noqa: E402

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_FLINK_STACK = f"cms-{_STAGE}-flink"
_DATA_STACK = f"cms-{_STAGE}-data-processing"


# ---------------------------------------------------------------------------
# Synth helpers
# ---------------------------------------------------------------------------

def _synth_data_processing() -> dict:
    try:
        from stacks.data_processing_stack import DataProcessingStack
    except ImportError as exc:
        pytest.skip(f"DataProcessingStack unavailable: {exc}")

    env = {"DEPLOYMENT_STAGE": _STAGE}
    app = App(context={
        f"cms-{_STAGE}-ui-user-pool-arn": (
            f"arn:aws:cognito-idp:{_REGION}:{_ACCOUNT}:userpool/dummy"
        ),
    })
    with __import__("unittest.mock", fromlist=["patch"]).patch.dict(os.environ, env):
        DataProcessingStack(
            app, _DATA_STACK,
            env=Environment(account=_ACCOUNT, region=_REGION),
        )
    raw = app.synth().get_stack_by_name(_DATA_STACK).template
    return json.loads(json.dumps(raw))


@pytest.fixture(scope="module")
def data_template() -> dict:
    return _synth_data_processing()


@pytest.fixture(scope="module")
def flink_template() -> dict:
    try:
        from stacks.flink_stack import FlinkStack
    except ImportError as exc:
        pytest.skip(f"FlinkStack unavailable: {exc}")

    app = App()
    env = Environment(account=_ACCOUNT, region=_REGION)
    net = Stack(app, "cms-test-msk", env=env)
    vpc = ec2.Vpc(net, "Vpc", max_azs=2)
    sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
    storage = Stack(app, "cms-test-storage", env=env)
    pk = dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING)
    tables = {
        k: dynamodb.Table(storage, k, table_name=f"cms-test-storage-{k}", partition_key=pk)
        for k in ("vehicles", "fleet_enrollment", "maintenance_events", "safety_events", "telemetry", "trips")
    }
    FlinkStack(
        app, _FLINK_STACK,
        storage_tables=tables,
        msk_stack=SimpleNamespace(vpc=vpc, msk_security_group=sg, redis_endpoint="redis.test:6379"),
        env=env,
    )
    raw = app.synth().get_stack_by_name(_FLINK_STACK).template
    return json.loads(json.dumps(raw))


def _of_type(t: dict, cfn_type: str) -> dict[str, dict]:
    return {k: v for k, v in t.get("Resources", {}).items() if v["Type"] == cfn_type}


def _resolve(node, template: dict | None = None, region: str = _REGION, account: str = _ACCOUNT) -> str:
    """Resolve CFN intrinsics to plain strings (best-effort)."""
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if set(node) == {"Ref"}:
            ref = node["Ref"]
            if ref == "AWS::Partition":
                return "aws"
            if ref == "AWS::AccountId":
                return account
            if ref == "AWS::Region":
                return region
            return f"{{Ref:{ref}}}"
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(_resolve(p, template, region, account) for p in parts)
        if "Fn::GetAtt" in node and template is not None:
            logical_id, attr = node["Fn::GetAtt"]
            res = template.get("Resources", {}).get(logical_id, {})
            res_type = res.get("Type", "")
            if attr == "Arn":
                if res_type == "AWS::DynamoDB::Table":
                    tname = _resolve(
                        res.get("Properties", {}).get("TableName", logical_id), template, region, account
                    )
                    return f"arn:aws:dynamodb:{region}:{account}:table/{tname}"
                if res_type == "AWS::S3::Bucket":
                    bname = _resolve(
                        res.get("Properties", {}).get("BucketName", logical_id), template, region, account
                    )
                    return f"arn:aws:s3:::{bname}"
            return f"{{GetAtt:{logical_id}.{attr}}}"
        return str(node)
    if isinstance(node, list):
        return [_resolve(p, template, region, account) for p in node]
    return str(node)


def _resources_as_strings(stmt: dict, template: dict | None = None) -> list[str]:
    raw = stmt.get("Resource", [])
    if isinstance(raw, str):
        return [_resolve(raw, template)]
    if isinstance(raw, list):
        return [_resolve(r, template) for r in raw]
    return [_resolve(raw, template)]


def _actions_as_set(stmt: dict) -> frozenset[str]:
    raw = stmt.get("Action", [])
    if isinstance(raw, str):
        return frozenset([raw])
    return frozenset(raw)


def _operator_role(flink_template: dict) -> dict:
    """Find the DecoderManifestOperatorRole resource properties."""
    roles = _of_type(flink_template, "AWS::IAM::Role")
    for props in roles.values():
        if "decoder-manifest-operator" in str(props["Properties"].get("RoleName", "")):
            return props["Properties"]
    raise AssertionError("DecoderManifestOperatorRole not found in template")


# ---------------------------------------------------------------------------
# PITR tests (DataProcessingStack)
# ---------------------------------------------------------------------------

def test_decoder_manifest_table_pitr_enabled(data_template):
    """cms-<stage>-decoder-manifest table must have PITR enabled."""
    tables = _of_type(data_template, "AWS::DynamoDB::Table")
    dm_tables = [
        v["Properties"] for v in tables.values()
        if _resolve(v["Properties"].get("TableName", ""), data_template)
        == f"cms-{_STAGE}-decoder-manifest"
    ]
    assert len(dm_tables) == 1, dm_tables
    pitr = dm_tables[0].get("PointInTimeRecoverySpecification", {})
    assert pitr.get("PointInTimeRecoveryEnabled") is True, (
        f"PointInTimeRecoverySpecification.PointInTimeRecoveryEnabled must be True, got: {pitr}"
    )


# ---------------------------------------------------------------------------
# Operator role tests (FlinkStack)
# ---------------------------------------------------------------------------

def test_role_trust_policy_account_root_only(flink_template):
    """Trust policy must have exactly one statement: sts:AssumeRole, Principal = account root."""
    role = _operator_role(flink_template)
    assume_doc = role["AssumeRolePolicyDocument"]
    stmts = assume_doc["Statement"]
    assert len(stmts) == 1, f"Expected 1 trust statement, got {len(stmts)}: {stmts}"
    s = stmts[0]
    assert s["Action"] == "sts:AssumeRole"
    assert s["Effect"] == "Allow"
    principal = s["Principal"]
    # Must be AWS = account root (arn:<partition>:iam::<account>:root)
    aws_principal = principal.get("AWS")
    assert aws_principal is not None, f"Principal must be AWS, got: {principal}"
    resolved = _resolve(aws_principal, flink_template)
    assert resolved == f"arn:aws:iam::{_ACCOUNT}:root", (
        f"Trust principal must be account root, got: {resolved!r}"
    )
    # No other principal types
    assert set(principal.keys()) == {"AWS"}, f"Unexpected principal keys: {principal}"


def test_role_no_managed_policies_exactly_one_inline(flink_template):
    """Role must have no ManagedPolicyArns and exactly one inline policy named ManifestWork."""
    role = _operator_role(flink_template)
    managed = role.get("ManagedPolicyArns", [])
    assert managed == [], f"Role must have no managed policies, got: {managed}"
    # Check no AWS::IAM::Policy is attached to this role
    role_logical_ids = [
        k for k, v in _of_type(flink_template, "AWS::IAM::Role").items()
        if "decoder-manifest-operator" in str(v["Properties"].get("RoleName", ""))
    ]
    assert len(role_logical_ids) == 1
    role_id = role_logical_ids[0]
    # No standalone IAM policies attached to this role
    for policy_props in _of_type(flink_template, "AWS::IAM::Policy").values():
        roles_field = policy_props["Properties"].get("Roles", [])
        for r in roles_field:
            assert _resolve(r, flink_template) != role_id, (
                f"Standalone IAM policy unexpectedly attached to operator role"
            )
    # Exactly one inline policy
    inline_policies = role.get("Policies", [])
    assert len(inline_policies) == 1, f"Expected 1 inline policy, got {len(inline_policies)}"
    assert inline_policies[0]["PolicyName"] == "ManifestWork"


def test_role_actions_and_resources(flink_template):
    """Exact (action-set, resource-set) pairs across all policies attached to the role.

    Set equality after resolving Fn::Join/Fn::GetAtt to strings.
    No wildcard '*' as the sole resource; no dynamodb:*/s3:*.
    """
    role = _operator_role(flink_template)
    inline_policies = role.get("Policies", [])
    assert len(inline_policies) == 1
    stmts = inline_policies[0]["PolicyDocument"]["Statement"]

    # Build (frozenset(actions), frozenset(resources)) pairs from the template
    pairs = set()
    for s in stmts:
        actions = _actions_as_set(s)
        resources = frozenset(_resources_as_strings(s, flink_template))
        pairs.add((actions, resources, json.dumps(s.get("Condition"), sort_keys=True)))

    # Determine the jar bucket logical ID
    jar_bucket_ids = [
        lid for lid, res in _of_type(flink_template, "AWS::S3::Bucket").items()
        if "FlinkJarBucket" in lid
    ]
    assert len(jar_bucket_ids) == 1, f"Expected one FlinkJarBucket, got: {jar_bucket_ids}"
    jar_bucket_id = jar_bucket_ids[0]
    # Bucket ARN is auto-named; resolve it via the logical ID
    bucket_arn = _resolve(
        {"Fn::GetAtt": [jar_bucket_id, "Arn"]}, flink_template
    )
    # bucket_arn is arn:aws:s3:::<logical-id> when no BucketName property set

    expected_pairs = {
        # 1. DynamoDB CRUD on decoder-manifest table
        (
            frozenset(["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem",
                       "dynamodb:DeleteItem", "dynamodb:Query"]),
            frozenset([f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-decoder-manifest"])
        ),
        # 2. Scan on signal catalog
        (
            frozenset(["dynamodb:Scan"]),
            frozenset([f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-signal-catalog"])
        ),
        # 3. S3 on jar bucket for manifest files
        (
            frozenset(["s3:GetObject", "s3:PutObject"]),
            frozenset([
                f"{bucket_arn}/fwe-manifests/*",
                f"{bucket_arn}/fwe-config/DecoderManifest.bin",
            ])
        ),
        # 4. CloudFormation DescribeStacks on this stack
        (
            frozenset(["cloudformation:DescribeStacks"]),
            frozenset([f"arn:aws:cloudformation:{_REGION}:{_ACCOUNT}:stack/{_FLINK_STACK}/*"])
        ),
        # 5. Guard read: telemetry query (observed_signal_ids, pointer modes)
        (
            frozenset(["dynamodb:Query"]),
            frozenset([f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-storage-telemetry"])
        ),
        # 6. Guard read: vehicles scan (_get_all_vehicle_vins) + GetItem (_resolve_sync_id)
        (
            frozenset(["dynamodb:GetItem", "dynamodb:Scan"]),
            frozenset([f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-storage-vehicles"])
        ),
        # 7. Guard read: live-tier roster query (_get_live_vins)
        (
            frozenset(["dynamodb:Query"]),
            frozenset([f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-storage-live-plan"])
        ),
        # 8. Guard read: model-manifest scan (_get_all_model_manifests)
        (
            frozenset(["dynamodb:Scan"]),
            frozenset([f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-model-manifest"])
        ),
        # 9. Guard read: ECS ListTasks (_get_running_vins). Its resource type is container-instance, so the
        #    cluster is pinned by the ecs:cluster condition (checked below), not by the resource.
        (
            frozenset(["ecs:ListTasks"]),
            frozenset(["*"])
        ),
        # 10. Guard read: ECS DescribeTasks on simulation task ARNs (_get_running_vins)
        (
            frozenset(["ecs:DescribeTasks"]),
            frozenset([f"arn:aws:ecs:{_REGION}:{_ACCOUNT}:task/cms-{_STAGE}-simulation/*"])
        ),
    }

    list_tasks_condition = json.dumps(
        {"ArnEquals": {"ecs:cluster": f"arn:aws:ecs:{_REGION}:{_ACCOUNT}:cluster/cms-{_STAGE}-simulation"}},
        sort_keys=True)
    expected_pairs = {(acts, rs, list_tasks_condition if acts == frozenset(["ecs:ListTasks"]) else "null")
                      for acts, rs in expected_pairs}
    assert pairs == expected_pairs, (
        f"Action/resource pairs mismatch.\n"
        f"Got:      {pairs}\n"
        f"Expected: {expected_pairs}"
    )

    # The only '*' resource is the ListTasks statement, and it carries the exact cluster condition.
    star = [(acts, cond) for acts, rs, cond in pairs if "*" in rs]
    assert star == [(frozenset(["ecs:ListTasks"]), list_tasks_condition)], star
    # No wildcard actions
    all_actions = [a for acts, _, _ in pairs for a in acts]
    assert "dynamodb:*" not in all_actions
    assert "s3:*" not in all_actions
    # ECS DescribeTasks must be scoped to a task ARN, not bare "*"
    ecs_describe_pairs = [(acts, rs) for acts, rs, _ in pairs if "ecs:DescribeTasks" in acts]
    assert len(ecs_describe_pairs) == 1, "Expected exactly one ecs:DescribeTasks statement"
    ecs_describe_resources = list(ecs_describe_pairs[0][1])
    assert all(r.startswith("arn:aws:ecs:") and ":task/" in r for r in ecs_describe_resources), (
        f"ecs:DescribeTasks must be scoped to task ARN, got: {ecs_describe_resources}"
    )


def test_role_name_ends_with_region_and_fits_longest_region(flink_template):
    """Role name must end with the region and fit within 64 chars for ap-southeast-7."""
    role = _operator_role(flink_template)
    role_name = role.get("RoleName", "")
    assert isinstance(role_name, str), role_name
    assert role_name.endswith(_REGION), (
        f"RoleName {role_name!r} does not end with region {_REGION!r}"
    )
    # Verify the name template fits <= 64 chars for the longest region (ap-southeast-7, 14 chars)
    longest_region = "ap-southeast-7"
    # The name pattern is cms-<stage>-decoder-manifest-operator-<region>
    # Replace us-west-2 (9 chars) with ap-southeast-7 (14 chars): diff = 5 chars
    name_with_longest = role_name.replace(_REGION, longest_region)
    assert len(name_with_longest) <= 64, (
        f"RoleName with longest region ({longest_region!r}) is {len(name_with_longest)} chars > 64: "
        f"{name_with_longest!r}"
    )
