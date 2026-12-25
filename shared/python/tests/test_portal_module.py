# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``CmsPortalModule`` (spec 2026-12-17-platform-core-modules, D7 item 4)."""
import json

import pytest
from aws_cdk import App, Environment, Stack
from aws_cdk.assertions import Template

import cms_platform
from cms_platform import CmsModule, CmsPortalModule, PlatformContextError, PortalScreen

STAGE = "test"
CONTEXT = {"modules/sdv/segments/ready": None, "modules/sdv/segments/assignments-table": None,
           "modules/sdv/segments/segments-table": None, "modules/sdv/segments/audit-table": None,
           "mqtt/topic-schemes": "cms", "signal-extension-branch": "CMS"}


def _module():
    stack = Stack(App(), "PortalTest", env=Environment(account="123456789012", region="us-west-2"))
    platform = cms_platform.CmsPlatform.from_stage(stack, STAGE, region="us-west-2", extension_context=CONTEXT)
    return stack, CmsModule(stack, "Sdv", platform=platform, module_id="sdv")


def _screen(**overrides):
    values = {"path": "/ota/campaigns", "nav_section": "software", "required_groups": ("ota-campaign-operator",),
              "required_api_keys": ("api/url",)}
    values.update(overrides)
    return PortalScreen(**values)


def test_register_writes_portal_screens_json():
    stack, module = _module()
    portal = CmsPortalModule(module, [
        _screen(path="/ota/releases", required_groups=("sw-release-manager", "platform-admin")),
        _screen(path="/ota/campaigns/:campaignId"),
    ])
    portal.register(version="0.1.0", owner_repo="sdv", api_url="https://example.invalid/api")
    params = Template.from_stack(stack).find_resources("AWS::SSM::Parameter")
    by_name = {p["Properties"]["Name"]: p["Properties"]["Value"] for p in params.values()}
    assert set(by_name) == {f"/platform/{STAGE}/modules/sdv/{k}"
                            for k in ("version", "owner-repo", "api-url", "portal-screens")}
    assert json.loads(by_name[f"/platform/{STAGE}/modules/sdv/portal-screens"]) == {"screens": [
        {"path": "/ota/campaigns/:campaignId", "navSection": "software",
         "requiredGroups": ["ota-campaign-operator"], "requiredApiKeys": ["api/url"]},
        {"path": "/ota/releases", "navSection": "software",
         "requiredGroups": ["platform-admin", "sw-release-manager"], "requiredApiKeys": ["api/url"]},
    ]}


def test_value_is_stable_across_screen_order():
    _, module = _module()
    a = CmsPortalModule(module, [_screen(path="/a"), _screen(path="/b")]).value()
    b = CmsPortalModule(module, [_screen(path="/b"), _screen(path="/a")]).value()
    assert a == b


@pytest.mark.parametrize("overrides", [
    {"required_groups": ("not-a-group",)},
    {"required_groups": ()},
    {"required_groups": "platform-admin"},
    {"required_api_keys": ("api/nope",)},
    {"required_api_keys": ("modules/sdv/segments/ready",)},  # an extension key, not a runtime key
    {"path": "ota/campaigns"},
    {"path": "/ota/"},
    {"path": "/OTA"},
    {"path": "/ota/../x"},
    {"nav_section": "Software"},
    {"nav_section": "a/b"},
])
def test_refuses_bad_screens(overrides):
    _, module = _module()
    with pytest.raises(PlatformContextError):
        CmsPortalModule(module, [_screen(**overrides)])


def test_refuses_duplicate_paths_and_empty_list():
    _, module = _module()
    with pytest.raises(PlatformContextError):
        CmsPortalModule(module, [_screen(), _screen()])
    with pytest.raises(PlatformContextError):
        CmsPortalModule(module, [])


def test_refuses_non_module():
    with pytest.raises(PlatformContextError):
        CmsPortalModule(object(), [_screen()])
