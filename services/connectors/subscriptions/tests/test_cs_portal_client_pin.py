"""Prompt 302: `connected-services` grants on the subscriptions API need a CS-portal ID token.

Issue `2026-12-15-cs-portal-backends-aud-pin`. The `COGNITO_USER_POOLS` authorizer
accepts an ID token from any app client in the pool; the six operator handlers
and `/products` (operator path only) must refuse one whose `aud` is not env
`CS_PORTAL_CLIENT_ID`. Subscriber access to `/products` stays client-agnostic.
"""

from __future__ import annotations

import importlib
import json
import os
import sys

import pytest

_SUBSCRIPTIONS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SUBSCRIPTIONS_DIR not in sys.path:
    sys.path.insert(0, _SUBSCRIPTIONS_DIR)

from _lib.cs_portal_client import (  # noqa: E402
    WRONG_CLIENT,
    cs_portal_client_id,
    is_cs_portal_token,
)

CS_CLIENT = "cs-portal-client-302"
CMS_CLIENT = "cms-user-pool-client-302"

#: The six handlers whose only grant is `connected-services` (`_require_operator`).
OPERATOR_MODULES = (
    "admin_data_sharing.handler",
    "admin_grants.handler",
    "admin_list_subscriptions.handler",
    "admin_mark_available.handler",
    "admin_provision_subscriber.handler",
    "simulate_vehicle.handler",
)


def _claims(*, groups="connected-services", aud=CS_CLIENT, token_use="id"):
    c = {"sub": "op-sub-302", "email": "op@example.com", "cognito:groups": groups}
    if aud is not None:
        c["aud"] = aud
    if token_use is not None:
        c["token_use"] = token_use
    return c


def _event(claims):
    return {"requestContext": {"requestId": "r-302", "authorizer": {"claims": claims}}}


@pytest.fixture
def cs_env(monkeypatch):
    monkeypatch.setenv("CS_PORTAL_CLIENT_ID", CS_CLIENT)


# --------------------------------------------------------------------------- helper


class TestHelper:
    def test_cs_portal_id_token_is_accepted(self):
        assert is_cs_portal_token(_claims(), CS_CLIENT) is True

    @pytest.mark.parametrize("client_id", ["", None, 0, ["x"]])
    def test_empty_or_non_str_client_id_refuses(self, client_id):
        assert is_cs_portal_token(_claims(aud=""), client_id) is False
        assert is_cs_portal_token(_claims(), client_id) is False

    def test_other_client_aud_refused(self):
        assert is_cs_portal_token(_claims(aud=CMS_CLIENT), CS_CLIENT) is False

    def test_access_token_refused(self):
        assert is_cs_portal_token(_claims(token_use="access"), CS_CLIENT) is False

    def test_missing_token_use_refused(self):
        assert is_cs_portal_token(_claims(token_use=None), CS_CLIENT) is False

    @pytest.mark.parametrize("aud", [None, [CS_CLIENT], 302])
    def test_missing_or_non_str_aud_refused(self, aud):
        claims = _claims(aud=aud) if aud is not None else _claims(aud=None)
        assert is_cs_portal_token(claims, CS_CLIENT) is False

    @pytest.mark.parametrize("claims", [None, "aud", ["aud"]])
    def test_non_dict_claims_refused(self, claims):
        assert is_cs_portal_token(claims, CS_CLIENT) is False

    def test_client_id_read_at_call_time(self, monkeypatch):
        monkeypatch.delenv("CS_PORTAL_CLIENT_ID", raising=False)
        assert cs_portal_client_id() == ""
        monkeypatch.setenv("CS_PORTAL_CLIENT_ID", CS_CLIENT)
        assert cs_portal_client_id() == CS_CLIENT


# --------------------------------------------------------------------- operator gates


@pytest.mark.parametrize("modname", OPERATOR_MODULES)
class TestOperatorGate:
    def test_cs_portal_token_allowed(self, modname, cs_env):
        h = importlib.import_module(modname)
        assert h._require_operator(_event(_claims())) in {"op-sub-302", "op@example.com"}

    def test_cms_client_aud_refused_wrong_client(self, modname, cs_env):
        h = importlib.import_module(modname)
        with pytest.raises(h._Unauthorized, match=WRONG_CLIENT):
            h._require_operator(_event(_claims(aud=CMS_CLIENT)))

    def test_access_token_refused(self, modname, cs_env):
        h = importlib.import_module(modname)
        with pytest.raises(h._Unauthorized, match=WRONG_CLIENT):
            h._require_operator(_event(_claims(token_use="access")))

    @pytest.mark.parametrize("env_value", [None, ""])
    def test_env_unset_or_empty_refused(self, modname, env_value, monkeypatch):
        if env_value is None:
            monkeypatch.delenv("CS_PORTAL_CLIENT_ID", raising=False)
        else:
            monkeypatch.setenv("CS_PORTAL_CLIENT_ID", env_value)
        h = importlib.import_module(modname)
        with pytest.raises(h._Unauthorized, match=WRONG_CLIENT):
            h._require_operator(_event(_claims(aud=env_value or "")))

    def test_non_operator_group_still_refused_on_group(self, modname, cs_env):
        """The group check still runs first; a CS-portal token alone grants nothing."""
        h = importlib.import_module(modname)
        with pytest.raises(h._Unauthorized) as exc:
            h._require_operator(_event(_claims(groups="platform-admin")))
        assert WRONG_CLIENT not in str(exc.value)


def test_list_all_handler_returns_403_for_cms_client(cs_env):
    """End to end: the refusal goes through the handler's existing 403 path."""
    h = importlib.import_module("admin_list_subscriptions.handler")
    resp = h.list_all_handler(_event(_claims(aud=CMS_CLIENT)), None)
    assert resp["statusCode"] == 403
    assert json.loads(resp["body"]) == {"error": "Forbidden"}


# --------------------------------------------------------------------------- products


@pytest.fixture
def products():
    h = importlib.import_module("products.handler")
    h._load_catalog.cache_clear()
    return h


class TestProducts:
    def test_operator_with_cs_portal_token_allowed(self, products, cs_env):
        assert products.products_handler(_event(_claims()), None)["statusCode"] == 200

    def test_operator_with_cms_client_refused(self, products, cs_env, caplog):
        resp = products.products_handler(_event(_claims(aud=CMS_CLIENT)), None)
        assert resp["statusCode"] == 403
        assert WRONG_CLIENT in caplog.text

    def test_operator_access_token_refused(self, products, cs_env):
        resp = products.products_handler(_event(_claims(token_use="access")), None)
        assert resp["statusCode"] == 403

    @pytest.mark.parametrize("env_value", [None, ""])
    def test_operator_env_unset_or_empty_refused(self, products, env_value, monkeypatch):
        if env_value is None:
            monkeypatch.delenv("CS_PORTAL_CLIENT_ID", raising=False)
        else:
            monkeypatch.setenv("CS_PORTAL_CLIENT_ID", env_value)
        resp = products.products_handler(_event(_claims(aud=env_value or "")), None)
        assert resp["statusCode"] == 403

    def test_subscriber_with_cms_client_still_allowed(self, products, cs_env):
        """`subscriber` is a non-CS grant: client-agnostic, unchanged."""
        resp = products.products_handler(
            _event(_claims(groups="subscriber", aud=CMS_CLIENT)), None
        )
        assert resp["statusCode"] == 200

    def test_subscriber_allowed_with_env_unset(self, products, monkeypatch):
        monkeypatch.delenv("CS_PORTAL_CLIENT_ID", raising=False)
        resp = products.products_handler(
            _event(_claims(groups="subscriber", aud=CMS_CLIENT, token_use="access")), None
        )
        assert resp["statusCode"] == 200

    def test_no_allowed_group_refused(self, products, cs_env):
        resp = products.products_handler(_event(_claims(groups="platform-admin")), None)
        assert resp["statusCode"] == 403
