# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The Connected Services portal's own Federate-only app client (spec ``.kiro/specs/2026-12-14-cs-portal-federate-client/``).

Asserted on the synthesized ``AWS::Cognito::UserPoolClient`` (``ui_stack.cs_portal_client``), not on the call:
providers, explicit auth flows, OAuth flows and scopes, callback and logout URLs, secret, user-existence errors and the
Federate IdP dependency. Plus the resolver ``make deploy-connected-services`` uses for the portal's client id and
``passwordSignIn``, and the runtime-config value the stack writes.

Mutations tried at write time are recorded in the spec's decisions.md.

Run:
  cd deployment && ../.venv/bin/python -m pytest stacks/tests/test_cs_portal_client.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_DEPLOYMENT / "scripts")):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from stacks import ui_stack  # noqa: E402

ORIGIN = "https://connected-services.example.invalid"


def _synth(*, origin: str = ORIGIN, federate_allowed: bool = True, with_idp: bool = True) -> dict:
    from aws_cdk import App, Stack
    from aws_cdk import aws_cognito as cognito
    from aws_cdk.assertions import Template

    stack = Stack(App(), "t")
    pool = cognito.UserPool(stack, "Pool")
    idp = None
    if with_idp:
        idp = cognito.CfnUserPoolIdentityProvider(
            stack, "AmazonFederateIdP", user_pool_id=pool.user_pool_id, provider_name="AmazonFederate",
            provider_type="OIDC", provider_details={"client_id": "x", "authorize_scopes": "openid",
                                                    "oidc_issuer": "https://idp.example.invalid"})
    client = ui_stack.cs_portal_client(stack, user_pool=pool, portal_origin=origin,
                                       federate_allowed=federate_allowed, federate_idp=idp)
    tpl = Template.from_stack(stack).to_json()
    return {"client": client, "resources": tpl["Resources"]}


def _client_resource(resources: dict) -> tuple[str, dict]:
    (item,) = [(k, v) for k, v in resources.items() if v["Type"] == "AWS::Cognito::UserPoolClient"]
    return item


@pytest.fixture(scope="module")
def portal() -> tuple[str, dict]:
    return _client_resource(_synth()["resources"])


def test_federate_is_the_only_identity_provider(portal):
    assert portal[1]["Properties"]["SupportedIdentityProviders"] == ["AmazonFederate"]


def test_only_refresh_token_auth_no_password_srp_or_custom(portal):
    assert portal[1]["Properties"]["ExplicitAuthFlows"] == ["ALLOW_REFRESH_TOKEN_AUTH"]


def test_authorization_code_only_no_implicit(portal):
    props = portal[1]["Properties"]
    assert props["AllowedOAuthFlows"] == ["code"]
    assert props["AllowedOAuthFlowsUserPoolClient"] is True


def test_scopes_are_what_the_portal_requests(portal):
    assert sorted(portal[1]["Properties"]["AllowedOAuthScopes"]) == ["email", "openid", "profile"]


def test_callback_and_logout_on_the_portal_origin_only(portal):
    props = portal[1]["Properties"]
    assert props["CallbackURLs"] == [f"{ORIGIN}/auth/callback"]
    assert props["LogoutURLs"] == [f"{ORIGIN}/"]


def test_public_client_no_secret_user_existence_hidden(portal):
    props = portal[1]["Properties"]
    assert props["GenerateSecret"] is False
    assert props["PreventUserExistenceErrors"] == "ENABLED"
    assert props["EnableTokenRevocation"] is True


def test_refresh_token_lives_the_minimum_60_minutes(portal):
    props = portal[1]["Properties"]
    assert props["RefreshTokenValidity"] == 60
    assert props["TokenValidityUnits"]["RefreshToken"] == "minutes"


def test_write_attributes_cover_the_federate_mapping(portal):
    assert sorted(portal[1]["Properties"]["WriteAttributes"]) == ["email", "name"]


def test_depends_on_the_federate_idp(portal):
    assert "AmazonFederateIdP" in portal[1].get("DependsOn", [])


def test_trailing_slash_origin_is_normalised():
    _, res = _client_resource(_synth(origin=ORIGIN + "/")["resources"])
    assert res["Properties"]["CallbackURLs"] == [f"{ORIGIN}/auth/callback"]


@pytest.mark.parametrize("origin,federate", [("", True), (ORIGIN, False)])
def test_no_client_without_origin_or_federate(origin, federate):
    out = _synth(origin=origin, federate_allowed=federate)
    assert out["client"] is None
    assert not [v for v in out["resources"].values() if v["Type"] == "AWS::Cognito::UserPoolClient"]


def test_http_origin_refused():
    with pytest.raises(ValueError, match="https://"):
        _synth(origin="http://connected-services.example.invalid")


def test_ui_stack_wires_client_and_export():
    """UIStack builds the client from the portal origin context and exports the id OtaStack and the deploy read."""
    src = (_DEPLOYMENT / "stacks" / "ui_stack.py").read_text()
    assert 'portal_origin=(self.node.try_get_context("connectedServicesUiCallbackOrigin") or "")' in src
    assert "federate_allowed=_portal_idp_permitted," in src
    assert "identity_provider=_portal_idp," in src
    assert ui_stack.cs_portal_client_id_export("cms-staging-ui") == "cms-staging-ui-cs-portal-client-id"


# ── resolver used by make deploy-connected-services ──────────────────────────

class _Cfn:
    def __init__(self, exports):
        self._exports = exports

    def get_paginator(self, name):
        assert name == "list_exports"
        exports = self._exports

        class _P:
            def paginate(self):
                return [{"Exports": exports[:1]}, {"Exports": exports[1:]}]
        return _P()


class _NotFound(Exception):
    response = {"Error": {"Code": "ResourceNotFoundException"}}


class _Lambda:
    def __init__(self, ota_client):
        self.ota_client = ota_client

    def get_function_configuration(self, FunctionName):  # noqa: N803 (boto3 parameter name)
        assert FunctionName == "cms-staging-ota-api"
        if self.ota_client is None:
            raise _NotFound()
        return {"Environment": {"Variables": {"OTA_USER_CLIENT_ID": self.ota_client}}}


class _Idp:
    def __init__(self, flows):
        self.flows, self.calls = flows, []

    def describe_user_pool_client(self, **kw):
        self.calls.append(kw)
        return {"UserPoolClient": {"ClientId": kw["ClientId"], "ExplicitAuthFlows": self.flows}}


def test_resolver_reads_export_and_federate_only_flows():
    import resolve_cs_portal_client as r

    cfn = _Cfn([{"Name": "other", "Value": "zzz"},
                {"Name": "cms-staging-ui-cs-portal-client-id", "Value": "newclient0001"}])
    idp = _Idp(["ALLOW_REFRESH_TOKEN_AUTH"])
    assert r.resolve(stage="staging", pool_id="us-west-2_x", cfn=cfn, idp=idp) == ("newclient0001", False)
    assert idp.calls == [{"UserPoolId": "us-west-2_x", "ClientId": "newclient0001"}]


def test_resolver_password_true_for_the_shared_client_override():
    import resolve_cs_portal_client as r

    idp = _Idp(["ALLOW_REFRESH_TOKEN_AUTH", "ALLOW_USER_PASSWORD_AUTH", "ALLOW_USER_SRP_AUTH"])
    assert r.resolve(stage="staging", pool_id="p", cfn=_Cfn([]), idp=idp, override="sharedclient01") == (
        "sharedclient01", True)


def test_resolver_legacy_password_flow_counts():
    import resolve_cs_portal_client as r

    assert r.resolve(stage="staging", pool_id="p", cfn=_Cfn([]), idp=_Idp(["USER_PASSWORD_AUTH"]),
                     override="legacy0001") == ("legacy0001", True)


_EXPORT = [{"Name": "cms-staging-ui-cs-portal-client-id", "Value": "newclient0001"}]


def test_resolver_refuses_when_ota_accepts_another_client():
    """Portal and OTA must agree, or every Software screen gets 403 WRONG_CLIENT (p255 review c1 S4)."""
    import resolve_cs_portal_client as r

    with pytest.raises(SystemExit, match="WRONG_CLIENT"):
        r.resolve(stage="staging", pool_id="p", cfn=_Cfn(_EXPORT), idp=_Idp([]), lam=_Lambda("sharedclient01"))
    assert r.resolve(stage="staging", pool_id="p", cfn=_Cfn(_EXPORT), idp=_Idp([]), lam=_Lambda("sharedclient01"),
                     allow_ota_mismatch=True) == ("newclient0001", False)


def test_resolver_refuses_an_ota_api_with_an_empty_client():
    import resolve_cs_portal_client as r

    with pytest.raises(SystemExit, match="WRONG_CLIENT"):
        r.resolve(stage="staging", pool_id="p", cfn=_Cfn(_EXPORT), idp=_Idp([]), lam=_Lambda(""))


def test_resolver_accepts_matching_ota_or_no_ota_api():
    import resolve_cs_portal_client as r

    for lam in (_Lambda("newclient0001"), _Lambda(None)):
        assert r.resolve(stage="staging", pool_id="p", cfn=_Cfn(_EXPORT), idp=_Idp([]), lam=lam) == (
            "newclient0001", False)


def test_ota_user_client_override_is_the_shared_override():
    """OTA's override is the one every pinned backend reads (issue 2026-12-15-cs-portal-signin-runbook-override);
    the retired OTA-only context is refused in test_cs_portal_client_override.py."""
    from stacks import ota_stack

    assert not hasattr(ota_stack, "parse_user_client_id")
    src = (_DEPLOYMENT / "app.py").read_text()
    assert "user_client_id=_cs_portal_client_override," in src


def test_resolver_refuses_missing_export_and_bad_id():
    import resolve_cs_portal_client as r

    with pytest.raises(SystemExit, match="not found"):
        r.resolve(stage="staging", pool_id="p", cfn=_Cfn([]), idp=_Idp([]))
    with pytest.raises(SystemExit, match="not a Cognito app client id"):
        r.resolve(stage="staging", pool_id="p", cfn=_Cfn([]), idp=_Idp([]), override="x;rm -rf")


# ── runtime-config passwordSignIn ────────────────────────────────────────────

def _runtime_config(tmp_path: Path, password_sign_in, monkeypatch) -> str:
    """runtime-config.js as synthesized (needs the portal's dist/, like test_connected_services_ui_ota_endpoint)."""
    if not (_DEPLOYMENT.parent / "modules/connected_services_ui/dist").is_dir():
        pytest.skip("CS portal synth needs modules/connected_services_ui/dist (npm run build)")
    from aws_cdk import App, Environment
    from stacks.connected_services_ui_stack import ConnectedServicesUiStack

    ctx = {
        "connectedServicesUiCognitoUserPoolId": "us-west-2_TEST",
        "connectedServicesUiCognitoClientId": "testclient0001",
        "connectedServicesUiCognitoDomain": "auth.example.invalid",
        "connectedServicesUiApiEndpoint": "https://api.example.invalid",
        "connectedServicesUiCallbackOrigin": ORIGIN,
    }
    if password_sign_in is not None:
        ctx["connectedServicesUiPasswordSignIn"] = password_sign_in
    monkeypatch.setenv("DEPLOYMENT_STAGE", "staging")
    app = App(context=ctx, outdir=str(tmp_path))
    ConnectedServicesUiStack(app, "cms-staging-connected-services-ui", stage="staging",
                             env=Environment(account="123456789012", region="us-west-2"))
    app.synth()
    (found,) = list(tmp_path.rglob("runtime-config.js"))
    return found.read_text()


@pytest.mark.parametrize("value,expected", [("false", '"passwordSignIn": false,'),
                                            ("true", '"passwordSignIn": true,'),
                                            (False, '"passwordSignIn": false,'),
                                            (None, '"passwordSignIn": true,')])
def test_runtime_config_carries_password_sign_in(tmp_path, monkeypatch, value, expected):
    assert expected in _runtime_config(tmp_path, value, monkeypatch)


def test_runtime_config_refuses_other_values(tmp_path, monkeypatch):
    with pytest.raises(Exception, match="connectedServicesUiPasswordSignIn"):
        _runtime_config(tmp_path, "no", monkeypatch)


def test_resolver_fails_closed_when_the_ota_read_is_denied():
    import resolve_cs_portal_client as r

    class _Denied(Exception):
        response = {"Error": {"Code": "AccessDeniedException"}}

    class _DeniedLambda:
        def get_function_configuration(self, FunctionName):  # noqa: N803
            raise _Denied()

    with pytest.raises(SystemExit, match="OTA client check: .*AccessDeniedException"):
        r.resolve(stage="staging", pool_id="p", cfn=_Cfn(_EXPORT), idp=_Idp([]), lam=_DeniedLambda())


# ── resolver: the identity provider the portal names (issue 2026-12-15-cs-portal-signin-runbook-override) ──

class _IdpP(_Idp):
    def __init__(self, flows, providers):
        super().__init__(flows)
        self.providers = providers

    def describe_user_pool_client(self, **kw):
        out = super().describe_user_pool_client(**kw)
        out["UserPoolClient"]["SupportedIdentityProviders"] = self.providers
        return out


def _sign_in(providers, flows=(), configured=""):
    import resolve_cs_portal_client as r

    return r.resolve_sign_in(stage="staging", pool_id="p", cfn=_Cfn(_EXPORT), idp=_IdpP(list(flows), providers),
                             identity_provider=configured)


def test_provider_is_the_clients_only_federated_provider():
    assert _sign_in(["ExampleIdp"]) == ("newclient0001", False, "ExampleIdp")
    assert _sign_in(["COGNITO", "ExampleIdp"], flows=["ALLOW_USER_PASSWORD_AUTH"]) == (
        "newclient0001", True, "ExampleIdp")


def test_provider_setting_must_be_permitted_by_the_client():
    assert _sign_in(["COGNITO", "AmazonFederate", "ExampleIdp"], configured="ExampleIdp")[2] == "ExampleIdp"
    with pytest.raises(SystemExit, match="does not permit provider 'OtherIdp'"):
        _sign_in(["ExampleIdp"], configured="OtherIdp")
    with pytest.raises(SystemExit, match="not a provider name"):
        _sign_in(["ExampleIdp"], configured="a b")


def test_no_provider_named_when_the_client_permits_several_or_none():
    assert _sign_in(["COGNITO", "A1", "B2"], flows=["ALLOW_USER_PASSWORD_AUTH"])[2] == ""
    assert _sign_in(["COGNITO"], flows=["ALLOW_USER_PASSWORD_AUTH"])[2] == ""


def test_refuses_a_client_nobody_can_sign_in_with():
    with pytest.raises(SystemExit, match="nobody"):
        _sign_in([])


def test_hosted_ui_choice_is_a_way_in():
    # No provider named: the Hosted UI offers what the client permits (review p355 c1 S4).
    assert _sign_in(["COGNITO"]) == ("newclient0001", False, "")
    assert _sign_in(["A1", "B2"]) == ("newclient0001", False, "")


def test_main_prints_three_fields(monkeypatch, capsys):
    import types

    import resolve_cs_portal_client as r

    seen = {}

    def fake(**kw):
        seen.update(kw)
        return ("newclient0001", False, "")

    monkeypatch.setattr(r, "resolve_sign_in", fake)
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(Session=lambda **kw: types.SimpleNamespace(
        client=lambda name: None)))
    monkeypatch.setenv("CS_PORTAL_IDENTITY_PROVIDER", "ExampleIdp")
    monkeypatch.setenv("CS_PORTAL_COGNITO_CLIENT_ID", "sharedclient01")
    assert r.main(["--stage", "staging", "--pool-id", "p", "--region", "us-west-2"]) == 0
    assert capsys.readouterr().out == "newclient0001 false -\n"
    assert seen["identity_provider"] == "ExampleIdp" and seen["override"] == "sharedclient01"
