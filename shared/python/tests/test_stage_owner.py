# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``cms_platform.stage_owner``: one owner Region per stage for the us-east-1 stage stacks.

Copied from CMS ``deployment/stacks/tests/test_stage_owner.py`` (spec 2026-12-17-platform-core-modules, Group 2):
the tests of the module itself (owner resolution, Region shape, owner lock). The CMS tests of
``_fleet_intelligence_naming``, ``app.py`` and the UI and OTA stacks stay in CMS. ``ALL_REGIONS`` is copied from CMS
``deployment/scripts/test_bucket_name_lengths.py``. Imports adapted; the assertions are unchanged, plus one test of
``fi_cache_folder`` (the CMS file covers it through the naming module).
"""
from __future__ import annotations

import json
import re

import pytest

from cms_platform import stage_owner as _stage_owner

ALL_REGIONS: list[str] = [
    "af-south-1", "ap-east-1", "ap-east-2", "ap-northeast-1", "ap-northeast-2", "ap-northeast-3", "ap-south-1",
    "ap-south-2", "ap-southeast-1", "ap-southeast-2", "ap-southeast-3", "ap-southeast-4", "ap-southeast-5",
    "ap-southeast-6", "ap-southeast-7", "ca-central-1", "ca-west-1", "eu-central-1", "eu-central-2", "eu-north-1",
    "eu-south-1", "eu-south-2", "eu-west-1", "eu-west-2", "eu-west-3", "eusc-de-east-1", "il-central-1",
    "me-central-1", "me-south-1", "mx-central-1", "sa-east-1", "us-east-1", "us-east-2", "us-gov-east-1",
    "us-gov-west-1", "us-west-1", "us-west-2",
]

_ACCOUNT = "123456789012"
_STAGE_STACK_SUFFIXES = ("ui-waf", "ui-analytics", "ota-detection-global")
_LONG_STAGE = "abcdefghijklmn"
# IAM: https://docs.aws.amazon.com/IAM/latest/APIReference/API_CreatePolicy.html
_IAM_PATH = re.compile(r"^/([\x21-\x7E]+/)*$")
_IAM_POLICY_NAME = re.compile(r"^[\w+=,.@-]+$")


# --------------------------------------------------------------------------- owner resolution

def test_resolve_defaults_to_the_deploying_region():
    assert _stage_owner.resolve_owner_region("eu-west-1", None, env={}) == "eu-west-1"


def test_resolve_precedence_context_then_env():
    env = {"CMS_STAGE_OWNER_REGION": "us-west-2"}
    assert _stage_owner.resolve_owner_region("ap-northeast-1", None, env=env) == "us-west-2"
    assert _stage_owner.resolve_owner_region("ap-northeast-1", "eu-west-1", env=env) == "eu-west-1"
    assert _stage_owner.resolve_owner_region("ap-northeast-1", "", env=env) == "us-west-2"


@pytest.mark.parametrize("bad", ["*", "us-west", "US-WEST-2", "us-west-2/", "../x", "us-west-2 ", "global"])
def test_resolve_rejects_malformed(bad):
    with pytest.raises(ValueError):
        _stage_owner.resolve_owner_region("us-west-2", bad, env={})
    with pytest.raises(ValueError):
        _stage_owner.resolve_owner_region("us-west-2", None, env={"CMS_STAGE_OWNER_REGION": bad})


@pytest.mark.parametrize("region", ALL_REGIONS)
def test_every_region_is_accepted(region):
    assert _stage_owner.validate_region(region) == region


def test_fi_cache_folder_owner_root_consumer_region():
    assert _stage_owner.fi_cache_folder("us-west-2", "us-west-2") == ""
    assert _stage_owner.fi_cache_folder("us-west-2", "ap-northeast-1") == "regions/ap-northeast-1/"


# --------------------------------------------------------------------------- stacks read the owner from context

def test_regional_stack_default_owner_is_itself():
    from aws_cdk import App, Environment, Stack

    stack = Stack(App(), "probe", env=Environment(account=_ACCOUNT, region="us-west-2"))
    assert _stage_owner.deploying_region_and_owner(stack) == ("us-west-2", "us-west-2")


def test_regional_stack_consumer_reads_context_owner():
    from aws_cdk import App, Environment, Stack

    stack = Stack(App(context={"stageOwnerRegion": "us-west-2"}), "probe",
                  env=Environment(account=_ACCOUNT, region="ap-northeast-1"))
    assert _stage_owner.deploying_region_and_owner(stack) == ("ap-northeast-1", "us-west-2")


# --------------------------------------------------------------------------- owner lock

def _locked_template(owner: str, stack_name: str = "cms-staging-ui-waf") -> dict:
    from aws_cdk import App, Environment, Stack
    from aws_cdk import aws_sns as sns

    app = App()
    stack = Stack(app, stack_name, env=Environment(account=_ACCOUNT, region="us-east-1"))
    sns.Topic(stack, "A")
    nested_parent = sns.Topic(stack, "B")
    sns.Topic(nested_parent, "C")
    _stage_owner.add_owner_lock(stack, owner)
    return json.loads(json.dumps(app.synth().get_stack_by_name(stack_name).template))


def _lock(template: dict) -> dict:
    locks = {k: v for k, v in template["Resources"].items() if v["Type"] == "AWS::IAM::ManagedPolicy"}
    assert list(locks) == ["StageOwnerRegionLock"], locks
    return locks["StageOwnerRegionLock"]["Properties"]


def test_lock_name_fixed_path_carries_owner():
    """The property that makes CloudFormation refuse: same custom name, different Path (Path needs replacement)."""
    a, b = _lock(_locked_template("us-west-2")), _lock(_locked_template("ap-northeast-1"))
    assert a["ManagedPolicyName"] == b["ManagedPolicyName"] == "cms-staging-ui-waf-owner-lock"
    assert a["Path"] == "/cms-stage-owner/us-west-2/"
    assert b["Path"] == "/cms-stage-owner/ap-northeast-1/"


def test_lock_grants_nothing():
    stmt = _lock(_locked_template("us-west-2"))["PolicyDocument"]["Statement"]
    assert len(stmt) == 1 and stmt[0]["Effect"] == "Deny" and stmt[0]["Action"] == "sts:AssumeRole"


def test_lock_is_first():
    template = _locked_template("us-west-2")
    others = {k: v for k, v in template["Resources"].items() if k != "StageOwnerRegionLock"}
    assert len(others) == 3
    for logical_id, resource in others.items():
        deps = resource.get("DependsOn", [])
        deps = [deps] if isinstance(deps, str) else deps
        assert "StageOwnerRegionLock" in deps, logical_id


@pytest.mark.parametrize("region", ALL_REGIONS)
@pytest.mark.parametrize("suffix", _STAGE_STACK_SUFFIXES)
def test_lock_name_and_path_fit_every_region(region, suffix):
    name = _stage_owner.lock_policy_name(f"cms-{_LONG_STAGE}-{suffix}")
    path = _stage_owner.lock_path(region)
    assert len(name) <= 128 and _IAM_POLICY_NAME.match(name), name
    assert len(path) <= 512 and _IAM_PATH.match(path), path
