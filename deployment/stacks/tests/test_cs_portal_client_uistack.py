# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The whole ``cms-<stage>-ui`` stack, synthesized offline (review p295 c1 W3): the portal export and CMSUserPoolClient.

* Federate on: two app clients; ``CsPortalClientId`` exports ``cms-staging-ui-cs-portal-client-id`` as a ``Ref`` to
  ``ConnectedServicesPortalClient``; ``CMSUserPoolClient`` keeps its password/SRP flows, ``COGNITO`` + Federate
  providers, code + implicit grants and its three callback origins (unchanged by spec 2026-12-14-cs-portal-federate-client).
* Federate off (``CLIENT_EXTRA_IDPS=cognito-only``): one app client, and the export ``Ref``s ``CMSUserPoolClient`` (the portal keeps the shared client).

Reuses ``test_ui_stack_resource_budget``'s every-flag context and boto3 fake.

Run (from ``deployment/``)::

    AWS_MAX_ATTEMPTS=1 ../.venv/bin/python -m pytest stacks/tests/test_cs_portal_client_uistack.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE), str(_DEPLOYMENT.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

import test_ui_stack_resource_budget as budget  # noqa: E402

_FEDERATE_ENV = ("CLIENT_EXTRA_IDPS", "FEDERATE_CLIENT_ID", "FEDERATE_OIDC_SECRET_ID",
                 "FEDERATE_OIDC_SECRET_VERSION_ID", "FEDERATE_ISSUER")


def _synth(*, federate: bool) -> dict:
    if not (budget._REPO / "modules/cms_ui/source/frontend/build").is_dir():
        pytest.skip("UI synth needs modules/cms_ui/source/frontend/build (yarn build)")
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack

    env = dict(budget._ENV)
    if not federate:
        for key in _FEDERATE_ENV:
            env.pop(key)
        # The guard refuses a custom-domain stage with no federated provider unless it says so on purpose.
        env["CLIENT_EXTRA_IDPS"] = "cognito-only"
    saved = {k: os.environ.get(k) for k in (*budget._ENV, *_FEDERATE_ENV)}
    for key in _FEDERATE_ENV:
        os.environ.pop(key, None)
    os.environ.update(env)
    try:
        with mock.patch("boto3.client", budget._fake_boto3_client):
            app = App(context=dict(budget._CONTEXT))
            UIStack(app, budget._UI_STACK, env=Environment(account=budget._ACCOUNT, region=budget._REGION))
            return json.loads(json.dumps(app.synth().get_stack_by_name(budget._UI_STACK).template))
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _clients(tpl: dict) -> dict[str, dict]:
    return {k: v for k, v in tpl["Resources"].items() if v["Type"] == "AWS::Cognito::UserPoolClient"}


def _logical(tpl: dict, prefix: str) -> str:
    (key,) = [k for k in _clients(tpl) if k.startswith(prefix)]
    return key


def _export(tpl: dict) -> dict:
    (out,) = [v for v in tpl["Outputs"].values()
              if v.get("Export", {}).get("Name") == "cms-staging-ui-cs-portal-client-id"]
    return out


@pytest.fixture(scope="module")
def on() -> dict:
    return _synth(federate=True)


@pytest.fixture(scope="module")
def off() -> dict:
    return _synth(federate=False)


def test_federate_on_two_clients_and_export_refs_the_portal_client(on):
    assert len(_clients(on)) == 2
    assert _export(on)["Value"] == {"Ref": _logical(on, "ConnectedServicesPortalClient")}
    portal = _clients(on)[_logical(on, "ConnectedServicesPortalClient")]["Properties"]
    assert portal["SupportedIdentityProviders"] == ["AmazonFederate"]
    assert portal["ExplicitAuthFlows"] == ["ALLOW_REFRESH_TOKEN_AUTH"]
    assert portal["CallbackURLs"] == [f"{budget._CONTEXT['connectedServicesUiCallbackOrigin']}/auth/callback"]


def test_cms_user_pool_client_is_unchanged(on):
    props = _clients(on)[_logical(on, "CMSUserPoolClient")]["Properties"]
    cs = budget._CONTEXT["connectedServicesUiCallbackOrigin"]
    dms = budget._CONTEXT["dmsUiCallbackOrigin"]
    ui = f"https://{budget._CONTEXT['uiCustomDomain']}"
    assert sorted(props["ExplicitAuthFlows"]) == [
        "ALLOW_REFRESH_TOKEN_AUTH", "ALLOW_USER_PASSWORD_AUTH", "ALLOW_USER_SRP_AUTH"]
    assert props["SupportedIdentityProviders"] == ["COGNITO", "AmazonFederate"]
    assert props["AllowedOAuthFlows"] == ["implicit", "code"]
    assert props["CallbackURLs"] == [f"{ui}/auth/callback", f"{dms}/auth/callback", f"{cs}/auth/callback"]
    assert props["LogoutURLs"] == [f"{ui}/", f"{dms}/", f"{cs}/"]
    assert sorted(props["WriteAttributes"]) == ["email", "name"]
    assert props["GenerateSecret"] is False


def test_cms_user_pool_client_export_still_names_it(on):
    (out,) = [v for v in on["Outputs"].values()
              if v.get("Export", {}).get("Name") == "cms-staging-ui-user-pool-client-id"]
    assert out["Value"] == {"Ref": _logical(on, "CMSUserPoolClient")}


def test_federate_off_one_client_and_export_refs_the_shared_client(off):
    assert len(_clients(off)) == 1
    assert _export(off)["Value"] == {"Ref": _logical(off, "CMSUserPoolClient")}


# ── Prompt 302: the UIStack Lambdas that pin `aud` carry the portal client id ──────────────────────────────

_PIN_HANDLERS = {"main_api": "index.handler", "fleet_intelligence": "index.handler", "command_center": "api.handler"}


def _pinned_functions(tpl: dict) -> dict[str, dict]:
    return {k: v["Properties"] for k, v in tpl["Resources"].items()
            if v["Type"] == "AWS::Lambda::Function"
            and "CS_PORTAL_CLIENT_ID" in (v["Properties"].get("Environment", {}).get("Variables") or {})}


@pytest.mark.parametrize("federate,client_prefix", [(True, "ConnectedServicesPortalClient"),
                                                     (False, "CMSUserPoolClient")])
def test_aud_pin_env_names_the_portal_client(federate, client_prefix):
    tpl = _synth(federate=federate)
    fns = _pinned_functions(tpl)
    want = {"Ref": _logical(tpl, client_prefix)}
    # Exactly the three functions whose handlers pin the CS portal client: main_api, FI, Command Center API.
    names = sorted(k for k in fns)
    assert len(names) == 3, names
    assert sum(1 for k in names if k.startswith("CommandCenterApiFunction")) == 1, names
    assert sum(1 for k in names if "FleetIntelligence" in k) == 1, names
    assert sum(1 for k in names if k.startswith("FleetAPIFunction")) == 1, names  # main_api (review c1 S4)
    for key, props in fns.items():
        assert props["Environment"]["Variables"]["CS_PORTAL_CLIENT_ID"] == want, key


def test_main_api_env_stays_under_the_lambda_4kb_cap():
    # Review p302 c1 S4: CS_PORTAL_CLIENT_ID joins main_api's large env. Lambda caps the env at 4 KB; count each
    # unresolved token (Ref/ImportValue/GetAtt) as 64 characters, longer than any id it can resolve to.
    tpl = _synth(federate=True)
    (props,) = [v["Properties"] for k, v in tpl["Resources"].items()
                if v["Type"] == "AWS::Lambda::Function" and k.startswith("FleetAPIFunction")]

    def size(v):
        return len(v) if isinstance(v, str) else 64

    total = sum(len(k) + size(v) for k, v in props["Environment"]["Variables"].items())
    assert total < 4096, total
