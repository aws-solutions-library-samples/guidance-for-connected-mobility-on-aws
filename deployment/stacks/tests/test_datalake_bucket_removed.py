# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for removing the CMS S3 data lake bucket (issue 2026-12-01-cms-datalake-bucket-cfn-drift).

cms-{stage}-storage declared ``DatalakeBucket`` (auto-named, RETAIN) and exported it as
``{stack}-datalake-bucket-name`` / ``-arn``; cms-{stage}-flink granted the shared Flink role
``s3:PutObject``/``s3:PutObjectAcl`` on it and passed ``S3_DATALAKE_BUCKET`` to the
telemetry-enhanced-final app. The bucket had been deleted outside CloudFormation and nothing read
or wrote it, so the user chose option (a) on 2026-12-16: remove all of it.

What this file pins
-------------------
* cms-{stage}-storage has no data lake bucket, no ``Datalake*`` output and no ``*-datalake-*`` export,
  and ``StorageStack.tables`` no longer carries a ``datalake_bucket_name`` entry.
* cms-{stage}-flink, even when handed a ``datalake_bucket_name`` (as the old storage stack did), puts
  no ``S3_DATALAKE_BUCKET`` into any app's properties and no policy statement naming the bucket.

Mutations (each fails a test here): put the bucket back; put either export back; put the
``tables`` entry back; put the Flink grant back; put the app env back (with or without the
fallback name).

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_datalake_bucket_removed.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"   # AWS-documentation placeholder, never a real account
_REGION = "us-west-2"
_STORAGE_STACK = f"cms-{_STAGE}-storage"
_OLD_BUCKET = "cms-test-storage-datalakebucket-old"


@pytest.fixture(scope="module")
def storage():
    from aws_cdk import App, Environment
    from stacks.storage_stack import StorageStack  # noqa: PLC0415

    saved = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "AWS_REGION")}
    os.environ.update({"DEPLOYMENT_STAGE": _STAGE, "AWS_REGION": _REGION})
    try:
        app = App()
        stack = StorageStack(app, _STORAGE_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        template = json.loads(json.dumps(app.synth().get_stack_by_name(_STORAGE_STACK).template))
        return stack, template
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@pytest.fixture(scope="module")
def flink_resources() -> dict:
    from aws_cdk import App, Environment, Stack
    from aws_cdk import aws_dynamodb as dynamodb
    from aws_cdk import aws_ec2 as ec2
    from aws_cdk.assertions import Template
    from stacks.flink_stack import FlinkStack  # noqa: PLC0415

    env = Environment(account=_ACCOUNT, region=_REGION)
    app = App()
    net = Stack(app, "cms-test-msk", env=env)
    vpc = ec2.Vpc(net, "Vpc", max_azs=2)
    sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
    st = Stack(app, "cms-test-storage", env=env)
    pk = dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING)
    tables: dict = {
        k: dynamodb.Table(st, k, table_name=f"cms-test-storage-{k}", partition_key=pk)
        for k in ("vehicles", "fleet_enrollment", "maintenance_events", "safety_events", "telemetry", "trips")
    }
    # What the old storage stack handed over; the Flink stack must ignore it now.
    tables["datalake_bucket_name"] = _OLD_BUCKET
    flink = FlinkStack(app, "cms-test-flink", storage_tables=tables,
                       msk_stack=SimpleNamespace(vpc=vpc, msk_security_group=sg, redis_endpoint="redis.test:6379"),
                       env=env)
    return Template.from_stack(flink).to_json()["Resources"]


def test_storage_has_no_datalake_bucket(storage):
    _, template = storage
    for logical_id, res in template["Resources"].items():
        assert not logical_id.startswith("DatalakeBucket"), f"{logical_id} is back in cms-{{stage}}-storage"
        if res.get("Type") == "AWS::S3::Bucket":
            assert "datalake" not in json.dumps(res.get("Properties", {})).lower(), logical_id


def test_storage_has_no_datalake_outputs_or_exports(storage):
    _, template = storage
    for logical_id, out in template.get("Outputs", {}).items():
        assert "datalake" not in logical_id.lower(), logical_id
        assert "datalake" not in json.dumps(out.get("Export", {})).lower(), logical_id


def test_storage_tables_has_no_datalake_entry(storage):
    stack, _ = storage
    assert "datalake_bucket_name" not in stack.tables


def test_flink_sets_no_datalake_env(flink_resources):
    apps = {k: v for k, v in flink_resources.items() if v["Type"] == "AWS::KinesisAnalyticsV2::Application"}
    assert apps, "no Flink applications synthesised"
    for logical_id, res in apps.items():
        blob = json.dumps(res["Properties"])
        assert "S3_DATALAKE_BUCKET" not in blob, logical_id
        assert "datalake" not in blob.lower(), logical_id


def test_flink_grants_nothing_on_the_old_bucket(flink_resources):
    for logical_id, res in flink_resources.items():
        if res["Type"] not in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy", "AWS::IAM::Role"):
            continue
        blob = json.dumps(res["Properties"])
        assert _OLD_BUCKET not in blob, f"{logical_id} still grants on the data lake bucket"
        assert "datalake" not in blob.lower(), logical_id
