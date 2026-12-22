"""No Flink application role can call the Managed Flink control plane or pass a role
(issue 2026-12-14-flink-role-kinesisanalytics-full-access).

The shared Flink execution role carried the AWS-managed ``AmazonKinesisAnalyticsFullAccess``: ``kinesisanalytics:*``
on ``*``, ``kinesis:CreateStream``/``DeleteStream`` and ``iam:PassRole``. Code in any of the apps on that role could
update, stop or delete every Flink app in the account and region, and their snapshots. The apps make none of these
calls (IAM Access Advisor on the staging role, 2026-12-14: kinesisanalytics, kinesis, firehose and iam never
authenticated), so the policy is gone with no replacement Allow, and two Denies keep a later grant from reopening it.

Checked here, for every role trusted by ``kinesisanalytics.amazonaws.com`` in the Flink stack, and for the managed
policy the FWE telemetry stack attaches to the shared role by name:
- no Allow action pattern (wildcards included) covers any ``kinesisanalytics:`` action (checked on the service
  part, so no action list can fall behind), ``iam:PassRole`` or a ``kinesis:`` stream create/delete;
- the shared role has no ``AmazonKinesisAnalyticsFullAccess``;
- the shared role's ``DenyFlinkControlPlane`` and ``DenyPassRole`` statements are exactly
  ``kinesisanalytics:*`` / ``iam:PassRole`` on ``*``, with no Condition.

MUTANTS (each caught here, prompt 280): the managed policy put back; an inline Allow ``kinesisanalytics:*`` on ``*``;
an Allow ``kinesisanalytics:UpdateApplication`` on one app ARN; an Allow ``iam:*`` in the FWE stack's managed policy;
``DenyPassRole`` narrowed to one role ARN; ``DenyFlinkControlPlane`` narrowed to ``kinesisanalytics:Delete*``;
a Condition added to ``DenyFlinkControlPlane``; the engine role given an Allow ``*`` on ``*``; the engine role given an
Allow ``kinesisanalytics:DeleteSnapshot`` (review c1 Warning: survived the first, sample-based check); the shared role
given an Allow ``kinesisanalytics:AddApplicationVpcConfiguration``; an Allow ``kinesis:CreateStream``.

Run: cd deployment && .venv/bin/python -m pytest -q stacks/tests/test_flink_stack_no_control_plane.py
"""
import fnmatch
import json
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from aws_cdk import App, Environment, Stack  # noqa: E402
from aws_cdk import aws_dynamodb as dynamodb  # noqa: E402
from aws_cdk import aws_ec2 as ec2  # noqa: E402
from aws_cdk.assertions import Template  # noqa: E402

from stacks.flink_stack import FlinkStack  # noqa: E402
from stacks.fwe_telemetry_stack import FweTelemetryStack  # noqa: E402

ENV = Environment(account="123456789012", region="us-west-2")

# No kinesisanalytics action is needed, so any Allow pattern whose service part covers `kinesisanalytics` is a hit,
# whatever its action part (no sample of action names to fall behind the API). Besides that, these concrete actions:
# PassRole, and the stream create/delete the managed policy carried.
_FORBIDDEN = (
    "iam:PassRole",
    "kinesis:CreateStream", "kinesis:DeleteStream",
)


def _covers_kinesisanalytics(pattern: str) -> bool:
    service = pattern.lower().split(":", 1)[0]
    return fnmatch.fnmatchcase("kinesisanalytics", service)


@pytest.fixture(scope="module")
def flink_resources() -> dict:
    app = App()
    net = Stack(app, "cms-test-msk", env=ENV)
    vpc = ec2.Vpc(net, "Vpc", max_azs=2)
    sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
    storage = Stack(app, "cms-test-storage", env=ENV)
    pk = dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING)
    tables = {
        k: dynamodb.Table(storage, k, table_name=f"cms-test-storage-{k}", partition_key=pk)
        for k in ("vehicles", "fleet_enrollment", "maintenance_events", "safety_events", "telemetry", "trips")
    }
    flink = FlinkStack(app, "cms-test-flink", storage_tables=tables,
                       msk_stack=SimpleNamespace(vpc=vpc, msk_security_group=sg, redis_endpoint="redis.test:6379"),
                       env=ENV)
    return Template.from_stack(flink).to_json()["Resources"]


@pytest.fixture(scope="module")
def fwe_resources() -> dict:
    app = App()
    stack = FweTelemetryStack(app, "cms-test-fwe-telemetry", env=ENV)
    return Template.from_stack(stack).to_json()["Resources"]


def _as_list(x) -> list:
    return x if isinstance(x, list) else [x]


def _flink_roles(res: dict) -> set[str]:
    return {k for k, v in res.items() if v["Type"] == "AWS::IAM::Role"
            and "kinesisanalytics.amazonaws.com" in json.dumps(v["Properties"]["AssumeRolePolicyDocument"])}


def _shared(res: dict) -> str:
    roles = [r for r in _flink_roles(res) if r.startswith("FlinkExecutionRole")]
    assert len(roles) == 1, roles
    return roles[0]


def _statements_reaching(res: dict, role: str) -> list[dict]:
    # Inline policies and AWS::IAM::Policy/ManagedPolicy resources that name the role in `Roles`. An in-template
    # managed policy attached through the role's own ManagedPolicyArns (a Ref) isn't followed here; the shared
    # role's ManagedPolicyArns are pinned to exactly CloudWatchAgentServerPolicy by
    # test_event_catalog_write_grants.py::test_flink_role_has_no_secrets_manager_access and by
    # test_flink_stack_jar_bucket_no_delete.py::test_managed_policies_are_allowlisted.
    out = []
    for doc in res[role]["Properties"].get("Policies", []):
        out += doc["PolicyDocument"]["Statement"]
    for v in res.values():
        if v["Type"] in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy") and {"Ref": role} in v["Properties"].get("Roles", []):
            out += v["Properties"]["PolicyDocument"]["Statement"]
    return out


def _allow_hits(statements: list[dict]) -> list:
    bad = []
    for st in statements:
        if st.get("Effect") != "Allow":
            continue
        assert "NotAction" not in st, st  # a NotAction Allow covers everything it doesn't name
        for pattern in _as_list(st.get("Action", [])):
            hits = [a for a in _FORBIDDEN if fnmatch.fnmatchcase(a.lower(), pattern.lower())]
            if _covers_kinesisanalytics(pattern):
                hits.append("kinesisanalytics:<any>")
            if hits:
                bad.append((pattern, hits, json.dumps(st.get("Resource"))[:160]))
    return bad


def test_both_flink_roles_found(flink_resources):
    assert len(_flink_roles(flink_resources)) == 2, _flink_roles(flink_resources)


def test_shared_role_has_no_kinesis_analytics_full_access(flink_resources):
    arns = json.dumps(flink_resources[_shared(flink_resources)]["Properties"].get("ManagedPolicyArns", []))
    assert "AmazonKinesisAnalyticsFullAccess" not in arns, arns
    assert "CloudWatchAgentServerPolicy" in arns, arns  # control: the role still has its one managed policy


@pytest.mark.parametrize("which", ["FlinkExecutionRole", "CriticalEventEngineRole"])
def test_no_flink_role_allows_control_plane_or_pass_role(flink_resources, which):
    role = next(r for r in _flink_roles(flink_resources) if r.startswith(which))
    bad = _allow_hits(_statements_reaching(flink_resources, role))
    assert not bad, (role, bad)


def test_fwe_stack_policy_on_shared_role_allows_neither(fwe_resources):
    """FlinkCampaignSyncPolicy is attached to the shared role by name from another stack."""
    pols = [v for v in fwe_resources.values() if v["Type"] == "AWS::IAM::ManagedPolicy"
            and "FlinkCampaignSyncAccess" in json.dumps(v["Properties"].get("ManagedPolicyName", ""))]
    assert len(pols) == 1, len(pols)
    bad = _allow_hits(pols[0]["Properties"]["PolicyDocument"]["Statement"])
    assert not bad, bad


@pytest.mark.parametrize("sid,action", [("DenyFlinkControlPlane", "kinesisanalytics:*"), ("DenyPassRole", "iam:PassRole")])
def test_shared_role_denies_are_exact(flink_resources, sid, action):
    sts = [s for s in _statements_reaching(flink_resources, _shared(flink_resources)) if s.get("Sid") == sid]
    assert len(sts) == 1, sts
    st = sts[0]
    assert st["Effect"] == "Deny", st
    assert _as_list(st["Action"]) == [action], st
    assert _as_list(st["Resource"]) == ["*"], st
    assert "Condition" not in st, st
