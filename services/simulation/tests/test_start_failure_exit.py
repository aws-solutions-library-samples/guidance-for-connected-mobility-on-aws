# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A run whose every vehicle thread dies before it starts exits non-zero.

Issue: issues/2026-10-07-fleet-map-locations-route-times-out/ (sim 44f5fc0e: no IoT
certificate for any of its three vehicles; every MQTT client failed; the worker
returned normally, exited 0, and the run was recorded `completed`).

The simulation Lambda records a STOPPED task whose container exited non-zero as
`failed` (``lambda/test_sim_stopped_outcome.py``); these tests pin the worker side.
"""
import os
import sys
import threading
import types
from unittest.mock import MagicMock, patch

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

import realtime_telemetry_simulator as rts  # noqa: E402

VEHICLES = [{"vehicleId": "VEH-T-1", "vin": "VIN1"}, {"vehicleId": "VEH-T-2", "vin": "VIN2"}]


def _bare_simulator():
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
    sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.logger = MagicMock()
    sim.simulation_threads = []
    sim.running = False
    sim.route_length = 5
    sim.telemetry_interval = 1
    sim.skip_mqtt = False
    sim.commands_mqtt = False
    # __init__'s default. start_simulation reads it since critical events 2b (the shared CAN
    # writer refusal); a fake without it raises AttributeError before any thread starts.
    sim.mode = "mqtt_direct"
    return sim


class TestStartSimulation:
    def test_every_thread_failing_sets_start_failed(self):
        sim = _bare_simulator()
        # What simulate_vehicle_telemetry does when create_mqtt_client fails:
        # log and return at once.
        sim.simulate_vehicle_telemetry = lambda *a, **k: None
        with patch.object(rts.time, "sleep", lambda *_: None):
            sim.start_simulation(trips_per_vehicle=1, vehicles=VEHICLES)
        assert sim.start_failed is True

    def test_a_thread_that_starts_does_not_set_start_failed(self):
        sim = _bare_simulator()
        release = threading.Event()
        sim.simulate_vehicle_telemetry = lambda *a, **k: release.wait(5)
        threading.Timer(0.3, release.set).start()
        with patch.object(rts.time, "sleep", lambda *_: None):
            sim.start_simulation(trips_per_vehicle=1, vehicles=VEHICLES)
        assert getattr(sim, "start_failed", False) is False


def _run_main(start_failed):
    fake_sim = MagicMock()
    fake_sim.table_names = {}

    def start(**_kw):
        if start_failed:
            fake_sim.start_failed = True

    fake_sim.start_simulation.side_effect = start
    catalog_mod = types.ModuleType("event_catalog_driver")
    driver = MagicMock()
    driver.get_safe_ranges.return_value = {}
    catalog_mod.EventCatalogDriver = MagicMock(return_value=driver)
    argv = ["realtime_telemetry_simulator.py", "--trips", "1", "--no-cleanup",
            "--vehicle-config", '[{"vehicleId": "VEH-T-1", "vin": "VIN1"}]']
    with patch.object(sys, "argv", argv), \
            patch.dict(os.environ, {"DEPLOYMENT_STAGE": "test"}), \
            patch.dict(sys.modules, {"event_catalog_driver": catalog_mod}), \
            patch.object(rts, "RealtimeTelemetrySimulator", MagicMock(return_value=fake_sim)), \
            patch.object(rts.signal, "signal", lambda *a: None):
        rts.main()
    return fake_sim


class TestMainExitCode:
    def test_start_failure_exits_with_the_start_failed_code(self):
        with pytest.raises(SystemExit) as exc:
            _run_main(start_failed=True)
        assert exc.value.code == rts.START_FAILED_EXIT_CODE
        assert rts.START_FAILED_EXIT_CODE != 0

    def test_a_run_that_started_returns_normally(self):
        fake_sim = _run_main(start_failed=False)
        fake_sim.start_simulation.assert_called_once()
