# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Security identity tests for POST /fleet-intelligence/moves.

Pins two m-s2 mutant gaps (security-review-g7-cycle1-s2.md):
  - m-s2-approver-sub-from-body: approverSub stored from claims.sub, never body
  - m-s2-write-scope-not-write: authorize_fleet_write (not _scope) gates /moves
"""
from __future__ import annotations

import datetime
import os
import sys
from unittest.mock import MagicMock

import pytest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from services.fleet_intelligence.tests.test_moves_route import (
    _ACTION_ID, _FakeTransactClient, _FLEET_ID, _FROM_LOC, _OTHER_FLEET,
    _SERVER_SET_ACTION, _TABLE_ENV, _VID_FOR_VIN, _VINS,
    _fake_groundings_table, _fake_locations_table, _fake_moves_table,
    _fake_vehicles_table, _make_fake_set, _table_router,
)

_NOW = datetime.datetime(2026, 10, 10, 12, 0, 0, tzinfo=datetime.timezone.utc)
_TABLES = {
    "avx_actions": _TABLE_ENV["AVX_ACTIONS_TABLE_NAME"],
    "moves":       _TABLE_ENV["VEHICLE_MOVES_TABLE_NAME"],
    "vehicles":    _TABLE_ENV["VEHICLES_TABLE_NAME"],
    "groundings":  _TABLE_ENV["GROUNDINGS_TABLE_NAME"],
    "locations":   _TABLE_ENV["FLEET_LOCATIONS_TABLE_NAME"],
}


@pytest.fixture(autouse=True)
def _tables_env(monkeypatch):
    for k, v in _TABLE_ENV.items():
        monkeypatch.setenv(k, v)


def _call(body: dict, claims: dict, *, table_fn) -> dict:
    from services.fleet_intelligence.moves import create_move
    return create_move(body, claims, table_fn=table_fn, tables=_TABLES, now=_NOW)


class TestApproverSubFromToken:
    """m-s2-approver-sub-from-body: stored approverSub == claims.sub, never a body value."""

    def test_approver_sub_stored_from_token_not_body(self):
        """approverSub in stored record equals token sub; body-supplied approverSub/sub fields ignored."""
        token_sub = "token-real-sub-001"
        moves, vehicles, groundings, locations, avx, _ = _make_fake_set()
        table_fn = _table_router(moves, vehicles, groundings, locations, avx)
        body = {
            "actionId": _ACTION_ID,
            "vehicle_vins": [_VINS[0]],
            "approverSub": "body-other-sub-999",
            "approver_sub": "body-other-sub-998",
            "sub":          "body-other-sub-997",
        }
        claims = {
            "cognito:groups": "fleet-operator",
            "custom:fleetIds": _FLEET_ID,
            "sub": token_sub,
        }
        resp = _call(body, claims, table_fn=table_fn)
        assert resp["statusCode"] == 200, resp
        stored = moves._store.get(_ACTION_ID)
        assert stored is not None, "move record not written to store"
        assert stored["approverSub"] == token_sub
        assert stored["approverSub"] != "body-other-sub-999"
        assert stored["approverSub"] != "body-other-sub-998"
        assert stored["approverSub"] != "body-other-sub-997"

    def test_approver_sub_is_stripped_before_storage(self):
        """S.S2: leading/trailing whitespace in sub is stripped before storing approverSub.

        The Cognito authorizer never issues a padded sub, but unit-testing the strip
        pins the validated-value contract at line 293 of moves.py.
        """
        moves, vehicles, groundings, locations, avx, _ = _make_fake_set()
        table_fn = _table_router(moves, vehicles, groundings, locations, avx)
        claims = {
            "cognito:groups": "fleet-operator",
            "custom:fleetIds": _FLEET_ID,
            "sub": "  padded-sub-001  ",
        }
        resp = _call(
            {"actionId": _ACTION_ID, "vehicle_vins": [_VINS[0]]},
            claims, table_fn=table_fn,
        )
        assert resp["statusCode"] == 200, f"padded sub must succeed; got {resp}"
        stored = moves._store.get(_ACTION_ID)
        assert stored is not None, "move record must be written"
        assert stored["approverSub"] == "padded-sub-001", (
            f"approverSub must be the stripped sub; stored {stored['approverSub']!r}"
        )


class TestApproverSubWithoutTokenSub:
    """Security cycle 2 S3 (c2-m4): with no ``sub`` claim the body still can't supply
    the approver. Either the route refuses and writes nothing, or it records an empty
    approver; it never records the body's value."""

    @pytest.mark.parametrize("claims_sub", [None, ""])
    def test_body_approver_never_used_when_token_has_no_sub(self, claims_sub):
        moves, vehicles, groundings, locations, avx, _ = _make_fake_set()
        table_fn = _table_router(moves, vehicles, groundings, locations, avx)
        body = {"actionId": _ACTION_ID, "vehicle_vins": [_VINS[0]],
                "approverSub": "body-other-sub-999", "approver_sub": "body-other-sub-998"}
        claims = {"cognito:groups": "fleet-operator", "custom:fleetIds": _FLEET_ID}
        if claims_sub is not None:
            claims["sub"] = claims_sub
        resp = _call(body, claims, table_fn=table_fn)
        stored = moves._store.get(_ACTION_ID)
        if resp["statusCode"] == 200:
            assert stored is not None, "200 without a stored move record"
            assert stored["approverSub"] == "", stored["approverSub"]
        else:
            assert 400 <= resp["statusCode"] < 500, resp
            assert stored is None, "a refused move must write nothing"


class TestOperatorSubGate:
    """Decision 1a: operator route 403 before any table call when sub is
    missing/empty/non-string.

    Mutant catch target: c2-m4-approver-sub-fallback-on-blank-token.
    """

    @pytest.mark.parametrize("claims_sub,include_key", [
        (None, False),   # sub key absent
        ("", True),      # sub present but empty string
        (42, True),      # sub present but not a string
        ("   ", True),   # sub present but whitespace-only (S.S2 suggestion pinned)
    ])
    def test_invalid_sub_returns_403_and_no_table_read(self, claims_sub, include_key):
        """403 before any table read when sub is absent/empty/non-string.

        Body carries approverSub so the c2-m4 fallback (claims.get('sub') or
        body.get('approverSub')) is actually triggered for the None/''/non-string cases.
        """
        from unittest.mock import MagicMock
        from services.fleet_intelligence.moves import create_move

        table_calls: list = []

        def _tracking_table_fn(name: str):
            table_calls.append(name)
            return MagicMock()

        claims: dict = {"cognito:groups": "fleet-operator", "custom:fleetIds": _FLEET_ID}
        if include_key:
            claims["sub"] = claims_sub

        tables = {
            "avx_actions": "t-avx-actions",
            "moves": "t-moves",
            "vehicles": "t-vehicles",
            "groundings": "t-groundings",
            "locations": "t-locations",
        }
        # Include approverSub in the body so the c2-m4 body-fallback mutant
        # actually produces a non-empty sub (rather than falling back to "").
        resp = create_move(
            {
                "actionId": _ACTION_ID,
                "vehicle_vins": [_VINS[0]],
                "approverSub": "body-injected-sub-c2m4",
            },
            claims,
            table_fn=_tracking_table_fn,
            tables=tables,
            now=_NOW,
        )
        assert resp["statusCode"] == 403, (
            f"Expected 403 for sub={claims_sub!r} (key present={include_key}); "
            f"got {resp['statusCode']}: {resp.get('body')}"
        )
        assert table_calls == [], (
            f"No table reads/writes must occur before sub check; saw {table_calls}"
        )


class TestWriteScopeGatesFleetWrite:
    """m-s2-write-scope-not-write: authorize_fleet_write (not _scope) guards /moves."""

    def _fleet_b_action(self) -> MagicMock:
        """AVX actions table returning an approved Action for _OTHER_FLEET (fleet B)."""
        tbl = MagicMock()
        action = {
            **_SERVER_SET_ACTION,
            "parameters": {**_SERVER_SET_ACTION["parameters"], "fleet_id": _OTHER_FLEET},
        }
        tbl.get_item.side_effect = lambda *, Key, **kw: (
            {"Item": dict(action)} if Key.get("action_id") == _ACTION_ID else {}
        )
        return tbl

    def test_fleet_b_own_fleet_succeeds(self):
        """Control: fleet-operator+fleet-viewer with fleet B succeeds on a fleet B Action."""
        moves_store: dict = {}
        vstore = {
            _VID_FOR_VIN[v]: {
                "vehicleId": _VID_FOR_VIN[v], "vin": v,
                "fleetId": _OTHER_FLEET, "locationId": _FROM_LOC,
            }
            for v in _VINS
        }
        client = _FakeTransactClient(moves_store, vstore)
        moves = _fake_moves_table(transact_client=client, store=moves_store)
        vehicles = _fake_vehicles_table(
            fleet_id=_OTHER_FLEET, location_id=_FROM_LOC,
            transact_client=client, vehicles_store=vstore,
        )
        table_fn = _table_router(
            moves, vehicles,
            _fake_groundings_table(), _fake_locations_table(),
            self._fleet_b_action(),
        )
        claims = {
            "cognito:groups": "fleet-operator,fleet-viewer",
            "custom:fleetIds": _OTHER_FLEET,
            "sub": "sub-b-oper-001",
        }
        resp = _call({"actionId": _ACTION_ID, "vehicle_vins": [_VINS[0]]}, claims, table_fn=table_fn)
        assert resp["statusCode"] == 200, resp

    def test_fleet_b_cross_fleet_a_is_403(self):
        """fleet-operator+fleet-viewer with fleet B only → 403 on fleet A (write check, not read)."""
        moves, vehicles, groundings, locations, avx, _ = _make_fake_set()
        table_fn = _table_router(moves, vehicles, groundings, locations, avx)
        claims = {
            "cognito:groups": "fleet-operator,fleet-viewer",
            "custom:fleetIds": _OTHER_FLEET,
            "sub": "sub-b-oper-001",
        }
        resp = _call({"actionId": _ACTION_ID, "vehicle_vins": [_VINS[0]]}, claims, table_fn=table_fn)
        assert resp["statusCode"] == 403, resp
        assert moves._store == {}, "move record written despite 403"
