# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Module-owned Cognito groups (request R1; spec 2026-12-17-platform-core-modules D5, D7 item 4).

A ``module`` group in the registry names its owning module. Only that module may create it (``CmsModule.add_group``)
or name it on a screen (``CmsPortalModule``); core groups stay core's, and an unknown name is still refused.
"""
import copy
import json
from pathlib import Path

import jsonschema
import pytest
from aws_cdk import App, Environment, Stack
from aws_cdk.assertions import Template

from cms_platform import CmsModule, CmsPlatform, CmsPortalModule, PlatformContextError, PortalScreen, load_contract
from cms_platform import contract as contract_mod

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((ROOT / "contract" / "platform-contract.schema.json").read_text())
STAGE = "test"
CONTEXT = {"modules/sdv/segments/ready": None, "modules/sdv/segments/assignments-table": None,
           "modules/sdv/segments/segments-table": None, "modules/sdv/segments/audit-table": None,
           "mqtt/topic-schemes": "cms", "signal-extension-branch": "CMS"}


def _contract_with_fleet_group():
    contract = copy.deepcopy(load_contract())
    contract["groups"].append({"name": "fleet-extra", "kind": "module", "module": "fleet"})
    return contract


def _module(module_id="sdv", contract=None):
    stack = Stack(App(), "GroupTest", env=Environment(account="123456789012", region="us-west-2"))
    platform = CmsPlatform(stack, STAGE, region="us-west-2", contract=contract or load_contract(),
                           extension_context=CONTEXT, context_dir="cdk.out")
    return stack, CmsModule(stack, "Mod", platform=platform, module_id=module_id)


def _screen(groups):
    return PortalScreen(path="/connectivity/subscribers", nav_section="connectivity", required_groups=groups,
                        required_api_keys=("auth/user-pool-id",))


# Contract shape

def test_shipped_contract_lists_connectivity_admin_as_an_sdv_group():
    groups = [g for g in load_contract()["groups"] if g["kind"] == "module"]
    assert groups == [{"name": "connectivity-admin", "kind": "module", "module": "sdv"}]


def test_every_module_group_names_a_contract_module_and_has_no_core_key():
    contract = load_contract()
    keys = {k["name"] for k in contract["keys"]}
    for group in (g for g in contract["groups"] if g["kind"] == "module"):
        assert group["module"] in contract["modules"]
        assert f"groups/{group['name']}" not in keys  # core doesn't write a key for a group it doesn't create


@pytest.mark.parametrize("entry", [
    {"name": "x-admin", "kind": "module"},                       # module kind without its owner
    {"name": "x-admin", "kind": "cdk", "module": "sdv"},         # owner on a core group
    {"name": "x-admin", "kind": "external", "module": "sdv"},
    {"name": "x-admin", "kind": "module", "module": "Sdv"},      # owner not a kebab name
    {"name": "x-admin", "kind": "segment"},                      # unknown kind
])
def test_schema_refuses_bad_group_entries(entry):
    bad = copy.deepcopy(load_contract())
    bad["groups"].append(entry)
    assert list(jsonschema.Draft202012Validator(SCHEMA).iter_errors(bad))


def test_schema_accepts_a_module_group():
    good = _contract_with_fleet_group()
    assert not list(jsonschema.Draft202012Validator(SCHEMA).iter_errors(good))


# check_module_group

def test_own_module_group_accepted():
    assert contract_mod.check_module_group(load_contract(), "sdv", "connectivity-admin") == "connectivity-admin"


@pytest.mark.parametrize("module_id,name,match", [
    ("sdv", "platform-admin", "core group"),          # a cdk group
    ("sdv", "ota-admin", "core group"),               # an external group
    ("fleet", "connectivity-admin", "belongs to module 'sdv'"),
    ("sdv", "not-a-group", "exactly once"),
    ("sdv", "Connectivity-Admin", "kebab-case"),
    ("sdv", None, "kebab-case"),
])
def test_check_module_group_refuses(module_id, name, match):
    with pytest.raises(PlatformContextError, match=match):
        contract_mod.check_module_group(load_contract(), module_id, name)


def test_check_module_group_refuses_an_owner_not_in_modules():
    contract = copy.deepcopy(load_contract())
    contract["groups"].append({"name": "ghost-admin", "kind": "module", "module": "ghost"})
    with pytest.raises(PlatformContextError, match="not in the contract"):
        contract_mod.check_module_group(contract, "sdv", "ghost-admin")


def test_check_module_group_refuses_a_name_listed_twice():
    contract = copy.deepcopy(load_contract())
    contract["groups"].append({"name": "connectivity-admin", "kind": "module", "module": "sdv"})
    with pytest.raises(PlatformContextError, match="exactly once"):
        contract_mod.check_module_group(contract, "sdv", "connectivity-admin")


# CmsModule.add_group

def test_add_group_creates_the_group_on_the_platform_pool():
    stack, module = _module()
    module.add_group("connectivity-admin", description="Connectivity changes (SDV)")
    template = Template.from_stack(stack)
    groups = template.find_resources("AWS::Cognito::UserPoolGroup")
    assert len(groups) == 1
    resource = next(iter(groups.values()))
    assert resource["DeletionPolicy"] == "Retain"
    assert resource["UpdateReplacePolicy"] == "Retain"
    props = resource["Properties"]
    assert props["GroupName"] == "connectivity-admin"
    assert props["Description"] == "Connectivity changes (SDV)"
    pool_ref = props["UserPoolId"]["Ref"]
    params = template.to_json()["Parameters"]
    assert params[pool_ref]["Default"] == f"/platform/{STAGE}/auth/user-pool-id"


@pytest.mark.parametrize("name", ["platform-admin", "ota-admin", "connected-services", "not-a-group"])
def test_add_group_refuses_core_and_unknown_groups(name):
    stack, module = _module()
    with pytest.raises(PlatformContextError):
        module.add_group(name)
    assert Template.from_stack(stack).find_resources("AWS::Cognito::UserPoolGroup") == {}


def test_add_group_refuses_another_modules_group():
    stack, fleet = _module("fleet")
    with pytest.raises(PlatformContextError, match="belongs to module 'sdv'"):
        fleet.add_group("connectivity-admin")
    _, sdv = _module("sdv", _contract_with_fleet_group())
    with pytest.raises(PlatformContextError, match="belongs to module 'fleet'"):
        sdv.add_group("fleet-extra")


def test_add_group_twice_refused():
    _, module = _module()
    module.add_group("connectivity-admin")
    with pytest.raises(PlatformContextError, match="already added"):
        module.add_group("connectivity-admin")


def test_add_group_refuses_an_empty_description():
    _, module = _module()
    with pytest.raises(PlatformContextError):
        module.add_group("connectivity-admin", description="")


# CmsPortalModule

def test_portal_accepts_the_modules_own_group_with_core_groups():
    _, module = _module()
    portal = CmsPortalModule(module, [_screen(("connectivity-admin", "connected-services", "platform-admin"))])
    assert json.loads(portal.value())["screens"][0]["requiredGroups"] == [
        "connected-services", "connectivity-admin", "platform-admin"]


def test_portal_refuses_another_modules_group():
    _, fleet = _module("fleet")
    with pytest.raises(PlatformContextError, match="connectivity-admin"):
        CmsPortalModule(fleet, [_screen(("connectivity-admin",))])
    _, sdv = _module("sdv", _contract_with_fleet_group())
    with pytest.raises(PlatformContextError, match="fleet-extra"):
        CmsPortalModule(sdv, [_screen(("platform-admin", "fleet-extra"))])


def test_portal_still_refuses_an_unknown_group():
    _, module = _module()
    with pytest.raises(PlatformContextError, match="not-a-group"):
        CmsPortalModule(module, [_screen(("connectivity-admin", "not-a-group"))])


def test_groups_usable_by_is_core_plus_own():
    contract = _contract_with_fleet_group()
    core = {g["name"] for g in contract["groups"] if g["kind"] in ("cdk", "external")}
    assert contract_mod.groups_usable_by(contract, "sdv") == core | {"connectivity-admin"}
    assert contract_mod.groups_usable_by(contract, "fleet") == core | {"fleet-extra"}
