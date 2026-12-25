# SPDX-License-Identifier: Apache-2.0
"""OTA user routes accept only the CS portal app client's ID tokens (security g7a c3 S1, prompt 255 item 1).

The CMS pool has more than one app client (the CMS/CS portal client and the SiL runner). A user token from any other
client, now or added later, must get 403 ``WRONG_CLIENT`` on every user route, reads included, before any table or
signer is touched. The client id comes from deployment config (``OtaDeps.user_client_id`` / env
``OTA_USER_CLIENT_ID``), never from the token; empty config refuses everything.

Mutations this file catches (prompt 255, recorded in the issue summary):
  M1  drop the ``aud`` comparison in ``is_user_client``                     -> test_other_client_id_token_*
  M2  accept an empty configured client (``return True`` on empty)          -> test_empty_config_fails_closed
  M3  drop the ``token_use == "id"`` condition                              -> test_access_token_from_portal_client
  M4  remove the call from the read path only                               -> test_other_client_id_token_read
  M5  remove the call from the mutating path only                           -> test_other_client_id_token_write

Run:
  cd deployment && .venv/bin/python -m pytest ../services/ota/tests/test_user_client_binding.py -v
"""
from __future__ import annotations

import json
import logging

import pytest

from services.ota import api, approvals
from services.ota.approvals import Actor, SW_RELEASE_MANAGER
from services.ota.tests.fakes import PORTAL_CLIENT_ID, RELEASE_A, api_event

P = "/api/v1/ota"
WRITE = ("POST", f"{P}/catalog/packages/{{packageId}}/versions", {"packageId": "BMS"})
READ = ("GET", f"{P}/catalog/packages", {})
OTHER_CLIENT = "otherappclient0001"


def _actor(aud: str | None) -> Actor:
    return Actor(sub=RELEASE_A.sub, groups=RELEASE_A.groups, federated_ids=RELEASE_A.federated_ids,
                 token_use="id", audience=aud)


def _call(route, actor: Actor, *, drop_aud: bool = False) -> dict:
    method, resource, params = route
    event = api_event(method, resource, actor, path_params=params, body={})
    if drop_aud:
        event["requestContext"]["authorizer"]["claims"].pop("aud")
    return api.handler(event, None)


@pytest.fixture
def wired(monkeypatch, deps):
    monkeypatch.setattr(api, "_deps", deps)
    return deps


@pytest.fixture
def no_deps(monkeypatch):
    """Deps not built: the check must run from env alone, and building deps is a test failure."""
    monkeypatch.setattr(api, "_deps", None)

    def _boom():
        raise AssertionError("the client check touched the deps")
    monkeypatch.setattr(api, "_production_deps", _boom)


def _err(resp: dict) -> str:
    return json.loads(resp["body"])["error"]


# ── the predicate ───────────────────────────────────────────────────────────

def test_is_user_client_only_for_a_portal_id_token():
    assert approvals.is_user_client(_actor(PORTAL_CLIENT_ID), PORTAL_CLIENT_ID) is True
    assert approvals.is_user_client(_actor(OTHER_CLIENT), PORTAL_CLIENT_ID) is False
    assert approvals.is_user_client(_actor(None), PORTAL_CLIENT_ID) is False
    access = Actor(sub="s", groups=frozenset({SW_RELEASE_MANAGER}), token_use="access", client_id=PORTAL_CLIENT_ID,
                   audience=PORTAL_CLIENT_ID)
    assert approvals.is_user_client(access, PORTAL_CLIENT_ID) is False


@pytest.mark.parametrize("configured", ["", None, 0])
def test_empty_config_fails_closed(configured):
    assert approvals.is_user_client(_actor(PORTAL_CLIENT_ID), configured) is False
    assert approvals.is_user_client(_actor(""), configured) is False


def test_actor_reads_aud_from_the_claims():
    event = api_event("GET", READ[1], _actor(OTHER_CLIENT))
    assert api.actor_from_event(event).audience == OTHER_CLIENT


# ── the routes, deps built ──────────────────────────────────────────────────

def test_other_client_id_token_write(wired, caplog):
    with caplog.at_level(logging.INFO, logger=api.log.name):
        resp = _call(WRITE, _actor(OTHER_CLIENT))
    assert resp["statusCode"] == 403 and _err(resp) == "WRONG_CLIENT", resp
    audit = [json.loads(r.getMessage()) for r in caplog.records if '"ota_mutation"' in r.getMessage()]
    assert [(a["outcome"], a["code"]) for a in audit] == [("forbidden", "WRONG_CLIENT")]


def test_other_client_id_token_read(wired):
    resp = _call(READ, _actor(OTHER_CLIENT))
    assert resp["statusCode"] == 403 and _err(resp) == "WRONG_CLIENT", resp


@pytest.mark.parametrize("route", [WRITE, READ], ids=["write", "read"])
def test_missing_aud_is_refused(wired, route):
    resp = _call(route, _actor(PORTAL_CLIENT_ID), drop_aud=True)
    assert resp["statusCode"] == 403 and _err(resp) == "WRONG_CLIENT", resp


@pytest.mark.parametrize("route", [WRITE, READ], ids=["write", "read"])
def test_portal_id_token_passes_the_client_check(wired, route):
    resp = _call(route, _actor(PORTAL_CLIENT_ID))
    assert not (resp["statusCode"] == 403 and _err(resp) == "WRONG_CLIENT"), resp


@pytest.mark.parametrize("route", [WRITE, READ], ids=["write", "read"])
def test_empty_deps_config_refuses_the_portal_too(wired, route):
    wired.user_client_id = ""
    resp = _call(route, _actor(PORTAL_CLIENT_ID))
    assert resp["statusCode"] == 403 and _err(resp) == "WRONG_CLIENT", resp


def test_access_token_from_portal_client(wired):
    """API Gateway passes only ID tokens on user routes; an access token is refused here as well."""
    access = Actor(sub=RELEASE_A.sub, groups=RELEASE_A.groups, federated_ids=RELEASE_A.federated_ids,
                   token_use="access", client_id=PORTAL_CLIENT_ID, username="corporate-idp_rel-a")
    for route in (WRITE, READ):
        resp = _call(route, access)
        assert resp["statusCode"] == 403 and _err(resp) == "WRONG_CLIENT", resp


# ── the routes, deps not built (env only) ───────────────────────────────────

@pytest.mark.parametrize("route", [WRITE, READ], ids=["write", "read"])
def test_env_config_refuses_other_client_before_deps(no_deps, monkeypatch, route):
    monkeypatch.setenv("OTA_USER_CLIENT_ID", PORTAL_CLIENT_ID)
    resp = _call(route, _actor(OTHER_CLIENT))
    assert resp["statusCode"] == 403 and _err(resp) == "WRONG_CLIENT", resp


@pytest.mark.parametrize("route", [WRITE, READ], ids=["write", "read"])
def test_env_unset_refuses_before_deps(no_deps, monkeypatch, route):
    monkeypatch.delenv("OTA_USER_CLIENT_ID", raising=False)
    resp = _call(route, _actor(PORTAL_CLIENT_ID))
    assert resp["statusCode"] == 403 and _err(resp) == "WRONG_CLIENT", resp


def test_production_deps_does_not_require_the_setting():
    """Absent, it degrades only the user routes (the env fallback above refuses them); the runner routes, the
    ota-control mapping and the late-joiner job don't depend on it, so it isn't in the required list."""
    import inspect  # noqa: PLC0415
    src = inspect.getsource(api._production_deps)
    required = src[src.index("env = {k: os.environ.get(k, \"\") for k in ("):src.index("missing = sorted")]
    assert "OTA_USER_CLIENT_ID" not in required
    assert 'user_client_id=os.environ.get("OTA_USER_CLIENT_ID", "")' in src
