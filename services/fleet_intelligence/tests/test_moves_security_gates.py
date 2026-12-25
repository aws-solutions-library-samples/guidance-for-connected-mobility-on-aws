# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Security-gate removal tests for POST /moves.

Covers two Warning-class findings from security-review-g7-cycle1-s2.md:
  1. moves.py:145-146 — approval gate: pending/declined/missing decision → 409, no write
  2. moves.py:140     — action_kind gate: cost_action/missing → 400, no write

Imports fixture helpers from test_moves_route without modifying that file.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any
from unittest.mock import MagicMock

import pytest
from unittest.mock import patch

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

# Re-use table-env fixture from the sibling file via conftest-style import.
from services.fleet_intelligence.tests.test_moves_route import (  # noqa: E402
    _FLEET_ID,
    _FLEET_OPERATOR_CLAIMS,
    _MOVE_BODY,
    _SERVER_SET_ACTION,
    _TABLE_ENV,
    _event,
    _table_router,
    _make_fake_set,
    _import_handler,
)


@pytest.fixture(autouse=True)
def _set_table_env(monkeypatch):
    for key, value in _TABLE_ENV.items():
        monkeypatch.setenv(key, value)


def _call(body: dict, action_override: dict | None = None):
    """Invoke the handler with patched _table and optional AVX action override.

    Returns (response, client) where client._txn_write_calls tracks committed transactions.
    """
    moves, vehicles, groundings, locations, avx_actions, client = _make_fake_set()

    if action_override is not None:
        custom_action = dict(action_override)
        avx_fake = MagicMock()
        avx_fake.get_item.side_effect = lambda *, Key, **kw: (
            {"Item": custom_action}
            if Key.get("action_id") == custom_action.get("action_id")
            else {}
        )
        avx_fake.scan.return_value = {"Items": []}
        avx_actions = avx_fake

    handler = _import_handler()
    ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                claims=_FLEET_OPERATOR_CLAIMS, body=body)
    with patch.object(handler, "_table",
                      side_effect=_table_router(moves, vehicles, groundings, locations,
                                                avx_actions)):
        resp = handler.handler(ev, None)
    return resp, client


# ---------------------------------------------------------------------------
# Approval-gate tests (moves.py:145-146)
# ---------------------------------------------------------------------------

class TestApprovalGate:
    """Parametrised: decision 'pending', 'declined', and missing all → 409.
    Control: 'approved' passes the gate and returns 2xx.
    """

    @pytest.mark.parametrize("decision", ["pending", "declined", None])
    def test_unapproved_decision_returns_409_and_no_write(self, decision):
        action = {**_SERVER_SET_ACTION, "decision": decision} if decision is not None \
            else {k: v for k, v in _SERVER_SET_ACTION.items() if k != "decision"}
        resp, client = _call(_MOVE_BODY, action_override=action)
        assert resp["statusCode"] == 409
        body = json.loads(resp["body"])
        assert "wasn't approved" in body.get("message", "").lower() or \
               "wasn't approved" in body.get("error", "").lower() or \
               "approved" in (body.get("message", "") + body.get("error", "")).lower()
        assert client._txn_write_calls == [], \
            "No transaction must be committed for an unapproved decision"
        assert client._txn_attempt_calls == [], \
            "Transaction must not even be attempted for an unapproved decision"

    def test_approved_decision_control_succeeds(self):
        resp, _client = _call(_MOVE_BODY)
        assert resp["statusCode"] in (200, 201)


# ---------------------------------------------------------------------------
# action_kind gate tests (moves.py:140)
# ---------------------------------------------------------------------------

class TestActionKindGate:
    """action_kind 'cost_action' and missing action_kind → 400, no write."""

    @pytest.mark.parametrize("kind", ["cost_action", None])
    def test_wrong_action_kind_returns_400_and_no_write(self, kind):
        if kind is None:
            action = {k: v for k, v in _SERVER_SET_ACTION.items() if k != "action_kind"}
        else:
            action = {**_SERVER_SET_ACTION, "action_kind": kind}
        resp, client = _call(_MOVE_BODY, action_override=action)
        assert resp["statusCode"] == 400
        assert client._txn_write_calls == [], \
            "No transaction must be committed for a non-move action_kind"
        assert client._txn_attempt_calls == [], \
            "Transaction must not even be attempted for a non-move action_kind"
