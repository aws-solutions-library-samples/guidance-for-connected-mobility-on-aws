# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for --exit-after-trips in simulate_vehicle_telemetry (MQTT mode).

Finding B2-C1 (review-g6-B-cycle2.md): after `--trips 1` the simulator
enters the unbounded presence idle loop; nothing in the live tier stops the
Fargate task.  Fix: when exit_after_trips is set on the simulator instance,
simulate_vehicle_telemetry calls presence_loop.shutdown() and returns
instead of calling presence_loop.run().

Both tests are seen failing on the old code first (before the fix).

Run:
    cd services/simulation
    ../../.venv/bin/python -m pytest tests/test_live_tier_exit_after_trips_simulator.py -v
"""
from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch, call

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")

import realtime_telemetry_simulator as rts  # noqa: E402

_VEHICLE = {
    "vehicleId": "VEH-EXIT-TEST",
    "make": "Meridian",
    "model": "Azimuth",
    "mileage": 5000,
    "fuelType": "electric",
    "location": {"latitude": 33.749, "longitude": -84.388},
}


# ── Helper: build a minimal simulator suitable for MQTT-mode testing ──────────

def _make_sim(*, exit_after_trips: bool = False):
    """Build a minimal RealtimeTelemetrySimulator in mqtt_direct mode."""
    with patch("realtime_telemetry_simulator._spawn_uds_responder"):
        sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)

    sim.mode = "mqtt_direct"
    sim.running = True
    sim.vehicle_states = {}
    sim.presence_loops = {}
    sim.simulation_threads = []
    sim.logger = MagicMock()
    sim.route_length = 10
    sim.city_lat = sim.city_lng = 33.749
    sim.current_city = "ATLANTA"
    sim.telemetry_interval = 15
    sim.iot_rule_name = "test_rule"
    sim.iot_endpoint = "test.iot.example.com"
    sim.skip_mqtt = False   # MQTT mode — PresenceLoop will be instantiated
    sim.commands_mqtt = False

    # Forced-alert defaults (all off)
    for attr in (
        "force_tire_blowout", "force_engine_overheat", "force_battery_critical",
        "force_brake_failure", "force_oil_pressure_low", "force_hv_battery_degradation",
        "tire_slow_leak", "tire_pressure_imbalance",
    ):
        setattr(sim, attr, False)
    sim.force_safety_event = None
    sim.safety_rate = 0.02
    sim.progressive_degradation = False
    sim.random_maintenance_rate = 0.0
    sim.min_soc = None
    sim.start_soc = None
    sim.charge_plan = None

    # The flag under test
    sim.exit_after_trips = exit_after_trips

    sim.generate_route_points = lambda lat, lon, num_points=20: [
        {"lat": lat + i * 1e-4, "lng": lon} for i in range(max(2, num_points))
    ]
    return sim


def _run_one_trip(sim):
    """Run simulate_vehicle_telemetry with all heavy deps mocked.

    Returns the fake PresenceLoop mock so the caller can assert on it.

    Setup:
    * PresenceLoop is patched at module level → returns a controllable MagicMock.
    * create_mqtt_connection returns a fake MQTT client.
    * The fake client's connect() side-effect fires on_connect immediately,
      setting connected=True so the connection wait exits at once.
    * generate_telemetry_data immediately puts the vehicle state at the end of
      its route with trip_started=True, so the trip loop completes after one tick.
    * compress_telemetry, publish_heartbeat and time.sleep are no-ops.
    """
    fake_presence_loop = MagicMock()
    fake_presence_loop.shutdown.return_value = None
    # run() would block in real code; the mock returns immediately.

    fake_client = MagicMock()
    fake_client.subscribe.return_value = (0, 1)  # (MQTT_ERR_SUCCESS, mid)

    # Auto-fire on_connect when connect() is called.  By this point the real
    # on_connect closure has already been assigned to fake_client.on_connect
    # (the code sets `mqtt_client.on_connect = on_connect` before calling
    # `mqtt_client.connect()`), so calling it here sets connected=True inside
    # the enclosing simulate_vehicle_telemetry scope.
    def _auto_on_connect(host, port, keepalive=300):
        fake_client.on_connect(fake_client, None, {"session_present": False}, 0)

    fake_client.connect.side_effect = _auto_on_connect

    # generate_telemetry_data: set vehicle_state to trip-end on first call so
    # the while loop detects completion immediately.
    call_idx = [0]

    def _fake_gen_telemetry(vehicle, vehicle_state, force=False):
        call_idx[0] += 1
        vehicle_state.trip_started = True
        vehicle_state.route = [{"lat": 33.749, "lng": -84.388}] * 2
        vehicle_state.route_index = 1   # at last index → trip-complete check passes
        return {"ignitionOn": True, "timestamp": 1_000_000 + call_idx[0], "speed": 0}

    with patch("realtime_telemetry_simulator.PresenceLoop",
               return_value=fake_presence_loop) as _pl_cls, \
         patch.object(sim, "create_mqtt_connection", return_value=fake_client), \
         patch.object(sim, "generate_telemetry_data", side_effect=_fake_gen_telemetry), \
         patch.object(sim, "compress_telemetry", return_value=b"{}"), \
         patch.object(sim, "publish_heartbeat", return_value=None), \
         patch("realtime_telemetry_simulator.time") as mock_time:

        # time.time() must return increasing values so wait loops can exit.
        _t = [0.0]
        def _mono():
            _t[0] += 100.0   # each call is 100 s in the future → timeouts expire
            return _t[0]
        mock_time.time.side_effect = _mono
        mock_time.sleep.return_value = None

        sim.simulate_vehicle_telemetry(_VEHICLE, trips_count=1)

    return fake_presence_loop


# ── Tests ─────────────────────────────────────────────────────────────────────


class TestExitAfterTripsBehavior:
    """simulate_vehicle_telemetry must honour exit_after_trips (B2-C1)."""

    def test_with_flag_shutdown_called_run_never_called(self):
        """With exit_after_trips=True: shutdown() called once, run() never.

        FAILS on old code (which enters presence_loop.run unconditionally);
        PASSES on the fixed code.
        """
        sim = _make_sim(exit_after_trips=True)
        presence_loop = _run_one_trip(sim)

        presence_loop.run.assert_not_called()
        presence_loop.shutdown.assert_called_once()

    def test_without_flag_run_called(self):
        """Without exit_after_trips: run() is called (baseline unchanged)."""
        sim = _make_sim(exit_after_trips=False)
        presence_loop = _run_one_trip(sim)

        presence_loop.run.assert_called_once()



# ── S3-2: CLI → main() wiring ─────────────────────────────────────────────────

def _run_main_capturing_sim(argv_extra):
    """Run rts.main() with extra argv; return the captured simulator mock.

    Mirrors _run_main from tests/test_start_failure_exit.py (same patches).
    """
    import types as _types

    fake_sim = MagicMock()
    fake_sim.table_names = {}

    catalog_mod = _types.ModuleType("event_catalog_driver")
    driver = MagicMock()
    driver.get_safe_ranges.return_value = {}
    catalog_mod.EventCatalogDriver = MagicMock(return_value=driver)

    base_argv = [
        "realtime_telemetry_simulator.py",
        "--trips", "1",
        "--no-cleanup",
        "--vehicle-config", '[{"vehicleId": "VEH-CLI-T", "vin": "VIN-CLI-T"}]',
    ]
    with patch.object(sys, "argv", base_argv + list(argv_extra)), \
            patch.dict(os.environ, {"DEPLOYMENT_STAGE": "test"}), \
            patch.dict(sys.modules, {"event_catalog_driver": catalog_mod}), \
            patch.object(rts, "RealtimeTelemetrySimulator", MagicMock(return_value=fake_sim)), \
            patch.object(rts.signal, "signal", lambda *a: None):
        rts.main()

    return fake_sim


class TestExitAfterTripsCliArgParsing:
    """main() must wire --exit-after-trips from argparse to simulator.exit_after_trips (S3-2).

    Catches:
      S3-M1 (``simulator.exit_after_trips = False`` hardcoded):
          test_with_flag sees False, not True → AssertionError.
      S3-M2 (argparse add_argument line deleted):
          parse_args rejects --exit-after-trips → SystemExit(2) → test fails.
    """

    def test_with_flag_sets_exit_after_trips_true(self):
        """main() with the live-tier argv (including --exit-after-trips) → True."""
        # Mirror the exact flags that live_tier_handlers.start_drive passes so
        # every allowlisted flag is proved parseable.
        argv_extra = [
            "--exit-after-trips",
            "--min-soc", "20.0",
            "--random-maintenance-rate", "0",
            "--no-progressive-degradation",
            "--city-lat", "33.749",
            "--city-lng", "-84.388",
        ]
        fake_sim = _run_main_capturing_sim(argv_extra)
        assert fake_sim.exit_after_trips is True, (
            f"expected True, got {fake_sim.exit_after_trips!r} — "
            "argparse --exit-after-trips line or main() wiring may be missing"
        )

    def test_without_flag_sets_exit_after_trips_false(self):
        """main() without --exit-after-trips → exit_after_trips is False."""
        fake_sim = _run_main_capturing_sim([])
        assert fake_sim.exit_after_trips is False, (
            f"expected False, got {fake_sim.exit_after_trips!r}"
        )
