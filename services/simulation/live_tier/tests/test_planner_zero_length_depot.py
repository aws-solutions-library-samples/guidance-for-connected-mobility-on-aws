# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The planner never plans a depot session shorter than DEPOT_MIN_SESSION_S.

Issue 2026-10-17-planner-zero-length-depot-session: a top-up whose whole-second duration
rounded to 0 was planned with endAt == startAt; charging_session_writer.build_session refuses
it, so the dispatcher marked the item FAILED. The grid below (the one that found it) held one
such item: a demo-lastmile-delivery vehicle on 2026-11-23.

Run from services/:  python -m pytest simulation/live_tier/tests/test_planner_zero_length_depot.py
"""
from __future__ import annotations

import datetime
import importlib
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(_HERE))))  # services/

cw = importlib.import_module("simulation.live_tier.charging_session_writer")
planner = importlib.import_module("simulation.live_tier.planner")

LOCATIONS = {
    "demo-field-service": {"locationId": "loc-fs", "latitude": 41.85,
                           "longitude": -87.65, "timeZone": "America/Chicago"},
    "demo-lastmile-delivery": {"locationId": "loc-lm", "latitude": 47.61,
                               "longitude": -122.33, "timeZone": "America/Los_Angeles"},
}


def _grid():
    start = datetime.date(2026, 10, 1)
    for fleet, loc in LOCATIONS.items():
        for n in range(5):
            vehicle = {"vehicleId": f"VEH-{fleet[5:9]}-{n}", "vin": f"VIN{fleet[5:9]}{n:05d}",
                       "fleetId": fleet, "fuelType": "electric", "batteryCapacityKwh": 75.0}
            for k in range(60):
                d = (start + datetime.timedelta(days=k)).isoformat()
                yield vehicle, d, planner.plan_vehicle_day(vehicle, d, location=LOCATIONS[fleet],
                                                           is_fwe=False)


def _seconds(item):
    ts = lambda v: datetime.datetime.fromisoformat(v.replace("Z", "+00:00"))  # noqa: E731
    return (ts(item["endAt"]) - ts(item["startAt"])).total_seconds()


def test_the_minimum_is_one_minute():
    assert planner.DEPOT_MIN_SESSION_S == 60


def test_every_planned_depot_session_is_long_enough_and_writable():
    depots = [i for _, _, items in _grid() for i in items if i["kind"] == "depot_session"]
    assert len(depots) > 100
    short = [(i["vehicleId"], i["planDate"], _seconds(i)) for i in depots
             if _seconds(i) < planner.DEPOT_MIN_SESSION_S]
    assert short == []
    for i in depots:
        cw.session_from_plan_item(i)  # raises on a session build_session would refuse


def test_the_day_that_held_the_zero_length_session_now_plans_none():
    """VEH-last-3 on 2026-11-23 ends the day a hair under its next-day target (66.4 % both,
    rounded): the old planner gave it a 0 s depot item at 2026-11-24T03:00:00Z. Now it plans
    none, and the rest of the day is unchanged."""
    for vehicle, d, items in _grid():
        if vehicle["vehicleId"] == "VEH-last-3" and d == "2026-11-23":
            assert [i for i in items if i["kind"] == "depot_session"] == []
            assert any(i["kind"] == "drive" for i in items)
            return
    raise AssertionError("grid lost VEH-last-3 on 2026-11-23")
