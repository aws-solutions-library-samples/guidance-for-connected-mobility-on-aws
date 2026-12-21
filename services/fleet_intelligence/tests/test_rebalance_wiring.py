# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Stage E Group 7 wiring (AVX spec 2026-10-06-fi-rebalancing-stage-e, group7-notes G7E-D3):
depot fleets on every cache-backed route, each with a must-succeed rental control, and the
refresh task's dispatch. Added by the architect after the wiring stage's mutants M3 (depot check
removed on /gaps) and M4 (refresh dispatch removed) survived the red tests."""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from services.fleet_intelligence import index  # noqa: E402
from services.fleet_intelligence.tests import test_rebalance_source as _source_tests  # noqa: E402

_RENTAL = "demo-rental-carshare"
_DEPOT = "demo-lastmile-delivery"
_ADMIN = {"cognito:groups": "platform-admin"}


def _get(resource: str, fleet_id: str) -> dict:
    ev = {
        "httpMethod": "GET", "resource": resource, "pathParameters": {},
        "queryStringParameters": {"fleetId": fleet_id},
        "requestContext": {"authorizer": {"claims": _ADMIN}},
    }
    resp = index.handler(ev, None)
    return {"status": resp["statusCode"], "body": json.loads(resp["body"])}


_DEPOT_MESSAGE_DEMAND = "Demand forecasts and moves apply to rental and car-share fleets."

_VIEWS = _source_tests.TestRoundTrip._views()  # module import: pytest doesn't re-collect the class


@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize("route,dataset", [
    ("demand", "demand"), ("gaps", "gaps"),
])
def test_depot_fleet_gets_demand_message_on_demand_and_gaps(route, dataset):
    """G9-D4: a depot fleet on /demand and /gaps gets the demand-message, never a view.

    /utilization is covered separately since depot fleets now load their view there.
    """
    resource = f"/api/v1/fleet-intelligence/{route}"
    loader = MagicMock(side_effect=lambda ds, fid: _VIEWS[ds])
    # The fleets GetItem: rental fleet is typed rental, depot fleet is delivery.
    table = MagicMock()
    table.get_item.side_effect = lambda **kw: {"Item": {"fleetType": {
        _RENTAL: "rental", _DEPOT: "delivery"}[kw["Key"]["fleetId"]]}}
    with patch.object(index, "_table", return_value=table), \
            patch.object(index.rebalance_source, "load", loader):
        control = _get(resource, _RENTAL)
        depot = _get(resource, _DEPOT)
    # Control: the rental fleet reads the view.
    assert control["status"] == 200, control
    assert control["body"].get("rows"), f"{route}: the rental control must return rows"
    assert "depot_message" not in control["body"]
    # Depot fleet: gets the demand message, no view loaded.
    assert depot["status"] == 200, depot
    assert depot["body"].get("depot_message") == _DEPOT_MESSAGE_DEMAND, (
        f"{route}: depot fleet must have '{_DEPOT_MESSAGE_DEMAND}'; "
        f"got {depot['body'].get('depot_message')!r}"
    )
    assert depot["body"].get("rows") is None
    assert depot["body"].get("unavailable") is True
    assert [c.args[1] for c in loader.call_args_list] == [_RENTAL], (
        "only the rental fleet's view may be read on demand/gaps"
    )


@pytest.mark.no_default_admin_claims
def test_depot_fleet_loads_utilization_view_on_utilization():
    """G9-D4: a depot fleet on /utilization loads its view (no depot_message).

    The depot fleet has kind 'depot', so the route loads its utilization view
    just as a rental fleet would (different view content, same load path).
    """
    # S1: depot fleet needs basis='trips' in its view; rental fleet has 'on_rent'.
    def _loader(ds, fid):
        view = dict(_VIEWS[ds])
        if ds == "utilization" and fid == _DEPOT:
            view["basis"] = "trips"
        return view
    loader = MagicMock(side_effect=_loader)
    table = MagicMock()
    table.get_item.side_effect = lambda **kw: {"Item": {"fleetType": {
        _RENTAL: "rental", _DEPOT: "delivery"}[kw["Key"]["fleetId"]]}}
    resource = "/api/v1/fleet-intelligence/utilization"
    with patch.object(index, "_table", return_value=table), \
            patch.object(index.rebalance_source, "load", loader):
        control = _get(resource, _RENTAL)
        depot = _get(resource, _DEPOT)
    assert control["status"] == 200, control
    assert "depot_message" not in control["body"]
    # Depot fleet also loads its view on /utilization.
    assert depot["status"] == 200, depot
    assert "depot_message" not in depot["body"], (
        f"depot fleet on /utilization must not carry depot_message; got {depot['body']!r}"
    )
    assert depot["body"].get("unavailable") is not True
    # Both fleets' views were read (rental first, then depot).
    loaded_fleet_ids = [c.args[1] for c in loader.call_args_list]
    assert _RENTAL in loaded_fleet_ids and _DEPOT in loaded_fleet_ids


def test_refresh_task_dispatches_to_the_rebalance_refresh():
    sentinel = {"status": "refreshed", "computedAt": "2026-10-14T06:40:00+00:00"}
    with patch.object(index, "_refresh_rebalance_cache", return_value=sentinel) as fn:
        out = index.handler({"fleetIntelligenceTask": "refresh-rebalance-cache"}, None)
    assert out is sentinel
    assert fn.call_count == 1


def test_refresh_task_name_matches_the_scheduled_rule_input():
    """The rule in ui_stack.py sends this exact task name (G7E-D8)."""
    stack = open(os.path.join(_REPO_ROOT, "deployment", "stacks", "ui_stack.py")).read()
    assert index._REFRESH_REBALANCE_TASK == "refresh-rebalance-cache"
    assert '"refresh-rebalance-cache"' in stack or "'refresh-rebalance-cache'" in stack
