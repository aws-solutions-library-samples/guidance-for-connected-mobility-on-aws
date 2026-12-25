"""Prompt 302 (issue 2026-12-15-cs-portal-backends-aud-pin): the Command Center's maker (population) scope is
honoured only for an ID token issued to the CS portal's app client; other tokens fall through to the fleet rules."""
from __future__ import annotations

import pytest

import _auth
import scoping
from conftest import CS_TEST_CLIENT

_CMS = "6fig3o3ndv7a0j29irl0lm4qi5"
_OFF = [
    {"aud": _CMS, "token_use": "id"},
    {"aud": CS_TEST_CLIENT, "token_use": "access"},
    {"token_use": "id"},
    {"aud": CS_TEST_CLIENT},
    {},
]
_OFF_IDS = ["other-client", "access-token", "no-aud", "no-token-use", "none"]


def _c(groups, token, fleets=None):
    c = {"cognito:groups": groups, **token}
    if fleets is not None:
        c["custom:fleetIds"] = fleets
    return c


@pytest.mark.parametrize("group", sorted(_auth.MAKER_READ_GROUPS))
@pytest.mark.parametrize("token", _OFF, ids=_OFF_IDS)
def test_maker_off_the_cs_portal_client_is_refused(group, token):
    assert scoping.caller_scopes(_c(group, token)) == (None, False)


@pytest.mark.parametrize("token", _OFF, ids=_OFF_IDS)
def test_maker_off_the_client_falls_through_to_its_fleet_group(token):
    assert scoping.caller_scopes(_c("product-engineer,fleet-viewer", token)) == (["all"], False)
    assert scoping.caller_scopes(_c("connected-services,fleet-operator", token, "f2,f1")) == (["f1", "f2"], False)


@pytest.mark.parametrize("env", ["", None])
def test_maker_refused_without_the_client_env(monkeypatch, env):
    if env is None:
        monkeypatch.delenv("CS_PORTAL_CLIENT_ID", raising=False)
    else:
        monkeypatch.setenv("CS_PORTAL_CLIENT_ID", env)
    assert scoping.caller_scopes(_c("connected-services", {"aud": CS_TEST_CLIENT, "token_use": "id"})) == (None, False)
    assert scoping.caller_scopes(_c("connected-services", {"aud": "", "token_use": "id"})) == (None, False)


@pytest.mark.parametrize("group", sorted(_auth.MAKER_READ_GROUPS))
def test_maker_on_the_cs_portal_token_reads_the_population(group):
    assert scoping.caller_scopes(_c(group, {"aud": CS_TEST_CLIENT, "token_use": "id"})) == (["all"], True)


def test_route_403_for_a_maker_on_another_client():
    import api
    ev = {"httpMethod": "GET", "path": "/api/v1/command-center",
          "requestContext": {"authorizer": {"claims": _c("connected-services", {"aud": _CMS, "token_use": "id"})}}}
    assert api.handler(ev, None)["statusCode"] == 403
