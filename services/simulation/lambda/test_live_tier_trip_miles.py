"""Live-tier day-1 finding F3 (ADP stage 2 task 6.6a): a drive's planned miles reach the simulator.

The planner writes ``plannedMiles`` on every drive item; the starter passes it as
``--trip-miles`` and the sim API's live-tier allowlist bounds it. Before 6.6a the
starter passed only ``routeLength``, so a trip's distance was random (1.5-6.5 km on
2026-10-15 against 13.7 km planned).

Each test was seen failing on its own assertion on CMS main 52f26e1f1.

Run:
    cd services/simulation
    ../../.venv/bin/python -m pytest lambda/test_live_tier_trip_miles.py -v
"""
from __future__ import annotations

import json
import os
import sys

import pytest

os.environ.setdefault("ECS_CLUSTER", "test-cluster")
os.environ.setdefault("WORKER_TASK_DEF", "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-worker:1")
os.environ.setdefault("WORKER_SUBNETS", "subnet-aaa")
os.environ.setdefault("WORKER_SECURITY_GROUP", "sg-zzz")
os.environ.setdefault("SIMULATIONS_TABLE", "cms-test-simulations")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("FWE_TASK_DEF", "cms-test-fwe-agent")
os.environ.setdefault("FWE_SIM_TASK_DEF", "cms-test-fwe-simulator")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
_SIM_DIR = os.path.normpath(os.path.join(HERE, ".."))
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

import simulation_lambda as sl  # noqa: E402
import live_tier_handlers as lth  # noqa: E402


def _item(**extra):
    item = {
        "vehicleId": "VEH-TEST-MILES", "vin": "MRDTESTMILES00001", "planDate": "2026-10-16",
        "sk": "VEH-TEST-MILES#000", "fleetId": "demo-lastmile-delivery", "mode": "mqtt_direct",
        "trips": 1, "routeLength": 60, "safetyRate": 0.03, "minSocPct": 20,
        "cityLat": 47.6062, "cityLng": -122.3321, "batteryCapacityKwh": 75.0,
    }
    item.update(extra)
    return item


def _extra_args(monkeypatch, item):
    captured = {}

    def fake_start(config, *, live_tier=None):
        captured["live_tier"] = live_tier
        return {"statusCode": 200, "body": json.dumps({"success": True, "simulation_id": "s1", "task_arn": "t1"})}

    monkeypatch.setattr(sl, "_start", fake_start)
    lth.LiveTierStarter().start_drive(item)
    return captured["live_tier"]["extra_args"]


class TestStarterPassesPlannedMiles:

    def test_planned_miles_become_trip_miles(self, monkeypatch):
        ea = _extra_args(monkeypatch, _item(plannedMiles=8.5))
        assert "--trip-miles" in ea
        assert float(ea[ea.index("--trip-miles") + 1]) == 8.5

    def test_no_planned_miles_no_flag(self, monkeypatch):
        ea = _extra_args(monkeypatch, _item())
        assert "--trip-miles" not in ea

    def test_starter_output_passes_the_allowlist(self, monkeypatch):
        ea = _extra_args(monkeypatch, _item(plannedMiles=12.5, startSocPct=40.33))
        assert sl._validate_live_tier_extra_args(ea) is None


class TestAllowlistBoundsTripMiles:

    @pytest.mark.parametrize("val", ["8.5", "0.5", "100", "12.5"])
    def test_in_bounds_accepted(self, val):
        assert sl._validate_live_tier_extra_args(["--trip-miles", val]) is None

    @pytest.mark.parametrize("val", ["0", "-1", "100.1", "1e9", "nan", "inf", "abc", ""])
    def test_out_of_bounds_refused(self, val):
        r = sl._validate_live_tier_extra_args(["--trip-miles", val])
        assert r is not None and r["statusCode"] == 400, f"{val!r} accepted"

    def test_missing_value_refused(self):
        r = sl._validate_live_tier_extra_args(["--trip-miles"])
        assert r is not None and r["statusCode"] == 400


class TestBoundCoversThePlanner:
    """The allowlist's upper bound must cover the longest drive the planner can write
    (review 6.6a c1 S10): a row above it would turn every such drive into a 400 at start."""

    def test_longest_planned_trip_within_bound(self):
        from live_tier.planner import load_duty_cycle
        dc = load_duty_cycle()
        rows = [r for r in dc.values() if isinstance(r, dict) and "miles_per_trip" in r]
        assert rows, "duty cycle has no rows"
        # A booking holding one trip gets trips_per_day x miles_per_trip (planner rental split).
        longest = max(float(r["trips_per_day"]) * float(r["miles_per_trip"]) for r in rows)
        assert longest <= sl._LIVE_TIER_TRIP_MILES_MAX, (longest, sl._LIVE_TIER_TRIP_MILES_MAX)
