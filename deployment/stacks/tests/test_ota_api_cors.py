# SPDX-License-Identifier: Apache-2.0
"""OTA REST API with the CS portal origin set (SDV OTA v1a T7.2-T7.5, D19, D32 "CORS ... when they are built").

* every handler route is still a method with the authorizer; the only additions are unauthenticated ``MOCK``
  ``OPTIONS`` methods, one per non-``/sil/`` leaf, answering exactly the portal origin;
* each OPTIONS method has its own small throttle bucket, and all methods together stay inside the account-quota
  shares the T5.2h throttle test pins;
* ``DEFAULT_4XX`` / ``DEFAULT_5XX`` gateway responses carry the origin; the Lambda gets it as
  ``OTA_CORS_ALLOWED_ORIGIN``;
* the invoke permission is unchanged; a wildcard, path or non-https origin is refused at synth;
* the list Scan attribute lists equal ``services/ota/listing.py``'s.

Run (from ``deployment/``)::

    AWS_MAX_ATTEMPTS=1 .venv/bin/python -m pytest stacks/tests/test_ota_api_cors.py -v
"""
from __future__ import annotations

import json

import pytest

import test_ota_routes_runner as base  # noqa: E402  (also puts deployment/ and the repo on sys.path)
from stacks import ota_stack as ota  # noqa: E402

_ORIGIN = "https://portal.example.invalid"


@pytest.fixture(scope="module")
def cors_tpl() -> dict:
    return base._synth_ota(user_pool_arn=base._POOL_ARN, cors_allowed_origin=_ORIGIN)


def _split(tpl):
    methods = base._methods(tpl)
    options = {k: v for k, v in methods.items() if k[0] == "OPTIONS"}
    return {k: v for k, v in methods.items() if k[0] != "OPTIONS"}, options


def test_handler_routes_unchanged_and_options_only_on_portal_leaves(cors_tpl):
    real, options = _split(cors_tpl)
    assert set(real) == base._expected_routes()
    want = {("OPTIONS", f"{base._OTA_PREFIX}/{p}") for p in ota.preflight_paths()}
    assert set(options) == want
    assert not [k for k in options if "/sil/" in k[1]]
    assert {p for _, p in base._expected_routes() if "/sil/" not in p} == {p for _, p in options}


def test_options_methods_are_mock_unauthenticated_and_name_the_origin_only(cors_tpl):
    _, options = _split(cors_tpl)
    for key, props in options.items():
        assert props["AuthorizationType"] == "NONE", key
        assert props["Integration"]["Type"] == "MOCK", key
        (resp,) = props["Integration"]["IntegrationResponses"]
        params = resp["ResponseParameters"]
        assert params["method.response.header.Access-Control-Allow-Origin"] == f"'{_ORIGIN}'", key
        path = key[1].removeprefix(base._OTA_PREFIX + "/")
        allowed = params["method.response.header.Access-Control-Allow-Methods"].strip("'").split(",")
        assert sorted(allowed) == ota.preflight_methods(path), key
        assert params["method.response.header.Access-Control-Allow-Headers"] == "'Authorization,Content-Type'"
        assert params["method.response.header.Access-Control-Max-Age"] == f"'{ota.OTA_PREFLIGHT_MAX_AGE_S}'"
        assert "*" not in json.dumps(params), key


def test_real_methods_keep_the_authorizer(cors_tpl):
    auth_id = next(iter(base._of_type(cors_tpl, "AWS::ApiGateway::Authorizer")))
    real, _ = _split(cors_tpl)
    for key, props in real.items():
        assert props["AuthorizationType"] == "COGNITO_USER_POOLS" and props["AuthorizerId"] == {"Ref": auth_id}, key
        assert props["Integration"]["Type"] == "AWS_PROXY", key


def test_preflight_buckets_and_totals_stay_inside_the_quota_shares(cors_tpl):
    (stage,) = base._of_type(cors_tpl, "AWS::ApiGateway::Stage").values()
    settings = {(m["HttpMethod"], m["ResourcePath"]): m for m in stage["Properties"]["MethodSettings"]}
    stage_wide = settings.pop(("*", "/*"))
    real, options = _split(cors_tpl)
    for _, path in options:
        s = settings[("OPTIONS", "/" + path.replace("/", "~1"))]
        assert s["ThrottlingRateLimit"] == ota.OTA_PREFLIGHT_THROTTLE_RATE <= stage_wide["ThrottlingRateLimit"]
        assert s["ThrottlingBurstLimit"] == ota.OTA_PREFLIGHT_THROTTLE_BURST <= stage_wide["ThrottlingBurstLimit"]
        assert s.get("DataTraceEnabled") is False and "LoggingLevel" not in s
    n_default = len(base._methods(cors_tpl)) - len(settings)
    total_rate = n_default * stage_wide["ThrottlingRateLimit"] + sum(v["ThrottlingRateLimit"] for v in settings.values())
    total_burst = n_default * stage_wide["ThrottlingBurstLimit"] + sum(v["ThrottlingBurstLimit"] for v in settings.values())
    assert total_rate <= 0.10 * ota.ACCOUNT_API_GATEWAY_RATE, total_rate
    assert total_burst <= 0.25 * ota.ACCOUNT_API_GATEWAY_BURST, total_burst
    assert n_default == len(real) - len(ota.OTA_SAFETY_ROUTES)   # every OPTIONS has its own bucket


def test_gateway_responses_carry_the_origin(cors_tpl):
    responses = {v["Properties"]["ResponseType"]: v["Properties"]
                 for v in base._of_type(cors_tpl, "AWS::ApiGateway::GatewayResponse").values()}
    assert set(responses) == {"DEFAULT_4XX", "DEFAULT_5XX"}
    for props in responses.values():
        assert props["ResponseParameters"]["gatewayresponse.header.Access-Control-Allow-Origin"] == f"'{_ORIGIN}'"


def test_lambda_gets_the_origin(cors_tpl, tpl):
    def env(t):
        (fn,) = [v for v in base._of_type(t, "AWS::Lambda::Function").values()
                 if v["Properties"].get("FunctionName") == ota.api_function_name(base._STAGE)]
        return fn["Properties"]["Environment"]["Variables"]
    assert env(cors_tpl)["OTA_CORS_ALLOWED_ORIGIN"] == _ORIGIN
    assert "OTA_CORS_ALLOWED_ORIGIN" not in env(tpl)


def test_without_origin_no_options_and_no_gateway_responses(tpl):
    assert not [k for k in base._methods(tpl) if k[0] == "OPTIONS"]
    assert not base._of_type(tpl, "AWS::ApiGateway::GatewayResponse")


def test_invoke_permission_identical_with_and_without_origin(cors_tpl, tpl):
    def perms(t):
        return [v["Properties"] for v in base._of_type(t, "AWS::Lambda::Permission").values()
                if v["Properties"].get("Principal") == "apigateway.amazonaws.com"]
    assert perms(cors_tpl) == perms(tpl) and len(perms(tpl)) == 1


@pytest.mark.parametrize("bad", ["*", "https://*.example.invalid", "http://portal.example.invalid",
                                 "https://portal.example.invalid/", "https://portal.example.invalid/x/",
                                 "https://a.example.invalid,https://b.example.invalid", "https://a' b"])
def test_bad_origin_refused_at_synth(bad):
    with pytest.raises(ValueError, match="cors_allowed_origin"):
        base._synth_ota(user_pool_arn=base._POOL_ARN, cors_allowed_origin=bad)


def test_list_scan_attributes_match_the_handler():
    from services.ota import listing  # noqa: PLC0415
    assert ota.LIST_CATALOG_ATTRIBUTES == listing.CATALOG_LIST_ATTRIBUTES
    assert ota.LIST_BUNDLE_ATTRIBUTES == listing.BUNDLE_LIST_ATTRIBUTES
    assert ota.LIST_CAMPAIGN_ATTRIBUTES == listing.CAMPAIGN_LIST_ATTRIBUTES
    for name in ("signedReleases", "signLog", "authorizations", "headerBytes", "header", "manifestBytes"):
        assert name not in ota.LIST_CATALOG_ATTRIBUTES + ota.LIST_BUNDLE_ATTRIBUTES + ota.LIST_CAMPAIGN_ATTRIBUTES


tpl = base.tpl
