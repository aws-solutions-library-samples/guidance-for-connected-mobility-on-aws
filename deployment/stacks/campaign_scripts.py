# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Campaign scripts for FWE Python custom functions (spec 2026-12-23-fwe-python-custom-functions D6).

The car's FWE agent (built with --with-micropython-support) downloads the scripts a campaign names with
``custom_function('python', 'scripts/<name>/', '<module>', ...)`` from one bucket. It gets credentials from the
AWS IoT credentials provider: the car's certificate is exchanged at the role alias below for the car role,
which can only list and read ``scripts/*`` in that bucket.

Names are deterministic functions of stage, region and account, so the simulation stack (the agents' config)
and the data-processing stack (the API's existence check) compute them without cross-stack exports.
"""
from __future__ import annotations

import re

from aws_cdk import Annotations, Duration, RemovalPolicy, Stack
from aws_cdk import aws_iam as iam
from aws_cdk import aws_iot as iot
from aws_cdk import aws_s3 as s3
from constructs import Construct

from stacks._stage_config import read_stage_setting

SCRIPTS_PREFIX = "scripts/"
CREDENTIAL_DURATION_SECONDS = 900

# Stage setting (deployment/config/<stage>.env): comma-separated IAM user/role ARNs that may upload scripts. Unset
# or empty: nobody can (the bucket refuses every upload). Security review c1 W1: whoever writes this bucket decides
# the code every car runs, so writes are limited to named principals and each key is write-once.
UPLOADERS_SETTING = "CAMPAIGN_SCRIPTS_UPLOADER_ARNS"
DENIED_CONTENT_WRITES = ("s3:PutObject*", "s3:RestoreObject", "s3:ReplicateObject")
"""Object writes that can put content in the bucket; denied to every principal but the uploaders. Deletes stay
allowed (a deleted script only makes a condition false, and teardown must empty the bucket)."""
_UPLOADER_ARN_RE = re.compile(r"arn:aws[a-z-]*:iam::(\d{12}):(?:user|role)/[\w+=,.@/-]{1,512}")


def uploader_arns(stage: str, account: str | None = None) -> list[str]:
    """The stage's uploader ARNs; ``ValueError`` on a malformed ARN or (when ``account`` is a literal) another account."""
    raw = read_stage_setting(stage, UPLOADERS_SETTING) or ""
    arns = [a.strip() for a in raw.split(",") if a.strip()]
    for a in arns:
        m = _UPLOADER_ARN_RE.fullmatch(a)
        if not m:
            raise ValueError(f"{UPLOADERS_SETTING}: {a!r} is not an IAM user or role ARN")
        if account and account.isdigit() and m.group(1) != account:
            raise ValueError(f"{UPLOADERS_SETTING}: {a!r} is not in account {account}")
    return arns


def bucket_name(stage: str, region: str, account: str) -> str:
    """Global S3 name: region and account suffixed (cross-region-namespace check 1)."""
    return f"cms-{stage}-campaign-scripts-{region}-{account}"


def role_alias_name(stage: str) -> str:
    """IoT role alias (account-region scope). Must match ``iot_device_policy.campaign_scripts_role_alias_name``."""
    return f"cms-{stage}-campaign-scripts-reader"


def car_role_name(stage: str, region: str) -> str:
    """IAM role (account-global) the car gets through the role alias."""
    return f"cms-{stage}-campaign-scripts-car-{region}"


class CampaignScripts(Construct):
    """Bucket, car role and role alias for campaign Python scripts."""

    def __init__(self, scope: Construct, construct_id: str, *, stage: str) -> None:
        super().__init__(scope, construct_id)
        st = Stack.of(self)

        self.bucket = s3.Bucket(
            self, "Bucket",
            bucket_name=bucket_name(stage, st.region, st.account),
            removal_policy=RemovalPolicy.RETAIN,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            versioned=True,
            object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
        )

        # Writes: only the named uploaders, and only create-only PutObject (If-None-Match: *), so a script can't be
        # replaced under a live campaign. A changed script is a new scripts/<name>/ and a new campaign version.
        uploaders = uploader_arns(stage, st.account)
        if not uploaders:
            Annotations.of(self).add_warning_v2(
                "cms:CampaignScriptsNoUploaders",
                f"{UPLOADERS_SETTING} is not set for stage {stage}: the campaign scripts bucket refuses every upload.")
        self.bucket.add_to_resource_policy(iam.PolicyStatement(
            sid="OnlyUploadersMayWrite",
            effect=iam.Effect.DENY,
            principals=[iam.AnyPrincipal()],
            actions=list(DENIED_CONTENT_WRITES),
            resources=[self.bucket.arn_for_objects("*")],
            conditions={"ArnNotEquals": {"aws:PrincipalArn": uploaders}} if uploaders else None,
        ))
        self.bucket.add_to_resource_policy(iam.PolicyStatement(
            sid="WriteOnce",
            effect=iam.Effect.DENY,
            principals=[iam.AnyPrincipal()],
            actions=["s3:PutObject"],
            resources=[self.bucket.arn_for_objects("*")],
            conditions={"Null": {"s3:if-none-match": "true"}},
        ))

        alias = role_alias_name(stage)
        # Built by name, not GetAtt: the alias references the role, so a GetAtt here would cycle.
        alias_arn = st.format_arn(service="iot", resource="rolealias", resource_name=alias)
        self.car_role = iam.Role(
            self, "CarRole",
            role_name=car_role_name(stage, st.region),
            assumed_by=iam.ServicePrincipal("credentials.iot.amazonaws.com").with_conditions({
                "ArnEquals": {"aws:SourceArn": alias_arn},
                "StringEquals": {"aws:SourceAccount": st.account},
            }),
            max_session_duration=Duration.hours(1),
            description="Assumed by cars through the IoT credentials provider to read campaign Python scripts",
        )
        # Read-only, this bucket, scripts/ only. FWE lists the prefix (ListObjectsV2) then gets each key.
        # s3:GetObjectVersion: FWE downloads through the C++ SDK's TransferManager, which on a versioned bucket
        # reads the key by the VersionId its HeadObject returned; without it every download is 403 (found by the
        # p481 live check, 2026-12-23). It also lets a car read a deleted script's old versions by ID, so pulling
        # a script still means deleting every version (upload_campaign_script.py says so).
        self.car_role.add_to_policy(iam.PolicyStatement(
            sid="ReadCampaignScripts",
            actions=["s3:GetObject", "s3:GetObjectVersion"],
            resources=[self.bucket.arn_for_objects(SCRIPTS_PREFIX + "*")],
            conditions={"StringEquals": {"s3:ResourceAccount": st.account}},
        ))
        self.car_role.add_to_policy(iam.PolicyStatement(
            sid="ListCampaignScripts",
            actions=["s3:ListBucket"],
            resources=[self.bucket.bucket_arn],
            conditions={"StringLike": {"s3:prefix": [SCRIPTS_PREFIX + "*"]},
                        "StringEquals": {"s3:ResourceAccount": st.account}},
        ))
        self.role_alias = iot.CfnRoleAlias(
            self, "RoleAlias",
            role_alias=alias,
            role_arn=self.car_role.role_arn,
            credential_duration_seconds=CREDENTIAL_DURATION_SECONDS,
        )
