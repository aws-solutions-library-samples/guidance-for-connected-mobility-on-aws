# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Rental trips get a car-share member as their driver, never one on two trips at once.

Issue ``2026-10-20-safety-rules-without-json-fields`` (the user's option C, ~5,700
members). Each rental car has two members of its own, drivers rows whose ids are a
function of the car's vehicleId; a trip goes to one of its car's members by its trip id.
The backfill, the daily top-up (``run_backfill(mode='topup')``) and the one-off
``assign_rental_member_drivers.py`` all use ``rental_member_ids`` /
``rental_member_for_trip``, so history and new days follow one rule.

Run from the repo root::

    deployment/.venv/bin/python -m pytest deployment/scripts/tests/test_backfill_rental_members.py -q
"""

from __future__ import annotations

import datetime as _dt
import os
import sys

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
_TESTS = os.path.dirname(os.path.abspath(__file__))
for _p in (_SCRIPTS, _TESTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import backfill_managed_fleet_history as mod  # noqa: E402
import test_backfill_runner as runner  # noqa: E402  (fixtures, fakes, offline env)
from test_backfill_runner import _offline, _no_real_aws  # noqa: E402,F401  (autouse fixtures)

# VINs the rental drive-day draw admits on 2026-10-01 (see test_backfill_runner).
_VIN = 'MRDN0000000000881'


def _booked(vin, days, start='09:00', end='19:00', loc=None):
    return [{'outcome': 'fulfilled', 'vin': vin, 'location_id': loc,
             'start_at': f'{d} {start}:00.000', 'end_at': f'{d} {end}:00.000'} for d in days]


def _days(first, n):
    d = _dt.date.fromisoformat(first)
    return [(d + _dt.timedelta(days=k)).isoformat() for k in range(n)]


def _plan(vehicle, rows, run_date, window_days, lib, locs, stats=None):
    return mod.plan_writes_for_vehicle(vehicle, run_date, window_days, library=lib,
                                       locations=locs, stats=stats,
                                       booking_source=mod.StaticBookingSource(rows))


# ── The two functions ─────────────────────────────────────────────────────────


def test_each_car_has_two_members_of_its_own():
    ids = mod.rental_member_ids(_VIN)
    assert ids == sorted(ids) and len(ids) == 2
    assert all(i.startswith(mod.RENTAL_MEMBER_PREFIX) for i in ids)
    assert mod.rental_member_ids(_VIN) == ids                       # deterministic
    cars = [f'VEH-RENTAL-{n:05d}' for n in range(20_000)]
    every = [m for c in cars for m in mod.rental_member_ids(c)]
    assert len(set(every)) == len(every), 'two cars share a member'


def test_a_trip_goes_to_one_of_its_cars_members():
    members = mod.rental_member_ids(_VIN)
    picks = [mod.rental_member_for_trip(members, f'trip-{n}') for n in range(200)]
    assert set(picks) == set(members), 'both members drive'
    assert mod.rental_member_for_trip(members, 'trip-7') == mod.rental_member_for_trip(
        list(reversed(members)), 'trip-7'), 'the pick does not depend on member order'
    assert mod.rental_member_for_trip([], 'trip-7') is None
    assert mod.rental_member_for_trip(None, 'trip-7') is None


# ── The planner ───────────────────────────────────────────────────────────────


def test_every_rental_trip_and_event_is_driven_by_its_cars_member():
    lib, locs, home = runner._two_rental_locations()
    members = mod.rental_member_ids(_VIN)
    car = dict(runner._rental_vehicle(_VIN, home), rentalMembers=members)
    duty = mod.load_duty_cycle()
    duty[mod._RENTAL_FLEET_ID] = dict(duty[mod._RENTAL_FLEET_ID], safety_event_rate=1.0)
    plan = mod.plan_writes_for_vehicle(car, '2026-10-02', 12, library=lib, locations=locs,
                                       duty=duty, booking_source=mod.StaticBookingSource(
                                           _booked(_VIN, _days('2026-09-20', 12), loc=home)))
    trips = [p for p in plan if p['kind'] == 'trip']
    events = [p for p in plan if p['kind'] == 'safety_event']
    assert len(trips) > 5
    assert events, 'every trip draws an event at rate 1.0'
    for t in trips:
        assert t['driverId'] == mod.rental_member_for_trip(members, t['tripId'])
    by_trip = {t['tripId']: t['driverId'] for t in trips}
    for e in events:
        assert e['driverId'] == by_trip[e['tripId']]


def test_no_member_is_on_two_overlapping_trips():
    """One car's trips never overlap, and its members drive no other car."""
    lib, locs, home = runner._two_rental_locations()
    cars = [f'MRDN00000000008{n:02d}' for n in range(10, 40)]
    trips = []
    for vin in cars:
        car = dict(runner._rental_vehicle(vin, home), rentalMembers=mod.rental_member_ids(vin))
        rows = _booked(vin, _days('2026-09-25', 7), start='07:00', end='22:00', loc=home)
        trips += [p for p in _plan(car, rows, '2026-10-02', 7, lib, locs) if p['kind'] == 'trip']
    assert len({t['vehicleId'] for t in trips}) > 10, 'the draw admitted too few cars'
    by_driver: dict = {}
    for t in trips:
        by_driver.setdefault(t['driverId'], []).append((int(t['startTime']), int(t['endTime'])))
    for driver, spans in by_driver.items():
        spans.sort()
        for (s1, e1), (s2, _e2) in zip(spans, spans[1:]):
            assert s2 >= e1, f'{driver} is on two trips at once'


def test_a_car_without_member_rows_keeps_driverless_trips_and_counts_them():
    lib, locs, home = runner._two_rental_locations()
    stats: dict = {}
    car = runner._rental_vehicle(_VIN, home)                        # no rentalMembers
    plan = _plan(car, _booked(_VIN, ['2026-10-01'], loc=home), '2026-10-02', 1, lib, locs,
                 stats=stats)
    trips = [p for p in plan if p['kind'] == 'trip']
    assert trips and all(not t.get('driverId') for t in trips)
    assert stats.get('rental_no_members') == 1


def test_depot_cars_keep_their_assigned_driver():
    plan = runner._plan()
    trips = [p for p in plan if p['kind'] == 'trip']
    assert trips and {t['driverId'] for t in trips} == {'DRV-RUN-1'}


# ── The runner (backfill and the daily top-up) reads members from the drivers table ──


class _MemberSession(runner._FakeSession):
    """The fake session, whose drivers Scan holds the car's member rows."""

    def __init__(self, tables, member_ids, seen):
        super().__init__(tables)
        self._member_ids = member_ids
        self._seen = seen

    def client(self, name, **_):
        def scan(**kw):
            self._seen.append(kw)
            return {'Items': [{'driverId': {'S': m}} for m in self._member_ids]
                    + [{'driverId': {'S': 'DRV-RNT-NOTMINE-1'}}]}
        return runner._types_ns(get_caller_identity=lambda: {'Account': '123456789012'},
                                scan=scan)


def test_the_run_gives_written_rental_trips_their_cars_members(monkeypatch):
    lib, locs, home = runner._two_rental_locations()
    members = mod.rental_member_ids(_VIN)
    t = runner._tables([])
    seen: list = []
    runner._patch_count(monkeypatch, t)
    rep = mod.run_backfill(dry_run=False, vehicles=[runner._rental_vehicle(_VIN, home)],
                           library=lib, locations=locs,
                           booking_source=mod.StaticBookingSource(
                               _booked(_VIN, ['2026-10-01'], loc=home)),
                           session=_MemberSession(t, members, seen), stage='staging',
                           account_id='123456789012', run_date='2026-10-02', window_days=1)
    assert rep['totals']['failed'] == 0
    written = list(t['trips'].items.values())
    assert written and all(w['driverId'] in members for w in written)
    assert seen and seen[0]['TableName'] == 'cms-staging-storage-drivers'
    assert seen[0]['ExpressionAttributeValues'][':p']['S'] == mod.RENTAL_MEMBER_PREFIX


# ── read_rental_members ──────────────────────────────────────────────────────


class _DriversScan:
    def __init__(self, ids):
        self.ids = ids

    def scan(self, **kw):
        return {'Items': [{'driverId': {'S': i}} for i in self.ids]}


def test_a_car_counts_as_having_members_only_when_all_exist():
    """A run cut off between a car's -1 and -2 rows must not give the top-up a one-member
    car, whose trips would all go to -1 and differ from the rule."""
    full, part = 'CAR-FULL', 'CAR-PART'
    ids = mod.rental_member_ids(full) + mod.rental_member_ids(part)[:1] + ['DRV-RNT-OTHER-1']
    got = mod.read_rental_members('staging', [full, part, 'CAR-NONE'], _DriversScan(ids))
    assert got == {full: mod.rental_member_ids(full), part: [], 'CAR-NONE': []}
