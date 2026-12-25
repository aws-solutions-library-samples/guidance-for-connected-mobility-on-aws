"""Prompt 302 (issue 2026-12-15-cs-portal-backends-aud-pin): the maker grants on the population routes are
honoured only for an ID token issued to the CS portal's app client (env ``CS_PORTAL_CLIENT_ID``)."""
from __future__ import annotations

import json

import pytest

from services.fleet_intelligence import _auth
from services.fleet_intelligence import maker as _mk

_CS = "cs-portal-test-client"
_CMS = "6fig3o3ndv7a0j29irl0lm4qi5"  # CMSUserPoolClient on staging
_UNROUTED = _mk.PREFIX + "p302-no-such-route"  # passes the gate, then 404 without touching a backend

pytestmark = pytest.mark.no_default_admin_claims


def _handle(claims, method="GET", resource=_UNROUTED):
    ev = {"requestContext": {"authorizer": {"claims": claims}}, "headers": {"Authorization": "Bearer t"}}
    return _mk.handle(ev, method, resource, {}, {}, None)


def _status(resp):
    return resp["statusCode"]


@pytest.mark.parametrize("group", sorted(_auth.MAKER_READ_GROUPS))
def test_maker_read_on_cs_portal_token_passes_the_gate(group):
    assert _status(_handle({"cognito:groups": group, "aud": _CS, "token_use": "id"})) == 404


@pytest.mark.parametrize("group", sorted(_auth.MAKER_READ_GROUPS))
@pytest.mark.parametrize("token", [
    {"aud": _CMS, "token_use": "id"},
    {"aud": _CS, "token_use": "access"},
    {"token_use": "id"},
    {"aud": _CS},
    {"aud": [_CS], "token_use": "id"},
    {},
], ids=["other-client", "access-token", "no-aud", "no-token-use", "aud-list", "none"])
def test_maker_read_refused_off_the_cs_portal_client(group, token):
    assert _status(_handle({"cognito:groups": group, **token})) == 403


@pytest.mark.parametrize("env", ["", None])
def test_maker_read_refused_without_the_client_env(monkeypatch, env):
    if env is None:
        monkeypatch.delenv("CS_PORTAL_CLIENT_ID", raising=False)
    else:
        monkeypatch.setenv("CS_PORTAL_CLIENT_ID", env)
    claims = {"cognito:groups": "connected-services", "aud": _CS, "token_use": "id"}
    assert _status(_handle(claims)) == 403
    # An empty env must not match an empty aud either.
    assert _status(_handle({"cognito:groups": "connected-services", "aud": "", "token_use": "id"})) == 403


def test_maker_write_needs_the_cs_portal_token():
    route = sorted(_mk._WRITE_ROUTES)[0]
    pe_cms = {"cognito:groups": "product-engineer", "aud": _CMS, "token_use": "id"}
    assert _auth.authorize_maker_write(pe_cms) is False
    assert _auth.authorize_maker_write({"cognito:groups": "product-engineer", "aud": _CS, "token_use": "id"}) is True
    assert _status(_handle(pe_cms, method=route[0], resource=route[1])) == 403


def test_refusal_body_is_unchanged():
    body = json.loads(_handle({"cognito:groups": "connected-services", "aud": _CMS, "token_use": "id"})["body"])
    assert body == json.loads(_handle({"cognito:groups": "fleet-operator"})["body"])


def test_fleet_grants_ignore_the_client():
    # The CMS UI signs in through CMSUserPoolClient; fleet scope must not depend on aud.
    claims = {"cognito:groups": "fleet-operator", "custom:fleetIds": "flt-a", "aud": _CMS, "token_use": "id"}
    assert _auth.authorize_fleet_scope(claims, "flt-a")[0] is True
    assert _auth.authorize_fleet_scope({"cognito:groups": "platform-admin", "aud": _CMS}, "flt-z")[0] is True


def test_helper_reads_the_env_at_call_time(monkeypatch):
    monkeypatch.setenv("CS_PORTAL_CLIENT_ID", "later-client")
    assert _auth.is_cs_portal_token({"aud": "later-client", "token_use": "id"}, _auth.cs_portal_client_id())
    assert not _auth.is_cs_portal_token({"aud": "later-client", "token_use": "id"}, "")
    assert not _auth.is_cs_portal_token(None, "later-client")
