# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The rental drive-day draw in the backfill and the daily top-up.

Spec ``2026-10-04-cms-adp-convergence-stage2`` task 5.5, the user's answer (a) of
2026-10-17 (ADP ``decisions.md`` "5.5: the user's answer is (a)"). Bookings cover a
rental vehicle on ~92% of UTC days, and before this rule every booked day drove, so the
plan's driving-day share was 100% against the generated side's 73.8% (5.5 Verify 2).

The rule: a rental vehicle drives on a UTC day iff it has a fulfilled booking segment
that day AND ``sha256("rental-drive-day|<vehicleId>|<YYYY-MM-DD>")[:8] / 2**64 <
days_per_week / 7``. The live planner takes the same draw (its parity test is in
``services/simulation/live_tier/tests/test_plan_day.py``). A booked day the draw skips is
a covered empty day; a driving day's trips and miles are unchanged.

Run from the repo root::

    .venv/bin/python -m pytest deployment/scripts/tests/test_backfill_rental_drive_days.py -q
"""

from __future__ import annotations

import datetime
import hashlib
import os
import sys

import pytest

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import backfill_managed_fleet_history as bf  # noqa: E402

_LOC = 'LOC-RDD-R01'
_LIBRARY = {
    'version': '1.0',
    'routes': {
        _LOC: {
            'fleet_id': 'demo-rental-carshare', 'metro': 'Chicago', 'location_id': _LOC,
            'routes': [{'points': [[-87.629, 41.878], [-87.619, 41.888], [-87.629, 41.878]],
                        'distance_miles': 5.0, 'duration_seconds': 600.0}],
        },
    },
}
_LOCATIONS = {
    _LOC: {'locationId': _LOC, 'timeZone': 'America/Chicago', 'metro': 'Chicago',
           'latitude': 41.878, 'longitude': -87.629, 'name': 'Chicago Airport'},
}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    """No real AWS credentials, an unreachable endpoint: these tests make no AWS call."""
    for key in list(os.environ):
        if key.startswith('AWS_'):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_ENDPOINT_URL', 'http://127.0.0.1:1')
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', '/dev/null')
    monkeypatch.setenv('AWS_CONFIG_FILE', '/dev/null')
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')


def _reference_draw(vehicle_id: str, day: str) -> float:
    """The rule's draw, written out independently of the module (it pins the key)."""
    h = hashlib.sha256(f"rental-drive-day|{vehicle_id}|{day}".encode()).digest()
    return int.from_bytes(h[:8], 'big') / float(1 << 64)


def _days(first: str, n: int) -> list[str]:
    d = datetime.date.fromisoformat(first)
    return [(d + datetime.timedelta(days=k)).isoformat() for k in range(n)]


def _vin(vid: str) -> str:
    """A VIN unlike the vehicleId, so a draw keyed on the VIN is caught."""
    return f'{vid}-VIN'


def _vehicle(vid: str) -> dict:
    return {'vehicleId': vid, 'vin': _vin(vid), 'fleetId': 'demo-rental-carshare',
            'locationId': _LOC, 'in_service_date': '2020-01-01'}


def _all_day_booking(vid: str, day: str, n: int = 0) -> dict:
    return {'request_id': f'REQ-RDD-{vid}-{day}-{n}', 'vin': _vin(vid), 'location_id': _LOC,
            'outcome': 'fulfilled', 'start_at': f'{day}T00:00:00Z',
            'end_at': f'{day}T23:59:59Z'}


def _trip_days(plan: list) -> set[str]:
    return {datetime.datetime.fromtimestamp(int(p['startTime']) / 1000,
                                            tz=datetime.timezone.utc).date().isoformat()
            for p in plan if p.get('kind') == 'trip'}


def _covered_days(plan: list) -> set[str]:
    out: set[str] = set()
    for p in plan:
        if p.get('kind') != 'coverage':
            continue
        d = datetime.date.fromisoformat(p['covers'][0])
        end = datetime.date.fromisoformat(p['covers'][1])
        while d < end:
            out.add(d.isoformat())
            d += datetime.timedelta(days=1)
    return out


def _find(vid_prefix: str, day: str, drives: bool) -> str:
    """The first vehicle id ``<prefix>-<k>`` the reference draw admits (or skips) on *day*."""
    for k in range(200):
        vid = f'{vid_prefix}-{k:03d}'
        if (_reference_draw(vid, day) < 5 / 7) is drives:
            return vid
    raise AssertionError(f'no {"driving" if drives else "skipped"} vehicle found on {day}')


def _plan(vid: str, bookings: list, *, run_date: str, window_days: int = 1,
          day_range=None, stats=None, duty=None) -> list:
    return bf.plan_writes_for_vehicle(
        _vehicle(vid), run_date, window_days, library=_LIBRARY, locations=_LOCATIONS,
        booking_source=bf.StaticBookingSource(bookings), day_range=day_range, stats=stats,
        duty=duty)


# ── the draw itself ──────────────────────────────────────────────────────────

def test_drive_day_draw_matches_the_reference_key():
    """The draw is keyed on exactly ``rental-drive-day|<vehicleId>|<YYYY-MM-DD>``.

    Mutations caught: another prefix, the VIN or a writer/plan version in the key,
    the high bytes taken in another order, a comparison flipped.
    """
    seen = {True: 0, False: 0}
    for k in range(40):
        vid = f'MRDN-RDD-KEY-{k:03d}'
        for day in _days('2026-07-14', 30):
            want = _reference_draw(vid, day) < 5 / 7
            assert bf.rental_drives_on_day(vid, day, 5) is want, (vid, day)
            seen[want] += 1
    # anti-vacuity: both outcomes occur in the sample
    assert seen[True] and seen[False], seen


def test_drive_day_share_follows_days_per_week():
    """The share is days_per_week / 7, read from the argument (not a hardcoded 5)."""
    days = _days('2026-07-14', 90)
    vids = [f'MRDN-RDD-SHARE-{k:03d}' for k in range(120)]

    def share(dpw):
        hits = sum(bf.rental_drives_on_day(v, d, dpw) for v in vids for d in days)
        return hits / (len(vids) * len(days))

    assert share(5) == pytest.approx(5 / 7, abs=0.015)
    assert share(2) == pytest.approx(2 / 7, abs=0.015)
    assert share(7) == 1.0


@pytest.mark.parametrize('bad', [0, -1, 7.5, 8])
def test_drive_day_draw_refuses_an_impossible_days_per_week(bad):
    with pytest.raises(ValueError):
        bf.rental_drives_on_day('MRDN-RDD-BAD-001', '2026-08-01', bad)


# ── the backfill's day plan ──────────────────────────────────────────────────

def test_booked_day_the_draw_skips_is_covered_and_empty():
    """A booked day the draw skips carries no trips and is still covered (empty-day rule).

    Positive control: the same booking on a day the draw admits gives trips.
    Mutations caught: the draw ignored (trips on the skipped day); the skipped day left
    out of coverage (the boundary would hand it to the generated history).
    """
    day, run = '2026-09-30', '2026-10-01'
    skip = _find('MRDN-RDD-SKIP', day, drives=False)
    drive = _find('MRDN-RDD-DRIVE', day, drives=True)

    stats: dict = {}
    plan = _plan(skip, [_all_day_booking(skip, day)], run_date=run, stats=stats)
    assert _trip_days(plan) == set()
    assert _covered_days(plan) == {day}
    assert stats.get('days_rental_not_drawn') == 1, stats

    control = _plan(drive, [_all_day_booking(drive, day)], run_date=run)
    assert _trip_days(control) == {day}
    assert _covered_days(control) == {day}


def test_rental_trip_days_are_exactly_the_booked_days_the_draw_admits():
    """Over 60 days booked every day, the trip days are the draw's set and nothing else.

    Mutations caught: every booked day drives (the 2026-10-17 defect); the comparison
    inverted (the complement drives); a hardcoded share.
    """
    days = _days('2026-08-01', 60)
    for k in range(4):
        vid = f'MRDN-RDD-WIN-{k:03d}'
        bookings = [_all_day_booking(vid, d) for d in days]
        plan = _plan(vid, bookings, run_date='2026-09-30', window_days=60)
        want = {d for d in days if _reference_draw(vid, d) < 5 / 7}
        assert _trip_days(plan) == want, vid
        assert _covered_days(plan) == set(days), vid
        assert 0.5 < len(want) / len(days) < 0.9, (vid, len(want))   # the fixture is not degenerate


@pytest.mark.parametrize('dpw', [7, 2])
def test_the_share_is_read_from_the_rental_row(dpw):
    """The plan takes days_per_week from the duty row it is given, not a hardcoded 5."""
    duty = bf.load_duty_cycle()
    duty = dict(duty, **{'demo-rental-carshare': dict(duty['demo-rental-carshare'],
                                                      days_per_week=dpw)})
    days = _days('2026-08-01', 30)
    vid = 'MRDN-RDD-ROWDPW-001'
    plan = _plan(vid, [_all_day_booking(vid, d) for d in days], run_date='2026-08-31',
                 window_days=30, duty=duty)
    want = {d for d in days if _reference_draw(vid, d) < dpw / 7}
    assert _trip_days(plan) == want
    assert want != {d for d in days if _reference_draw(vid, d) < 5 / 7}


def test_unbooked_settled_day_the_draw_admits_has_no_trips():
    """U4 still holds: a settled, admitted day without this vehicle's booking has no trips.

    Another VIN's request starting that day settles it (review cycle 1 W2: without one the
    day is unsettled and the day plan never runs). Mutation caught: ``fulfilled_for_day``
    inventing a booking (trips appear on the unbooked day).
    """
    day = '2026-09-30'
    vid = _find('MRDN-RDD-NOBOOK', day, drives=True)
    settles = dict(_all_day_booking('MRDN-RDD-OTHER-001', day))
    stats: dict = {}
    plan = _plan(vid, [settles, _all_day_booking(vid, '2026-09-29')],
                 run_date='2026-10-01', window_days=1, stats=stats)
    assert 'days_unsettled' not in stats, stats
    assert _covered_days(plan) == {day}          # settled: the day plan ran and is empty
    assert _trip_days(plan) == set()


def test_unsettled_day_the_draw_skips_is_not_covered():
    """The draw does not turn an unsettled day into a covered empty one (review cycle 1 W1).

    Mutation caught: the draw taken before the settled check (a skipped day covered).
    """
    day = '2026-09-30'
    vid = _find('MRDN-RDD-UNSET', day, drives=False)
    pending = {'request_id': 'REQ-RDD-PENDING', 'vin': None, 'location_id': _LOC,
               'outcome': 'pending', 'start_at': f'{day}T09:00:00Z', 'end_at': f'{day}T11:00:00Z'}
    stats: dict = {}
    plan = _plan(vid, [_all_day_booking(vid, day), pending], run_date='2026-10-01', stats=stats)
    assert stats.get('days_unsettled') == 1, stats
    assert plan == []


def test_unknown_location_booking_on_a_day_the_draw_skips_is_not_covered():
    """A day holding a booking at a location the run cannot place is never covered, even
    when the draw would skip it (the user's 2026-10-09 rule; review cycle 1 W1).

    Mutation caught: the draw taken before the unknown-location check.
    """
    day = '2026-09-30'
    vid = _find('MRDN-RDD-UNKLOC', day, drives=False)
    booking = dict(_all_day_booking(vid, day), location_id='LOC-NOT-SEEDED')
    stats: dict = {}
    plan = _plan(vid, [booking], run_date='2026-10-01', stats=stats)
    assert stats.get('days_unknown_booking_location') == 1, stats
    assert plan == []


def test_topup_day_range_takes_the_same_draw_as_the_backfill():
    """The top-up plans a day_range; its trip days are the backfill's on that range.

    Mutation caught: the draw applied only on the backfill window (day_range ignored).
    """
    days = _days('2026-08-01', 30)
    vid = 'MRDN-RDD-TOPUP-001'
    bookings = [_all_day_booking(vid, d) for d in days]
    full = _plan(vid, bookings, run_date='2026-08-31', window_days=30)
    part = _plan(vid, bookings, run_date='2026-08-31', day_range=('2026-08-21', '2026-08-31'))
    want = {d for d in days[20:] if _reference_draw(vid, d) < 5 / 7}
    assert want and want != set(days[20:]), 'fixture must hold both a driving and a skipped day'
    assert _trip_days(part) == want
    assert _trip_days(part) == {d for d in _trip_days(full) if d >= '2026-08-21'}


def test_rental_row_without_days_per_week_is_refused():
    """The draw needs the rental row's days_per_week; without it the vehicle fails closed."""
    duty = bf.load_duty_cycle()
    row = dict(duty['demo-rental-carshare'])
    row.pop('days_per_week')
    row['weekdays'] = [0, 1, 2, 3, 4]
    broken = dict(duty, **{'demo-rental-carshare': row})
    vid = 'MRDN-RDD-ROW-001'
    with pytest.raises(ValueError, match='days_per_week'):
        bf.plan_writes_for_vehicle(
            _vehicle(vid), '2026-10-01', 1, library=_LIBRARY, locations=_LOCATIONS,
            booking_source=bf.StaticBookingSource([_all_day_booking(vid, '2026-09-30')]),
            duty=broken)


def test_driving_day_trips_and_miles_are_unchanged_by_the_draw(monkeypatch):
    """On a day the draw admits, the plan is what it was before the rule existed.

    Compares against the same day with the draw forced on: the rule only removes days.
    """
    day = '2026-09-30'
    vid = _find('MRDN-RDD-SAME', day, drives=True)
    booking = [{'request_id': 'REQ-RDD-SAME', 'vin': _vin(vid), 'location_id': _LOC,
                'outcome': 'fulfilled', 'start_at': f'{day}T14:00:00Z',
                'end_at': f'{day}T19:00:00Z'}]
    with_rule = _plan(vid, booking, run_date='2026-10-01')
    monkeypatch.setattr(bf, 'rental_drives_on_day', lambda *a, **k: True)
    without = _plan(vid, booking, run_date='2026-10-01')
    assert [p for p in with_rule if p['kind'] == 'trip'] == \
        [p for p in without if p['kind'] == 'trip']
    assert [p for p in with_rule if p['kind'] == 'trip'], 'positive control: trips planned'


# ── fixtures of the older rental tests stay on driving days ──────────────────

@pytest.mark.parametrize('vid, day', [
    ('MRDN0000000000012', '2026-09-30'),    # test_rental_trips_have_no_driver
    ('MRDN0000000000060', '2026-09-30'),    # test_rental_trips_only_inside_fulfilled_bookings
    ('MRDN-RENTAL-SEG-001', '2026-09-30'),  # test_rental_trips_inside_booking_segment
    ('MRDN0000000000890', '2026-10-01'),    # test_backfill_runner: unknown-location booking
    ('MRDN0000000000891', '2026-10-04'),    # test_backfill_runner: changed booking never doubles
])
def test_older_rental_test_fixtures_are_driving_days(vid, day):
    """The older rental tests assert trips (or their absence) on these (vehicle, day) pairs;
    on a day the draw skipped, a negative assertion there would pass vacuously."""
    assert bf.rental_drives_on_day(vid, day, 5), (vid, day)
