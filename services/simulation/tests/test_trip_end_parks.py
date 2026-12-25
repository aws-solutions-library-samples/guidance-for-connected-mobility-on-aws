# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A finished trip leaves the car at speed 0, and SOVD reads know the car's powertrain.

Issue: issues/2026-11-11-dl1-n1-diagnostics-session-detail/ (S1 and C3 wiring).

S1: after the LAST trip neither trip loop called ``vehicle_state.reset()``, so
``last_speed`` kept the last driving tick's speed and ``run_routine`` refused a
park-only routine on a parked car ("The vehicle is moving (speed 33.5)") until the
agent restarted. Both loops are covered: ``PresenceLoop.run_trips`` (a drive on an
already-running agent, the dl1 case) and ``simulate_vehicle_telemetry``'s bounded loop
(a fresh launch).

C3 wiring: ``on_sovd`` passes ``powertrain`` ('ev' / 'ice', from the vehicle's
registry fuelType) to ``_handle_sovd``, which picks the freeze-frame table with it.

Mutants (each caught by the named test):
  M1 drop ``vs.last_speed = 0`` after the final frame in run_trips, keep the later one
     -> test_presence_loop_broadcast_window_reads_parked (speed seen during the
        ignition-off broadcast)
  M2 drop the ``vs.last_speed = 0`` before on_trip_complete
     -> test_presence_loop_final_frame_failure_still_parks
  M3 drop ``vehicle_state.last_speed = 0`` in simulate_vehicle_telemetry
     -> test_fresh_launch_last_trip_parks
  M4 on_sovd passes no powertrain (or 'ice' for every car)
     -> test_on_sovd_passes_ev_powertrain_for_electric_car

Run: PYTHONPATH=services .venv/bin/python -m pytest -q services/simulation/tests/test_trip_end_parks.py
"""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")

import realtime_telemetry_simulator as rts  # noqa: E402

_EV = {
    "vehicleId": "VEH-PARK-TEST",
    "vin": "MRDPARKTEST000001",
    "make": "Meridian",
    "model": "Azimuth",
    "mileage": 5000,
    "fuelType": "electric",
    "location": {"latitude": 45.52, "longitude": -122.68},
}
_ICE = dict(_EV, vehicleId="VEH-PARK-ICE", vin="MRDPARKTEST000002", fuelType="gasoline")

_DRIVING_SPEED = 33.5
_ABS_PUMP = {"command_type": "run_routine", "routine_id": "abs_pump_cycle",
             "correlation_id": "c-park"}


def _routine_is_refused_as_moving(vehicle_state) -> bool:
    out = rts.run_routine(dict(_ABS_PUMP), vehicle_state, MagicMock(), _EV["vehicleId"], _EV["vin"])
    return out.get("status") == rts._REFUSED_STATUS_MOVING


# ── PresenceLoop.run_trips (drive on a running agent) ──────────────────────────

def _presence_loop(mode="mqtt_direct"):
    sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.mode = mode
    sim.running = True
    sim.telemetry_interval = 15
    sim.iot_rule_name = "test_rule"
    sim.charge_plan = None
    sim._last_telemetry = {}
    pl = rts.PresenceLoop.__new__(rts.PresenceLoop)
    pl._simulator = sim
    pl._vehicle_id = _EV["vehicleId"]
    pl.mode = mode
    pl.vehicle_state = rts.VehicleState()
    pl.vehicle_state.route = [{"lat": 45.52, "lng": -122.68}, {"lat": 45.53, "lng": -122.69},
                              {"lat": 45.54, "lng": -122.70}]
    pl.vehicle_state.trip_started = True
    pl.vehicle_state.engine_on = True
    pl._vehicle = _EV
    pl._force_maintenance_alert = False
    pl._trip_uds_overlay = {}
    pl._mqtt_client = MagicMock()
    pl._mqtt_client.disconnected = False
    pl._mqtt_client.publish.return_value = MagicMock(rc=0)
    return pl


def _driving_then_done(final_raises=False, on_final=None):
    """Tick 1 drives at _DRIVING_SPEED; tick 2 reaches the route's end; tick 3 is the final frame."""
    calls = [0]

    def gen(_self, vehicle, vs, force=False, parked=False):
        calls[0] += 1
        if calls[0] == 1:
            vs.route_index = 0
            return {"ignitionOn": True, "speed": _DRIVING_SPEED, "timestamp": 1000}
        if calls[0] == 2:
            vs.route_index = len(vs.route) - 1
            return {"ignitionOn": True, "speed": 0, "timestamp": 2000}
        if final_raises:
            raise RuntimeError("final frame failed")
        return {"ignitionOn": False, "speed": 0, "timestamp": 3000}
    return gen


def test_presence_loop_last_trip_parks():
    pl = _presence_loop()
    with patch.object(rts.RealtimeTelemetrySimulator, "generate_telemetry_data", _driving_then_done()), \
         patch.object(rts.RealtimeTelemetrySimulator, "compress_telemetry", return_value=b"{}"), \
         patch("time.sleep"):
        pl.run_trips(1)
    assert pl.vehicle_state.last_speed == 0
    assert not _routine_is_refused_as_moving(pl.vehicle_state)


def test_presence_loop_broadcast_window_reads_parked():
    """During the 3 x 3 s ignition-off CAN broadcast the car is already parked."""
    pl = _presence_loop(mode="can")
    seen = []

    def publish_can(_self, vehicle_id, telemetry, client):
        seen.append(pl.vehicle_state.last_speed)

    with patch.object(rts.RealtimeTelemetrySimulator, "generate_telemetry_data", _driving_then_done()), \
         patch.object(rts.RealtimeTelemetrySimulator, "publish_can", publish_can), \
         patch("time.sleep"):
        pl.run_trips(1)
    # The first publish is the driving tick (speed still the driving speed); every
    # publish after it is the final ignition-off broadcast.
    assert seen[0] == _DRIVING_SPEED
    assert seen[1:] and all(s == 0 for s in seen[1:]), seen


def test_presence_loop_final_frame_failure_still_parks():
    pl = _presence_loop()
    with patch.object(rts.RealtimeTelemetrySimulator, "generate_telemetry_data",
                      _driving_then_done(final_raises=True)), \
         patch.object(rts.RealtimeTelemetrySimulator, "compress_telemetry", return_value=b"{}"), \
         patch("time.sleep"):
        pl.run_trips(1)
    assert pl.vehicle_state.last_speed == 0


def test_presence_loop_driving_tick_still_records_speed():
    """Control: the fix parks the car at the trip's end only; a driving tick keeps its speed.

    ``running = False`` only ends the test mid-trip. What a /stop in the middle of a drive should
    leave is outside this issue (review c1 suggestion, noted in the issue summary).
    """
    pl = _presence_loop()
    calls = [0]

    def gen(_self, vehicle, vs, force=False, parked=False):
        calls[0] += 1
        if calls[0] >= 2:
            pl._simulator.running = False   # stop mid-trip, before the route's end
        vs.route_index = 0
        return {"ignitionOn": True, "speed": _DRIVING_SPEED, "timestamp": 1000 * calls[0]}

    with patch.object(rts.RealtimeTelemetrySimulator, "generate_telemetry_data", gen), \
         patch.object(rts.RealtimeTelemetrySimulator, "compress_telemetry", return_value=b"{}"), \
         patch("time.sleep"):
        pl.run_trips(1)
    assert pl.vehicle_state.last_speed == _DRIVING_SPEED
    assert _routine_is_refused_as_moving(pl.vehicle_state)


# ── simulate_vehicle_telemetry (fresh launch) ──────────────────────────────────

def _fresh_sim():
    sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.mode = "mqtt_direct"
    sim.running = True
    sim.vehicle_states = {}
    sim.presence_loops = {}
    sim.simulation_threads = []
    sim.logger = MagicMock()
    sim.route_length = 10
    sim.city_lat = sim.city_lng = 45.52
    sim.current_city = "PORTLAND"
    sim.telemetry_interval = 15
    sim.iot_rule_name = "test_rule"
    sim.iot_endpoint = "test.iot.example.com"
    sim.skip_mqtt = False
    sim.commands_mqtt = False
    for attr in ("force_tire_blowout", "force_engine_overheat", "force_battery_critical",
                 "force_brake_failure", "force_oil_pressure_low", "force_hv_battery_degradation",
                 "tire_slow_leak", "tire_pressure_imbalance"):
        setattr(sim, attr, False)
    sim.force_safety_event = None
    sim.safety_rate = 0.0
    sim.progressive_degradation = False
    sim.random_maintenance_rate = 0.0
    sim.min_soc = None
    sim.start_soc = None
    sim.charge_plan = None
    sim.exit_after_trips = True
    sim.generate_route_points = lambda lat, lon, num_points=20: [
        {"lat": lat + i * 1e-4, "lng": lon} for i in range(max(2, num_points))]
    return sim


def _run_fresh(sim, vehicle):
    fake_pl = MagicMock()
    fake_pl.shutdown.return_value = None
    fake_client = MagicMock()
    fake_client.subscribe.return_value = (0, 1)
    fake_client.publish.return_value = MagicMock(rc=0)

    def _auto_on_connect(host, port, keepalive=300):
        fake_client.on_connect(fake_client, None, {"session_present": False}, 0)
    fake_client.connect.side_effect = _auto_on_connect

    calls = [0]

    def gen(vehicle, vs, force=False):
        calls[0] += 1
        vs.route = [{"lat": 45.52, "lng": -122.68}] * 3
        vs.trip_started = True
        if calls[0] == 1:
            vs.route_index = 0
            return {"ignitionOn": True, "speed": _DRIVING_SPEED, "timestamp": 1000,
                    "lat": 45.52, "lng": -122.68}
        vs.route_index = 2
        return {"ignitionOn": calls[0] == 2, "speed": 0, "timestamp": 1000 * calls[0],
                "lat": 45.52, "lng": -122.68}

    with patch("realtime_telemetry_simulator.PresenceLoop", return_value=fake_pl), \
         patch.object(sim, "create_mqtt_connection", return_value=fake_client), \
         patch.object(sim, "generate_telemetry_data", side_effect=gen), \
         patch.object(sim, "compress_telemetry", return_value=b"{}"), \
         patch.object(sim, "publish_heartbeat", return_value=None), \
         patch("realtime_telemetry_simulator.time") as mock_time:
        t = [0.0]

        def _mono():
            t[0] += 100.0
            return t[0]
        mock_time.time.side_effect = _mono
        mock_time.sleep.return_value = None
        sim.simulate_vehicle_telemetry(vehicle, trips_count=1)
    return fake_client


def test_fresh_launch_last_trip_parks():
    sim = _fresh_sim()
    _run_fresh(sim, _EV)
    vs = sim.vehicle_states[_EV["vehicleId"]]
    assert vs.last_speed == 0
    assert not _routine_is_refused_as_moving(vs)


# ── on_sovd → _handle_sovd powertrain ──────────────────────────────────────────

def _sovd_callback(fake_client):
    for c in fake_client.message_callback_add.call_args_list:
        topic, cb = c.args[0], c.args[1]
        if topic.endswith("/sovd/request"):
            return cb
    raise AssertionError("no SOVD callback registered")


def _thread_kwargs_for(vehicle):
    sim = _fresh_sim()
    client = _run_fresh(sim, vehicle)
    on_sovd = _sovd_callback(client)
    msg = MagicMock()
    msg.topic = f"cms/commands/things/{vehicle['vin']}/executions/e1/sovd/request"
    msg.payload = json.dumps({"command_type": "read_dtcs", "components": ["*"],
                              "include_freeze_frame": True}).encode()
    with patch("realtime_telemetry_simulator.threading.Thread") as thread_cls:
        on_sovd(client, None, msg)
    assert thread_cls.call_args is not None, "on_sovd spawned no worker"
    assert thread_cls.call_args.kwargs["target"] is rts._handle_sovd
    return thread_cls.call_args.kwargs["kwargs"]


def test_on_sovd_passes_ev_powertrain_for_electric_car():
    assert _thread_kwargs_for(_EV).get("powertrain") == "ev"


def test_on_sovd_passes_ice_powertrain_for_gasoline_car():
    assert _thread_kwargs_for(_ICE).get("powertrain") == "ice"
