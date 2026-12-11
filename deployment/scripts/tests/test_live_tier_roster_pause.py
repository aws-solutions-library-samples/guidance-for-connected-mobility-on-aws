"""Roster --pause / --resume against real table shapes (moto), with crashes mid-pause.

Backlog row "Live-tier pause option" (ADP spec 2026-10-04-cms-adp-convergence-stage2,
close-out 2026-10-22): --size stops at 25 and --remove hands the slot to the next ranked
vehicle, so nothing could close every live interval. A pause longer than a day needs that.

The harness is test_live_tier_roster_resume's World: moto tables with the real key
schemas, the real discover(), record_coverage, plan_store and charging writer; only the
key-delivery writer, the IoT teardown and Secrets Manager tagging are stubs.

Properties checked:
  * a pause leaves no live interval holding any day from its --date (as the planner
    and dispatcher read coverage), removes every roster row, and adds no vehicle;
  * the marker is written before the first removal, so a pause that stops part-way
    still refuses every later run that would refill the tier;
  * --resume refuses unless the tier is paused, the pause is finished and --date is not
    before the pause date; it adds the tier back with intervals from --date.
"""
from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock

import pytest
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
_TESTS = os.path.dirname(os.path.abspath(__file__))
for _p in (_SCRIPTS, _TESTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import live_tier_roster as _mod  # noqa: E402
import test_live_tier_roster_resume as _h  # noqa: E402  (the World harness)
from test_live_tier_roster_resume import _isolated, _no_dnd_recalls, world  # noqa: E402,F401
from simulation.live_tier.coverage_reader import open_live_interval  # noqa: E402

D0, D1, D2 = _h.D0, _h.D1, _h.D2
D3 = '2026-10-15'


def _two_live_one_spare(world):
    """Fleet size 2, three vehicles: two go live at D0, the third is the next ranked.

    Changed in lane L cycle 2: add_vehicle(vid) → add_vehicle(vid, cert=True)
    (FWE-only roster requires a certificate row; pause/resume is not about minting).
    """
    for vid in ('VEH-A', 'VEH-B', 'VEH-C'):
        world.add_vehicle(vid, cert=True)
    assert world.run(D0) == 0
    live = sorted(world.roster())
    assert len(live) == 2, live
    spare = ({'VEH-A', 'VEH-B', 'VEH-C'} - set(live)).pop()
    return live, spare


def _marker(world):
    return world.plan.get_item(Key={'planDate': 'roster-meta', 'sk': '#paused'},
                               ConsistentRead=True).get('Item')


def _snapshot(world):
    tables = (world.plan, world.cov, world.certs, world.sessions)
    return [sorted(map(repr, t.scan(ConsistentRead=True)['Items'])) for t in tables]


def _no_live_from(world, vids, day):
    """No live interval holds `day` or any later sampled day (the planner's and the
    dispatcher's own reader)."""
    for vid in vids:
        for d in (day, D3, '2026-11-30'):
            assert open_live_interval(world.cov, vid, d) is None, (vid, d)


# ── the pause ─────────────────────────────────────────────────────────────────

def test_pause_closes_every_interval_and_adds_none(world, capsys):
    live, spare = _two_live_one_spare(world)
    assert world.run(D1, '--pause') == 0
    assert world.roster() == {}
    for vid in live:
        ivs = world.intervals(vid)
        assert [(i['coverageKey'], i.get('untilDate')) for i in ivs] == [(f'live#{D0}', D1)]
        assert open_live_interval(world.cov, vid, D0) is not None   # the days before stay live
    _no_live_from(world, live + [spare], D1)
    assert world.intervals(spare) == [] and spare not in world.minted   # no refill
    assert world.retired == []              # pre-existing certs are not retired by the pause
    m = _marker(world)
    assert m['pauseDate'] == D1 and m['writer'] == 'live_tier_roster' and m['pausedAt']


def test_remove_refills_where_pause_does_not(world):
    """The gap the pause closes: --remove of every live vehicle hands each slot on."""
    live, spare = _two_live_one_spare(world)
    assert world.run(D1, *sum((['--remove', v] for v in live), [])) == 0
    assert set(world.roster()) == {spare}


def test_pause_removes_a_provisioning_row(world):
    """A row a crashed add left in 'provisioning' is a roster row too: the pause removes it.

    Changed in lane L cycle 2: add_vehicle() → add_vehicle(cert=True); pre-existing
    certificates are not retired on removal (FWE-only: no minting when drives are on).
    """
    world.add_vehicle('VEH-A', cert=True)
    world.crash['put_interval.before'] = 1
    assert world.run(D0) == 1
    assert {r['state'] for r in world.roster().values()} == {'provisioning'}
    assert world.run(D1, '--pause') == 0
    assert world.roster() == {}
    assert world.retired == []              # pre-existing cert: not retired by the pause
    _no_live_from(world, ['VEH-A'], D0)


def test_pause_dry_run_writes_nothing(world, capsys):
    live, _spare = _two_live_one_spare(world)
    before = _snapshot(world)
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        _mod.run(['--pause', '--date', D1])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert '2 roster vehicle(s) would be removed, none added' in out
    assert all(vid in out for vid in live)
    assert _snapshot(world) == before


def test_pause_reports_an_open_interval_no_removal_reaches(world, capsys):
    """An open live interval with no roster row (none of the roster's removals touches
    it) fails both the dry run and --apply, so the pause is not reported as done."""
    live, spare = _two_live_one_spare(world)
    import _lib.record_coverage as rc
    rc.put_interval(world.cov, vehicle_id=spare, source='live', from_date=D0,
                    writer='test', writer_version='1')
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        _mod.run(['--pause', '--date', D1])
    assert exc.value.code == 1
    assert (f'[!] {spare}: live interval live#{D0} (open, writer test) holds days from {D1}, '
            'and the pause would not close it') in capsys.readouterr().out
    assert world.run(D1, '--pause') == 1
    out = capsys.readouterr().out
    assert f'[!] {spare}: live interval live#{D0} (open, writer test) still holds days from {D1}' in out
    assert world.roster() == {}                     # the roster's own vehicles still went
    _no_live_from(world, live, D1)


def test_pause_reports_an_interval_closed_after_the_pause_date(world, capsys):
    """A live interval that ends after --date still holds days from --date: the dry run
    and --apply both report it."""
    live, spare = _two_live_one_spare(world)
    import _lib.record_coverage as rc
    rc.put_interval(world.cov, vehicle_id=spare, source='live', from_date=D0,
                    until_date=D3, writer='test', writer_version='1')
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        _mod.run(['--pause', '--date', D1])
    assert exc.value.code == 1
    assert f'[!] {spare}: live interval live#{D0} (ends {D3}, writer test) holds days' \
        in capsys.readouterr().out
    assert world.run(D1, '--pause') == 1
    assert f'[!] {spare}: live interval live#{D0} (ends {D3}, writer test) still holds days' \
        in capsys.readouterr().out


def test_dry_run_reports_a_roster_vehicles_interval_closed_after_the_pause_date(world, capsys):
    """A removal that stopped part-way on a later date closed the vehicle's own interval
    there; a pause from an earlier date keeps that end date (the removal never re-closes),
    so the dry run must say so, as --apply's final check does. Pausing from that end date
    works."""
    live, _spare = _two_live_one_spare(world)
    import _lib.record_coverage as rc
    rc.close_interval(world.cov, vehicle_id=live[0], source='live', from_date=D0,
                      until_date=D3, writer='test', writer_version='1')
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        _mod.run(['--pause', '--date', D1])
    assert exc.value.code == 1
    assert f'[!] {live[0]}: live interval live#{D0} (ends {D3}, writer test) holds days' \
        in capsys.readouterr().out
    assert world.run(D3, '--pause') == 0
    _no_live_from(world, live, D3)


@pytest.mark.parametrize('pause_date', [D0, '2026-10-11'])
def test_a_pause_on_or_before_a_vehicles_add_day_is_refused(world, capsys, pause_date):
    """An interval can't end on its first day, so the removal of a vehicle added on or
    after --date would fail on every re-run while the marker pinned the date (review c1
    C1). Refused before anything is written, in the dry run too."""
    live, _spare = _two_live_one_spare(world)
    before = _snapshot(world)
    with pytest.raises(SystemExit) as exc:
        _mod.run(['--pause', '--date', pause_date])
    assert exc.value.code == 2
    assert world.run(pause_date, '--pause') == 2
    assert _snapshot(world) == before and _marker(world) is None
    err = capsys.readouterr().err
    assert f'a pause from {pause_date} would leave no live day to close for' in err
    assert f'{live[0]} (added {D0})' in err and f'Pause from a date after {D0}' in err
    assert world.run(D1, '--pause') == 0             # the next day works


def test_a_provisioning_row_on_its_add_day_is_refused_too(world, capsys):
    """A crash after the interval opened leaves a 'provisioning' row whose interval is open
    from its add day; a pause that day would fail its removal the same way (review c2).

    Changed in lane L cycle 2: add_vehicle() → add_vehicle(cert=True); FWE-only roster
    requires a certificate row to reach put_interval.after.
    """
    world.add_vehicle('VEH-A', cert=True)
    world.crash['put_interval.after'] = 1
    assert world.run(D0) == 1
    row = world.roster()['VEH-A']
    assert row['state'] == 'provisioning' and row['addedAt'] == D0
    assert [i['coverageKey'] for i in world.intervals('VEH-A')] == [f'live#{D0}']
    assert world.run(D0, '--pause') == 2
    assert _marker(world) is None
    assert 'VEH-A (added 2026-10-12)' in capsys.readouterr().err
    assert world.run(D1, '--pause') == 0
    assert world.roster() == {}
    _no_live_from(world, ['VEH-A'], D1)


def test_the_refusal_names_the_latest_add_day(world, capsys):
    """Late vehicles added on different days: the advised date is after the latest."""
    live, spare = _two_live_one_spare(world)
    assert world.run(D1, '--remove', live[0]) == 0   # the spare takes the slot on D1
    assert world.roster()[spare]['addedAt'] == D1
    capsys.readouterr()
    assert world.run(D0, '--pause') == 2
    err = capsys.readouterr().err
    assert f'{live[1]} (added {D0})' in err and f'{spare} (added {D1})' in err
    assert f'Pause from a date after {D1}.' in err
    assert world.run(D2, '--pause') == 0


def test_a_late_row_under_an_existing_marker_names_the_way_out(world, capsys):
    """A roster run during a pause can add a row after the marker; then no command can
    finish the pause, so the refusal says to delete the marker first."""
    live, spare = _two_live_one_spare(world)
    assert world.run(D1, '--remove', live[0]) == 0   # added on D1, then a pause from D1 marks
    _mod._save_pause(world.plan, D1)
    assert world.run(D1, '--pause') == 2
    err = capsys.readouterr().err
    assert 'already marked paused from 2026-10-13, so first delete that marker by hand' in err
    assert 'planDate=roster-meta, sk=#paused in cms-staging-storage-live-plan' in err
    world.plan.delete_item(Key={'planDate': 'roster-meta', 'sk': '#paused'})
    assert world.run(D2, '--pause') == 0
    assert world.roster() == {}


def test_pause_resume_then_pause_on_the_resume_day(world, capsys):
    """The ordinary flow that hit C1: pause, resume on a later day, pause again that day."""
    live, _spare = _two_live_one_spare(world)
    assert world.run(D1, '--pause') == 0
    assert world.run(D2, '--resume') == 0
    before = _snapshot(world)
    assert world.run(D2, '--pause') == 2
    assert _snapshot(world) == before and _marker(world) is None
    assert sorted(world.roster()) == live            # still live, still refillable
    assert world.run(D3, '--pause') == 0
    assert world.roster() == {}
    _no_live_from(world, live, D3)


# ── a pause that stops part-way ───────────────────────────────────────────────

def test_marker_is_written_before_the_first_removal(world, monkeypatch, capsys):
    """A pause killed at its first removal (the process dies: nothing after it runs) has
    already written the marker, so the next ordinary run is refused instead of refilling."""
    live, _spare = _two_live_one_spare(world)
    seen = []
    real = _mod._execute_removal

    def die(*a, **k):
        seen.append(_marker(world))
        raise KeyboardInterrupt

    monkeypatch.setattr(_mod, '_execute_removal', die)
    with pytest.raises(KeyboardInterrupt):
        world.run(D1, '--pause')
    assert len(seen) == 1 and seen[0] is not None and seen[0]['pauseDate'] == D1
    monkeypatch.setattr(_mod, '_execute_removal', real)
    assert world.run(D2) == 2
    assert sorted(world.roster()) == live           # untouched, and nothing added


@pytest.mark.parametrize('point', ['close_interval.before', 'close_interval.after'])
def test_unfinished_pause_still_refuses_refills(world, capsys, point):
    """The marker is written before the first removal: after a crash mid-pause, a normal
    run (dry or --apply) is refused and adds nothing; --resume refuses an unfinished
    pause; the same pause re-run finishes it.

    Changed in lane L cycle 2: retire.before → close_interval.after (FWE-only roster
    does not retire pre-existing certificates, so retire.before is never reached).
    """
    live, spare = _two_live_one_spare(world)
    world.crash[point] = 1
    assert world.run(D1, '--pause') == 1
    assert world.crash[point] == 0
    assert _marker(world)['pauseDate'] == D1
    left = set(world.roster())
    assert len(left) == 1, left
    before = _snapshot(world)
    assert world.run(D2) == 2                       # --apply refused
    with pytest.raises(SystemExit) as exc:          # dry run refused
        _mod.run(['--date', D2])
    assert exc.value.code == 2
    assert world.run(D2, '--resume') == 2           # resume refuses an unfinished pause
    assert world.run(D2, '--pause') == 2            # another pause date is refused
    assert _snapshot(world) == before
    err = capsys.readouterr().err
    assert 'the live tier is paused from 2026-10-13' in err
    assert '--pause --apply --date 2026-10-13 to finish an unfinished pause' in err
    assert 'is unfinished: 1 roster row(s) remain' in err
    assert world.run(D1, '--pause') == 0            # finishing it
    assert world.roster() == {}
    _no_live_from(world, live + [spare], D1)
    assert spare not in world.minted


# ── refusals while paused, and the resume ─────────────────────────────────────

def test_every_other_run_is_refused_while_paused(world, capsys):
    live, spare = _two_live_one_spare(world)
    assert world.run(D1, '--pause') == 0
    before = _snapshot(world)
    for extra in ([], ['--remove', live[0]], ['--size', '25']):
        assert world.run(D2, *extra) == 2
        with pytest.raises(SystemExit) as exc:
            _mod.run(['--date', D2, *extra])
        assert exc.value.code == 2
    assert _snapshot(world) == before
    assert 'REFUSED: the live tier is paused from 2026-10-13' in capsys.readouterr().err


def test_resume_adds_the_tier_back_and_clears_the_marker(world):
    live, spare = _two_live_one_spare(world)
    assert world.run(D1, '--pause') == 0
    before = _snapshot(world)
    with pytest.raises(SystemExit) as exc:          # the dry run shows the resume, writes nothing
        _mod.run(['--resume', '--date', D3])
    assert exc.value.code == 0 and _snapshot(world) == before
    assert world.run(D3, '--resume') == 0
    assert _marker(world) is None
    roster = world.roster()
    assert sorted(roster) == live and {r['state'] for r in roster.values()} == {'live'}
    for vid in live:
        ivs = sorted((i['coverageKey'], i.get('untilDate')) for i in world.intervals(vid))
        assert ivs == [(f'live#{D0}', D1), (f'live#{D3}', None)], ivs
        assert roster[vid]['addedAt'] == D3
        assert open_live_interval(world.cov, vid, D2) is None       # the paused days
        assert open_live_interval(world.cov, vid, D3) is not None
    assert world.run(D3) == 0                       # an ordinary run afterwards: unchanged
    assert sorted(world.roster()) == live


def test_resume_on_the_pause_date_is_allowed(world):
    live, _spare = _two_live_one_spare(world)
    assert world.run(D1, '--pause') == 0
    assert world.run(D1, '--resume') == 0
    assert sorted(world.roster()) == live


def test_resume_refused_when_not_paused(world, capsys):
    _two_live_one_spare(world)
    before = _snapshot(world)
    assert world.run(D1, '--resume') == 2
    assert _snapshot(world) == before
    assert 'the live tier is not paused' in capsys.readouterr().err


def test_resume_refused_before_the_pause_date(world, capsys):
    _two_live_one_spare(world)
    assert world.run(D2, '--pause') == 0
    before = _snapshot(world)
    assert world.run(D1, '--resume') == 2
    assert _snapshot(world) == before
    assert f'--date {D1} is before the pause date {D2}' in capsys.readouterr().err


def test_resume_refused_when_the_marker_changed(world, capsys):
    """The marker is cleared only if it is still the one this run read."""
    _two_live_one_spare(world)
    assert world.run(D1, '--pause') == 0
    real = _mod._load_pause
    stale = dict(real(world.plan), pausedAt='2000-01-01T00:00:00')
    world.mp.setattr(_mod, '_load_pause', lambda table: stale)
    assert world.run(D2, '--resume') == 1
    assert _marker(world)['pauseDate'] == D1 and world.roster() == {}
    assert 'the pause marker could not be cleared' in capsys.readouterr().err


# ── the marker read and the flags ─────────────────────────────────────────────

def test_the_marker_is_written_once(world):
    """A second pause run racing the first can't overwrite its marker (conditional put)."""
    _mod._save_pause(world.plan, D1)
    first = _marker(world)
    with pytest.raises(ClientError) as exc:
        _mod._save_pause(world.plan, D2)
    assert exc.value.response['Error']['Code'] == 'ConditionalCheckFailedException'
    assert _marker(world) == first


def test_a_failed_marker_read_stops_the_run(monkeypatch):
    """No run may treat an unreadable marker as "not paused"."""
    err = ClientError({'Error': {'Code': 'ProvisionedThroughputExceededException'}}, 'GetItem')
    table = MagicMock()
    table.get_item.side_effect = err
    with pytest.raises(ClientError):
        _mod._load_pause(table)
    assert table.get_item.call_args.kwargs['ConsistentRead'] is True
    session = MagicMock()
    session.resource.return_value.Table.return_value = table
    fake_boto3 = MagicMock()
    fake_boto3.Session.return_value = session
    monkeypatch.setattr(_mod, 'boto3', fake_boto3)
    monkeypatch.setattr(_mod, '_install_dry_run_guard', lambda s, st: None)
    found = []
    monkeypatch.setattr(_mod, 'discover', lambda *a, **k: found.append(1) or {})
    with pytest.raises(ClientError):
        _mod.run(['--date', D1])
    assert found == []
    table.put_item.assert_not_called()
    table.delete_item.assert_not_called()


@pytest.mark.parametrize('argv', [
    ['--pause', '--resume'],
    ['--pause', '--remove', 'VEH-A'],
    ['--pause', '--date', '10/13/2026'],
    ['--resume', '--date', 'today'],
])
def test_flag_combinations_refused(argv):
    with pytest.raises(SystemExit) as exc:
        _mod.parse_args(argv)
    assert exc.value.code == 2
