"""The roster's closing session when the last live day's depot session starts after that day.

CMS issue 2026-11-02-depot-charging-at-peak (review cycle 1 W1; the user's answer (a), note K
2026-11-02). The planner now starts a depot session after the evening peak, so the last live
day's planned session usually starts on the interval's untilDate (03:00Z / 05:00Z). ADP prices a
session on its UTC start day (fleet_cost_events generator `_session_start_day`), so that session
falls outside the interval and is not priced, and `battery_boundary_report` rule 2 finds no depot
session starting on the last live day (`missing_closing_sessions`, `ok=False`).

So on a removal or a pause the roster writes its closing session on the last live day
(22:00-23:59Z, as before) whenever that day's depot item starts on or after untilDate. It carries
that night's charge: from the planned session's `socBeforePct` up to the higher of its
`socAfterPct` and the interval's addedAt draw. That is the energy the old start rule priced on the
last live day (the planned session, plus the old closing session when the planned one stopped
below the draw). A depot item that starts on the last live day itself (`peak_no_fit`, or a plan
written before the planner change) keeps the old rule: it is priced there, and the closing session
only tops it up to the draw.

Harness: test_live_tier_roster_resume's World (moto tables with the real key schemas, the real
record_coverage, plan_store and charging writer), runs through run() with --remove and --pause.
"""
from __future__ import annotations

import datetime
import os
import sys

import pytest

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
_TESTS = os.path.dirname(os.path.abspath(__file__))
for _p in (_SCRIPTS, _TESTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import live_tier_roster as _mod  # noqa: E402
import test_live_tier_roster_resume as _h  # noqa: E402  (the World harness)
from test_live_tier_roster_resume import _isolated, _no_dnd_recalls, world  # noqa: E402,F401
from test_live_tier_roster_pause import _two_live_one_spare  # noqa: E402
from simulation.live_tier import planner as _planner  # noqa: E402

D0 = _h.D0            # addedAt
D1 = _h.D1            # the last live day
D2 = _h.D2            # untilDate (the removal or pause date)
D3 = '2026-10-15'


def _cap(world, vid):
    return float(world.roster()[vid].get('batteryCapacityKwh') or 75.0)


def _plan_last_live_day(world, vid, *, start_at, soc_before, soc_after, rule):
    """The planner's items for the last live day: a drive, then the depot session
    (plan_vehicle_day's depot fields)."""
    world.plan.put_item(Item={
        'planDate': D1, 'sk': f'{vid}#001', 'vehicleId': vid, 'kind': 'drive',
        'status': 'DONE', 'startSocPct': _mod._decimal(min(soc_before + 20.0, 95.0))})
    start = datetime.datetime.fromisoformat(start_at.replace('Z', '+00:00'))
    kwh = (soc_after - soc_before) / 100.0 * 75.0
    end = start + datetime.timedelta(hours=kwh / _planner.DEPOT_CHARGE_KW)
    world.plan.put_item(Item={
        'planDate': D1, 'sk': f'{vid}#002', 'vehicleId': vid, 'kind': 'depot_session',
        'status': 'PENDING', 'startAt': start_at, 'endAt': end.strftime('%Y-%m-%dT%H:%M:%SZ'),
        'stationType': 'depot', 'powerClass': 'l2',
        'rateKw': _mod._decimal(_planner.DEPOT_CHARGE_KW),
        'socBeforePct': _mod._decimal(soc_before), 'socAfterPct': _mod._decimal(soc_after),
        'kwh': _mod._decimal(round(kwh, 3)), 'depotStartRule': rule})


def _socs(vid, case):
    """(socBeforePct, socAfterPct, addedAt draw) for a depot item ending above or below the draw."""
    target = _planner.day_start_soc(vid, D0)
    if case == 'above_draw':      # the old rule wrote no closing session for this one
        return round(target + 1.0, 2), round(min(target + 12.0, 99.0), 2), target
    return round(target - 25.0, 2), round(target - 5.0, 2), target


def _assert_one_closing(world, vid, *, soc_before, soc_after, cap):
    rows = world.charging(vid)
    assert len(rows) == 1, rows
    r = rows[0]
    # Rule 2: a depot session that starts on the last live day (ADP's event_date).
    assert r['sessionStartTime'][:10] == D1, r
    assert r['stationType'] == 'depot', r
    assert float(r['socBefore']) == pytest.approx(soc_before), r
    assert float(r['socAfter']) == pytest.approx(soc_after), r
    assert float(r['kwhDelivered']) == pytest.approx((soc_after - soc_before) / 100.0 * cap,
                                                     abs=1e-3), r
    assert float(r['socAfter']) > float(r['socBefore']), r     # never discharges (L5)


@pytest.mark.parametrize('start_at', [f'{D2}T03:00:00Z', f'{D2}T05:00:00Z', f'{D2}T00:00:00Z'])
@pytest.mark.parametrize('case', ['above_draw', 'below_draw'])
def test_removal_writes_the_after_peak_charge_on_the_last_live_day(world, case, start_at):
    live, _spare = _two_live_one_spare(world)
    vid = live[0]
    cap = _cap(world, vid)
    sb, sa, target = _socs(vid, case)
    _plan_last_live_day(world, vid, start_at=start_at, soc_before=sb, soc_after=sa,
                        rule='after_peak')
    assert world.run(D2, '--remove', vid) == 0
    assert vid not in world.roster()
    _assert_one_closing(world, vid, soc_before=sb, soc_after=max(sa, target), cap=cap)


@pytest.mark.parametrize('finish', ['remove', 'plain'])
@pytest.mark.parametrize('case', ['above_draw', 'below_draw'])
def test_a_removal_stopped_after_closing_the_interval_closes_on_its_last_live_day(world, case,
                                                                                   finish):
    """Review cycle 3 W2: a removal that dies after closing the interval is finished by a later
    run (with --remove, or a plain run), on a later --date. The after-peak test uses the stored
    untilDate, not that run's --date, so the session is the one the first attempt would write."""
    live, _spare = _two_live_one_spare(world)
    vid = live[0]
    cap = _cap(world, vid)
    sb, sa, target = _socs(vid, case)
    _plan_last_live_day(world, vid, start_at=f'{D2}T03:00:00Z', soc_before=sb, soc_after=sa,
                        rule='after_peak')
    world.crash['close_interval.after'] = 1
    assert world.run(D2, '--remove', vid) == 1
    assert world.crash['close_interval.after'] == 0, 'the crash point was never reached'
    assert world.charging(vid) == [], 'stopped before the closing session'
    assert world.run(D3, *(('--remove', vid) if finish == 'remove' else ())) == 0
    assert vid not in world.roster()
    ivs = world.intervals(vid)
    assert [(i['coverageKey'], i.get('untilDate')) for i in ivs] == [(f'live#{D0}', D2)], ivs
    _assert_one_closing(world, vid, soc_before=sb, soc_after=max(sa, target), cap=cap)


@pytest.mark.parametrize('case', ['above_draw', 'below_draw'])
def test_a_depot_session_on_the_last_live_day_keeps_the_old_closing_rule(world, case):
    """A planned session that starts on the last live day is priced there: the closing session
    only tops it up to the addedAt draw, and is skipped when it already reaches it."""
    live, _spare = _two_live_one_spare(world)
    vid = live[0]
    cap = _cap(world, vid)
    sb, sa, target = _socs(vid, case)
    _plan_last_live_day(world, vid, start_at=f'{D1}T23:59:59Z', soc_before=sb, soc_after=sa,
                        rule='peak_no_fit')
    assert world.run(D2, '--remove', vid) == 0
    if case == 'above_draw':
        assert world.charging(vid) == []
    else:
        _assert_one_closing(world, vid, soc_before=sa, soc_after=target, cap=cap)


def test_pause_writes_every_cars_closing_session_on_its_last_live_day(world):
    live, _spare = _two_live_one_spare(world)
    expected = {}
    for vid, case in zip(live, ('above_draw', 'below_draw')):
        sb, sa, target = _socs(vid, case)
        _plan_last_live_day(world, vid, start_at=f'{D2}T03:00:00Z', soc_before=sb, soc_after=sa,
                            rule='after_peak')
        expected[vid] = (sb, max(sa, target), _cap(world, vid))
    assert world.run(D2, '--pause') == 0
    assert world.roster() == {}
    for vid, (sb, sa, cap) in expected.items():
        _assert_one_closing(world, vid, soc_before=sb, soc_after=sa, cap=cap)


def test_removal_after_a_real_planned_day_closes_on_the_last_live_day(world):
    """The same through the planner's own items for the last live day (plan_vehicle_day, written
    with plan_store.write_plan_items), so a renamed or reshaped depot field fails here."""
    from simulation.live_tier import plan_store as _ps
    duty = _planner.load_duty_cycle(os.path.join(
        _SCRIPTS, '..', 'config', 'duty_cycle.yaml'))
    live, _spare = _two_live_one_spare(world)
    vid = live[0]
    row = world.roster()[vid]
    cap = _cap(world, vid)
    vehicle = {'vehicleId': vid, 'vin': row['vin'], 'fleetId': _h.FLEET,
               'fuelType': 'electric', 'batteryCapacityKwh': cap}
    location = {'locationId': _h.LOC, 'latitude': 41.881, 'longitude': -87.623,
                'timeZone': 'America/Chicago'}
    last_live = depot = None
    for k in range(1, 60):     # the first weekday after addedAt whose plan has a depot session
        day = (datetime.date.fromisoformat(D0) + datetime.timedelta(days=k)).isoformat()
        items = _planner.plan_vehicle_day(vehicle, day, location=location, is_fwe=True,
                                          duty_cycle=duty)
        depots = [i for i in items if i['kind'] == 'depot_session']
        if depots:
            last_live, depot = day, depots[0]
            break
    assert depot is not None, 'no planned depot session in 60 days'
    until = (datetime.date.fromisoformat(last_live) + datetime.timedelta(days=1)).isoformat()
    assert depot['depotStartRule'] == 'after_peak' and depot['startAt'][:10] == until, depot
    _ps.write_plan_items(world.plan, items)
    assert world.run(until, '--remove', vid) == 0
    rows = world.charging(vid)
    assert len(rows) == 1, rows
    r = rows[0]
    assert r['sessionStartTime'][:10] == last_live, r
    target = _planner.day_start_soc(vid, D0)
    sb, sa = float(depot['socBeforePct']), max(float(depot['socAfterPct']), target)
    assert float(r['socBefore']) == pytest.approx(sb), r
    assert float(r['socAfter']) == pytest.approx(sa), r
    assert float(r['kwhDelivered']) == pytest.approx((sa - sb) / 100.0 * cap, abs=1e-3), r
