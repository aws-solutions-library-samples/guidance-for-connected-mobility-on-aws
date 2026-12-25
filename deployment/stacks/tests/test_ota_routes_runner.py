# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""OTA REST API, its authorizer, the SiL runner app client and the invoke grant (SDV OTA v1a, T5.2h).

Spec 2026-12-10-sdv-ota-v1a D32 (OtaStack owns its own REST API; issue 2026-12-12-cms-ui-stack-over-500-resources),
D31 (runner identity: only the runner client lists the scope, with ``AllowedOAuthFlows = [client_credentials]``),
D26 W4 (the runner scope reaches ``/sil/...`` only).

* every route in ``services.ota.api`` (``MUTATING_ROUTES`` + ``READ_ROUTES``) is a method on OtaStack's REST API under
  ``/api/v1/ota``; nothing else is a method there and there is no proxy, ``ANY`` or ``OPTIONS``;
* one Cognito authorizer, trusting the CMS user pool only (UIStack's export by default);
* ``/sil/`` methods carry ``ota-api/sil.runner``; user methods carry no scope (ID tokens);
* exactly one app client lists the scope, client-credentials only, on that pool, and ``OTA_RUNNER_CLIENT_ID`` is that
  client's ``Ref``;
* the one API Gateway invoke permission names this API, its deployed stage and the OTA paths;
* ``cms-<stage>-ui`` carries no OTA resource.

Run (from ``deployment/``)::

    AWS_MAX_ATTEMPTS=1 .venv/bin/python -m pytest stacks/tests/test_ota_routes_runner.py -v
"""
from __future__ import annotations

import fnmatch
import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
_REPO = _DEPLOYMENT.parent
for _dir in (str(_DEPLOYMENT), str(_HERE), str(_REPO)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from stacks import ota_stack as ota  # noqa: E402

_STAGE = "staging"
_ACCOUNT = "123456789012"  # AWS documentation placeholder
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"
_OTA_PREFIX = "/api/v1/ota"
_SCOPE = "ota-api/sil.runner"
_POOL_ARN = f"arn:aws:cognito-idp:{_REGION}:{_ACCOUNT}:userpool/{_REGION}_EXAMPLE00"
_HAS_FRONTEND_BUILD = (_REPO / "modules/cms_ui/source/frontend/build").is_dir()


def _expected_routes() -> set[tuple[str, str]]:
    from services.ota import api  # noqa: PLC0415

    return {(m, r) for m, r, _ in api.MUTATING_ROUTES} | {(m, r) for m, r in api.READ_ROUTES}


def _synth_ota(**kwargs) -> dict:
    from aws_cdk import App, Environment
    from aws_cdk.assertions import Template

    stack = ota.OtaStack(App(), ota.stack_name(_STAGE), stage=_STAGE,
                         env=Environment(account=_ACCOUNT, region=_REGION), **kwargs)
    return Template.from_stack(stack).to_json()


@pytest.fixture(scope="module")
def tpl() -> dict:
    """OtaStack with an explicit pool ARN, so the tests can name the one pool the authorizer may trust."""
    return _synth_ota(user_pool_arn=_POOL_ARN)


@pytest.fixture(scope="module")
def default_tpl() -> dict:
    return _synth_ota()


@pytest.fixture(scope="module")
def ui() -> dict:
    if not _HAS_FRONTEND_BUILD:
        pytest.skip("UI synth needs modules/cms_ui/source/frontend/build (yarn build)")
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    overrides = {"DEPLOYMENT_STAGE": _STAGE, "DRIVER_SELF_GUARD_ENABLED": "true"}
    saved = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    try:
        app = App(context={})
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(_UI_STACK).template))
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _of_type(template: dict, cfn_type: str) -> dict:
    return {k: v for k, v in template["Resources"].items() if v["Type"] == cfn_type}


def _ota_function_lid(template: dict) -> str:
    (lid,) = [k for k, v in _of_type(template, "AWS::Lambda::Function").items()
              if v["Properties"].get("FunctionName") == ota.api_function_name(_STAGE)]
    return lid


def _rest_api_lid(template: dict) -> str:
    apis = _of_type(template, "AWS::ApiGateway::RestApi")
    assert len(apis) == 1, sorted(apis)
    (lid, res), = apis.items()
    assert res["Properties"]["Name"] == ota.rest_api_name(_STAGE)
    return lid


def _client_scopes(template: dict, props: dict) -> list[str]:
    """``AllowedOAuthScopes`` with ``Ref`` to a resource server resolved to its identifier."""
    servers = _of_type(template, "AWS::Cognito::UserPoolResourceServer")

    def render(node) -> str:
        if isinstance(node, str):
            return node
        if isinstance(node, dict) and "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(render(p) for p in parts)
        if isinstance(node, dict) and node.get("Ref") in servers:
            return servers[node["Ref"]]["Properties"]["Identifier"]
        return json.dumps(node)

    return [render(s) for s in props.get("AllowedOAuthScopes", [])]


def _clients_listing_scope(template: dict) -> dict[str, dict]:
    return {k: v["Properties"] for k, v in _of_type(template, "AWS::Cognito::UserPoolClient").items()
            if _SCOPE in _client_scopes(template, v["Properties"])}


def _resource_paths(template: dict, api_lid: str) -> dict[str, str]:
    """Logical id of every ``AWS::ApiGateway::Resource`` of *api_lid* -> its full path."""
    resources = _of_type(template, "AWS::ApiGateway::Resource")
    paths: dict[str, str] = {}

    def path_of(lid: str) -> str | None:
        if lid in paths:
            return paths[lid]
        props = resources[lid]["Properties"]
        if props.get("RestApiId") != {"Ref": api_lid}:
            return None
        parent = props["ParentId"]
        if "Ref" in parent:
            base = path_of(parent["Ref"])
            if base is None:
                return None
        else:
            assert parent == {"Fn::GetAtt": [api_lid, "RootResourceId"]}, parent
            base = ""
        paths[lid] = f"{base}/{props['PathPart']}"
        return paths[lid]

    for lid in resources:
        path_of(lid)
    return paths


def _methods(template: dict) -> dict[tuple[str, str], dict]:
    """Every method of OtaStack's REST API, keyed by (verb, full path)."""
    api_lid = _rest_api_lid(template)
    paths = _resource_paths(template, api_lid)
    out = {}
    for method in _of_type(template, "AWS::ApiGateway::Method").values():
        props = method["Properties"]
        assert props["RestApiId"] == {"Ref": api_lid}
        ref = props.get("ResourceId", {}).get("Ref")
        assert ref in paths, f"method on the API root or an unknown resource: {props.get('ResourceId')}"
        key = (props["HttpMethod"], paths[ref])
        assert key not in out, f"duplicate method {key}"
        out[key] = props
    return out


# ---------------------------------------------------------------------- routes


def test_every_ota_route_is_a_method_and_nothing_else(tpl):
    got = set(_methods(tpl))
    want = _expected_routes()
    assert all(r.startswith(_OTA_PREFIX + "/") for _, r in want)
    assert got - want == set(), f"methods the handler does not serve: {sorted(got - want)}"
    assert want - got == set(), f"handler routes with no API Gateway method: {sorted(want - got)}"


def test_no_proxy_any_or_options(tpl):
    paths = _resource_paths(tpl, _rest_api_lid(tpl)).values()
    assert all(p == _OTA_PREFIX or p.startswith(_OTA_PREFIX + "/") or _OTA_PREFIX.startswith(p) for p in paths)
    assert not [p for p in paths if "+" in p], "proxy resource on the OTA API"
    assert not [k for k in _methods(tpl) if k[0] in ("ANY", "OPTIONS")]


def test_one_authorizer_trusting_the_cms_pool_only(tpl):
    authorizers = _of_type(tpl, "AWS::ApiGateway::Authorizer")
    assert len(authorizers) == 1
    props = next(iter(authorizers.values()))["Properties"]
    assert props["Type"] == "COGNITO_USER_POOLS"
    assert props["ProviderARNs"] == [_POOL_ARN]
    assert props["RestApiId"] == {"Ref": _rest_api_lid(tpl)}


def test_default_authorizer_pool_is_the_ui_pool_export(default_tpl):
    """Until M2 the pool is the UI stack's export cms-<stage>-ui-user-pool-arn (option 2 of issue
    2026-12-22-m1-importer-switch-forces-replacement: the resource server's and runner client's UserPoolId is
    create-only). No SSM parameter names the pool."""
    props = next(iter(_of_type(default_tpl, "AWS::ApiGateway::Authorizer").values()))["Properties"]
    (arn,) = props["ProviderARNs"]
    assert arn == {"Fn::ImportValue": f"cms-{_STAGE}-ui-user-pool-arn"}, arn
    assert not [p for p in default_tpl.get("Parameters", {}).values() if "user-pool" in str(p.get("Default"))]


def test_methods_use_the_authorizer_and_the_ota_function(tpl):
    auth_id = next(iter(_of_type(tpl, "AWS::ApiGateway::Authorizer")))
    fn_lid = _ota_function_lid(tpl)
    for key, props in _methods(tpl).items():
        assert props["AuthorizationType"] == "COGNITO_USER_POOLS", key
        assert props["AuthorizerId"] == {"Ref": auth_id}, key
        assert props["Integration"]["Type"] == "AWS_PROXY", key
        uri = json.dumps(props["Integration"]["Uri"])
        assert json.dumps({"Fn::GetAtt": [fn_lid, "Arn"]}) in uri, key


def test_sil_methods_carry_runner_scope_user_methods_none(tpl):
    for (method, path), props in _methods(tpl).items():
        scopes = props.get("AuthorizationScopes")
        if path.startswith(f"{_OTA_PREFIX}/sil/"):
            assert scopes == [_SCOPE], (method, path, scopes)
        else:
            assert not scopes, f"user route {method} {path} carries scopes {scopes} (needs ID tokens)"


def test_stage_is_named_for_the_cms_stage_and_throttled(tpl):
    stages = list(_of_type(tpl, "AWS::ApiGateway::Stage").values())
    assert len(stages) == 1
    props = stages[0]["Properties"]
    assert props["StageName"] == ota.rest_api_stage_name(_STAGE) == _STAGE
    settings = {(m["HttpMethod"], m["ResourcePath"]): m for m in props["MethodSettings"]}
    for entry in props["MethodSettings"]:  # no request/response bodies in execution logs (security T5.2h c2 S2)
        assert entry.get("DataTraceEnabled") is False and "LoggingLevel" not in entry, entry
    stage_wide = settings.pop(("*", "/*"))
    assert stage_wide["ThrottlingRateLimit"] == ota.OTA_API_THROTTLE_RATE
    assert stage_wide["ThrottlingBurstLimit"] == ota.OTA_API_THROTTLE_BURST
    assert not _of_type(tpl, "AWS::ApiGateway::Account"), "the account CloudWatch role is not this stack's"
    # Security review T5.2h cycles 1 and 4: halt, cancel and resume have larger buckets of their own.
    want = {(m, "/" + f"{_OTA_PREFIX}/{r}".replace("/", "~1")) for m, r in ota.OTA_SAFETY_ROUTES}
    assert set(settings) == want, sorted(settings)
    for key, setting in settings.items():
        assert setting["ThrottlingRateLimit"] >= 5 * stage_wide["ThrottlingRateLimit"], key
        assert setting["ThrottlingBurstLimit"] >= 5 * stage_wide["ThrottlingBurstLimit"], key
    # Stage throttling is per method, and every bucket draws on the account's per-Region quota that every CMS API
    # shares: all methods together stay within 10% of its rate and 25% of its burst.
    n_default = len(_methods(tpl)) - len(settings)
    total_rate = n_default * stage_wide["ThrottlingRateLimit"] + sum(v["ThrottlingRateLimit"] for v in settings.values())
    total_burst = n_default * stage_wide["ThrottlingBurstLimit"] + sum(
        v["ThrottlingBurstLimit"] for v in settings.values())
    assert total_rate <= 0.10 * ota.ACCOUNT_API_GATEWAY_RATE == 1_000, total_rate
    assert total_burst <= 0.25 * ota.ACCOUNT_API_GATEWAY_BURST == 1_250, total_burst


def test_safety_routes_are_halt_cancel_resume_and_served(tpl):
    assert {r.rsplit("/", 1)[1] for _, r in ota.OTA_SAFETY_ROUTES} == {"halt", "cancel", "resume"}
    assert {(m, f"{_OTA_PREFIX}/{r}") for m, r in ota.OTA_SAFETY_ROUTES} <= set(_methods(tpl))


# ---------------------------------------------------------------------- invoke grant


def test_one_api_gateway_permission_scoped_to_this_api_stage_and_ota_paths(tpl):
    perms = [v["Properties"] for v in _of_type(tpl, "AWS::Lambda::Permission").values()
             if v["Properties"].get("Principal") == "apigateway.amazonaws.com"]
    assert len(perms) == 1, perms
    perm = perms[0]
    assert perm["Action"] == "lambda:InvokeFunction"
    assert perm["FunctionName"] == {"Fn::GetAtt": [_ota_function_lid(tpl), "Arn"]}
    assert perm["SourceAccount"] == _ACCOUNT
    sep, parts = perm["SourceArn"]["Fn::Join"]
    assert sep == ""
    rendered = "".join(
        p if isinstance(p, str) else
        "aws" if p == {"Ref": "AWS::Partition"} else
        "<OTA-API>" if p == {"Ref": _rest_api_lid(tpl)} else
        f"<UNEXPECTED {json.dumps(p)}>"
        for p in parts)
    assert rendered == f"arn:aws:execute-api:{_REGION}:{_ACCOUNT}:<OTA-API>/{_STAGE}/*/api/v1/ota/*", rendered


def test_no_other_invoke_path_from_api_gateway(tpl):
    fn_lid = _ota_function_lid(tpl)
    for lid, res in _of_type(tpl, "AWS::Lambda::Permission").items():
        if res["Properties"]["FunctionName"] == {"Fn::GetAtt": [fn_lid, "Arn"]}:
            assert lid.startswith("OtaApiGatewayInvoke"), lid


# ---------------------------------------------------------------------- runner client (D31)


def test_exactly_one_client_lists_runner_scope_client_credentials_only(tpl):
    listing = _clients_listing_scope(tpl)
    assert len(listing) == 1, f"clients listing {_SCOPE}: {sorted(listing)}"
    (lid, props), = listing.items()
    assert props["UserPoolId"] == _POOL_ARN.rsplit("/", 1)[1]
    assert props["AllowedOAuthFlows"] == ["client_credentials"]
    assert _client_scopes(tpl, props) == [_SCOPE]
    assert props["GenerateSecret"] is True
    assert props["AllowedOAuthFlowsUserPoolClient"] is True
    assert props["SupportedIdentityProviders"] == ["COGNITO"]
    assert not props.get("CallbackURLs") and not props.get("LogoutURLs")
    user_flows = {"ALLOW_USER_SRP_AUTH", "ALLOW_USER_PASSWORD_AUTH", "ALLOW_ADMIN_USER_PASSWORD_AUTH",
                  "ALLOW_CUSTOM_AUTH", "ALLOW_USER_AUTH"}
    assert "ExplicitAuthFlows" in props, "absent ExplicitAuthFlows means Cognito's defaults (SRP, custom)"
    assert not user_flows & set(props["ExplicitAuthFlows"])
    assert len(_of_type(tpl, "AWS::Cognito::UserPoolClient")) == 1, "OtaStack creates no other app client"


def test_resource_server_declares_runner_scope(tpl):
    servers = list(_of_type(tpl, "AWS::Cognito::UserPoolResourceServer").values())
    assert len(servers) == 1
    props = servers[0]["Properties"]
    assert props["Identifier"] == "ota-api"
    assert [s["ScopeName"] for s in props["Scopes"]] == ["sil.runner"]


def test_lambda_runner_client_id_is_the_runner_client_ref(tpl):
    runner = next(iter(_clients_listing_scope(tpl)))
    fn = tpl["Resources"][_ota_function_lid(tpl)]["Properties"]
    assert fn["Environment"]["Variables"]["OTA_RUNNER_CLIENT_ID"] == {"Ref": runner}


def test_runner_secret_stored_with_no_grants(tpl):
    secrets = [(k, v["Properties"]) for k, v in _of_type(tpl, "AWS::SecretsManager::Secret").items()
               if v["Properties"].get("Name") == ota.runner_secret_name(_STAGE)]
    assert len(secrets) == 1
    lid, props = secrets[0]
    assert "Fn::GetAtt" in json.dumps(props["SecretString"]), "secret must come from the client, not a literal"
    assert not _of_type(tpl, "AWS::SecretsManager::ResourcePolicy")
    # Any statement that could read the secret: by Ref, or by an ARN or wildcard that matches its ARN (security review
    # T5.2h cycle 1 S1: a `...:secret:cms-<stage>-ota-sil-runner-client-*` grant passed the Ref-only check).
    secret_arn = f"arn:aws:secretsmanager:{_REGION}:{_ACCOUNT}:secret:{ota.runner_secret_name(_STAGE)}-AbCdEf"
    for stmt in _policy_statements(tpl):
        if stmt.get("Effect") != "Allow":
            continue
        assert "NotAction" not in stmt and "NotResource" not in stmt, f"Allow with NotAction/NotResource: {stmt}"
        actions = stmt.get("Action", [])
        actions = actions if isinstance(actions, list) else [actions]
        # IAM matches action names case-insensitively.
        if not any(fnmatch.fnmatchcase("secretsmanager:getsecretvalue", a.lower()) for a in actions):
            continue
        resources = stmt.get("Resource", [])
        resources = resources if isinstance(resources, list) else [resources]
        for res in resources:
            assert res != {"Ref": lid}, stmt
            assert not fnmatch.fnmatchcase(secret_arn, _render_pattern(res)), stmt


def _render_pattern(node) -> str:
    """A resource as an fnmatch pattern: partition and literals kept, any other token a wildcard."""
    if isinstance(node, str):
        return node
    if node == {"Ref": "AWS::Partition"}:
        return "aws"
    if node == {"Ref": "AWS::Region"}:
        return _REGION
    if node == {"Ref": "AWS::AccountId"}:
        return _ACCOUNT
    if isinstance(node, dict) and "Fn::Join" in node:
        sep, parts = node["Fn::Join"]
        return sep.join(_render_pattern(p) for p in parts)
    return "*"


def _policy_statements(template: dict) -> list[dict]:
    out = []
    for res in template["Resources"].values():
        props = res.get("Properties", {})
        if res["Type"] in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            out += props["PolicyDocument"]["Statement"]
        elif res["Type"] == "AWS::IAM::Role":
            for pol in props.get("Policies", []):
                out += pol["PolicyDocument"]["Statement"]
    return out


def test_no_ota_ssm_handoff_parameters(tpl):
    names = [v["Properties"].get("Name") for v in _of_type(tpl, "AWS::SSM::Parameter").values()]
    assert not [n for n in names if isinstance(n, str) and n.startswith(f"/cms/{_STAGE}/ota/")]
    ssm_params = [p["Default"] for p in tpl.get("Parameters", {}).values()
                  if p["Type"].startswith("AWS::SSM::Parameter::Value")]
    assert not [p for p in ssm_params if p.endswith(("/ota/api-id", "/ota/runner-client-id"))]


# ---------------------------------------------------------------------- UI stack side


def test_ui_stack_has_no_ota_resource(ui):
    blob = json.dumps(ui)
    assert "ota-api" not in blob, "the ota-api resource server or scope is in the UI stack"
    assert "ota-sil-runner" not in blob
    assert f"/cms/{_STAGE}/ota/" not in blob
    assert ota.api_function_name(_STAGE) not in blob
    assert not [k for k in ui["Resources"] if k.startswith(("OtaApi", "OtaRunner", "OtaSil", "CMSUserPoolOta"))]
    paths = [v["Properties"].get("PathPart") for v in _of_type(ui, "AWS::ApiGateway::Resource").values()]
    assert "ota" not in paths


# ── D34: platform admin self-approval setting ────────────────────────────────


def test_admin_self_approval_on_by_default(tpl):
    fn = tpl["Resources"][_ota_function_lid(tpl)]["Properties"]
    assert fn["Environment"]["Variables"]["OTA_ADMIN_SELF_APPROVAL"] == "true"


def test_admin_self_approval_can_be_turned_off():
    off = _synth_ota(admin_self_approval=False)
    fn = off["Resources"][_ota_function_lid(off)]["Properties"]
    assert fn["Environment"]["Variables"]["OTA_ADMIN_SELF_APPROVAL"] == "false"


@pytest.mark.parametrize("value,expected", [(None, True), (True, True), ("true", True), (False, False),
                                            ("false", False)])
def test_admin_self_approval_context_parsed(value, expected):
    assert ota.parse_admin_self_approval(value) is expected


@pytest.mark.parametrize("value", ["off", "no", "FALSE", "False", "0", "", 0])
def test_admin_self_approval_context_refuses_other_spellings(value):
    with pytest.raises(ValueError):
        ota.parse_admin_self_approval(value)


# ── Security g7a c1 W1: OTA admin group setting ──────────────────────────────


def test_admin_group_defaults_to_platform_admin(tpl):
    fn = tpl["Resources"][_ota_function_lid(tpl)]["Properties"]
    assert fn["Environment"]["Variables"]["OTA_ADMIN_GROUP"] == "platform-admin"


def test_admin_group_reaches_the_lambda():
    other = _synth_ota(admin_group="ota-admin")
    fn = other["Resources"][_ota_function_lid(other)]["Properties"]
    assert fn["Environment"]["Variables"]["OTA_ADMIN_GROUP"] == "ota-admin"


@pytest.mark.parametrize("value,expected", [(None, "platform-admin"), ("", "platform-admin"),
                                            ("ota-admin", "ota-admin"), ("platform-admin", "platform-admin")])
def test_admin_group_context_parsed(value, expected):
    assert ota.parse_admin_group(value) == expected


@pytest.mark.parametrize("value", ["ota-admin,platform-admin", "ota admin", "sw-release-manager",
                                   "ota-campaign-operator", True, "x" * 129, "fleet-operator", "fleet-viewer",
                                   "fleet-guest", "connect-agent", "product-engineer"])
def test_admin_group_context_refuses_bad_values(value):
    with pytest.raises(ValueError):
        ota.parse_admin_group(value)


@pytest.mark.parametrize("ctx,env,file_value,expected", [
    ("ctx-group", {"OTA_ADMIN_GROUP": "env-group"}, "file-group", "ctx-group"),
    (None, {"OTA_ADMIN_GROUP": "env-group"}, "file-group", "env-group"),
    ("", {"OTA_ADMIN_GROUP": ""}, "file-group", "file-group"),
    (None, {}, None, "platform-admin"),
    ("", {}, "", "platform-admin"),
])
def test_admin_group_resolution_order(ctx, env, file_value, expected):
    assert ota.resolve_admin_group(context_value=ctx, environ=env, stage_file_value=file_value) == expected


def test_admin_group_resolution_bad_value_raises_not_falls_through():
    with pytest.raises(ValueError):
        ota.resolve_admin_group(context_value="a,b", environ={}, stage_file_value="ota-admin")


def _app_guard_problems(src: str) -> list[str]:
    """Every way app.py fails to run the OTA admin-group guard, on the resolved group, before the stacks using it.

    Parsed with ast, so formatting doesn't matter (e06284ae8 wrapped the call over three lines and the old text
    match went red, v0.6.1 S9). The guard must be a top-level statement (not under an ``if``, so it always runs),
    pass ``stage_name=DEPLOYMENT_STAGE`` and ``ota_admin_group=_ota_admin_group``, and come before both stacks.
    """
    import ast  # noqa: PLC0415
    tree = ast.parse(src)
    guards = [stmt for stmt in tree.body
              if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
              and isinstance(stmt.value.func, ast.Name)
              and stmt.value.func.id == "_require_ota_admin_group_not_auto_assigned"]
    if len(guards) != 1:
        return [f"expected one top-level guard call, found {len(guards)}"]
    call = guards[0].value
    kw = {k.arg: k.value for k in call.keywords}
    problems = []
    for name, want in (("stage_name", "DEPLOYMENT_STAGE"), ("ota_admin_group", "_ota_admin_group")):
        got = kw.get(name)
        if not (isinstance(got, ast.Name) and got.id == want):
            problems.append(f"guard {name}= is {ast.dump(got) if got is not None else None}, want {want}")
    for target, cls in (("connected_services_ui_stack", "ConnectedServicesUiStack"), ("ota_stack", "OtaStack")):
        lines = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call)
                 and any(isinstance(t, ast.Name) and t.id == target for t in n.targets)
                 and getattr(n.value.func, "attr", getattr(n.value.func, "id", None)) == cls]
        if not lines:
            problems.append(f"no `{target} = {cls}(...)` in app.py")
        elif min(lines) < guards[0].lineno:
            problems.append(f"{target} (line {min(lines)}) is built before the guard (line {guards[0].lineno})")
    return problems


def _app_src() -> str:
    with open(os.path.join(os.path.dirname(__file__), "..", "..", "app.py"), encoding="utf-8") as fh:
        return fh.read()


def test_app_guards_the_admin_group_before_the_stacks():
    """app.py runs the auto-assign guard on the resolved group before any stack that uses it."""
    src = _app_src()
    assert '_stage_env_values(DEPLOYMENT_STAGE, ("OTA_ADMIN_GROUP",)).get("OTA_ADMIN_GROUP")' in src
    assert _app_guard_problems(src) == []
    assert "    admin_group=_ota_admin_group,\n" in src


_GUARD_CALL = "_require_ota_admin_group_not_auto_assigned(\n    stage_name=DEPLOYMENT_STAGE,"


@pytest.mark.parametrize("mutant", ["one_line", "dropped", "under_if", "other_group", "after_stacks"])
def test_app_guard_mutants_are_caught(mutant):
    """S9 mutation check: reformatting passes; dropping, conditioning, re-arguing or moving the guard fails."""
    src = _app_src()
    start = src.index(_GUARD_CALL)
    end = src.index(")\n", src.index("context_enabled=", start)) + 2
    call = src[start:end]
    rest = src[:start] + src[end:]
    if mutant == "one_line":
        one = " ".join(part.strip() for part in call.splitlines()) + "\n"
        assert _app_guard_problems(src[:start] + one + src[end:]) == []
        return
    if mutant == "dropped":
        mutated = rest
    elif mutant == "under_if":
        mutated = src[:start] + "if False:\n" + "".join("    " + ln + "\n" for ln in call.splitlines()) + src[end:]
    elif mutant == "other_group":
        mutated = src[:start] + call.replace("ota_admin_group=_ota_admin_group", 'ota_admin_group="x"') + src[end:]
    else:
        anchor = rest.index("ota_stack = ota_stack_mod.OtaStack(")
        stmt_end = rest.index("\n)\n", anchor) + 3
        mutated = rest[:stmt_end] + call + rest[stmt_end:]
    assert mutated != src
    assert _app_guard_problems(mutated) != []


def test_cms_assignable_groups_match_main_api():
    """Review g7a c4 S1: parse_admin_group's CMS-role list is main_api's allowlist, so they can't drift."""
    import ast  # noqa: PLC0415
    path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "modules", "cms_ui", "source", "handlers",
                        "main_api", "index.py")
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    found = [node.value for node in ast.walk(tree) if isinstance(node, ast.Assign)
             and any(isinstance(t, ast.Name) and t.id == "_cms_assignable_groups" for t in node.targets)]
    assert len(found) == 1
    assert set(ast.literal_eval(found[0].args[0])) == set(ota.CMS_ASSIGNABLE_GROUPS)
    from services.ota import approvals  # noqa: PLC0415
    assert approvals.CMS_ASSIGNABLE_GROUPS == ota.CMS_ASSIGNABLE_GROUPS   # the Lambda's runtime check (S2)
