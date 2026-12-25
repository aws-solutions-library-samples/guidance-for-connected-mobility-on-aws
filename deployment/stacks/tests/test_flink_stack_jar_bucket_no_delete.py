"""No Flink application role can delete S3 objects or object versions (issue 2026-12-14-flink-role-jar-version-delete).

The shared Flink execution role carried ``s3:DeleteObject`` + ``s3:DeleteObjectVersion`` on the whole JAR bucket
("checkpoint cleanup"). Managed Flink keeps checkpoints and snapshots in service storage and no Flink code deletes
objects, so the grant only let any app on that role delete the ``jars/`` versions that snapshot-and-restore rollbacks
pin with ``ObjectVersionUpdate``. This test reads every policy that reaches a role trusted by
``kinesisanalytics.amazonaws.com`` (inline, ``AWS::IAM::Policy``, ``AWS::IAM::ManagedPolicy``) and checks no Allow
statement's action pattern covers an S3 delete action, wildcards included. AWS-managed policies (``ManagedPolicyArns``)
can't be read at synth, so each role's list is pinned to an allowlist that was checked by hand.

MUTANTS (each caught here): the removed statement put back; it put back as ``s3:DeleteObject*``; as ``s3:*``; on the
critical-event engine role instead; ``AmazonS3FullAccess`` added to the shared role's managed policies.
"""
import fnmatch
import json
import os
import re
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from aws_cdk import App, Environment, Stack  # noqa: E402
from aws_cdk import aws_dynamodb as dynamodb  # noqa: E402
from aws_cdk import aws_ec2 as ec2  # noqa: E402
from aws_cdk.assertions import Template  # noqa: E402

from stacks.flink_stack import FlinkStack  # noqa: E402

ENV = Environment(account="123456789012", region="us-west-2")
# The S3 delete actions a pattern must not cover (version deletes are the ones rollbacks depend on).
_S3_DELETES = ("s3:DeleteObject", "s3:DeleteObjectVersion", "s3:DeleteObjectTagging",
               "s3:DeleteObjectVersionTagging", "s3:DeleteBucket", "s3:PutLifecycleConfiguration")


@pytest.fixture(scope="module")
def resources() -> dict:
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


def _flink_roles(res: dict) -> set[str]:
    return {k for k, v in res.items() if v["Type"] == "AWS::IAM::Role"
            and "kinesisanalytics.amazonaws.com" in json.dumps(v["Properties"]["AssumeRolePolicyDocument"])}


def _statements_reaching(res: dict, role: str) -> list[dict]:
    out = []
    for doc in res[role]["Properties"].get("Policies", []):
        out += doc["PolicyDocument"]["Statement"]
    for v in res.values():
        if v["Type"] in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy") and {"Ref": role} in v["Properties"].get("Roles", []):
            out += v["Properties"]["PolicyDocument"]["Statement"]
    return out


def _as_list(x) -> list:
    return x if isinstance(x, list) else [x]


def test_two_flink_roles_found(resources):
    """The shared execution role and the critical-event engine's own role."""
    assert len(_flink_roles(resources)) == 2, _flink_roles(resources)


# AWS-managed policies a Flink role may carry; none grants an S3 delete (checked with get-policy-version 2026-12-14).
# AmazonKinesisAnalyticsFullAccess left the list with issue 2026-12-14-flink-role-kinesisanalytics-full-access.
# Adding one fails test_managed_policies_are_allowlisted until someone checks it and lists it here.
_ALLOWED_MANAGED = {
    "FlinkExecutionRole": {"CloudWatchAgentServerPolicy"},
    "CriticalEventEngineRole": set(),
}


def _managed_names(role: dict) -> set[str]:
    names = set()
    for arn in role["Properties"].get("ManagedPolicyArns", []):
        text = json.dumps(arn)
        m = re.search(r":iam::aws:policy/([A-Za-z0-9+=,.@_/-]+)", text)
        assert m, f"a managed policy that is not AWS-managed by name: {text}"
        names.add(m.group(1))
    return names


def test_managed_policies_are_allowlisted(resources):
    for role in _flink_roles(resources):
        prefix = next(p for p in _ALLOWED_MANAGED if role.startswith(p))
        assert _managed_names(resources[role]) == _ALLOWED_MANAGED[prefix], role


def test_no_flink_role_can_delete_s3_objects(resources):
    bad = []
    for role in sorted(_flink_roles(resources)):
        for st in _statements_reaching(resources, role):
            if st.get("Effect") != "Allow":
                continue
            for pattern in _as_list(st.get("Action", [])):
                hits = [a for a in _S3_DELETES if fnmatch.fnmatchcase(a.lower(), pattern.lower())]
                if hits:
                    bad.append((role, pattern, hits, json.dumps(st.get("Resource"))[:160]))
    assert not bad, bad


def test_shared_role_still_reads_the_jar(resources):
    """The JAR read the apps need is untouched (grant_read on the bucket)."""
    shared = next(r for r in _flink_roles(resources) if r.startswith("FlinkExecutionRole"))
    actions = {a for st in _statements_reaching(resources, shared) for a in _as_list(st.get("Action", []))
               if "FlinkJarBucket" in json.dumps(st.get("Resource"))}
    assert "s3:GetObject*" in actions, actions
