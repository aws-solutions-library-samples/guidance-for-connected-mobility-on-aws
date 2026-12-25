# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""One override for every backend that pins the CS portal's app client, and the portal's identity provider setting.

Issue ``issues/2026-12-15-cs-portal-signin-runbook-override/`` (prompt 355). ``CS_PORTAL_COGNITO_CLIENT_ID`` (context
``csPortalClientId``, or ``config/<stage>.env``) reaches main_api, FI and the Command Center (UIStack), data
processing, simulation, subscriptions and OTA; set, none of them imports ``cms-<stage>-ui-cs-portal-client-id``.
``CS_PORTAL_IDENTITY_PROVIDER`` names the provider the portal's provider-only client permits.

The property asserted per backend is the value its Lambdas carry, on the synthesized template, so a backend that
ignores the override fails here (mutants in the issue's summary). The exact function sets for the unset case stay in
the per-stack tests (test_cs_portal_client_uistack.py, test_subscriptions_stack_cs_portal_client_id.py, ...).

Run (from ``deployment/``; the UI synth needs ``../modules/cms_ui/source/frontend/build``, the portal synth
``../modules/connected_services_ui/dist``)::

    env -u AWS_PROFILE AWS_MAX_ATTEMPTS=1 .venv/bin/python -m pytest stacks/tests/test_cs_portal_client_override.py -v
"""
from __future__ import annotations

import ast
import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
_REPO = _DEPLOYMENT.parent
for _dir in (str(_DEPLOYMENT), str(_HERE), str(_REPO)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from stacks import cs_portal_sign_in as sign_in  # noqa: E402

_STAGE = "staging"
_ACCOUNT = "123456789012"  # AWS documentation placeholder
_REGION = "us-west-2"
_OVERRIDE = "1override0000example0000ab"
_EXPORT = f"cms-{_STAGE}-ui-cs-portal-client-id"
_PIN_KEYS = ("CS_PORTAL_CLIENT_ID", "OTA_USER_CLIENT_ID")


# ── resolution: context, env, stage file; bad values never fall through ───────────────────────────────────────────

def _ctx(values: dict):
    return lambda key: values.get(key)


def test_override_unset_everywhere_is_none():
    assert sign_in.resolve_client_override(context_get=_ctx({}), environ={}, stage_file_value=None) == (None, None)
    assert sign_in.resolve_client_override(context_get=_ctx({"csPortalClientId": " "}),
                                           environ={"CS_PORTAL_COGNITO_CLIENT_ID": ""},
                                           stage_file_value="") == (None, None)


def test_override_precedence_context_env_stage_file():
    env = {"CS_PORTAL_COGNITO_CLIENT_ID": "fromenv0001"}
    assert sign_in.resolve_client_override(context_get=_ctx({"csPortalClientId": "fromcontext01"}), environ=env,
                                           stage_file_value="fromfile0001")[0] == "fromcontext01"
    assert sign_in.resolve_client_override(context_get=_ctx({}), environ={**env, "CS_PORTAL_OVERRIDE_FROM_ENV": "1"},
                                           stage_file_value="fromfile0001")[0] == "fromenv0001"
    value, source = sign_in.resolve_client_override(context_get=_ctx({}), environ={}, stage_file_value="fromfile0001")
    assert value == "fromfile0001" and "config/<stage>.env" in source


@pytest.mark.parametrize("bad", ["x;y", "ABC", "a" * 129, "id with space"])
def test_override_refuses_a_bad_value_rather_than_falling_through(bad):
    with pytest.raises(ValueError, match="CS_PORTAL_COGNITO_CLIENT_ID"):
        sign_in.resolve_client_override(context_get=_ctx({"csPortalClientId": bad}), environ={},
                                        stage_file_value="good0001")


def test_retired_ota_only_context_fails_synth():
    with pytest.raises(ValueError, match="otaUserClientId was retired.*csPortalClientId"):
        sign_in.resolve_client_override(context_get=_ctx({"otaUserClientId": "6fig3o3ndv7a0j29irl0lm4qi5"}),
                                        environ={}, stage_file_value=None)


def test_identity_provider_resolution():
    assert sign_in.resolve_identity_provider(context_get=_ctx({}), environ={}, stage_file_value=None) is None
    assert sign_in.resolve_identity_provider(context_get=_ctx({}), environ={"CS_PORTAL_IDENTITY_PROVIDER": "Okta-1"},
                                             stage_file_value="AmazonFederate") == "Okta-1"
    assert sign_in.resolve_identity_provider(context_get=_ctx({}), environ={},
                                             stage_file_value="AmazonFederate") == "AmazonFederate"
    for bad in ("COGNITO", "cognito-only", "a b", "-lead", "x" * 33, "a&b"):
        with pytest.raises(ValueError, match="CS_PORTAL_IDENTITY_PROVIDER"):
            sign_in.parse_identity_provider(bad)


# ── app.py passes the one resolved value to every stack with a pinned backend ─────────────────────────────────────

def _app_calls() -> dict[str, dict[str, str]]:
    tree = ast.parse((_DEPLOYMENT / "app.py").read_text())
    out: dict[str, dict[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            out.setdefault(name, {}).update(
                {k.arg: ast.unparse(k.value) for k in node.keywords if k.arg})
    return out


@pytest.mark.parametrize("stack,kwarg", [("UIStack", "cs_portal_client_override"),
                                         ("DataProcessingStack", "cs_portal_client_override"),
                                         ("SimulationStack", "cs_portal_client_override"),
                                         ("SubscriptionsStack", "cs_portal_client_override"),
                                         ("OtaStack", "user_client_id")])
def test_app_threads_the_override_to_every_pinned_stack(stack, kwarg):
    assert _app_calls()[stack].get(kwarg) == "_cs_portal_client_override"


def test_app_threads_the_identity_provider_to_the_ui_stack():
    assert _app_calls()["UIStack"].get("cs_portal_identity_provider") == "_cs_portal_identity_provider"


# ── each backend honours the override (synthesized templates) ─────────────────────────────────────────────────────

def _pins(tpl: dict) -> dict[str, object]:
    """Logical id -> pinned-client env value, for every Lambda carrying one."""
    out = {}
    for key, res in tpl["Resources"].items():
        if res["Type"] != "AWS::Lambda::Function":
            continue
        env = (res["Properties"].get("Environment") or {}).get("Variables") or {}
        for pin in _PIN_KEYS:
            if pin in env:
                out[f"{key}.{pin}"] = env[pin]
    return out


#: Since G3 T2 (platform split) an unset backend reads the portal client from this contract key, not the export.
_PLATFORM_KEY = f"/platform/{_STAGE}/auth/clients/cs-portal"


def _imports_the_export(tpl: dict) -> bool:
    """The backend reads the portal client from the stage: the old export, or the platform key."""
    keyed = any(p.get("Default") == _PLATFORM_KEY for p in tpl.get("Parameters", {}).values())
    return keyed or _EXPORT in json.dumps(tpl.get("Resources", {}))


def _ui_template(*, override=None, identity_provider=None, extra_env=None) -> dict:
    if not (_REPO / "modules/cms_ui/source/frontend/build").is_dir():
        pytest.skip("UI synth needs modules/cms_ui/source/frontend/build (yarn build)")
    import test_ui_stack_resource_budget as budget  # noqa: PLC0415
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack

    env = {**budget._ENV, **(extra_env or {})}
    with mock.patch.dict(os.environ, env), mock.patch("boto3.client", budget._fake_boto3_client):
        app = App(context=dict(budget._CONTEXT))
        UIStack(app, f"cms-{_STAGE}-ui", env=Environment(account=_ACCOUNT, region=_REGION),
                cs_portal_client_override=override, cs_portal_identity_provider=identity_provider)
        return json.loads(json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-ui").template))


def _dp_template(override) -> dict:
    from aws_cdk import App, Environment
    from stacks.data_processing_stack import DataProcessingStack

    app = App(context={f"cms-{_STAGE}-ui-user-pool-arn": f"arn:aws:cognito-idp:{_REGION}:{_ACCOUNT}:userpool/x"})
    with mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": _STAGE}):
        DataProcessingStack(app, f"cms-{_STAGE}-data-processing", cs_portal_client_override=override,
                            env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-data-processing").template))


def _subs_template(override) -> dict:
    from aws_cdk import App, Environment
    from stacks.subscriptions_stack import SubscriptionsStack

    app = App(context={})
    with mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": _STAGE}):
        SubscriptionsStack(app, f"cms-{_STAGE}-subscriptions", stage=_STAGE, cs_portal_client_override=override,
                           env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-subscriptions").template))


def _sim_template(override, tmp_path_factory) -> dict:
    from aws_cdk import App, Environment
    import stacks._stage_config as stage_config
    from stacks.simulation_stack import SimulationStack

    saved = stage_config.CONFIG_DIR
    stage_config.CONFIG_DIR = tmp_path_factory.mktemp("no-stage-config")
    try:
        with mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": _STAGE, "SIM_IMAGE_MODE_CMS_SIM_SERVICE": "asset",
                                          "SIM_IMAGE_ALLOW_STALE": "1", "DEPLOY_SIMULATION": "true"}):
            app = App()
            SimulationStack(app, f"cms-{_STAGE}-simulation", cs_portal_client_override=override,
                            env=Environment(account=_ACCOUNT, region=_REGION))
            return json.loads(json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-simulation").template))
    finally:
        stage_config.CONFIG_DIR = saved


def _ota_template(override) -> dict:
    from aws_cdk import App, Environment
    from stacks import ota_stack as ota

    app = App()
    ota.OtaStack(app, ota.stack_name(_STAGE), stage=_STAGE, user_client_id=override,
                 env=Environment(account=_ACCOUNT, region=_REGION))
    return json.loads(json.dumps(app.synth().get_stack_by_name(ota.stack_name(_STAGE)).template))


#: Backend -> (template builder, how many Lambda pins it has). The counts restate the per-stack tests' sets.
_BACKENDS = {
    "data-processing": (lambda f, o: _dp_template(o), 1),
    "subscriptions": (lambda f, o: _subs_template(o), 8),
    "simulation": (lambda f, o: _sim_template(o, f), 1),
    "ota": (lambda f, o: _ota_template(o), 1),
}


@pytest.mark.parametrize("backend", sorted(_BACKENDS))
def test_backend_takes_the_override_and_drops_the_import(backend, tmp_path_factory):
    build, count = _BACKENDS[backend]
    tpl = build(tmp_path_factory, _OVERRIDE)
    pins = _pins(tpl)
    assert len(pins) == count, pins
    assert set(map(json.dumps, pins.values())) == {json.dumps(_OVERRIDE)}, pins
    assert not _imports_the_export(tpl)


@pytest.mark.parametrize("backend", sorted(_BACKENDS))
def test_backend_unset_reads_the_platform_key(backend, tmp_path_factory):
    build, count = _BACKENDS[backend]
    tpl = build(tmp_path_factory, None)
    pins = _pins(tpl)
    assert len(pins) == count, pins
    refs = {json.dumps(v) for v in pins.values()}
    assert len(refs) == 1, pins
    (ref,) = {v["Ref"] for v in pins.values() if isinstance(v, dict) and set(v) == {"Ref"}} or {None}
    assert ref is not None, pins
    parameter = tpl["Parameters"][ref]
    assert parameter["Type"] == "AWS::SSM::Parameter::Value<String>"
    assert parameter["Default"] == _PLATFORM_KEY
    assert _EXPORT not in json.dumps(tpl.get("Resources", {}))


@pytest.fixture(scope="module")
def ui_override() -> dict:
    # One synth covers both settings: the override and a customer provider listed in CLIENT_EXTRA_IDPS.
    return _ui_template(override=_OVERRIDE, identity_provider="ExampleIdp",
                        extra_env={"CLIENT_EXTRA_IDPS": "AmazonFederate,ExampleIdp"})


def test_ui_backends_take_the_override(ui_override):
    pins = _pins(ui_override)
    # main_api, Fleet Intelligence, Command Center API.
    assert len(pins) == 3, pins
    assert set(map(json.dumps, pins.values())) == {json.dumps(_OVERRIDE)}, pins


def test_ui_export_still_names_the_real_client(ui_override):
    (out,) = [v for v in ui_override["Outputs"].values() if v.get("Export", {}).get("Name") == _EXPORT]
    (portal,) = [k for k, v in ui_override["Resources"].items()
                 if v["Type"] == "AWS::Cognito::UserPoolClient" and k.startswith("ConnectedServicesPortalClient")]
    assert out["Value"] == {"Ref": portal}


def test_ui_portal_client_permits_only_the_configured_provider(ui_override):
    (props,) = [v["Properties"] for k, v in ui_override["Resources"].items()
                if v["Type"] == "AWS::Cognito::UserPoolClient" and k.startswith("ConnectedServicesPortalClient")]
    assert props["SupportedIdentityProviders"] == ["ExampleIdp"]
    assert props["ExplicitAuthFlows"] == ["ALLOW_REFRESH_TOKEN_AUTH"]


def test_ui_refuses_a_provider_the_pool_client_does_not_permit():
    with pytest.raises(ValueError, match="CS_PORTAL_IDENTITY_PROVIDER='OtherIdp'"):
        _ui_template(identity_provider="OtherIdp")


def test_ui_cognito_only_synth_has_no_portal_client_and_no_error():
    """The portal deploy synthesizes the whole app with CLIENT_EXTRA_IDPS=cognito-only and no Federate creds: a
    provider setting must not break it, and no portal client is built (as before this setting)."""
    tpl = _ui_template(identity_provider="AmazonFederate",
                       extra_env={"CLIENT_EXTRA_IDPS": "cognito-only", "FEDERATE_CLIENT_ID": "",
                                  "FEDERATE_OIDC_SECRET_ID": "", "FEDERATE_ISSUER": "",
                                  "FEDERATE_OIDC_SECRET_VERSION_ID": ""})
    assert not [k for k, v in tpl["Resources"].items()
                if v["Type"] == "AWS::Cognito::UserPoolClient" and k.startswith("ConnectedServicesPortalClient")]


# ── the portal's runtime config carries the provider and the button label ─────────────────────────────────────────

def _runtime_config(tmp_path: Path, extra: dict) -> str:
    if not (_REPO / "modules/connected_services_ui/dist").is_dir():
        pytest.skip("CS portal synth needs modules/connected_services_ui/dist (npm run build)")
    from aws_cdk import App, Environment
    from stacks.connected_services_ui_stack import ConnectedServicesUiStack

    ctx = {"connectedServicesUiCognitoUserPoolId": "us-west-2_TEST",
           "connectedServicesUiCognitoClientId": "testclient0001",
           "connectedServicesUiCognitoDomain": "auth.example.invalid",
           "connectedServicesUiApiEndpoint": "https://api.example.invalid",
           "connectedServicesUiCallbackOrigin": "https://connected-services.example.invalid", **extra}
    with mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": _STAGE}):
        app = App(context=ctx, outdir=str(tmp_path))
        ConnectedServicesUiStack(app, f"cms-{_STAGE}-connected-services-ui", stage=_STAGE,
                                 env=Environment(account=_ACCOUNT, region=_REGION))
        app.synth()
    (found,) = list(tmp_path.rglob("runtime-config.js"))
    return found.read_text()


def _parsed(js: str) -> dict:
    return json.loads(js.split("=", 1)[1].strip().rstrip(";"))


def test_runtime_config_carries_provider_and_label(tmp_path):
    cfg = _parsed(_runtime_config(tmp_path, {"connectedServicesUiIdentityProvider": "ExampleIdp",
                                             "connectedServicesUiSignInLabel": "Sign in with Example's SSO"}))
    assert cfg["identityProvider"] == "ExampleIdp"
    assert cfg["signInLabel"] == "Sign in with Example's SSO"


@pytest.mark.parametrize("provider", [None, "", "-"])
def test_runtime_config_defaults_name_no_provider(tmp_path, provider):
    extra = {} if provider is None else {"connectedServicesUiIdentityProvider": provider}
    cfg = _parsed(_runtime_config(tmp_path, extra))
    assert cfg["identityProvider"] == ""
    assert cfg["signInLabel"] == "Sign in with single sign-on"


@pytest.mark.parametrize("ctx", [{"connectedServicesUiIdentityProvider": 'x"};alert(1)//'},
                                 {"connectedServicesUiSignInLabel": 'Sign in"};alert(1)//'},
                                 {"connectedServicesUiSignInLabel": "<b>Sign in</b>"},
                                 {"connectedServicesUiSignInLabel": "x" * 65}])
def test_runtime_config_refuses_values_that_could_break_out(tmp_path, ctx):
    with pytest.raises(Exception, match="connectedServicesUi(IdentityProvider|SignInLabel)"):
        _runtime_config(tmp_path, ctx)


# ── app.py reads the stage file, the persistent home of a rollback (review p355 c1 W2) ────────────────────────────

def _resolve_call_kwargs(fn_name: str) -> dict[str, str]:
    tree = ast.parse((_DEPLOYMENT / "app.py").read_text())
    (call,) = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
               and n.func.attr == fn_name]
    return {k.arg: ast.unparse(k.value) for k in call.keywords}


def test_app_reads_both_settings_from_the_stage_file():
    src = (_DEPLOYMENT / "app.py").read_text()
    assert ("_cs_stage_file = _stage_env_values_cs(DEPLOYMENT_STAGE, (cs_portal_sign_in.CLIENT_ENV_KEY, "
            "cs_portal_sign_in.IDP_ENV_KEY))") in src
    assert _resolve_call_kwargs("resolve_client_override")["stage_file_value"] == \
        "_cs_stage_file.get(cs_portal_sign_in.CLIENT_ENV_KEY)"
    assert _resolve_call_kwargs("resolve_identity_provider")["stage_file_value"] == \
        "_cs_stage_file.get(cs_portal_sign_in.IDP_ENV_KEY)"
    for fn in ("resolve_client_override", "resolve_identity_provider"):
        kw = _resolve_call_kwargs(fn)
        assert kw["context_get"] == "app.node.try_get_context" and kw["environ"] == "os.environ", kw


def test_stage_file_reader_returns_both_settings(tmp_path):
    from aspects.provisioning_guards import _stage_env_values

    cfg = tmp_path / "deployment" / "config"
    cfg.mkdir(parents=True)
    (cfg / "staging.env").write_text('# comment\nCS_PORTAL_COGNITO_CLIENT_ID="sharedclient01"\n'
                                     "export CS_PORTAL_IDENTITY_PROVIDER=ExampleIdp\nOTHER=x\n")
    got = _stage_env_values("staging", (sign_in.CLIENT_ENV_KEY, sign_in.IDP_ENV_KEY), repo_root=str(tmp_path))
    assert got == {"CS_PORTAL_COGNITO_CLIENT_ID": "sharedclient01", "CS_PORTAL_IDENTITY_PROVIDER": "ExampleIdp"}


# ── the portal deploy passes the resolver's provider and the label to the portal stack (review p355 c1 S1) ────────

def _recipe(target: str) -> str:
    text = (_DEPLOYMENT / "Makefile").read_text()
    start = text.index(f"\n{target}:")
    nxt = text.find("\n.PHONY", start + 1)
    return text[start: nxt if nxt != -1 else len(text)]


def test_deploy_connected_services_threads_provider_and_label():
    r = _recipe("deploy-connected-services")
    assert "CS_PORTAL_IDP=$$(echo \"$$_cs_client\" | cut -d' ' -f3)" in r
    assert "CS_PORTAL_CLIENT_ID=$$(echo \"$$_cs_client\" | cut -d' ' -f1)" in r
    assert "-c connectedServicesUiIdentityProvider=$$CS_PORTAL_IDP \\" in r
    assert '-c connectedServicesUiSignInLabel="$${CS_PORTAL_SIGN_IN_LABEL:-}" \\' in r
    assert "CS_PORTAL_IDP=-" not in r


# ── an override from the shell alone needs an acknowledgement (security p355 c1 S1) ───────────────────────────────

def test_env_only_override_is_refused_without_ack():
    for ack in ("0", "", "true", " 1"):
        with pytest.raises(ValueError, match="not in config/<stage>.env"):
            sign_in.resolve_client_override(context_get=_ctx({}), stage_file_value=None,
                                            environ={"CS_PORTAL_COGNITO_CLIENT_ID": "stale0001",
                                                     "CS_PORTAL_OVERRIDE_FROM_ENV": ack})
    with pytest.raises(ValueError, match="not in config/<stage>.env"):
        sign_in.resolve_client_override(context_get=_ctx({}), environ={"CS_PORTAL_COGNITO_CLIENT_ID": "stale0001"},
                                        stage_file_value=None)
    with pytest.raises(ValueError, match="not in config/<stage>.env"):
        sign_in.resolve_client_override(context_get=_ctx({}), environ={"CS_PORTAL_COGNITO_CLIENT_ID": "stale0001"},
                                        stage_file_value="other0001")


def test_env_override_allowed_with_ack_or_when_it_is_the_stage_files():
    env = {"CS_PORTAL_COGNITO_CLIENT_ID": "shared0001"}
    assert sign_in.resolve_client_override(context_get=_ctx({}), environ={**env, "CS_PORTAL_OVERRIDE_FROM_ENV": "1"},
                                           stage_file_value=None) == ("shared0001", "env CS_PORTAL_COGNITO_CLIENT_ID")
    # make sources the stage file with `set -a`, so its value is in the environment too.
    value, source = sign_in.resolve_client_override(context_get=_ctx({}), environ=env, stage_file_value="shared0001")
    assert value == "shared0001" and source.startswith("config/<stage>.env")
