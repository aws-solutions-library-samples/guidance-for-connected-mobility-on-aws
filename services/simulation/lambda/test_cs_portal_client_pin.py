"""Simulation API: connected-services grants need a CS-portal ID token (prompt 302,
issues/2026-12-15-cs-portal-backends-aud-pin). ``_extract_caller`` sets ``is_cs_portal`` from env
``CS_PORTAL_CLIENT_ID``; the ``allow_connected_services`` paths of ``_authorize_authenticated`` and
``_authorize_per_vin`` honour the group only when it is True. Other grants keep working with any client.
"""
from __future__ import annotations

import pytest

import test_cert_delivery as tcd

sl = tcd.sl
PORTAL, CMS = "portal-client-id", "cms-ui-client-id"
ALLOWED = next(iter(sl.CS_ALLOWED_FLEET_IDS))


def _caller(groups, aud=PORTAL, token_use="id", fleet_ids=None):
    claims = {"email": "x@example.com", "cognito:groups": groups, "aud": aud, "token_use": token_use}
    if fleet_ids is not None:
        claims["custom:fleetIds"] = fleet_ids
    return sl._extract_caller({"requestContext": {"authorizer": {"claims": claims}}})


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CS_PORTAL_CLIENT_ID", PORTAL)
    monkeypatch.setattr(sl, "resolve_vins_to_fleets", lambda ids: {v: ALLOWED for v in ids})


def test_is_cs_portal_only_for_portal_id_token(monkeypatch):
    assert _caller("connected-services")["is_cs_portal"] is True
    assert _caller("connected-services", aud=CMS)["is_cs_portal"] is False
    assert _caller("connected-services", token_use="access")["is_cs_portal"] is False
    # Review p302 c1 W2: aud must be the string itself, not a list holding it.
    assert _caller("connected-services", aud=[PORTAL])["is_cs_portal"] is False
    assert _caller("connected-services", aud="")["is_cs_portal"] is False
    monkeypatch.setenv("CS_PORTAL_CLIENT_ID", "")
    assert _caller("connected-services")["is_cs_portal"] is False
    monkeypatch.delenv("CS_PORTAL_CLIENT_ID")
    assert _caller("connected-services")["is_cs_portal"] is False


def test_authenticated_cs_path():
    assert sl._authorize_authenticated(_caller("connected-services"), allow_connected_services=True) is None
    for c in (_caller("connected-services", aud=CMS), _caller("connected-services", token_use="access")):
        resp = sl._authorize_authenticated(c, allow_connected_services=True)
        assert resp["statusCode"] == 403 and '"WRONG_CLIENT"' in resp["body"], resp


def test_authenticated_env_unset(monkeypatch):
    monkeypatch.delenv("CS_PORTAL_CLIENT_ID")
    resp = sl._authorize_authenticated(_caller("connected-services"), allow_connected_services=True)
    assert resp["statusCode"] == 403


def test_per_vin_cs_path():
    assert sl._authorize_per_vin(_caller("connected-services"), ["veh-1"], write_route=True,
                                 allow_connected_services=True) is None
    for c in (_caller("connected-services", aud=CMS), _caller("connected-services", token_use="access")):
        resp = sl._authorize_per_vin(c, ["veh-1"], write_route=True, allow_connected_services=True)
        assert resp["statusCode"] == 403 and '"WRONG_CLIENT"' in resp["body"], resp


def test_per_vin_env_unset(monkeypatch):
    monkeypatch.setenv("CS_PORTAL_CLIENT_ID", "")
    resp = sl._authorize_per_vin(_caller("connected-services"), ["veh-1"], write_route=True,
                                 allow_connected_services=True)
    assert resp["statusCode"] == 403


def test_non_cs_grants_unchanged_on_cms_client():
    admin = _caller("platform-admin", aud=CMS)
    assert sl._authorize_authenticated(admin, allow_connected_services=True) is None
    assert sl._authorize_per_vin(admin, ["veh-1"], write_route=True, allow_connected_services=True) is None
    op = _caller("fleet-operator", aud=CMS, fleet_ids=ALLOWED)
    assert sl._authorize_authenticated(op, allow_connected_services=True) is None
    assert sl._authorize_per_vin(op, ["veh-1"], write_route=True, allow_connected_services=True) is None


def test_agent_status_route_refuses_cs_on_cms_client(monkeypatch):
    called = []
    monkeypatch.setattr(sl, "_agent_status", lambda restrict_to_fleets=None: called.append(1) or {"statusCode": 200})
    ev = {"httpMethod": "GET", "path": "/api/simulation/agent/status", "requestContext": {"authorizer": {"claims": {
        "email": "x@example.com", "cognito:groups": "connected-services", "aud": CMS, "token_use": "id"}}}}
    resp = sl._handle(ev)
    assert resp["statusCode"] == 403 and not called, resp
