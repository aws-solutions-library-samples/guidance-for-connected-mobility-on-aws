"""Synth guards for the CORS origin scoping and coverage-route throttle (P464).

Spec: `issues/2026-11-12-subscriptions-cors-wildcard/`

## What is under test

MUST 1 — `cors_allowed_origin` parameter: validation rejects bad values at synth.
MUST 2 — Origin set: preflight `allow_origins=[origin]`, gateway responses carry
          `Access-Control-Allow-Origin: '<origin>'`, every API Lambda gets
          `CORS_ALLOWED_ORIGIN=<origin>`, availability-listener does NOT.
MUST 3 — Origin unset: no `default_cors_preflight_options`, no CORS headers on
          gateway responses, no `CORS_ALLOWED_ORIGIN` env, warning annotation
          present, no `'*'` origin anywhere in the template.
MUST 4 — `app.py` wiring: `test_app_passes_the_portal_origin` evaluates app.py's own
          `cors_allowed_origin=` argument (context first, then the env var).
MUST 5 — Stage method throttling: `GET /admin/consent/coverage` and
          `GET /admin/products/{productId}/coverage` at rate 2/s, burst 5;
          stage name `prod`; no other routes throttled.

## Mutation coverage (verify by applying one at a time and confirming failure)

M1  `allow_origins=apigateway.Cors.ALL_ORIGINS` back →
        test_no_wildcard_origin_set + test_preflight_uses_configured_origin fail
M2  gateway response `"'*'"` back →
        test_gateway_responses_have_origin_header + test_no_wildcard_origin_set fail
M3  `CORS_ALLOWED_ORIGIN` removed from one API Lambda's env →
        test_all_api_lambdas_have_cors_env fails
M4  unset path falls back to `'*'` origin →
        test_no_wildcard_origin_unset + test_gateway_responses_no_cors_headers fail
M5  validation removed (bad origin accepted) →
        TestOriginValidation::test_invalid_* all fail
M6  throttle entries removed →
        test_coverage_routes_throttled fails
M7  listener receives `CORS_ALLOWED_ORIGIN` →
        test_listener_has_no_cors_env fails

Run from deployment/:
    env -u AWS_PROFILE AWS_ACCESS_KEY_ID=x AWS_SECRET_ACCESS_KEY=x \\
        .venv/bin/python -m pytest \\
        stacks/tests/test_subscriptions_stack_cors.py \\
        stacks/tests/test_subscriptions_stack_simulate_invoke_grant.py \\
        stacks/tests/test_subscriptions_stack_admin_list_grant.py \\
        stacks/tests/test_subscriptions_stack_data_sharing.py \\
        stacks/tests/test_subscriptions_stack_json_logs.py \\
        stacks/tests/test_subscriptions_stack_readiness_scan_grants.py \\
        stacks/tests/test_stream_reader_budget.py -q
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# sys.path setup — mirrors test_subscriptions_stack_simulate_invoke_grant.py
# ---------------------------------------------------------------------------

_HERE = Path(__file__).resolve().parent          # deployment/stacks/tests/
_STACKS = _HERE.parent                           # deployment/stacks/
_DEPLOYMENT = _STACKS.parent                     # deployment/

for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"   # AWS-documentation placeholder — never a real account
_REGION = "us-west-2"
_STACK = f"cms-{_STAGE}-subscriptions"

# Origin used in the "set" fixture — a valid HTTPS origin with no path.
# Uses a generic example domain rather than an internal hostname.
_CORS_ORIGIN = "https://app.example.com"

# ---------------------------------------------------------------------------
# Expectations, written independently of the implementation
# ---------------------------------------------------------------------------

# Every Lambda function wired to the API must carry CORS_ALLOWED_ORIGIN.
# The availability listener (stream consumer) must NOT carry it.
_LISTENER_FN_NAME = f"cms-{_STAGE}-subscriptions-availability-listener"
_API_LAMBDA_NAMES = [
    f"cms-{_STAGE}-subscriptions-crud-create",
    f"cms-{_STAGE}-subscriptions-crud-list",
    f"cms-{_STAGE}-subscriptions-crud-detail",
    f"cms-{_STAGE}-subscriptions-scope-add",
    f"cms-{_STAGE}-subscriptions-scope-remove",
    f"cms-{_STAGE}-subscriptions-records",
    f"cms-{_STAGE}-subscriptions-products",
    f"cms-{_STAGE}-subscriptions-vehicles-available",
    f"cms-{_STAGE}-subscriptions-admin-mark-available",
    f"cms-{_STAGE}-subscriptions-admin-list-subscriptions",
    f"cms-{_STAGE}-subscriptions-admin-provision-subscriber",
    f"cms-{_STAGE}-subscriptions-admin-grants",
    f"cms-{_STAGE}-subscriptions-admin-data-sharing",
    f"cms-{_STAGE}-subscriptions-simulate-list-vehicles",
    f"cms-{_STAGE}-subscriptions-simulate-start",
]

# Throttled routes (rate 2/s, burst 5).
# CloudFormation MethodSettings uses ResourcePath and HttpMethod separately.
# APIGW Stage resource URL-encodes slashes in ResourcePath as ~1.
_THROTTLE_ROUTES = [
    ("/~1admin~1consent~1coverage", "GET"),
    ("/~1admin~1products~1{productId}~1coverage", "GET"),
]

# ---------------------------------------------------------------------------
# Shared helpers (identical to other test modules in this directory)
# ---------------------------------------------------------------------------


def _resources_of_type(template: dict, cfn_type: str) -> dict:
    return {k: v for k, v in template["Resources"].items()
            if v["Type"] == cfn_type}


def _function_env(template: dict, function_name: str) -> dict:
    fns = _resources_of_type(template, "AWS::Lambda::Function")
    for _k, v in fns.items():
        if v["Properties"].get("FunctionName") == function_name:
            return v["Properties"].get("Environment", {}).get("Variables", {})
    raise AssertionError(
        f"No Lambda function named {function_name!r} in template. "
        "If the function was renamed, update _API_LAMBDA_NAMES."
    )


def _gateway_responses(template: dict) -> list[dict]:
    return [
        v["Properties"]
        for v in _resources_of_type(template, "AWS::ApiGateway::GatewayResponse").values()
    ]


def _stage_resource(template: dict) -> dict:
    stages = _resources_of_type(template, "AWS::ApiGateway::Stage")
    assert len(stages) == 1, (
        f"expected exactly one AWS::ApiGateway::Stage, found {len(stages)}"
    )
    return next(iter(stages.values()))["Properties"]


def _options_integration_response_parameters(template: dict) -> list[dict]:
    """Collect ResponseParameters from every OPTIONS method's IntegrationResponse."""
    result: list[dict] = []
    for _k, v in _resources_of_type(template, "AWS::ApiGateway::Method").items():
        props = v["Properties"]
        if props.get("HttpMethod") != "OPTIONS":
            continue
        for ir in props.get("Integration", {}).get("IntegrationResponses", []):
            rp = ir.get("ResponseParameters", {})
            if rp:
                result.append(rp)
    return result


# ---------------------------------------------------------------------------
# Synth fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def _assembly_with_origin():
    """Synth with a valid cors_allowed_origin."""
    from aws_cdk import App, Environment
    from stacks.subscriptions_stack import SubscriptionsStack  # noqa: PLC0415
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App(context={})
    SubscriptionsStack(
        app, _STACK,
        stage=_STAGE,
        cors_allowed_origin=_CORS_ORIGIN,
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    return app.synth()


@pytest.fixture(scope="module")
def template_with_origin(_assembly_with_origin) -> dict:
    raw = _assembly_with_origin.get_stack_by_name(_STACK).template
    return json.loads(json.dumps(raw))


@pytest.fixture(scope="module")
def _assembly_without_origin():
    """Synth without cors_allowed_origin (None / unset)."""
    from aws_cdk import App, Environment
    from stacks.subscriptions_stack import SubscriptionsStack  # noqa: PLC0415
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App(context={})
    SubscriptionsStack(
        app, _STACK,
        stage=_STAGE,
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    return app.synth()


@pytest.fixture(scope="module")
def template_without_origin(_assembly_without_origin) -> dict:
    raw = _assembly_without_origin.get_stack_by_name(_STACK).template
    return json.loads(json.dumps(raw))


# ---------------------------------------------------------------------------
# MUST 1 — Validation
# ---------------------------------------------------------------------------


class TestOriginValidation:
    """MUST 1: `cors_allowed_origin` accepts valid HTTPS origins and rejects
    anything else with a ValueError at synth time."""

    def _stack(self, origin):
        """Instantiate a stack (no synth — just the constructor); returns the
        stack. Raises ValueError for invalid origins before any bundling."""
        from aws_cdk import App, Environment
        from stacks.subscriptions_stack import SubscriptionsStack  # noqa: PLC0415
        os.environ["DEPLOYMENT_STAGE"] = _STAGE
        app = App(context={})
        return SubscriptionsStack(
            app, _STACK,
            stage=_STAGE,
            cors_allowed_origin=origin,
            env=Environment(account=_ACCOUNT, region=_REGION),
        )

    # ── Valid inputs must not raise ───────────────────────────────────────

    def test_valid_https_bare_domain(self):
        self._stack("https://example.com")

    def test_valid_https_with_port(self):
        self._stack("https://example.com:3000")

    def test_valid_https_subdomain(self):
        self._stack("https://app.example-org.com")

    def test_valid_https_hyphenated_domain(self):
        self._stack("https://my-app.example-org.com")

    def test_none_is_accepted_as_unset(self):
        self._stack(None)

    def test_empty_string_is_accepted_as_unset(self):
        self._stack("")

    # ── Invalid inputs must raise ValueError ─────────────────────────────

    def test_invalid_http_scheme_raises(self):
        """MUTATION M5: remove the validation block → this passes instead of
        raising ValueError."""
        with pytest.raises(ValueError, match="cors_allowed_origin"):
            self._stack("http://example.com")

    def test_invalid_wildcard_raises(self):
        """MUTATION M5: validation removed → this passes; template gets '*' origin."""
        with pytest.raises(ValueError, match="cors_allowed_origin"):
            self._stack("*")

    def test_invalid_path_appended_raises(self):
        with pytest.raises(ValueError, match="cors_allowed_origin"):
            self._stack("https://example.com/path")

    def test_invalid_query_string_raises(self):
        with pytest.raises(ValueError, match="cors_allowed_origin"):
            self._stack("https://example.com?foo=bar")

    def test_invalid_no_scheme_raises(self):
        with pytest.raises(ValueError, match="cors_allowed_origin"):
            self._stack("example.com")

    def test_invalid_ftp_scheme_raises(self):
        with pytest.raises(ValueError, match="cors_allowed_origin"):
            self._stack("ftp://example.com")

    def test_invalid_trailing_newline_raises(self):
        """`re.match` with `$` accepts a trailing newline; the check must be a full match,
        or the header value would carry a line break (architect review, prompt 464)."""
        with pytest.raises(ValueError, match="cors_allowed_origin"):
            self._stack("https://example.com\n")


# ---------------------------------------------------------------------------
# Anti-vacuity — both synths must be plausible
# ---------------------------------------------------------------------------


class TestPremises:
    def test_template_with_origin_has_resources(self, template_with_origin):
        assert len(template_with_origin.get("Resources", {})) > 20

    def test_template_without_origin_has_resources(self, template_without_origin):
        assert len(template_without_origin.get("Resources", {})) > 20

    def test_all_api_lambda_names_resolve(self, template_with_origin):
        for name in _API_LAMBDA_NAMES:
            _function_env(template_with_origin, name)   # raises AssertionError if missing

    def test_listener_name_resolves(self, template_with_origin):
        _function_env(template_with_origin, _LISTENER_FN_NAME)


# ---------------------------------------------------------------------------
# MUST 2 — Origin set
# ---------------------------------------------------------------------------


class TestOriginSet:
    """When cors_allowed_origin is provided, the API is correctly scoped."""

    # ── Gateway responses ─────────────────────────────────────────────────

    def test_gateway_responses_have_origin_header(self, template_with_origin):
        """MUTATION M2: change the response header value back to "'*'" →
        this fails because the expected value is the configured origin."""
        gw_responses = _gateway_responses(template_with_origin)
        assert len(gw_responses) >= 2, (
            "expected at least two GatewayResponse resources (4XX, 5XX)"
        )
        for props in gw_responses:
            rp = props.get("ResponseParameters", {})
            origin_key = "gatewayresponse.header.Access-Control-Allow-Origin"
            assert origin_key in rp, (
                f"GatewayResponse {props} is missing {origin_key!r}"
            )
            assert rp[origin_key] == f"'{_CORS_ORIGIN}'", (
                f"expected \"'{_CORS_ORIGIN}'\", got {rp[origin_key]!r}"
            )

    def test_gateway_responses_no_wildcard(self, template_with_origin):
        """MUTATION M2: a gateway response with '*' origin back → this fails."""
        for props in _gateway_responses(template_with_origin):
            rp = props.get("ResponseParameters", {})
            for k, v in rp.items():
                if "allow-origin" in k.lower():
                    assert v != "'*'", (
                        f"GatewayResponse {k!r} carries wildcard origin"
                    )

    # ── Preflight (OPTIONS methods) ───────────────────────────────────────

    def test_preflight_uses_configured_origin(self, template_with_origin):
        """MUTATION M1: allow_origins=Cors.ALL_ORIGINS back → integration
        response parameter carries \"'*'\" instead of the configured origin."""
        origin_params = _options_integration_response_parameters(template_with_origin)
        assert origin_params, (
            "no OPTIONS methods with integration response parameters found — "
            "default_cors_preflight_options may not be set when origin is provided"
        )
        origin_key = "method.response.header.Access-Control-Allow-Origin"
        for rp in origin_params:
            # Every OPTIONS response names the origin (review cycle 1 S4: a response
            # lacking the key used to be skipped).
            assert rp.get(origin_key) == f"'{_CORS_ORIGIN}'", rp
            assert rp.get("method.response.header.Vary") == "'Origin'", rp

    def test_preflight_allows_the_headers_the_portal_sends(self, template_with_origin):
        """The portal sends Authorization (every call) and Content-Type (POSTs); a preflight
        without either refuses every portal call (review cycle 1 S2)."""
        key = "method.response.header.Access-Control-Allow-Headers"
        params = _options_integration_response_parameters(template_with_origin)
        assert params
        for rp in params:
            allowed = {h.strip().lower() for h in rp.get(key, "").strip("'").split(",")}
            assert {"authorization", "content-type"} <= allowed, rp

    def test_no_wildcard_anywhere_in_either_template(self, template_with_origin, template_without_origin):
        """Not only the CORS spots this file inspects: no quoted '*' anywhere (review cycle 1 S3)."""
        for t in (template_with_origin, template_without_origin):
            assert "'*'" not in json.dumps(t)

    def test_no_wildcard_origin_set(self, template_with_origin):
        """MUTATION M1 / M2: any wildcard origin in a CORS header → fails.
        Checks both gateway responses and OPTIONS integration parameters."""
        # Gateway responses
        for props in _gateway_responses(template_with_origin):
            for k, v in props.get("ResponseParameters", {}).items():
                if "allow-origin" in k.lower():
                    assert v != "'*'", f"GatewayResponse {k!r} carries '*'"
        # OPTIONS integration responses
        for rp in _options_integration_response_parameters(template_with_origin):
            for k, v in rp.items():
                if "allow-origin" in k.lower():
                    assert v != "'*'", f"OPTIONS {k!r} carries '*'"

    # ── Lambda env — API Lambdas must carry CORS_ALLOWED_ORIGIN ──────────

    def test_all_api_lambdas_have_cors_env(self, template_with_origin):
        """MUTATION M3: remove CORS_ALLOWED_ORIGIN from one Lambda →
        this fails for that Lambda."""
        for name in _API_LAMBDA_NAMES:
            env = _function_env(template_with_origin, name)
            assert "CORS_ALLOWED_ORIGIN" in env, (
                f"Lambda {name!r} is missing CORS_ALLOWED_ORIGIN. "
                f"Keys present: {sorted(env)}"
            )
            assert env["CORS_ALLOWED_ORIGIN"] == _CORS_ORIGIN, (
                f"Lambda {name!r} has CORS_ALLOWED_ORIGIN={env['CORS_ALLOWED_ORIGIN']!r}; "
                f"expected {_CORS_ORIGIN!r}"
            )

    def test_listener_has_no_cors_env(self, template_with_origin):
        """MUTATION M7: add CORS_ALLOWED_ORIGIN to the listener → this fails.
        The availability listener is a DynamoDB stream consumer, not an API
        route — it must NOT receive browser-facing configuration."""
        env = _function_env(template_with_origin, _LISTENER_FN_NAME)
        assert "CORS_ALLOWED_ORIGIN" not in env, (
            f"availability listener carries CORS_ALLOWED_ORIGIN; "
            f"it is not reachable from a browser. Keys: {sorted(env)}"
        )

    def test_api_lambda_list_is_every_function_but_the_listener(self, template_with_origin):
        """The list above must name every function in the stack except the listener, so a
        Lambda added later can't skip the env check by being left off it (prompt 464)."""
        names = {
            r["Properties"].get("FunctionName")
            for r in template_with_origin["Resources"].values()
            if r["Type"] == "AWS::Lambda::Function"
            and isinstance(r["Properties"].get("FunctionName"), str)
            and r["Properties"]["FunctionName"].startswith(f"cms-{_STAGE}-subscriptions-")
        }
        assert names - {_LISTENER_FN_NAME} == set(_API_LAMBDA_NAMES)
        assert _LISTENER_FN_NAME in names

# ---------------------------------------------------------------------------
# MUST 3 — Origin unset
# ---------------------------------------------------------------------------


class TestOriginUnset:
    """When cors_allowed_origin is not set, no CORS config appears in the
    template and a warning annotation is raised."""

    # ── No preflight (OPTIONS methods from default_cors_preflight_options) ─

    def test_no_preflight_options_method_carries_cors_origin(self, template_without_origin):
        """When origin is unset, default_cors_preflight_options must NOT be
        passed to RestApi, so no OPTIONS method integration response should
        carry an Access-Control-Allow-Origin header value."""
        for rp in _options_integration_response_parameters(template_without_origin):
            origin_key = "method.response.header.Access-Control-Allow-Origin"
            assert origin_key not in rp, (
                f"OPTIONS method has Access-Control-Allow-Origin={rp[origin_key]!r} "
                "even though cors_allowed_origin is unset"
            )

    # ── Gateway responses carry no CORS headers ──────────────────────────

    def test_gateway_responses_no_cors_headers(self, template_without_origin):
        """MUTATION M4: unset falls back to '*' origin → this fails because
        Access-Control-Allow-Origin would appear in the response parameters."""
        for props in _gateway_responses(template_without_origin):
            for k in props.get("ResponseParameters", {}):
                assert "access-control" not in k.lower(), (
                    f"GatewayResponse carries CORS header {k!r} "
                    "even though cors_allowed_origin is unset"
                )

    # ── No Lambda carries CORS_ALLOWED_ORIGIN ────────────────────────────

    def test_no_lambda_has_cors_env(self, template_without_origin):
        """When origin is unset, no Lambda should receive CORS_ALLOWED_ORIGIN."""
        fns = _resources_of_type(template_without_origin, "AWS::Lambda::Function")
        for _logical_id, v in fns.items():
            env_vars = v["Properties"].get("Environment", {}).get("Variables", {})
            fn_name = v["Properties"].get("FunctionName", _logical_id)
            assert "CORS_ALLOWED_ORIGIN" not in env_vars, (
                f"Lambda {fn_name!r} has CORS_ALLOWED_ORIGIN "
                "even though cors_allowed_origin is unset"
            )

    # ── No wildcard origin anywhere ───────────────────────────────────────

    def test_no_wildcard_origin_unset(self, template_without_origin):
        """MUTATION M4: unset falls back to '*' in any CORS header → fails.
        Checks both gateway response parameters and OPTIONS integration parameters."""
        for props in _gateway_responses(template_without_origin):
            for k, v in props.get("ResponseParameters", {}).items():
                if "allow-origin" in k.lower():
                    assert v != "'*'", (
                        f"GatewayResponse {k!r} carries wildcard origin "
                        "even though cors_allowed_origin is unset"
                    )
        for rp in _options_integration_response_parameters(template_without_origin):
            for k, v in rp.items():
                if "allow-origin" in k.lower():
                    assert v != "'*'", (
                        f"OPTIONS {k!r} carries wildcard origin "
                        "even though cors_allowed_origin is unset"
                    )

    # ── Warning annotation ────────────────────────────────────────────────

    def test_warning_annotation_present(self, _assembly_without_origin):
        """When cors_allowed_origin is not set, a CDK Warning annotation must
        be emitted so the deployer knows browsers cannot call the API."""
        messages = _assembly_without_origin.get_stack_by_name(_STACK).messages
        warning_texts = [
            m.entry.data for m in messages
            if str(m.level).lower() in ("warning", "synthesiswarninglevel.warning",
                                         "warn")
            or "warning" in str(m.level).lower()
        ]
        assert any("browsers cannot call" in t for t in warning_texts), (
            f"No 'browsers cannot call' warning annotation found. "
            f"Messages: {[m.entry.data for m in messages]}"
        )

    def test_no_warning_when_origin_set(self, _assembly_with_origin):
        """When a valid origin is configured the warning must NOT fire."""
        messages = _assembly_with_origin.get_stack_by_name(_STACK).messages
        cors_warnings = [
            m.entry.data for m in messages
            if "browsers cannot call" in m.entry.data
        ]
        assert cors_warnings == [], (
            f"Unexpected CORS warning when origin is set: {cors_warnings}"
        )


# ---------------------------------------------------------------------------
# MUST 5 — Stage throttle
# ---------------------------------------------------------------------------


class TestThrottle:
    """The two coverage routes must be throttled; stage name must stay 'prod';
    no other routes must have throttle settings."""

    def test_stage_name_is_prod(self, template_with_origin):
        """Stage name must remain 'prod' (CDK default) when deploy_options is
        supplied with throttle settings."""
        stage = _stage_resource(template_with_origin)
        assert stage.get("StageName") == "prod", (
            f"Stage name is {stage.get('StageName')!r}; expected 'prod'"
        )

    def test_coverage_routes_throttled(self, template_with_origin):
        """MUTATION M6: remove MethodDeploymentOptions → this fails."""
        stage = _stage_resource(template_with_origin)
        settings = stage.get("MethodSettings", [])
        assert settings, "MethodSettings is empty — throttle entries are missing"
        throttled = {
            (s["ResourcePath"], s["HttpMethod"]): s
            for s in settings
        }
        for path, method in _THROTTLE_ROUTES:
            key = (path, method)
            assert key in throttled, (
                f"Throttle entry missing for {method} {path}. "
                f"Present: {sorted(throttled)}"
            )
            entry = throttled[key]
            assert entry.get("ThrottlingRateLimit") == 2, (
                f"{method} {path}: ThrottlingRateLimit={entry.get('ThrottlingRateLimit')!r}; expected 2"
            )
            assert entry.get("ThrottlingBurstLimit") == 5, (
                f"{method} {path}: ThrottlingBurstLimit={entry.get('ThrottlingBurstLimit')!r}; expected 5"
            )

    def test_only_coverage_routes_throttled(self, template_with_origin):
        """No route OTHER than the two coverage routes should have throttle
        settings — the base stage behaviour for all other routes is unchanged."""
        stage = _stage_resource(template_with_origin)
        settings = stage.get("MethodSettings", [])
        expected_paths = {path for path, _ in _THROTTLE_ROUTES}
        assert {(e["ResourcePath"], e["HttpMethod"]) for e in settings} == set(_THROTTLE_ROUTES)
        for entry in settings:
            assert entry["ResourcePath"] in expected_paths, (
                f"Unexpected throttle entry: {entry['HttpMethod']} {entry['ResourcePath']}. "
                "Only the two coverage routes should be throttled."
            )

    def test_throttle_present_without_cors_origin(self, template_without_origin):
        """Throttle is independent of CORS — it must also be present when
        cors_allowed_origin is unset."""
        stage = _stage_resource(template_without_origin)
        settings = stage.get("MethodSettings", [])
        throttled = {(s["ResourcePath"], s["HttpMethod"]) for s in settings}
        for path, method in _THROTTLE_ROUTES:
            assert (path, method) in throttled, (
                f"Throttle missing for {method} {path} when origin is unset"
            )


# ---------------------------------------------------------------------------
# app.py wiring (review cycle 1 W2) and one origin rule (S7)
# ---------------------------------------------------------------------------


def _app_origin_expression():
    import ast

    tree = ast.parse((_DEPLOYMENT / "app.py").read_text())
    calls = [n for n in ast.walk(tree)
             if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "SubscriptionsStack"]
    assert len(calls) == 1, "app.py must build SubscriptionsStack exactly once"
    kw = {k.arg: k.value for k in calls[0].keywords}
    assert "cors_allowed_origin" in kw, "app.py does not pass the portal origin to the stack"
    return compile(ast.Expression(kw["cors_allowed_origin"]), "app.py", "eval")


class _FakeNode:
    def __init__(self, ctx):
        self._ctx = ctx

    def try_get_context(self, key):
        return self._ctx.get(key)


class _FakeApp:
    def __init__(self, ctx):
        self.node = _FakeNode(ctx)


class _FakeOs:
    def __init__(self, env):
        self.environ = env


@pytest.mark.parametrize("ctx,env,expected", [
    ({"connectedServicesUiCallbackOrigin": "https://ctx.example.com"},
     {"CONNECTED_SERVICES_UI_CALLBACK_ORIGIN": "https://env.example.com"}, "https://ctx.example.com"),
    ({}, {"CONNECTED_SERVICES_UI_CALLBACK_ORIGIN": "https://env.example.com"}, "https://env.example.com"),
    ({}, {}, ""),
])
def test_app_passes_the_portal_origin(ctx, env, expected):
    """Evaluates app.py's own argument: context first, then the env var both deploy paths
    source from config/<stage>.env. Deleting the argument left every other test green."""
    code = _app_origin_expression()
    assert eval(code, {"app": _FakeApp(ctx), "os": _FakeOs(env)}) == expected  # noqa: S307


def test_stack_and_handlers_share_one_origin_rule():
    """The stack and the handlers use the same origin pattern (S7). The stack is slightly stricter:
    the handlers strip whitespace before matching, the stack does not."""
    import importlib.util

    from stacks import subscriptions_stack

    path = _DEPLOYMENT.parent / "services/connectors/subscriptions/_lib/cors.py"
    spec = importlib.util.spec_from_file_location("p464_subscriptions_cors", path)
    cors = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cors)
    assert subscriptions_stack._CORS_ORIGIN_RE.pattern == cors._ORIGIN_RE.pattern

