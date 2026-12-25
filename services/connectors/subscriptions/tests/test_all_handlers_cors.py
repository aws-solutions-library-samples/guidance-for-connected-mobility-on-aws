# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Cross-handler CORS guard: all 11 handlers must never return '*' and must
return the configured origin when CORS_ALLOWED_ORIGIN is set.

Calls each handler's module-level ``_api_response(200, {})`` directly —
the same helper every route uses to build its Lambda response — so this
test covers every handler with minimal per-handler fixture setup.
"""
from __future__ import annotations

import importlib
import os
import sys

import pytest

# Ensure _lib and each handler subpackage are importable in source-tree layout.
_SUBSCRIPTIONS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SUBSCRIPTIONS_DIR not in sys.path:
    sys.path.insert(0, _SUBSCRIPTIONS_DIR)

# No env vars are set here: values set at import leak into every other test module in the
# session (review cycle 1 W1, prompt 464), and `_api_response` reads only CORS_ALLOWED_ORIGIN.

# Import each handler module. These are the 11 route handlers.
_HANDLER_MODULES = [
    importlib.import_module("admin_data_sharing.handler"),
    importlib.import_module("admin_grants.handler"),
    importlib.import_module("admin_list_subscriptions.handler"),
    importlib.import_module("admin_mark_available.handler"),
    importlib.import_module("admin_provision_subscriber.handler"),
    importlib.import_module("products.handler"),
    importlib.import_module("simulate_vehicle.handler"),
    importlib.import_module("subscription_crud.handler"),
    importlib.import_module("subscription_records.handler"),
    importlib.import_module("subscription_scope.handler"),
    importlib.import_module("vehicles_available.handler"),
]

_HANDLER_NAMES = [m.__name__ for m in _HANDLER_MODULES]

_ORIGIN = "https://portal.example.com"


@pytest.mark.parametrize("mod", _HANDLER_MODULES, ids=_HANDLER_NAMES)
def test_no_wildcard_when_origin_unset(mod, monkeypatch):
    """With CORS_ALLOWED_ORIGIN unset, _api_response must not include '*'."""
    monkeypatch.delenv("CORS_ALLOWED_ORIGIN", raising=False)
    resp = mod._api_response(200, {})
    headers = resp.get("headers", {})
    assert headers.get("Access-Control-Allow-Origin") != "*", (
        f"{mod.__name__}._api_response returned '*' with CORS_ALLOWED_ORIGIN unset"
    )
    assert "Access-Control-Allow-Origin" not in headers, (
        f"{mod.__name__}._api_response set CORS header when env unset"
    )


@pytest.mark.parametrize("mod", _HANDLER_MODULES, ids=_HANDLER_NAMES)
def test_exact_origin_when_set(mod, monkeypatch):
    """With a valid CORS_ALLOWED_ORIGIN set, _api_response must return it exactly."""
    monkeypatch.setenv("CORS_ALLOWED_ORIGIN", _ORIGIN)
    resp = mod._api_response(200, {})
    assert resp["headers"]["Access-Control-Allow-Origin"] == _ORIGIN, (
        f"{mod.__name__}._api_response did not return the configured origin"
    )
    assert resp["headers"]["Access-Control-Allow-Origin"] != "*"
