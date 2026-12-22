"""The sidecar's vehicles GetItem calls name only the harness attributes.

Spec 2026-12-10-one-cloud-connection-per-car D10 / T4.4b: the FWE car task role allows
vehicles ``GetItem`` only with ``dynamodb:Select = SPECIFIC_ATTRIBUTES`` and
``dynamodb:Attributes`` within {vehicleId, tripIntent, faultState}. A GetItem without a
``ProjectionExpression`` defaults to ``ALL_ATTRIBUTES`` and is denied, so each call the
PresenceLoop makes must project, and project only allowed names.
"""
from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

from realtime_telemetry_simulator import PresenceLoop, RealtimeTelemetrySimulator  # noqa: E402

_ALLOWED = {"vehicleId", "tripIntent", "faultState"}
_VEHICLE_ID = "VEH-PROJ-001"


def _presence_loop(item: dict) -> tuple[PresenceLoop, MagicMock]:
    sim = RealtimeTelemetrySimulator.__new__(RealtimeTelemetrySimulator)
    sim.mode = "can"
    sim.running = True
    sim.vehicle_states = {}
    sim.logger = MagicMock()
    sim.region = "us-west-2"
    sim.table_names = {"vehicles": "cms-test-storage-vehicles"}
    table = MagicMock()
    table.get_item.return_value = {"Item": item}
    table.update_item.return_value = {}
    sim.dynamodb = MagicMock()
    sim.dynamodb.Table.return_value = table
    # mqtt_client=None: the --presence-local sidecar (T4.3).
    return PresenceLoop(sim, _VEHICLE_ID, None), table


def _projected_names(call) -> set[str]:
    expr = call.kwargs.get("ProjectionExpression")
    assert isinstance(expr, str) and expr.strip(), f"get_item without ProjectionExpression: {call}"
    names = {p.strip() for p in expr.split(",")}
    aliases = call.kwargs.get("ExpressionAttributeNames") or {}
    return {aliases.get(n, n) for n in names}


def test_poll_trip_intent_projects_only_allowed_attributes():
    pl, table = _presence_loop({"vehicleId": _VEHICLE_ID, "tripIntent": {"simulationId": "s1"}})
    assert pl.poll_trip_intent() == {"simulationId": "s1"}
    calls = table.get_item.call_args_list
    assert len(calls) == 1
    assert _projected_names(calls[0]) == {"vehicleId", "tripIntent"}
    assert _projected_names(calls[0]) <= _ALLOWED


def test_reconcile_fault_state_projects_only_allowed_attributes():
    pl, table = _presence_loop({"vehicleId": _VEHICLE_ID})
    pl.reconcile_fault_state()
    calls = table.get_item.call_args_list
    assert len(calls) == 1
    assert _projected_names(calls[0]) == {"vehicleId", "faultState"}
    assert _projected_names(calls[0]) <= _ALLOWED
