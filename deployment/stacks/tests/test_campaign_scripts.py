"""Campaign scripts bucket, car role and role alias (spec 2026-12-23-fwe-python-custom-functions D6).

The car role is the security property: read-only, this bucket, ``scripts/`` only. Each test asserts the exact
statement set, so widening a resource to ``*``, adding an action, or dropping the ListBucket prefix condition
fails (mutants recorded in the spec's decisions.md).

Run from deployment/:  .venv/bin/python -m pytest -q -p no:cacheprovider stacks/tests/test_campaign_scripts.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from aws_cdk import App, Stack  # noqa: E402
from aws_cdk.assertions import Match, Template  # noqa: E402

from stacks import campaign_scripts  # noqa: E402
from stacks.campaign_scripts import CampaignScripts  # noqa: E402

_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_BUCKET = f"cms-staging-campaign-scripts-{_REGION}-{_ACCOUNT}"


_UPLOADER = f"arn:aws:iam::{_ACCOUNT}:user/operator"


def _synth(monkeypatch, uploaders: str | None) -> Template:
    from stacks import campaign_scripts as cs
    monkeypatch.setattr(cs, "read_stage_setting",
                        lambda stage, key: uploaders if key == cs.UPLOADERS_SETTING else None)
    app = App()
    stack = Stack(app, "cms-staging-fleetwise", env={"account": _ACCOUNT, "region": _REGION})
    CampaignScripts(stack, "CampaignScripts", stage="staging")
    return Template.from_stack(stack)


@pytest.fixture()
def template(monkeypatch) -> Template:
    return _synth(monkeypatch, _UPLOADER)


def _bucket_statements(template: Template) -> dict:
    (pol,) = template.find_resources("AWS::S3::BucketPolicy").values()
    return {st.get("Sid", ""): st for st in pol["Properties"]["PolicyDocument"]["Statement"]}


def _car_role(template: Template) -> dict:
    roles = template.find_resources("AWS::IAM::Role", {"Properties": {
        "RoleName": f"cms-staging-campaign-scripts-car-{_REGION}"}})
    assert len(roles) == 1
    return next(iter(roles.values()))


def _car_policy_statements(template: Template) -> list:
    policies = template.find_resources("AWS::IAM::Policy")
    stmts = []
    for p in policies.values():
        roles = p["Properties"]["Roles"]
        if any("CarRole" in str(r) for r in roles):
            stmts += p["Properties"]["PolicyDocument"]["Statement"]
    return stmts


def test_bucket_is_retained_private_versioned_tls_only(template):
    buckets = template.find_resources("AWS::S3::Bucket")
    assert len(buckets) == 1
    (b,) = buckets.values()
    assert b["DeletionPolicy"] == "Retain" and b["UpdateReplacePolicy"] == "Retain"
    props = b["Properties"]
    assert props["BucketName"] == _BUCKET
    assert props["VersioningConfiguration"] == {"Status": "Enabled"}
    assert props["PublicAccessBlockConfiguration"] == {
        "BlockPublicAcls": True, "BlockPublicPolicy": True, "IgnorePublicAcls": True, "RestrictPublicBuckets": True}
    assert props["OwnershipControls"] == {"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]}
    template.has_resource_properties("AWS::S3::BucketPolicy", {"PolicyDocument": {"Statement": Match.array_with([
        Match.object_like({"Effect": "Deny", "Condition": {"Bool": {"aws:SecureTransport": "false"}}})])}})


def test_car_role_trusts_only_the_alias_in_this_account(template):
    trust = _car_role(template)["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert len(trust) == 1
    t = trust[0]
    assert t["Principal"] == {"Service": "credentials.iot.amazonaws.com"}
    assert t["Action"] == "sts:AssumeRole"
    assert t["Condition"]["StringEquals"] == {"aws:SourceAccount": _ACCOUNT}
    src = t["Condition"]["ArnEquals"]["aws:SourceArn"]
    assert "rolealias/cms-staging-campaign-scripts-reader" in str(src)


def test_car_role_reads_only_scripts_in_this_bucket(template):
    stmts = _car_policy_statements(template)
    by_sid = {s["Sid"]: s for s in stmts}
    assert set(by_sid) == {"ReadCampaignScripts", "ListCampaignScripts"}
    read, lst = by_sid["ReadCampaignScripts"], by_sid["ListCampaignScripts"]
    # Exactly these two: FWE's TransferManager reads by VersionId on the versioned bucket (p481 live check).
    assert sorted(read["Action"]) == ["s3:GetObject", "s3:GetObjectVersion"] and read["Effect"] == "Allow"
    assert read["Condition"] == {"StringEquals": {"s3:ResourceAccount": _ACCOUNT}}
    # Resource is <bucket arn>/scripts/* — never "*" and never the whole bucket's objects.
    read_res = read["Resource"]
    assert read_res != "*"
    assert read_res["Fn::Join"][1][-1] == "/scripts/*"
    assert lst["Action"] == "s3:ListBucket" and lst["Effect"] == "Allow"
    assert lst["Resource"] != "*" and "Fn::GetAtt" in lst["Resource"]
    assert lst["Condition"] == {"StringLike": {"s3:prefix": ["scripts/*"]},
                                "StringEquals": {"s3:ResourceAccount": _ACCOUNT}}
    # No managed policies, no other inline policy on the role.
    role = _car_role(template)["Properties"]
    assert "ManagedPolicyArns" not in role and "Policies" not in role


def test_role_alias_is_short_lived_and_points_at_the_car_role(template):
    aliases = template.find_resources("AWS::IoT::RoleAlias")
    assert len(aliases) == 1
    (a,) = aliases.values()
    assert a["Properties"]["RoleAlias"] == "cms-staging-campaign-scripts-reader"
    assert a["Properties"]["CredentialDurationSeconds"] == 900
    assert "CarRole" in str(a["Properties"]["RoleArn"])


# Cross-region namespace check 2: the longest commercial region names are 14 characters.
@pytest.mark.parametrize("region", ["ap-northeast-1", "ap-southeast-7", "us-west-2"])
@pytest.mark.parametrize("stage", ["dev", "staging", "test"])
def test_global_names_fit_their_limits(stage, region):
    assert len(campaign_scripts.bucket_name(stage, region, _ACCOUNT)) <= 63
    assert len(campaign_scripts.car_role_name(stage, region)) <= 64
    assert region in campaign_scripts.bucket_name(stage, region, _ACCOUNT)
    assert region in campaign_scripts.car_role_name(stage, region)


# ── Security review c1 W1: only named uploaders write, and every key is write-once ──────────────────────────

def test_only_uploaders_may_write_content(template):
    st = _bucket_statements(template)["OnlyUploadersMayWrite"]
    assert st["Effect"] == "Deny" and st["Principal"] == {"AWS": "*"}
    assert sorted(st["Action"]) == sorted(["s3:PutObject*", "s3:RestoreObject", "s3:ReplicateObject"])
    assert st["Resource"]["Fn::Join"][1][-1] == "/*"
    assert st["Condition"] == {"ArnNotEquals": {"aws:PrincipalArn": [_UPLOADER]}}


def test_every_put_must_be_create_only(template):
    st = _bucket_statements(template)["WriteOnce"]
    assert st["Effect"] == "Deny" and st["Principal"] == {"AWS": "*"}
    assert st["Action"] == "s3:PutObject"
    assert st["Condition"] == {"Null": {"s3:if-none-match": "true"}}


def test_no_uploaders_denies_every_write(monkeypatch):
    t = _synth(monkeypatch, None)
    st = _bucket_statements(t)["OnlyUploadersMayWrite"]
    assert st["Effect"] == "Deny" and "Condition" not in st
    t.has_resource_properties("AWS::S3::Bucket", {})  # still synthesizes


@pytest.mark.parametrize("bad", ["*", "arn:aws:iam::*:user/x", "arn:aws:iam::" + "9" * 12 + ":user/x",
                                 "arn:aws:sts::123456789012:assumed-role/r/s", "user/x",
                                 "arn:aws:iam::123456789012:role/*", "arn:aws:iam::123456789012:user/a?b"])
def test_malformed_or_foreign_uploader_fails_synth(monkeypatch, bad):
    with pytest.raises(ValueError, match="CAMPAIGN_SCRIPTS_UPLOADER_ARNS"):
        _synth(monkeypatch, bad)
