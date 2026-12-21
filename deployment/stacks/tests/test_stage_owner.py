# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""One owner Region per stage for the us-east-1 stage stacks (spec 2026-12-15-us-east-1-stage-owner).

Literals are restated rather than imported, so a change in ``stacks/_stage_owner.py`` or
``stacks/_fleet_intelligence_naming.py`` fails here instead of moving both sides together.

Mutations this file catches (recorded in the spec's decisions.md):
  M-O1  lock name carries the owner Region (CloudFormation would replace instead of refuse) -> test_lock_*
  M-O2  lock Path drops the owner Region                                                  -> test_lock_*
  M-O3  a resource in a locked stack does not depend on the lock                          -> test_lock_is_first
  M-O4  consumer cache folder dropped (consumer writes the stage root)                    -> test_cache_*
  M-O5  owner cache location changed (breaks AVX, OTA, live checks)                       -> test_cache_*
  M-O6  app.py builds a us-east-1 stage stack outside `if IS_STAGE_OWNER`, without
        termination protection, or without the lock                                        -> test_app_*
  M-O7  default owner is not the deploying Region / malformed owner accepted               -> test_resolve_*
"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS), str(_DEPLOYMENT / "scripts")):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from test_bucket_name_lengths import ALL_REGIONS  # noqa: E402

_ACCOUNT = "123456789012"
_STAGE_STACK_SUFFIXES = ("ui-waf", "ui-analytics", "ota-detection-global")
# Longest stage the FI role-name pattern supports (see _fleet_intelligence_naming FI_ROLE_LOGICAL_ID note).
_LONG_STAGE = "abcdefghijklmn"
# IAM: https://docs.aws.amazon.com/IAM/latest/APIReference/API_CreatePolicy.html
_IAM_PATH = re.compile(r"^/([\x21-\x7E]+/)*$")
_IAM_POLICY_NAME = re.compile(r"^[\w+=,.@-]+$")


# --------------------------------------------------------------------------- owner resolution

def test_resolve_defaults_to_the_deploying_region():
    from stacks import _stage_owner

    assert _stage_owner.resolve_owner_region("eu-west-1", None, env={}) == "eu-west-1"


def test_resolve_precedence_context_then_env():
    from stacks import _stage_owner

    env = {"CMS_STAGE_OWNER_REGION": "us-west-2"}
    assert _stage_owner.resolve_owner_region("ap-northeast-1", None, env=env) == "us-west-2"
    assert _stage_owner.resolve_owner_region("ap-northeast-1", "eu-west-1", env=env) == "eu-west-1"
    assert _stage_owner.resolve_owner_region("ap-northeast-1", "", env=env) == "us-west-2"


@pytest.mark.parametrize("bad", ["*", "us-west", "US-WEST-2", "us-west-2/", "../x", "us-west-2 ", "global"])
def test_resolve_rejects_malformed(bad):
    from stacks import _stage_owner

    with pytest.raises(ValueError):
        _stage_owner.resolve_owner_region("us-west-2", bad, env={})
    with pytest.raises(ValueError):
        _stage_owner.resolve_owner_region("us-west-2", None, env={"CMS_STAGE_OWNER_REGION": bad})


@pytest.mark.parametrize("region", ALL_REGIONS)
def test_every_region_is_accepted(region):
    from stacks import _stage_owner

    assert _stage_owner.validate_region(region) == region


# --------------------------------------------------------------------------- FI cache location

def test_cache_owner_location_is_unchanged():
    from stacks import _fleet_intelligence_naming as nm

    assert nm.fi_cache_location("staging", _ACCOUNT, "us-west-2", "us-west-2") == (
        f"s3://cms-staging-athena-results-{_ACCOUNT}-us-east-1/fleet-intelligence/")
    assert nm.fi_cache_location("staging", _ACCOUNT, "us-west-2", "us-west-2") == nm.results_output_location(
        "staging", _ACCOUNT)
    assert nm.recall_campaign_index_key("us-west-2", "us-west-2") == (
        "fleet-intelligence/_cache/fi-recall-campaign-index-v1/index.json")


def test_cache_consumer_location_carries_the_region():
    from stacks import _fleet_intelligence_naming as nm

    assert nm.fi_cache_location("staging", _ACCOUNT, "us-west-2", "ap-northeast-1") == (
        f"s3://cms-staging-athena-results-{_ACCOUNT}-us-east-1/fleet-intelligence/regions/ap-northeast-1/")
    assert nm.recall_campaign_index_key("us-west-2", "ap-northeast-1") == (
        "fleet-intelligence/regions/ap-northeast-1/_cache/fi-recall-campaign-index-v1/index.json")


@pytest.mark.parametrize("region", ALL_REGIONS)
def test_cache_consumer_keys_distinct_and_outside_the_root_guard(region):
    """Each consumer Region gets its own folder; none falls under the owner's guarded `fleet-intelligence/_cache/*`,
    and the longest cache key stays far under S3's 1024-byte key limit."""
    import fnmatch

    from stacks import _fleet_intelligence_naming as nm

    owner = "us-west-2" if region != "us-west-2" else "eu-west-1"
    prefix = nm.fi_cache_prefix(owner, region)
    assert prefix == f"fleet-intelligence/regions/{region}/"
    assert not fnmatch.fnmatchcase(prefix + "_cache/x", "fleet-intelligence/_cache/*")
    assert fnmatch.fnmatchcase(nm.recall_campaign_index_key(owner, region),
                               "fleet-intelligence/regions/*/_cache/fi-recall-campaign-index-v1/index.json")
    longest = prefix + "_cache/fi-cost-views-v1/w120/20261215T235959Z-0123456789abcdef/kind-name/" + "n" * 128
    assert len(longest.encode()) < 1024
    others = {nm.fi_cache_prefix(owner, r) for r in ALL_REGIONS if r != owner}
    assert len(others) == len(ALL_REGIONS) - 1


# --------------------------------------------------------------------------- owner lock

def _locked_template(owner: str, stack_name: str = "cms-staging-ui-waf") -> dict:
    from aws_cdk import App, Environment, Stack
    from aws_cdk import aws_sns as sns

    from stacks import _stage_owner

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
    from stacks import _stage_owner

    name = _stage_owner.lock_policy_name(f"cms-{_LONG_STAGE}-{suffix}")
    path = _stage_owner.lock_path(region)
    assert len(name) <= 128 and _IAM_POLICY_NAME.match(name), name
    assert len(path) <= 512 and _IAM_PATH.match(path), path


# --------------------------------------------------------------------------- app.py wiring (static)

def _app_tree() -> ast.Module:
    return ast.parse((_DEPLOYMENT / "app.py").read_text())


def _owner_blocks(tree: ast.Module) -> list[ast.If]:
    return [n for n in tree.body if isinstance(n, ast.If) and isinstance(n.test, ast.Name)
            and n.test.id == "IS_STAGE_OWNER"]


def _constructions(nodes, names: set[str]) -> list[ast.Call]:
    found = []
    for node in nodes:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                fn = sub.func
                fname = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
                if fname in names:
                    found.append(sub)
    return found


_STAGE_STACK_CLASSES = {"WafStack", "FleetIntelligenceAnalyticsStack", "OtaGlobalDetectionStack"}


def test_app_builds_stage_stacks_only_in_the_owner_region():
    tree = _app_tree()
    inside = _constructions(_owner_blocks(tree), _STAGE_STACK_CLASSES)
    everywhere = _constructions(tree.body, _STAGE_STACK_CLASSES)
    assert len(inside) == 3 and len(everywhere) == 3


def test_app_stage_stacks_are_protected_and_locked():
    tree = _app_tree()
    for call in _constructions(_owner_blocks(tree), _STAGE_STACK_CLASSES):
        kw = {k.arg: k.value for k in call.keywords}
        assert isinstance(kw.get("termination_protection"), ast.Constant) and kw["termination_protection"].value is True
    src = (_DEPLOYMENT / "app.py").read_text()
    assert src.count("_stage_owner_stacks.append(") == 3
    assert "for _locked_stack in _stage_owner_stacks:\n    _stage_owner.add_owner_lock(_locked_stack, STAGE_OWNER_REGION)" in src
    assert "IS_STAGE_OWNER = STAGE_OWNER_REGION == AWS_REGION" in src
    # The owner context is set before the first stack is built.
    assert src.index("app.node.set_context(_stage_owner.CONTEXT_KEY") < src.index("DataProcessingStack(")
    assert "owner_region=STAGE_OWNER_REGION" in src


# --------------------------------------------------------------------------- stacks read the owner from context

def _ota_index_key(region: str, owner: str | None) -> str:
    """OTA stack's recall index key under a context owner; constructs only the attribute path, not the whole stack."""
    from aws_cdk import App, Environment, Stack

    from stacks import _fleet_intelligence_naming as nm
    from stacks import _stage_owner

    app = App(context={} if owner is None else {"stageOwnerRegion": owner})
    stack = Stack(app, "probe", env=Environment(account=_ACCOUNT, region=region))
    r, o = _stage_owner.deploying_region_and_owner(stack)
    return nm.recall_campaign_index_key(o, r)


def test_regional_stack_default_owner_is_itself():
    assert _ota_index_key("us-west-2", None) == "fleet-intelligence/_cache/fi-recall-campaign-index-v1/index.json"


def test_regional_stack_consumer_reads_its_own_folder():
    assert _ota_index_key("ap-northeast-1", "us-west-2") == (
        "fleet-intelligence/regions/ap-northeast-1/_cache/fi-recall-campaign-index-v1/index.json")


# --------------------------------------------------------------------------- UI stack, consumer Region (real synth)

@pytest.fixture(scope="module")
def consumer_ui_template() -> dict:
    import os

    from aws_cdk import App, Environment

    (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").mkdir(parents=True, exist_ok=True)
    os.environ["DEPLOYMENT_STAGE"] = "staging"
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    app = App(context={"stageOwnerRegion": "us-west-2"})
    UIStack(app, "cms-staging-ui", env=Environment(account=_ACCOUNT, region="ap-northeast-1"))
    return json.loads(json.dumps(app.synth().get_stack_by_name("cms-staging-ui").template))


def _walk_strings(node, out: list[str]) -> None:
    if isinstance(node, str):
        out.append(node)
    elif isinstance(node, dict):
        for v in node.values():
            _walk_strings(v, out)
    elif isinstance(node, list):
        for v in node:
            _walk_strings(v, out)


def test_consumer_ui_points_fi_and_command_center_at_its_folder(consumer_ui_template):
    locs = set()
    for res in consumer_ui_template["Resources"].values():
        env = res.get("Properties", {}).get("Environment", {}).get("Variables", {})
        if "ATHENA_OUTPUT_LOC" in env:
            locs.add(env["ATHENA_OUTPUT_LOC"])
    assert locs == {f"s3://cms-staging-athena-results-{_ACCOUNT}-us-east-1/fleet-intelligence/regions/ap-northeast-1/"}


def test_consumer_ui_grants_name_no_stage_root_cache(consumer_ui_template):
    strings: list[str] = []
    _walk_strings(consumer_ui_template, strings)
    cache_strings = [s for s in strings if "_cache/" in s and "athena-results" in s]
    assert cache_strings, "expected FI cache grants in the UI template"
    assert all("/fleet-intelligence/regions/ap-northeast-1/_cache/" in s for s in cache_strings), cache_strings


# --------------------------------------------------------------------------- OTA stack, consumer Region (review c1 W1)

def _ota_template(region: str, owner: str | None) -> dict:
    from aws_cdk import App, Environment
    from aws_cdk.assertions import Template

    from stacks import ota_stack as ota  # noqa: PLC0415

    app = App(context={} if owner is None else {"stageOwnerRegion": owner})
    stack = ota.OtaStack(app, ota.stack_name("staging"), stage="staging",
                         env=Environment(account=_ACCOUNT, region=region))
    return Template.from_stack(stack).to_json()


def _ota_index_facts(template: dict) -> tuple[set, set]:
    keys, reads = set(), set()
    for res in template["Resources"].values():
        env = res.get("Properties", {}).get("Environment", {}).get("Variables", {})
        if "OTA_RECALL_INDEX_KEY" in env:
            keys.add(env["OTA_RECALL_INDEX_KEY"])
        if res["Type"] == "AWS::IAM::Policy":
            for st in res["Properties"]["PolicyDocument"]["Statement"]:
                if st.get("Sid") == "FiRecallCampaignIndexRead":
                    strings: list[str] = []
                    _walk_strings(st["Resource"], strings)
                    reads.update(s for s in strings if "index.json" in s)
    return keys, reads


def test_consumer_ota_reads_its_own_index():
    keys, reads = _ota_index_facts(_ota_template("ap-northeast-1", "us-west-2"))
    consumer_key = "fleet-intelligence/regions/ap-northeast-1/_cache/fi-recall-campaign-index-v1/index.json"
    assert keys == {consumer_key}
    assert reads and all(r.endswith(f"-us-east-1/{consumer_key}") for r in reads), reads


def test_owner_ota_reads_the_stage_root_index():
    keys, reads = _ota_index_facts(_ota_template("us-west-2", "us-west-2"))
    root_key = "fleet-intelligence/_cache/fi-recall-campaign-index-v1/index.json"
    assert keys == {root_key}
    assert reads and all(r.endswith(f"-us-east-1/{root_key}") for r in reads), reads
