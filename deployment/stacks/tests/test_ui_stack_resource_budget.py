# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``cms-<stage>-ui`` resource budget: at most 480 resources with every optional flag on.

Issue 2026-12-12-cms-ui-stack-over-500-resources: the SDV OTA routes plus Command Center put the staging
``cms-staging-ui`` template at 503 resources. CloudFormation allows 500 per stack, and CDK then refuses to
synthesize the whole app, so every stack's deploy fails, not just the UI stack's. No test synthesized the UI stack
in its full deploy shape, so the stack suites did not see it. This test does, and keeps 20 resources of
headroom below the hard limit, so the next addition fails here instead of in a deploy.

When this test fails, move resources out of the UI stack (as SDV spec D32 moved the OTA API to its own REST API in
OtaStack), or merge resources. The budget was 450 (PO, prompt 205) and the user raised it to 480 on 2026-12-12;
480 is the ceiling (20 below CloudFormation's 500), so the next failure means splitting the stack.

The second test keeps "every optional flag" true: each literal context key and environment variable that
``ui_stack.py`` reads must be set in ``_CONTEXT`` / ``_ENV`` below, or listed in ``_NOT_SET`` with the reason it adds
no resource when set. A new flag therefore needs a line here.

All identifiers are synthetic; the account is the AWS-documentation placeholder.

Run (from ``deployment/``)::

    AWS_MAX_ATTEMPTS=1 .venv/bin/python -m pytest stacks/tests/test_ui_stack_resource_budget.py -v
"""
from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter
from pathlib import Path
from unittest import mock

import botocore.exceptions
import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
_REPO = _DEPLOYMENT.parent
for _dir in (str(_DEPLOYMENT), str(_HERE), str(_REPO)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_BUDGET = 480  # pinned by test_budget_is_the_ceiling: the ceiling, raised from 450 by the user 2026-12-12
_CFN_LIMIT = 500
_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"
_UI_SOURCE = _DEPLOYMENT / "stacks" / "ui_stack.py"
_ZERO_ID = "00000000-0000-0000-0000-000000000000"

_ENV = {
    "DEPLOYMENT_STAGE": _STAGE,
    "DRIVER_SELF_GUARD_ENABLED": "true",
    "INTERNAL_IDP_PROVIDER_NAME": "ExampleIdp",
    "INTERNAL_AUTO_ASSIGN_GROUP": "platform-admin",
    "INTERNAL_ALLOWED_EMAIL_DOMAINS": "example.com",
    "INTERNAL_ALLOW_UNSCOPED_READ_GROUP": "fleet-viewer",
    "EXTERNAL_SELF_SIGNUP_GROUP": "fleet-guest",
    "EXTERNAL_SELF_SIGNUP_FLEET_IDS": "FLEET-DEMO-PUBLIC",
    "AUTO_ASSIGN_SKIP_CLIENT_IDS": "exampledocsreviewclient0001",
    "CLIENT_EXTRA_IDPS": "AmazonFederate",
    "COGNITO_DOMAIN_PREFIX": "example-staging",
    "COGNITO_DOMAIN": f"example-staging.auth.{_REGION}.amazoncognito.com",
    # stacks/federate_oidc.py: the IdP is created only with these (the template carries a secret reference).
    "FEDERATE_CLIENT_ID": "example-client",
    "FEDERATE_OIDC_SECRET_ID": "example-federate-secret",
    "FEDERATE_OIDC_SECRET_VERSION_ID": _ZERO_ID,
    "FEDERATE_ISSUER": "https://idp.example.com",
    "DEPLOY_SUBSCRIPTIONS": "true",
    "CS_SUBSCRIPTION_ID": "EXAMPLESUB",
    "CS_FEED_CACHE_TTL_SECONDS": "30",
    "CMS_EXTRA_USER_POOL_IDS": f"{_REGION}_EXAMPLE01",
    "DMS_API_ENDPOINT": f"https://abc123defg.execute-api.{_REGION}.amazonaws.com/staging/",
    "AVX_API_ENDPOINT": f"https://abc123defh.execute-api.{_REGION}.amazonaws.com/staging/",
    "DEVICE_FARM_ENABLED": "true",
    "DEVICE_FARM_PROJECT_ARN": f"arn:aws:devicefarm:{_REGION}:{_ACCOUNT}:project:{_ZERO_ID}",
    "DEVICE_FARM_DEVICE_ARN": f"arn:aws:devicefarm:{_REGION}::device:0000",
    "DEVICE_FARM_IPA_S3_BUCKET": "example-ipa-bucket",
    "DEVICE_FARM_IPA_S3_KEY": "ios/example.ipa",
    "DEVICE_FARM_IPA_UPLOAD_ARN": f"arn:aws:devicefarm:{_REGION}:{_ACCOUNT}:upload:{_ZERO_ID}/{_ZERO_ID}",
    "ADP_DATA_PROVENANCE": "simulated",
}

_CONTEXT = {
    "uiCustomDomain": "ui.example.com",
    "uiCustomDomainCertArn": f"arn:aws:acm:us-east-1:{_ACCOUNT}:certificate/{_ZERO_ID}",
    "uiCustomDomainRegion": _REGION,
    "uiCustomDomainManageDns": "true",
    "stagingGateKeyGroupId": _ZERO_ID,
    "wafWebAclArn": f"arn:aws:wafv2:us-east-1:{_ACCOUNT}:global/webacl/example/{_ZERO_ID}",
    "cms.allow_self_signup": "true",
    "cms.allow_unauth_map_auth": "true",
    "cms.enable_internal_auto_provisioning": "true",
    "cms.enable_external_self_signup": "true",
    "csProducerApiEndpoint": f"https://abc123defi.execute-api.{_REGION}.amazonaws.com/prod/",
    "csSubscriptionId": "EXAMPLESUB",
    "deviceFarmEnabled": "true",
    "deviceFarmProjectArn": f"arn:aws:devicefarm:{_REGION}:{_ACCOUNT}:project:{_ZERO_ID}",
    "deviceFarmDeviceArn": f"arn:aws:devicefarm:{_REGION}::device:0000",
    "deviceFarmIpaBucket": "example-ipa-bucket",
    "deviceFarmIpaKey": "ios/example.ipa",
    "deviceFarmIpaUploadArn": f"arn:aws:devicefarm:{_REGION}:{_ACCOUNT}:upload:{_ZERO_ID}/{_ZERO_ID}",
    "connectivityPlatformUrl": f"https://abc123defj.execute-api.{_REGION}.amazonaws.com/staging/",
    "dmsApiEndpoint": f"https://abc123defg.execute-api.{_REGION}.amazonaws.com/staging/",
    "avxApiEndpoint": f"https://abc123defh.execute-api.{_REGION}.amazonaws.com/staging/",
    "dmsUiUrl": "https://dms.example.com",
    "vsaUserPoolId": f"{_REGION}_EXAMPLE02",
    # EXTERNAL_UI_CALLBACK_CONTEXT_KEYS (read in a loop; the coverage test checks the registry).
    "dmsUiCallbackOrigin": "https://dms.example.com",
    "connectedServicesUiCallbackOrigin": "https://cs.example.com",
    "apiAccessLogs": "true",  # adds the API stage access log group
}

# Read by ui_stack.py but left unset here, each with the reason it adds no resource when set.
_NOT_SET = {
    "cms.allow_unauth_websocket": "true REMOVES the WebSocket authorizer; the default (false) is the larger stack",
    "bedrockAgentsStackName": "accepted and ignored since the VFO teardown",
    "CMS_DEMO_DEFAULT_PASSWORD": "a string for the demo-password custom resource, which exists either way",
    # _resolve_endpoint(env_var, ...): runtimeConfig strings only (an env value or a describe-stacks output).
    "DATA_PROCESSING_API_ENDPOINT": "runtimeConfig string, no resource",
    "SIMULATION_API_ENDPOINT": "runtimeConfig string, no resource",
    "COMMANDS_API_ENDPOINT": "runtimeConfig string, no resource",
    "vssUnitsSwitchMs": "VSS 6.1 units switch: a main_api env string (VSS_UNITS_SWITCH_MS), no resource",
}
# Whole-environment readers (the call and the rest of its line) -> where their keys are covered.
_WHOLE_ENV_READERS = {"federate_oidc_settings(os.environ)": "stacks/federate_oidc.py: the FEDERATE_* keys in _ENV"}
# Non-literal env reads and the literal keys that reach them.
_INDIRECT_ENV = {"env_var": ("_resolve_endpoint", ("DATA_PROCESSING_API_ENDPOINT", "SIMULATION_API_ENDPOINT",
                                                   "COMMANDS_API_ENDPOINT"))}


def _source() -> str:
    return _UI_SOURCE.read_text()


def _context_keys_read(src: str) -> set[str]:
    return set(re.findall(r"try_get_context\(\s*['\"]([^'\"]+)['\"]", src))


def _env_keys_read(src: str) -> set[str]:
    keys = set(re.findall(r"os\.(?:environ\.get|getenv)\(\s*['\"]([A-Z0-9_]+)['\"]", src)) | set(
        re.findall(r"os\.environ\[\s*['\"]([A-Z0-9_]+)['\"]\s*\]", src))
    for func, _ in _INDIRECT_ENV.values():
        keys |= set(re.findall(rf"{func}\(\s*['\"]([A-Z0-9_]+)['\"]", src))
    return keys


def test_every_flag_ui_stack_reads_is_set_or_explained():
    from stacks.ui_stack import EXTERNAL_UI_CALLBACK_CONTEXT_KEYS  # noqa: PLC0415

    src = _source()
    non_literal = re.findall(r"try_get_context\(\s*([^'\"\s][^)]*)\)", src)
    assert set(non_literal) <= {"_ctx_key"}, (
        f"try_get_context with a non-literal key {non_literal}: list its keys here so this test can cover them")
    non_literal_env = re.findall(r"os\.(?:environ\.get|getenv)\(\s*([^'\"\s][^,)]*)", src) + re.findall(
        r"os\.environ\[\s*([^'\"\s][^\]]*)\]", src)
    assert set(non_literal_env) <= set(_INDIRECT_ENV), (
        f"env reads with a non-literal key {non_literal_env}: add them to _INDIRECT_ENV with the keys that reach them")
    for func, keys in _INDIRECT_ENV.values():
        assert set(re.findall(rf"{func}\(\s*['\"]([A-Z0-9_]+)['\"]", src)) == set(keys), func
        calls = re.findall(rf"(?<!def ){func}\(\s*([^)\s,]+)", src)
        assert all(c[0] in "'\"" for c in calls), f"{func} called with a non-literal key: {calls}"
    # Any other use of os.environ (the whole mapping passed on, setdefault, items, ...) must be a known reader.
    code = "\n".join(line for line in src.splitlines() if not line.lstrip().startswith("#"))
    other = [m.group(0) for m in re.finditer(r"(?:[\w.]+\()?os\.environ(?!\.get\(|\[)[^\n]{0,40}", code)]
    assert set(other) <= set(_WHOLE_ENV_READERS), (
        f"os.environ used another way {other}: list the reader in _WHOLE_ENV_READERS and its keys in _ENV/_NOT_SET")
    for key in EXTERNAL_UI_CALLBACK_CONTEXT_KEYS:
        assert key in _CONTEXT, f"callback-origin context key {key!r} is not set in _CONTEXT"
    missing_ctx = _context_keys_read(src) - set(_CONTEXT) - set(_NOT_SET)
    missing_env = _env_keys_read(src) - set(_ENV) - set(_NOT_SET)
    assert not missing_ctx, f"context keys ui_stack.py reads that this test neither sets nor explains: {missing_ctx}"
    assert not missing_env, f"env vars ui_stack.py reads that this test neither sets nor explains: {missing_env}"


def test_no_dead_entries_in_the_flag_lists():
    from stacks.ui_stack import EXTERNAL_UI_CALLBACK_CONTEXT_KEYS  # noqa: PLC0415

    src = _source()
    read = _context_keys_read(src) | _env_keys_read(src) | set(EXTERNAL_UI_CALLBACK_CONTEXT_KEYS)
    federate = {k for k in _ENV if k.startswith("FEDERATE_")}  # read by stacks/federate_oidc.py
    dead = (set(_CONTEXT) | set(_ENV) | set(_NOT_SET)) - read - federate
    assert not dead, f"flags ui_stack.py no longer reads (remove them here): {dead}"


class _FakeRoute53:
    """The hosted zone ``uiCustomDomainManageDns`` looks up at synth, so the DNS records are counted."""

    def list_hosted_zones_by_name(self, DNSName, MaxItems):  # noqa: N803 (boto3 parameter names)
        zone = _CONTEXT["uiCustomDomain"].split(".", 1)[1]
        return {"HostedZones": [{"Id": "/hostedzone/Z0EXAMPLE", "Name": f"{zone}.", "Config": {"PrivateZone": False}}]}


def _fake_boto3_client(service, *args, **kwargs):
    """No AWS call at synth: Route 53 answers from ``_FakeRoute53``; every other client has no credentials, which
    ui_stack.py's synth-time lookups treat as "not found"."""
    if service == "route53":
        return _FakeRoute53()
    raise botocore.exceptions.NoCredentialsError()


def test_budget_is_the_ceiling():
    """450 (PO, prompt 205), raised to 480 by the user on 2026-12-12 (SDV spec decisions.md, T5.2h follow-up). 480 is
    the ceiling: past it, move resources out of the UI stack instead of raising the budget."""
    assert _BUDGET == 480


@pytest.fixture(scope="module")
def full_template() -> dict:
    if not (_REPO / "modules/cms_ui/source/frontend/build").is_dir():
        pytest.skip("UI synth needs modules/cms_ui/source/frontend/build (yarn build)")
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    saved = {k: os.environ.get(k) for k in _ENV}
    os.environ.update(_ENV)
    try:
        with mock.patch("boto3.client", _fake_boto3_client):
            # No msk_stack / storage_tables, unlike app.py: msk_stack only places FleetAPIFunction in the given VPC
            # and security group, and storage_tables is unused, so neither changes the resource count.
            app = App(context=dict(_CONTEXT))
            UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
            return json.loads(json.dumps(app.synth().get_stack_by_name(_UI_STACK).template))
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_ui_stack_with_every_optional_flag_stays_within_budget(full_template):
    resources = full_template["Resources"]
    top = Counter(v["Type"] for v in resources.values()).most_common(6)
    assert _BUDGET <= _CFN_LIMIT - 20
    assert len(resources) <= _BUDGET, (
        f"cms-{_STAGE}-ui synthesizes {len(resources)} resources with every optional flag on; the budget is "
        f"{_BUDGET} (CloudFormation's limit is {_CFN_LIMIT}). Largest types: {top}. Move resources to their own "
        "stack (see this module's docstring) rather than raising the budget.")


def test_the_flags_take_effect(full_template):
    """Guards the test itself: the optional features it turns on are in the template."""
    types = Counter(v["Type"] for v in full_template["Resources"].values())
    assert types["AWS::Cognito::UserPoolDomain"] == 1, "COGNITO_DOMAIN_PREFIX had no effect"
    assert types["AWS::Cognito::UserPoolIdentityProvider"] >= 1, "FEDERATE_* had no effect"
    assert types["AWS::Route53::RecordSet"] >= 1, "uiCustomDomainManageDns had no effect"
    blob = json.dumps(full_template)
    assert "ExampleIdp" in blob, "internal auto-provisioning had no effect"
    assert _CONTEXT["wafWebAclArn"] in blob, "wafWebAclArn had no effect"
