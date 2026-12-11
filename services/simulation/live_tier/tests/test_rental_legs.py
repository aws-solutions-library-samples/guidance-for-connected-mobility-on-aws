# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A planned trip longer than one simulator run is split into legs, and every leg is
driven in full.

Issue 2026-10-16-long-rental-plans-drive-short (backlog row "Long rental plans short").
One simulator trip is at most 29 minutes of 15 s frames with no hop over 100 km/h, and the
simulator routes a longer plan to 90% of that (27.03 mi), logging a warning, while the
plan keeps its miles. Only rental plans exceed it: a booking of 7.6-10.5 of the 14 duty
hours plans one trip of 27-37.5 mi.

Run from services/:  python -m pytest simulation/live_tier/tests/test_rental_legs.py
"""
from __future__ import annotations

import datetime as dt
import math
import os
import random
import sys
from unittest.mock import patch

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SERVICES = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_SIM = os.path.join(_SERVICES, "simulation")
for _p in (_SERVICES, _SIM):
    if _p not in sys.path:
        sys.path.insert(0, _p)
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")

from simulation.live_tier import planner  # noqa: E402

UTC = dt.timezone.utc
KM_PER_MILE = 1.609344
PLAN_DATE = "2026-10-06"          # a Monday
CHICAGO = dt.timezone(dt.timedelta(hours=-5))   # CDT on 2026-10-06
LOC = {"locationId": "loc-chi-rs", "latitude": 41.88, "longitude": -87.64,
       "timeZone": "America/Chicago"}
RENTAL = "demo-rental-carshare"


def _vehicle(fleet=RENTAL, vid="VEH-RENT-1"):
    return {"vehicleId": vid, "vin": f"VIN-{vid}", "fleetId": fleet,
            "fuelType": "electric", "batteryCapacityKwh": 75.0}


def _booking(start_h: float, end_h: float, vid="VEH-RENT-1"):
    d = dt.date.fromisoformat(PLAN_DATE)
    base = dt.datetime(d.year, d.month, d.day, tzinfo=CHICAGO)
    s = base + dt.timedelta(hours=start_h)
    e = base + dt.timedelta(hours=end_h)
    return {"start_at": s.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_at": e.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "outcome": "fulfilled", "vehicle_id": vid, "location_id": "loc-chi-rs"}


def _drives(items):
    return [i for i in items if i["kind"] == "drive"]


def _ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def _sim_routable_km() -> float:
    """What the simulator routes in full for one trip, from its own budget and cap."""
    import realtime_telemetry_simulator as rts
    with patch("realtime_telemetry_simulator._spawn_uds_responder"):
        sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.telemetry_interval = 15
    _interval, seg_km, max_points = sim._route_budget()
    return rts._ROUTE_CAP_SHARE * (max_points - 1) * seg_km


def _sim_plan(miles: float):
    import realtime_telemetry_simulator as rts
    with patch("realtime_telemetry_simulator._spawn_uds_responder"):
        sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.telemetry_interval = 15
    sim.trip_miles = miles
    return sim._planned_route_plan(60)


def test_the_bound_is_what_the_simulator_routes_in_full():
    cap_mi = _sim_routable_km() / KM_PER_MILE
    assert planner.MAX_MILES_PER_DRIVE <= cap_mi, (planner.MAX_MILES_PER_DRIVE, cap_mi)
    assert planner.MAX_MILES_PER_DRIVE > cap_mi - 0.5, (planner.MAX_MILES_PER_DRIVE, cap_mi)
    target_km, _points = _sim_plan(planner.MAX_MILES_PER_DRIVE)
    assert math.isclose(target_km, planner.MAX_MILES_PER_DRIVE * KM_PER_MILE, rel_tol=1e-12)


def test_an_eight_hour_booking_is_two_legs_that_add_up_to_its_miles():
    """10:00-18:00 local: 8 of 14 duty hours -> one 28.57 mi trip before the fix."""
    items = planner.plan_vehicle_day(_vehicle(), PLAN_DATE, location=LOC, is_fwe=False,
                                     bookings=[_booking(10, 18)])
    drives = _drives(items)
    expected = 2 * 25 * (8 / 14)
    assert len(drives) == 2, [d["plannedMiles"] for d in drives]
    assert [float(d["plannedMiles"]) for d in drives] == [round(expected / 2, 3)] * 2
    assert math.isclose(sum(float(d["plannedMiles"]) for d in drives), expected, abs_tol=0.002)
    b0, b1 = _ts(_booking(10, 18)["start_at"]), _ts(_booking(10, 18)["end_at"])
    first, second = sorted(drives, key=lambda d: d["startAt"])
    assert b0 <= _ts(first["startAt"]) and _ts(second["endAt"]) <= b1, (first, second)
    gap = (_ts(second["startAt"]) - _ts(first["endAt"])).total_seconds()
    assert gap >= planner.LEG_GAP_S, gap
    for d in drives:
        assert d["trips"] == planner.TRIPS_PER_DRIVE_ITEM


def test_every_leg_is_routed_in_full_by_the_simulator():
    items = planner.plan_vehicle_day(_vehicle(), PLAN_DATE, location=LOC, is_fwe=False,
                                     bookings=[_booking(9, 19)])
    drives = _drives(items)
    assert drives
    for d in drives:
        miles = float(d["plannedMiles"])
        target_km, _points = _sim_plan(miles)
        assert math.isclose(target_km, miles * KM_PER_MILE, rel_tol=1e-12), (miles, target_km)


def _random_day(seed: int):
    """One or two fulfilled bookings inside local 08:00-19:00 (none clipped at the UTC
    day's end). A single booking of 7.6-10.5 h plans one trip over the bound."""
    rng = random.Random(seed)
    if rng.random() < 2 / 3:
        length = rng.uniform(3, 11)
        start = rng.uniform(8, 19 - length)
        segs = [(start, start + length)]
    else:
        l1, l2 = rng.uniform(3, 5), rng.uniform(3, 5)
        s1 = rng.uniform(8, 19 - l1 - l2 - 0.5)
        s2 = rng.uniform(s1 + l1 + 0.1, 19 - l2)
        segs = [(s1, s1 + l1), (s2, s2 + l2)]
    return [_booking(a, b) for a, b in segs], segs


_SEEDS = range(24)


def test_the_random_days_include_split_trips():
    """Anti-vacuity: enough of the random days plan a trip over the bound."""
    over = 0
    for seed in _SEEDS:
        _b, segs = _random_day(seed)
        if len(segs) == 1 and 2 * 25 * (segs[0][1] - segs[0][0]) / 14 > planner.MAX_MILES_PER_DRIVE:
            over += 1
    assert over >= 3, over


@pytest.mark.parametrize("seed", _SEEDS)
def test_no_planned_drive_is_longer_than_one_run_and_no_miles_are_lost(seed):
    """Every drive is at most the bound, no two drives overlap, and each booking plans its
    share of the day's miles (2 x 25 x booked share of the 14 h window), as before the
    split."""
    bookings, segs = _random_day(seed)
    items = planner.plan_vehicle_day(_vehicle(), PLAN_DATE, location=LOC, is_fwe=False,
                                     bookings=bookings)
    drives = _drives(items)
    assert drives
    for d in drives:
        assert float(d["plannedMiles"]) <= planner.MAX_MILES_PER_DRIVE, d["plannedMiles"]
    for s, e in segs:
        b0, b1 = _ts(_booking(s, e)["start_at"]), _ts(_booking(s, e)["end_at"])
        # a drive's endAt includes its charge stop, so place it by its start
        inside = [d for d in drives if b0 <= _ts(d["startAt"]) < b1]
        planned = sum(float(d["plannedMiles"]) for d in inside)
        booked_h = (b1 - b0).total_seconds() / 3600.0       # the booking as written (whole s)
        assert math.isclose(planned, 2 * 25 * min(1.0, booked_h / 14),
                            abs_tol=0.001 * max(1, len(inside))), (s, e, planned)
    assert len({d["sk"] for d in drives}) == len(drives)
    ordered = sorted(drives, key=lambda d: d["startAt"])
    for a, b in zip(ordered, ordered[1:]):
        assert _ts(b["startAt"]) >= _ts(a["endAt"]), (a["sk"], b["sk"])


@pytest.mark.parametrize("fleet", ["demo-lastmile-delivery", "demo-field-service",
                                   "demo-city-public"])
def test_fleets_whose_trips_fit_are_planned_as_before(fleet):
    """Every other fleet's trip is its duty-cycle miles (8.5-12.5): one drive per trip."""
    table = planner._cached_duty_cycle()
    items = planner.plan_vehicle_day(_vehicle(fleet, "VEH-OTHER-1"), PLAN_DATE,
                                     location=LOC, is_fwe=False)
    drives = _drives(items)
    assert len(drives) == int(table[fleet]["trips_per_day"]), len(drives)
    assert {float(d["plannedMiles"]) for d in drives} == {float(table[fleet]["miles_per_trip"])}


def test_a_long_duty_cycle_trip_is_split_too(monkeypatch):
    """The bound holds for every fleet, not only rental: a duty cycle whose trip is longer
    than one run plans legs of equal miles."""
    drives = _plan_long(3)          # 3 trips of 40 mi -> 6 legs of 20 mi (see below)
    assert len(drives) == 6, len(drives)
    assert {float(d["plannedMiles"]) for d in drives} == {20.0}


def _long_trip_cycle(trips_per_day: int) -> dict:
    """field-service with 40-mile trips at 28 mph (85.7 min; legs of 20 mi, 42.9 min) in
    its 9 h window."""
    table = {k: dict(v) for k, v in planner._cached_duty_cycle().items()}
    table["demo-field-service"].update(miles_per_trip=40, trips_per_day=trips_per_day)
    return table


def _plan_long(trips_per_day: int):
    vehicle = dict(_vehicle("demo-field-service", "VEH-LONG-1"), fuelType="gasoline")
    return _drives(planner.plan_vehicle_day(vehicle, PLAN_DATE, location=LOC, is_fwe=False,
                                            duty_cycle=_long_trip_cycle(trips_per_day)))


def test_the_leg_gap_covers_the_dispatchers_start_window():
    """A leg may start as late as DRIVE_START_WINDOW_S after its planned start (the
    dispatcher's miss rule reads the same constant), plus task start."""
    assert planner.LEG_GAP_S >= planner.DRIVE_START_WINDOW_S + 120, planner.LEG_GAP_S


def test_legs_are_never_closer_than_the_leg_gap():
    """3 trips -> 6 legs of 20 mi (42.9 min) in 90 min slots: every gap >= LEG_GAP_S."""
    drives = sorted(_plan_long(3), key=lambda d: d["startAt"])
    assert [float(d["plannedMiles"]) for d in drives] == [20.0] * 6
    for a, b in zip(drives, drives[1:]):
        gap = (_ts(b["startAt"]) - _ts(a["endAt"])).total_seconds()
        assert gap >= planner.LEG_GAP_S, (a["sk"], b["sk"], gap)


def test_legs_that_cannot_be_spaced_fall_back_to_whole_trips():
    """4 trips -> 8 legs would need 77.9 min slots; the window gives 67.5. The trips are then
    planned whole, as before the split (4 of 40 mi), never placed under LEG_GAP_S apart
    and never dropped."""
    drives = sorted(_plan_long(4), key=lambda d: d["startAt"])
    assert [float(d["plannedMiles"]) for d in drives] == [40.0] * 4, \
        [d["plannedMiles"] for d in drives]
