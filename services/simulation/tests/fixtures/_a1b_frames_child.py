#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Child runner for record_a1b_frames_golden.py.
# Reads JSON from stdin; writes {"frames": [...]} to stdout.
import sys
import os
import json
import random as _random_mod

data = json.loads(sys.stdin.read())
tree = data["tree"]

# sys.path: tree's simulation dir first, then services
_sim_dir = os.path.join(tree, "services", "simulation")
_svc_dir = os.path.join(tree, "services")
for _d in (_sim_dir, _svc_dir):
    if _d not in sys.path:
        sys.path.insert(0, _d)

# Seed random for determinism
_random_mod.seed(42)

# Patch time.sleep and time.time
import time as _time_mod
_FIXED_TS = 1704067200.0   # 2024-01-01T00:00:00Z
_time_mod.sleep = lambda s: None
_time_mod.time = lambda: _FIXED_TS

# Suppress print output from rts module
import io as _io
_real_stdout = sys.stdout
sys.stdout = _io.StringIO()

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("AWS_REGION", "us-west-2")

import realtime_telemetry_simulator as rts  # noqa: E402
from can_encoder import CANEncoder  # noqa: E402

# Restore stdout
sys.stdout = _real_stdout

assert tree in rts.__file__, (
    "wrong tree: rts.__file__=%r not under %r" % (rts.__file__, tree)
)

# Vehicle info (ICE, 2 trips)
_VEHICLE = {
    "vehicleId": "VEH-A1B-GOLD",
    "vin": "MRDNA1BGOLD00001",
    "make": "Meridian",
    "model": "Azimuth",
    "mileage": 12000,
    "fuelType": "gasoline",
    "location": {"latitude": 47.6062, "longitude": -122.3321},
}

# A short fixed route for determinism (3 points)
_ROUTE = [
    {"lat": 47.6062, "lng": -122.3321},
    {"lat": 47.6162, "lng": -122.3421},
    {"lat": 47.6262, "lng": -122.3521},
]


def _make_gen(trips_state):
    '''Deterministic generator: drives one trip through _ROUTE per call sequence.

    trips_state["n"] counts total generate_telemetry_data calls globally.
    Each trip: route_index 0..len-1 (drive), then len-1 again (final ignition-off).
    '''
    def gen(_self, vehicle, vs, force=False, parked=False):
        trips_state["n"] += 1
        # What each tick sees of the state A1b may touch (safety pin, forced events).
        _gen_calls.append({
            "n": trips_state["n"],
            "safety_rate": getattr(vs, "safety_rate", None),
            "force_safety_event": getattr(vs, "force_safety_event", None),
        })
        if not vs.route:
            vs.route = list(_ROUTE)
            vs.route_index = 0
            vs.trip_started = True
            vs.engine_on = True
        else:
            vs.route_index = min(vs.route_index + 1, len(vs.route) - 1)
        ignition_on = vs.route_index < len(vs.route) - 1
        return {
            "ignitionOn": ignition_on,
            "speed": 30.0 if ignition_on else 0.0,
            "timestamp": int(_FIXED_TS * 1000) + trips_state["n"] * 1000,
            "lat": vs.route[vs.route_index]["lat"],
            "lng": vs.route[vs.route_index]["lng"],
            "heading": 10.0,
            "engineEvent": "ENGINE_START" if trips_state["n"] == 1 else (
                "ENGINE_STOP" if not ignition_on else None
            ),
        }
    return gen


# Captured frames
_sent_frames = []
_gen_calls = []


class _RecWriter:
    channel = "vcan0"

    def send(self, frames):
        for f in frames:
            _sent_frames.append({
                "arbitration_id": f.arbitration_id,
                "data": bytes(f.data).hex(),
            })


# Build PresenceLoop
sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
sim.mode = "can"
sim.running = True
sim.telemetry_interval = 15
sim.iot_rule_name = "test_rule"
sim.charge_plan = None
sim._last_telemetry = {}
sim.can_encoder = CANEncoder()
sim.can_writer = _RecWriter()
sim.can_writers = {}
sim.scenario_name = None
sim.scenario_seed = 0

pl = rts.PresenceLoop.__new__(rts.PresenceLoop)
pl._simulator = sim
pl._vehicle_id = _VEHICLE["vehicleId"]
pl.vehicle_state = rts.VehicleState()
pl._vehicle = _VEHICLE
pl._force_maintenance_alert = False
pl._trip_uds_overlay = {}

# MagicMock-like mqtt client
class _FakeMQTT:
    disconnected = False
    def publish(self, *a, **k):
        class _R:
            rc = 0
        return _R()

pl._mqtt_client = _FakeMQTT()
pl._current_sim_id = "a1b-gold-01"
pl._simulations_table = lambda: None

# Suppress rts print output during run_trips
sys.stdout = _io.StringIO()
trips_state = {"n": 0}

from unittest.mock import patch as _patch
with _patch.object(
    rts.RealtimeTelemetrySimulator,
    "generate_telemetry_data",
    _make_gen(trips_state),
):
    # An ordinary intent WITHOUT realisticBus (the UI's default safety rate), resolved,
    # applied and restored the way PresenceLoop.run does around run_trips.
    _intent = {
        "simulationId": "a1b-gold-01", "routeLength": 10, "safetyRate": "0.15",
        "safetyScenarios": [], "maintenanceScenarios": [], "tripMiles": "3",
    }
    _overrides, _catalog = pl._resolve_trip_overrides(_intent)
    _snap = pl._snapshot_sim_attrs()
    pl._apply_trip_overrides(_overrides)
    try:
        pl.run_trips(2)
    finally:
        pl._restore_trip_overrides(_snap)

sys.stdout = _real_stdout

# Output
print(json.dumps({
    "frames": _sent_frames,
    "gen_calls": _gen_calls,
    "overrides": {k: (v if isinstance(v, (int, float, str, bool, type(None))) else repr(v))
                  for k, v in sorted(_overrides.items())},
    "catalog": [repr(c) for c in _catalog],
    "after": {"sim_safety_rate": getattr(sim, "safety_rate", None),
              "vs_safety_rate": getattr(pl.vehicle_state, "safety_rate", None)},
}, sort_keys=True))
