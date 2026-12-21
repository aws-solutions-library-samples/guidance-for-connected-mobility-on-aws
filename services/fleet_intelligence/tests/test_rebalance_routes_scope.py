# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Scope-isolation and qs-key-allowlist tests for Stage E GET rebalancing routes.

Security-review findings s1-m9 (/moves DDB partition key bypassed via peerFleetId)
and s1-m10 (/utilization|/demand|/gaps view-load key bypassed via viewFleetId)
from security-review-g7-cycle1-s1.md.

Imports fixtures from test_rebalance_routes.py; does not edit that file.
"""
from __future__ import annotations

import ast as _ast
import json
import os
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

# Import fixtures from the sibling test module (read-only; do not edit that file).
from services.fleet_intelligence.tests.test_rebalance_routes import (  # noqa: E402
    _RENTAL_FLEET,
    _DELIVERY_FLEET,
    _FLEET_OPERATOR_CLAIMS,
    _import_handler,
    _event,
    _stub_table,
)

_FLEET_A = _RENTAL_FLEET    # authorized fleet
_FLEET_B = _DELIVERY_FLEET  # attacker-supplied value in secondary qs params

# All secondary qs params that carry a fleet-id shape; each set to fleet B.
_POISON = {
    "peerFleetId": _FLEET_B, "viewFleetId": _FLEET_B,
    "fleet": _FLEET_B, "fleet_id": _FLEET_B, "targetFleetId": _FLEET_B,
}

# Minimal stub views for routes that load from S3 cache (avoid ViewUnavailable).
_UTIL_VIEW = {
    "computed_at": "2026-10-01T06:40:00Z", "data_as_of": "2026-10-01",
    "location": {"7": []}, "vehicle": {"7": []}, "metro": {"7": []},
    "district": {"7": []}, "summary": {},
}
_DEMAND_VIEW = {
    "computed_at": "2026-10-01T06:40:00Z", "data_as_of": "2026-10-01",
    "run_date": "2026-10-01", "rows": [],
}
_GAPS_VIEW = {
    "computed_at": "2026-10-01T06:40:00Z", "data_as_of": "2026-10-01",
    "materialised_on": "2026-10-01", "horizons": {"7": {"summary": None, "rows": []}},
}


def _ev_poison(resource: str) -> dict:
    """Event with fleetId=A and all secondary fleet params=B."""
    return _event("GET", resource, claims=_FLEET_OPERATOR_CLAIMS,
                  qs={"fleetId": _FLEET_A, **_POISON})


@pytest.mark.no_default_admin_claims
class TestRebalanceRoutesScopeIsolation:
    """fleetId=A + all secondary fleet params=B → every route reads/loads fleet A only.
    Catches s1-m9 (moves DDB key) and s1-m10 (utilization/demand/gaps load key).
    """

    def test_locations_secondary_params_do_not_affect_read(self, monkeypatch):
        """GET /locations: locations_response receives fleet A even with all poison params.
        Records: first positional arg to rebalance_source.locations_response.
        """
        import services.fleet_intelligence.rebalance_source as rs
        handler = _import_handler()
        stub = _stub_table(monkeypatch)
        with patch.object(handler, "_table", return_value=stub):
            with patch.object(rs, "locations_response", wraps=rs.locations_response) as spy:
                resp = handler.handler(_ev_poison("/api/v1/fleet-intelligence/locations"), None)
        assert resp["statusCode"] == 200
        assert spy.call_count >= 1
        passed_fleet = spy.call_args[0][0]
        assert passed_fleet == _FLEET_A, (
            f"/locations passed fleet {passed_fleet!r} to locations_response; "
            f"expected {_FLEET_A!r}"
        )
        body = json.loads(resp["body"]) if isinstance(resp.get("body"), str) else resp.get("body", {})
        assert body.get("fleetId") == _FLEET_A

    def test_utilization_secondary_params_do_not_divert_load(self, monkeypatch):
        """GET /utilization: rebalance_source.load is called with fleet A, not viewFleetId=B.
        Catches s1-m10: mutant load("utilization", qs.get("viewFleetId") or fleet_id).
        Records: second positional arg to rebalance_source.load.
        """
        import services.fleet_intelligence.rebalance_source as rs
        handler = _import_handler()
        with patch.object(handler, "_table", return_value=_stub_table(monkeypatch)):
            with patch.object(rs, "load", return_value=_UTIL_VIEW) as load_spy:
                resp = handler.handler(_ev_poison("/api/v1/fleet-intelligence/utilization"), None)
        assert resp["statusCode"] == 200, f"/utilization: {resp['statusCode']}"
        assert load_spy.call_count >= 1
        loaded_fleet = load_spy.call_args[0][1]
        assert loaded_fleet == _FLEET_A, (
            f"load() called with fleet {loaded_fleet!r}; expected {_FLEET_A!r} — s1-m10"
        )
        body = json.loads(resp["body"]) if isinstance(resp.get("body"), str) else resp.get("body", {})
        assert body.get("fleetId") == _FLEET_A

    def test_demand_secondary_params_do_not_divert_load(self, monkeypatch):
        """GET /demand: same s1-m10 pattern — load must use fleet A, not viewFleetId=B."""
        import services.fleet_intelligence.rebalance_source as rs
        handler = _import_handler()
        with patch.object(handler, "_table", return_value=_stub_table(monkeypatch)):
            with patch.object(rs, "load", return_value=_DEMAND_VIEW) as load_spy:
                resp = handler.handler(_ev_poison("/api/v1/fleet-intelligence/demand"), None)
        assert resp["statusCode"] == 200, f"/demand: {resp['statusCode']}"
        assert load_spy.call_count >= 1
        loaded_fleet = load_spy.call_args[0][1]
        assert loaded_fleet == _FLEET_A, (
            f"/demand load() called with fleet {loaded_fleet!r}; expected {_FLEET_A!r}"
        )
        body = json.loads(resp["body"]) if isinstance(resp.get("body"), str) else resp.get("body", {})
        assert body.get("fleetId") == _FLEET_A

    def test_gaps_secondary_params_do_not_divert_load(self, monkeypatch):
        """GET /gaps: same s1-m10 pattern — load must use fleet A, not viewFleetId=B."""
        import services.fleet_intelligence.rebalance_source as rs
        handler = _import_handler()
        with patch.object(handler, "_table", return_value=_stub_table(monkeypatch)):
            with patch.object(rs, "load", return_value=_GAPS_VIEW) as load_spy:
                resp = handler.handler(_ev_poison("/api/v1/fleet-intelligence/gaps"), None)
        assert resp["statusCode"] == 200, f"/gaps: {resp['statusCode']}"
        assert load_spy.call_count >= 1
        loaded_fleet = load_spy.call_args[0][1]
        assert loaded_fleet == _FLEET_A, (
            f"/gaps load() called with fleet {loaded_fleet!r}; expected {_FLEET_A!r}"
        )
        body = json.loads(resp["body"]) if isinstance(resp.get("body"), str) else resp.get("body", {})
        assert body.get("fleetId") == _FLEET_A

    def test_moves_secondary_params_do_not_divert_ddb_partition(self, monkeypatch):
        """GET /moves: peerFleetId=B must not divert the DDB Query partition key.
        Catches s1-m9: mutant Key("fleetId").eq(qs.get("peerFleetId") or fleet_id).
        Records: attribute_value_placeholders of KeyConditionExpression passed to query.
        """
        from boto3.dynamodb.conditions import ConditionExpressionBuilder
        import services.fleet_intelligence.rebalance_source as rs
        handler = _import_handler()
        stub = _stub_table(monkeypatch)
        with patch.object(handler, "_table", return_value=stub):
            with patch.object(rs, "load", return_value={"rows": []}):
                resp = handler.handler(_ev_poison("/api/v1/fleet-intelligence/moves"), None)
        assert resp["statusCode"] == 200, f"/moves: {resp['statusCode']}"
        assert stub.query.called, "/moves must call DDB query"
        kce = stub.query.call_args[1].get("KeyConditionExpression")
        assert kce is not None, "KeyConditionExpression must be present in query call"
        built = ConditionExpressionBuilder().build_expression(kce)
        vals = list(built.attribute_value_placeholders.values())
        assert _FLEET_B not in vals, (
            f"DDB partition key used fleet B {_FLEET_B!r} — s1-m9 mutant active; values={vals!r}"
        )
        assert _FLEET_A in vals, (
            f"DDB partition key must reference fleet A {_FLEET_A!r}; values={vals!r}"
        )


class TestRebalanceQsKeyAllowlist:
    """AST: qs string-key reads in the 5 rebalancing branches of index.py
    (lines 3353–3415), moves.list_moves, and rebalance_source *_response
    functions equal the explicit allowlist (no new fleet-id-shaped key slips in).
    """

    _ROUTES = tuple(f"/api/v1/fleet-intelligence/{r}"
                    for r in ("locations", "utilization", "demand", "gaps", "moves"))

    @staticmethod
    def _strings(node: _ast.AST) -> set[str]:
        return {n.value for n in _ast.walk(node)
                if isinstance(n, _ast.Constant) and isinstance(n.value, str)}

    def _scopes(self) -> list[_ast.AST]:
        """The five GET branches of index.py (found by their method and path, not by
        line numbers), moves.list_moves, and rebalance_source's *_response builders."""
        svc = Path(_REPO_ROOT) / "services" / "fleet_intelligence"
        index_tree = _ast.parse((svc / "index.py").read_text())
        branches: dict[str, _ast.If] = {}
        for node in _ast.walk(index_tree):
            if isinstance(node, _ast.If):
                strs = self._strings(node.test)
                for route in self._ROUTES:
                    if "GET" in strs and route in strs:
                        assert route not in branches, f"two GET branches for {route}"
                        branches[route] = node
        assert set(branches) == set(self._ROUTES), (
            f"GET branches not found for {sorted(set(self._ROUTES) - set(branches))}"
        )
        # The branch body only (its elif chain continues in orelse).
        scopes: list[_ast.AST] = [_ast.Module(body=b.body, type_ignores=[])
                                  for b in branches.values()]
        for fname, pred in (("moves.py", lambda n: n == "list_moves"),
                            ("rebalance_source.py", lambda n: n.endswith("_response"))):
            tree = _ast.parse((svc / fname).read_text())
            scopes += [n for n in _ast.walk(tree)
                       if isinstance(n, _ast.FunctionDef) and pred(n.name)]
        return scopes

    def test_qs_key_reads_equal_allowlist(self):
        """AST: every qs.get('k') / qs['k'] in the five rebalancing GET branches,
        list_moves, and the *_response builders equals the explicit allowlist, and
        no read there uses a non-literal key (qs.get(name), qs[expr]), which the
        allowlist could not see (security cycle 2 S2, mutant c2-m5).

        Scope: literal reads of a dict named ``qs`` in those functions. A read of the
        raw event, or of ``qs`` under another name, is outside what this test sees.
        """
        found: set[str] = set()
        non_literal: list[str] = []
        for scope in self._scopes():
            for node in _ast.walk(scope):
                key = None
                if (isinstance(node, _ast.Call) and isinstance(node.func, _ast.Attribute)
                        and node.func.attr == "get" and isinstance(node.func.value, _ast.Name)
                        and node.func.value.id == "qs" and node.args):
                    key = node.args[0]
                elif (isinstance(node, _ast.Subscript) and isinstance(node.value, _ast.Name)
                        and node.value.id == "qs"):
                    key = node.slice
                if key is None:
                    continue
                if isinstance(key, _ast.Constant) and isinstance(key.value, str):
                    found.add(key.value)
                else:
                    non_literal.append(f"line {node.lineno}: {_ast.unparse(node)}")
        assert not non_literal, f"qs read with a non-literal key: {non_literal}"

        expected = {
            "fleetId", "vin", "locationId", "limit", "nextToken",
            "dimension", "days", "horizon",
        }
        extra = found - expected
        missing = expected - found
        assert not extra, (
            f"New qs keys not in allowlist (potential scope-bypass): {sorted(extra)!r}"
        )
        assert not missing, (
            f"Expected qs keys not found in source (allowlist stale?): {sorted(missing)!r}"
        )
