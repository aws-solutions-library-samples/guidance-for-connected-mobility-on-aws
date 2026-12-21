# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The one-off car-share member assignment: its plan, its pacing and its reader gate.

Issue ``2026-10-20-safety-rules-without-json-fields``. Run from the repo root::

    deployment/.venv/bin/python -m pytest deployment/scripts/tests/test_assign_rental_member_drivers.py -q
"""

from __future__ import annotations

import datetime as _dt
import io
import os
import sys
import zipfile

import pytest

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import assign_rental_member_drivers as a  # noqa: E402
import backfill_managed_fleet_history as bf  # noqa: E402

H = 3_600_000


def _trip(tid, vid, start_h, end_h, driver=None):
    t = {'tripId': tid, 'vehicleId': vid, 'startTime': start_h * H, 'endTime': end_h * H,
         'distance': 10}
    if driver:
        t['driverId'] = driver
    return t


def _cars(*ids):
    return [{'vehicleId': v, 'fleetId': a.FLEET, 'locationId': 'LOC-1'} for v in ids]


# ── plan_assignment ───────────────────────────────────────────────────────────


def test_each_driverless_trip_gets_its_cars_member_and_its_event_follows():
    trips = [_trip('t1', 'CAR-A', 1, 2), _trip('t2', 'CAR-A', 3, 4), _trip('t3', 'CAR-B', 1, 2)]
    events = [{'eventId': 'e1', 'tripId': 't2'}, {'eventId': 'e2', 'tripId': 't3'}]
    plan = a.plan_assignment(_cars('CAR-A', 'CAR-B'), trips, events, live=set())
    by_trip = {w['tripId']: w['driverId'] for w in plan['trips']}
    for t in trips:
        assert by_trip[t['tripId']] == bf.rental_member_for_trip(
            bf.rental_member_ids(t['vehicleId']), t['tripId'])
    assert {e['eventId']: e['driverId'] for e in plan['events']} == {
        'e1': by_trip['t2'], 'e2': by_trip['t3']}
    assert len(plan['members']) == 4 and plan['checks']['overlaps'] == 0


def test_a_trip_or_event_that_has_a_driver_is_left_alone():
    trips = [_trip('t1', 'CAR-A', 1, 2, driver='DRV-X')]
    events = [{'eventId': 'e1', 'tripId': 't1'}, {'eventId': 'e2', 'tripId': 't1', 'driverId': 'D'}]
    plan = a.plan_assignment(_cars('CAR-A'), trips, events, live=set())
    assert plan['trips'] == []
    assert plan['events'] == [{'eventId': 'e1', 'tripId': 't1', 'driverId': 'DRV-X'}]  # its trip's
    assert plan['checks']['has_driver'] == 1


def test_live_roster_cars_are_never_touched():
    trips = [_trip('t1', 'CAR-LIVE', 1, 2)]
    plan = a.plan_assignment(_cars('CAR-LIVE'), trips, [{'eventId': 'e1', 'tripId': 't1'}],
                             live={'CAR-LIVE'})
    assert plan['trips'] == [] and plan['events'] == [] and plan['members'] == []
    assert plan['checks']['live_vehicle'] == 1


def test_overlapping_trips_of_one_member_are_counted():
    """The gate the run refuses on: a car whose own trips overlap would put a member
    on two trips at once (one car's trips never overlap in the data)."""
    trips = [_trip(f't{n}', 'CAR-A', 1, 5) for n in range(6)]          # all at the same time
    plan = a.plan_assignment(_cars('CAR-A'), trips, [], live=set())
    assert plan['checks']['overlaps'] > 0


def test_an_event_without_a_known_trip_is_counted_not_guessed():
    plan = a.plan_assignment(_cars('CAR-A'), [], [{'eventId': 'e1', 'tripId': 'nope'}], live=set())
    assert plan['events'] == [] and plan['checks']['events_unmatched'] == 1


def test_member_rows_are_deterministic_and_belong_to_the_fleet():
    now = _dt.datetime(2026, 10, 20, tzinfo=_dt.timezone.utc)
    mid = bf.rental_member_ids('CAR-A')[0]
    r1, r2 = a.member_row(mid, 'CAR-A', 'Dallas', 60, 900.0, now), \
        a.member_row(mid, 'CAR-A', 'Dallas', 60, 900.0, now)
    assert r1 == r2
    assert r1['fleetId'] == a.FLEET and r1['homeBase'] == 'Dallas' and r1['status'] == 'active'
    assert 'assignedVehicleId' not in r1, 'members are not fleet drivers with a car'
    assert r1['email'].endswith('@example.com')


# ── Pacer ─────────────────────────────────────────────────────────────────────


class _Clock:
    def __init__(self, now):
        self.t, self.wall, self.slept = 0.0, now, []

    def clock(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s
        self.wall += _dt.timedelta(seconds=s)

    def now(self):
        return self.wall


def test_the_pacer_holds_the_write_rate():
    c = _Clock(_dt.datetime(2026, 10, 20, 12, tzinfo=_dt.timezone.utc))
    p = a.Pacer(25, ('04:00', '06:15'), clock=c.clock, sleep=c.sleep, now=c.now)
    for _ in range(100):
        p.wait()
    assert c.t >= 99 / 25 - 1e-9


def test_the_pacer_sleeps_through_the_pause_window():
    c = _Clock(_dt.datetime(2026, 10, 21, 4, 30, tzinfo=_dt.timezone.utc))
    p = a.Pacer(25, ('04:00', '06:15'), clock=c.clock, sleep=c.sleep, now=c.now)
    p.wait()
    assert c.now().strftime('%H:%M') >= '06:15'
    assert not a.in_pause(_dt.datetime(2026, 10, 21, 6, 15, tzinfo=_dt.timezone.utc), '04:00', '06:15')
    assert a.in_pause(_dt.datetime(2026, 10, 21, 4, 0, tzinfo=_dt.timezone.utc), '04:00', '06:15')


# ── check_readers ─────────────────────────────────────────────────────────────


class _Exc(Exception):
    pass


class _Fake:
    """dynamodb, lambda and pipes in one, enough for check_readers."""

    class exceptions:  # noqa: N801
        PolicyNotFoundException = _Exc

    def __init__(self, readers, handler=b'print(1)', pipes=()):
        self.readers, self.handler, self.pipes_ = readers, handler, list(pipes)

    def describe_table(self, TableName):
        return {'Table': {'LatestStreamArn': f'arn:{TableName}/stream'}}

    def describe_kinesis_streaming_destination(self, TableName):
        return {'KinesisDataStreamDestinations': []}

    def get_resource_policy(self, ResourceArn):
        raise _Exc()

    def get_paginator(self, _name):
        fake = self

        class _P:
            def paginate(self, EventSourceArn):
                table = EventSourceArn.split('storage-')[1].split('/')[0]
                yield {'EventSourceMappings': [{'FunctionArn': f'arn:aws:lambda:r:a:function:{f}'}
                                               for f in fake.readers.get(table, [])]}
        return _P()

    def get_function(self, FunctionName):
        return {'Code': {'Location': 'https://x'}}

    def list_pipes(self, SourcePrefix):
        return {'Pipes': [{'Name': n} for n in self.pipes_]}


class _Session:
    def __init__(self, fake):
        self.fake = fake

    def client(self, *_a, **_k):
        return self.fake


def _zip(handler: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('handler.py', handler)
    return buf.getvalue()


_T = 'adp-staging-foundation-cms-ingest-transformer'
_U = 'cms-staging-storage-SafetyEventLatestUpdaterE9E9F2-v8K0cksCUmog'


def test_the_reviewed_readers_pass(monkeypatch):
    import hashlib
    body = b'reviewed'
    monkeypatch.setitem(a.KNOWN_READERS['safety-events'], _U, hashlib.sha256(body).hexdigest())
    fake = _Fake({'drivers': [_T], 'trips': [_T], 'safety-events': [_U, _T]})
    facts = a.check_readers(_Session(fake), 'staging', 'us-west-2', fetch=lambda u: _zip(body))
    assert facts['safety-events'] == [_U, _T]


def test_an_unknown_reader_stops_the_run():
    fake = _Fake({'trips': [_T, 'someone-else']})
    with pytest.raises(a.Refused, match='unknown stream reader'):
        a.check_readers(_Session(fake), 'staging', 'us-west-2', fetch=lambda u: _zip(b''))


def test_a_changed_reviewed_reader_stops_the_run():
    fake = _Fake({'safety-events': [_U]})
    with pytest.raises(a.Refused, match='changed since review'):
        a.check_readers(_Session(fake), 'staging', 'us-west-2', fetch=lambda u: _zip(b'changed'))


def test_a_pipe_stops_the_run():
    fake = _Fake({}, pipes=['p1'])
    with pytest.raises(a.Refused, match='Pipe'):
        a.check_readers(_Session(fake), 'staging', 'us-west-2', fetch=lambda u: _zip(b''))


def test_reader_check_refuses_replicas_kinesis_and_stream_policies():
    class Rep(_Fake):
        def describe_table(self, TableName):
            return {'Table': {'LatestStreamArn': 'x', 'Replicas': [{'RegionName': 'us-east-1'}]}}

    class Kin(_Fake):
        def describe_kinesis_streaming_destination(self, TableName):
            return {'KinesisDataStreamDestinations': [{'DestinationStatus': 'UPDATING'}]}

    class Pol(_Fake):
        def get_resource_policy(self, ResourceArn):
            return {'Policy': '{}'}

    for cls, msg in ((Rep, 'replicas'), (Kin, 'Kinesis'), (Pol, 'resource policy')):
        with pytest.raises(a.Refused, match=msg):
            a.check_readers(_Session(cls({})), 'staging', 'us-west-2', fetch=lambda u: _zip(b''))
    # A disabled destination does not stream.
    class Off(_Fake):
        def describe_kinesis_streaming_destination(self, TableName):
            return {'KinesisDataStreamDestinations': [{'DestinationStatus': 'DISABLED'}]}
    a.check_readers(_Session(Off({})), 'staging', 'us-west-2', fetch=lambda u: _zip(b''))


def test_an_unknown_reader_on_the_drivers_table_stops_the_run():
    with pytest.raises(a.Refused, match='unknown stream reader'):
        a.check_readers(_Session(_Fake({'drivers': ['other']})), 'staging', 'us-west-2',
                        fetch=lambda u: _zip(b''))


def test_pipes_are_read_past_the_first_page():
    class Paged(_Fake):
        def list_pipes(self, SourcePrefix, NextToken=None):
            return {'Pipes': [{'Name': 'late'}]} if NextToken else {'Pipes': [], 'NextToken': 't'}
    with pytest.raises(a.Refused, match='late'):
        a.check_readers(_Session(Paged({})), 'staging', 'us-west-2', fetch=lambda u: _zip(b''))


# ── plan_assignment: review cycle 1 warnings ─────────────────────────────────


def test_a_live_car_with_a_driven_trip_has_none_of_its_events_planned():
    trips = [_trip('t1', 'CAR-LIVE', 1, 2, driver='DRV-L')]
    events = [{'eventId': 'e1', 'vehicleId': 'CAR-LIVE', 'tripId': 't1'}]
    plan = a.plan_assignment(_cars('CAR-LIVE'), trips, events, live={'CAR-LIVE'})
    assert plan['events'] == [] and plan['trips'] == [] and plan['members'] == []


def test_a_driverless_event_on_a_live_car_is_counted_for_the_gate():
    plan = a.plan_assignment(_cars('CAR-A'), [], [{'eventId': 'e1', 'vehicleId': 'CAR-L'}],
                             live={'CAR-L'})
    assert plan['events'] == [] and plan['checks']['events_live_vehicle'] == 1


def test_the_overlap_gate_counts_trips_that_already_carry_a_member():
    vid = 'CAR-A'
    for n in range(40):                       # find a trip id that draws the earlier driver
        if a.bf.rental_member_for_trip(a.bf.rental_member_ids(vid), f'new{n}') == \
                a.bf.rental_member_ids(vid)[0]:
            new = f'new{n}'
            break
    member = a.bf.rental_member_ids(vid)[0]
    trips = [_trip('old', vid, 1, 5, driver=member), _trip(new, vid, 2, 3)]
    assert a.plan_assignment(_cars(vid), trips, [], live=set())['checks']['overlaps'] == 1


def test_a_trip_with_no_end_is_open_for_the_overlap_gate():
    vid = 'CAR-A'
    member = a.bf.rental_member_ids(vid)[0]
    open_trip = {'tripId': 'old', 'vehicleId': vid, 'startTime': 1 * H, 'driverId': member}
    later = [t for t in (_trip(f'n{k}', vid, 3 + 2 * k, 4 + 2 * k) for k in range(20))
             if a.bf.rental_member_for_trip(a.bf.rental_member_ids(vid), t['tripId']) == member]
    plan = a.plan_assignment(_cars(vid), [open_trip, later[0]], [], live=set())
    assert plan['checks']['overlaps'] == 1


def test_pause_windows_must_be_zero_padded_and_ordered():
    assert a.valid_pause('04:00', '06:15')
    assert not a.valid_pause('4:00', '06:15')
    assert not a.valid_pause('23:00', '01:00')
    assert not a.valid_pause('06:15', '06:15')


def test_the_pacer_rechecks_after_a_pause_and_a_refusal_stops_it():
    c = _Clock(_dt.datetime(2026, 10, 21, 5, 0, tzinfo=_dt.timezone.utc))
    calls = []

    def stop():
        calls.append(c.now())
        raise a.Refused('reader added')
    p = a.Pacer(25, ('04:00', '06:15'), clock=c.clock, sleep=c.sleep, now=c.now, on_resume=stop)
    with pytest.raises(a.Refused):
        p.wait()
    assert len(calls) == 1 and calls[0].strftime('%H:%M') >= '06:15'
    # Outside a pause there is no recheck.
    c2 = _Clock(_dt.datetime(2026, 10, 21, 12, tzinfo=_dt.timezone.utc))
    a.Pacer(25, ('04:00', '06:15'), clock=c2.clock, sleep=c2.sleep, now=c2.now,
            on_resume=stop).wait()
    assert len(calls) == 1


# ── apply: the write path ────────────────────────────────────────────────────


class _CCF(Exception):
    pass


class _WriteDdb:
    """Records writes; rows in *driven* fail their condition like DynamoDB would."""

    class exceptions:  # noqa: N801
        ConditionalCheckFailedException = _CCF

    def __init__(self, driven=()):
        self.driven, self.calls = set(driven), []

    def put_item(self, **kw):
        self.calls.append(('put', kw))
        if kw['Item']['driverId']['S'] in self.driven:
            exc = _CCF()                     # with ALL_OLD: someone else's row of that id
            exc.response = {'Item': {'driverId': kw['Item']['driverId'],
                                     'fleetId': {'S': 'another-fleet'}}}
            raise exc

    def update_item(self, **kw):
        self.calls.append(('update', kw))
        if next(iter(kw['Key'].values()))['S'] in self.driven:
            exc = _CCF()                     # with ALL_OLD: the row carries another driver
            exc.response = {'Item': {'driverId': {'S': 'DRV-OTHER'}}}
            raise exc


class _NoWait:
    def wait(self):
        pass


def _small_plan():
    trips = [_trip('t1', 'CAR-A', 1, 2), _trip('t2', 'CAR-A', 3, 4)]
    events = [{'eventId': 'e1', 'tripId': 't1'}, {'eventId': 'e2', 'tripId': 't2'}]
    return a.plan_assignment(_cars('CAR-A'), trips, events, live=set())


def test_apply_writes_members_then_trips_then_events_all_conditionally():
    plan = _small_plan()
    ddb = _WriteDdb()
    counts = a.apply(ddb, 'staging', plan, {'LOC-1': {'metro': 'Dallas'}},
                     {'CAR-A': _cars('CAR-A')[0]}, _NoWait(), log=lambda *_: None)
    kinds = [(op, kw['TableName'].split('storage-')[1]) for op, kw in ddb.calls]
    assert kinds == [('put', 'drivers')] * 2 + [('update', 'trips')] * 2 + \
        [('update', 'safety-events')] * 2
    for op, kw in ddb.calls:
        if op == 'put':
            assert kw['ConditionExpression'] == 'attribute_not_exists(driverId)'
            assert kw['ReturnValuesOnConditionCheckFailure'] == 'ALL_OLD'
        else:
            assert kw['ConditionExpression'] == (
                'attribute_exists(#k) AND (attribute_not_exists(driverId) OR driverId = :e)')
            assert kw['ExpressionAttributeValues'][':e'] == {'S': ''}
    assert counts == {'members': {'written': 2}, 'trips': {'written': 2},
                      'events': {'written': 2}}


def test_apply_never_overwrites_and_skips_events_of_a_trip_driven_since_the_read():
    plan = _small_plan()
    member = plan['members'][0][0]
    ddb = _WriteDdb(driven={member, 't1'})
    counts = a.apply(ddb, 'staging', plan, {}, {'CAR-A': _cars('CAR-A')[0]}, _NoWait(),
                     log=lambda *_: None)
    assert counts['members'] == {'skipped': 1, 'written': 1}
    assert counts['trips'] == {'skipped': 1, 'written': 1}
    assert counts['events'] == {'trip_skipped': 1, 'written': 1}
    event_keys = [kw['Key']['eventId']['S'] for op, kw in ddb.calls
                  if op == 'update' and 'eventId' in kw['Key']]
    assert event_keys == ['e2']


# ── main: the gates ──────────────────────────────────────────────────────────


@pytest.fixture
def fake_main(monkeypatch):
    import types
    import readonly_guard
    writes = []
    inputs = {'vehicles': _cars('CAR-A'), 'locations': {}, 'live': set(),
              'trips': [_trip('t1', 'CAR-A', 1, 2)], 'events': [{'eventId': 'e1', 'tripId': 't1'}]}
    monkeypatch.setattr(a, 'check_readers', lambda *a_, **k: {})
    monkeypatch.setattr(a, 'read_inputs', lambda ddb, stage: inputs)
    monkeypatch.setattr(a, 'apply', lambda *a_, **k: writes.append('apply') or {})
    monkeypatch.setattr(a, 'post_check', lambda *a_, **k: {'trips': 0, 'events': 0, 'cars': []})
    monkeypatch.setattr(a.bf, 'check_apply_guards', lambda **k: None)
    import boto3
    # The guard installs on the default session too: give it a real one, restored after.
    monkeypatch.setattr(boto3, 'DEFAULT_SESSION', boto3.Session(region_name='us-west-2'))
    monkeypatch.setattr(boto3, 'Session', lambda **k: types.SimpleNamespace(
        client=lambda *a_, **k_: object()))
    yield inputs, writes
    readonly_guard._uninstall_process_guard_for_tests()


def test_main_dry_run_installs_the_guard_and_writes_nothing(fake_main):
    import readonly_guard
    _inputs, writes = fake_main
    assert a.main(['--expect-trips', '1', '--expect-events', '1']) == 0
    assert readonly_guard.process_guard_installed() and writes == []


def test_main_refuses_on_a_count_mismatch(fake_main):
    _inputs, writes = fake_main
    assert a.main(['--apply', '--account-id', '1', '--expect-trips', '2',
                   '--expect-events', '1']) == 2
    assert writes == []


def test_main_refuses_on_overlaps_and_on_live_cars(fake_main):
    inputs, writes = fake_main
    inputs['trips'] = [_trip(f't{n}', 'CAR-A', 1, 5) for n in range(6)]
    inputs['events'] = []                      # only the overlap gate can refuse here
    assert a.main(['--apply', '--account-id', '1', '--expect-trips', '6',
                   '--expect-events', '0']) == 2
    inputs['trips'] = [_trip('t1', 'CAR-L', 1, 2)]
    inputs['vehicles'] = _cars('CAR-A', 'CAR-L')
    inputs['live'] = {'CAR-L'}
    assert a.main(['--apply', '--account-id', '1', '--expect-trips', '0',
                   '--expect-events', '0']) == 2
    assert writes == []


def test_main_applies_when_every_gate_holds(fake_main):
    _inputs, writes = fake_main
    assert a.main(['--apply', '--account-id', '1', '--expect-trips', '1',
                   '--expect-events', '1']) == 0
    assert writes == ['apply']


def test_main_refuses_on_driverless_rows_of_live_or_unenrolled_cars(fake_main):
    inputs, writes = fake_main
    inputs['trips'], inputs['live'] = [], {'CAR-L'}
    inputs['events'] = [{'eventId': 'e9', 'vehicleId': 'CAR-L'}]
    assert a.main(['--apply', '--account-id', '1', '--expect-trips', '0',
                   '--expect-events', '0']) == 2
    inputs['events'], inputs['live'] = [], set()
    inputs['trips'] = [_trip('t9', 'CAR-ELSEWHERE', 1, 2)]
    assert a.main(['--apply', '--account-id', '1', '--expect-trips', '0',
                   '--expect-events', '0']) == 2
    assert writes == []


def test_main_rejects_an_unpadded_pause(fake_main):
    with pytest.raises(SystemExit):
        a.main(['--expect-trips', '1', '--expect-events', '1', '--pause-from', '4:00'])


def test_main_hands_the_recheck_to_the_pacer(fake_main, monkeypatch):
    seen = {}
    monkeypatch.setattr(a, 'make_recheck', lambda session, ddb, stage, region, touched:
                        seen.setdefault('touched', touched) and 'RECHECK')

    class P:
        def __init__(self, *a_, on_resume=None, **k):
            seen['on_resume'] = on_resume
    monkeypatch.setattr(a, 'Pacer', P)
    assert a.main(['--apply', '--account-id', '1', '--expect-trips', '1',
                   '--expect-events', '1']) == 0
    assert seen['on_resume'] == 'RECHECK' and 'CAR-A' in seen['touched']


# ── make_recheck, read_live_roster, post_check ───────────────────────────────


class _Pages:
    """A fake ddb whose paginators record their kwargs and return canned pages."""

    def __init__(self, pages):
        self.pages, self.kwargs = pages, []

    def get_paginator(self, _name):
        outer = self

        class _P:
            def paginate(self, **kw):
                outer.kwargs.append(kw)
                yield from outer.pages(kw)
        return _P()

    def query(self, **kw):
        self.kwargs.append(kw)
        return next(iter(self.pages(kw)))


def test_the_live_roster_is_every_live_coverage_row():
    ddb = _Pages(lambda kw: [{'Items': [{'vehicleId': {'S': 'CAR-L'}}]}])
    assert a.read_live_roster(ddb, 'staging') == {'CAR-L'}
    kw = ddb.kwargs[0]
    assert kw['TableName'] == 'cms-staging-storage-record-coverage'
    assert kw['FilterExpression'] == 'begins_with(coverageKey, :l)'
    assert kw['ExpressionAttributeValues'] == {':l': {'S': 'live#'}}


def test_the_recheck_stops_on_a_touched_live_car_or_a_reader_and_passes_otherwise(monkeypatch):
    readers = []
    monkeypatch.setattr(a, 'check_readers', lambda *a_, **k: readers.append(1) or {})
    monkeypatch.setattr(a, 'read_live_roster', lambda ddb, stage: {'CAR-L'})
    with pytest.raises(a.Refused, match='live roster'):
        a.make_recheck(None, None, 'staging', 'r', {'CAR-L', 'CAR-A'})()
    a.make_recheck(None, None, 'staging', 'r', {'CAR-A'})()            # untouched: passes
    assert readers == [1, 1]

    def boom(*a_, **k):
        raise a.Refused('unknown stream reader x')
    monkeypatch.setattr(a, 'check_readers', boom)
    with pytest.raises(a.Refused, match='unknown stream reader'):
        a.make_recheck(None, None, 'staging', 'r', {'CAR-A'})()


def test_post_check_counts_driverless_rows_per_car_through_the_vehicle_indexes():
    rows = {('CAR-A', 'vehicleId-startTime-index'): [{'fleetId': {'S': 'f'}}, {}],
            ('CAR-B', 'vehicleId-timestamp-index'): [{'fleetId': {'S': 'f'}}],
            ('CAR-L', 'vehicleId-startTime-index'): [{}]}
    ddb = _Pages(lambda kw: [{'Items': rows.get(
        (kw['ExpressionAttributeValues'][':v']['S'], kw['IndexName']), [])}])
    got = a.post_check(ddb, 'staging', ['CAR-A', 'CAR-B', 'CAR-C', 'CAR-L'], live={'CAR-L'})
    assert got == {'trips': 2, 'events': 1, 'trips_no_fleet': 1, 'events_no_fleet': 0,
                   'cars': ['CAR-A', 'CAR-B']}
    for kw in ddb.kwargs:
        assert kw['FilterExpression'] == 'attribute_not_exists(driverId) OR driverId = :e'
        assert kw['ExpressionAttributeValues'][':e'] == {'S': ''}


def test_verify_is_read_only_and_exits_1_while_driverless_rows_remain(fake_main, monkeypatch):
    import readonly_guard
    seen = []
    monkeypatch.setattr(a.bf, 'read_fleet_vehicles', lambda *a_: _cars('CAR-A', 'CAR-B'))
    monkeypatch.setattr(a, 'read_live_roster', lambda ddb, stage: set())
    result = {'trips': 1, 'events': 0, 'trips_no_fleet': 0, 'events_no_fleet': 0, 'cars': ['CAR-A']}
    monkeypatch.setattr(a, 'post_check', lambda ddb, stage, cars, live=(): seen.append(cars) or result)
    assert a.main(['--verify']) == 1
    assert seen == [['CAR-A', 'CAR-B']] and readonly_guard.process_guard_installed()
    result.update(trips=0, cars=[])
    assert a.main(['--verify']) == 0
    with pytest.raises(SystemExit):
        a.main(['--verify', '--apply'])


def test_the_event_read_carries_vehicle_id_for_the_live_gate(monkeypatch):
    monkeypatch.setattr(a.bf, 'read_fleet_vehicles', lambda *a_: [])
    monkeypatch.setattr(a.bf, 'read_locations', lambda *a_: {})
    ddb = _Pages(lambda kw: [{'Items': []}])
    a.read_inputs(ddb, 'staging')
    ev = [kw for kw in ddb.kwargs if kw.get('IndexName') == 'fleetId-timestamp-index'][0]
    assert 'vehicleId' in [x.strip() for x in ev['ProjectionExpression'].split(',')]


def test_apply_keeps_its_counts_when_the_run_is_stopped():
    plan = _small_plan()

    class StopAfter:
        def __init__(self):
            self.n = 0

        def wait(self):
            self.n += 1
            if self.n == 3:
                raise a.Refused('reader added')
    counts: dict = {}
    with pytest.raises(a.Refused):
        a.apply(_WriteDdb(), 'staging', plan, {}, {'CAR-A': _cars('CAR-A')[0]}, StopAfter(),
                log=lambda *_: None, counts=counts)
    assert counts['members'] == {'written': 2}


# ── Network blips ────────────────────────────────────────────────────────────


from botocore.exceptions import EndpointConnectionError as _Ece  # noqa: E402


def EndpointConnectionError():  # noqa: N802 - reads like the class it builds
    return _Ece(endpoint_url='https://dynamodb.us-west-2.amazonaws.com/')


class _FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_with_retry_waits_out_a_network_blip_and_gives_up_after_its_budget():
    slept, calls = [], []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise EndpointConnectionError()
        return 'ok'
    assert a.with_retry(flaky, sleep=slept.append, log=lambda *_: None) == 'ok'
    assert slept == [10.0, 20.0]

    def down():
        raise EndpointConnectionError()
    clk = _FakeClock()
    with pytest.raises(_Ece):
        a.with_retry(down, sleep=clk.sleep, clock=clk, budget_s=60, log=lambda *_: None)
    assert clk.t == 70.0                      # 10 + 20 + 40, then the budget is spent

    def slow_down():                          # time inside the call counts too
        clk.t += 1000
        raise EndpointConnectionError()
    clk.t = 0.0
    with pytest.raises(_Ece):
        a.with_retry(slow_down, sleep=clk.sleep, clock=clk, budget_s=1800, log=lambda *_: None)
    assert clk.t < 2100

    def denied():
        calls.append('x')
        raise ValueError('not transient')
    with pytest.raises(ValueError):
        a.with_retry(denied, sleep=slept.append, log=lambda *_: None)
    assert calls.count('x') == 1


def test_query_pages_resume_from_the_last_key_after_a_blip():
    pages = [{'Items': [1], 'LastEvaluatedKey': {'k': 1}}, {'Items': [2]}]
    seen, fails = [], [1]

    class D:
        def query(self, **kw):
            seen.append(kw.get('ExclusiveStartKey'))
            if kw.get('ExclusiveStartKey') and fails:
                fails.pop()
                raise EndpointConnectionError()
            return pages[1] if kw.get('ExclusiveStartKey') else pages[0]
    import unittest.mock as m
    with m.patch.object(a.time, 'sleep', lambda s: None):
        assert a._query_all(D(), TableName='t') == [1, 2]
    assert seen == [None, {'k': 1}, {'k': 1}]


def test_a_write_whose_response_was_lost_counts_as_already_written():
    class Lost(_WriteDdb):
        def update_item(self, **kw):
            self.calls.append(('update', kw))
            exc = _CCF()
            exc.response = {'Item': {'driverId': kw['ExpressionAttributeValues'][':d']}}
            raise exc
    ddb = Lost()
    assert a._cond_update(ddb, 't', {'tripId': {'S': 't1'}}, 'SET driverId = :d',
                          {':d': {'S': 'DRV-RNT-X-1'}}) == 'already'
    assert ddb.calls[0][1]['ReturnValuesOnConditionCheckFailure'] == 'ALL_OLD'
    plan = _small_plan()
    counts = a.apply(Lost(), 'staging', plan, {}, {'CAR-A': _cars('CAR-A')[0]}, _NoWait(),
                     log=lambda *_: None)
    assert counts['trips'] == {'already': 2} and counts['events'] == {'already': 2}


def test_a_retried_write_resends_the_same_conditional_request_and_counts_once():
    class Once(_WriteDdb):
        def update_item(self, **kw):
            self.calls.append(('update', kw))
            if len(self.calls) == 1:
                raise EndpointConnectionError()
    ddb = Once()
    import unittest.mock as m
    with m.patch.object(a.time, 'sleep', lambda s: None):
        assert a._cond_update(ddb, 't', {'tripId': {'S': 't1'}}, 'SET driverId = :d',
                              {':d': {'S': 'D'}}) == 'written'
    assert len(ddb.calls) == 2 and ddb.calls[0][1] == ddb.calls[1][1]


def test_a_member_row_this_run_already_wrote_counts_as_already():
    class Lost(_WriteDdb):
        def put_item(self, **kw):
            self.calls.append(('put', kw))
            exc = _CCF()
            exc.response = {'Item': {'driverId': kw['Item']['driverId'],
                                     'fleetId': {'S': a.FLEET}}}
            raise exc
    plan = _small_plan()
    counts = a.apply(Lost(), 'staging', plan, {}, {'CAR-A': _cars('CAR-A')[0]}, _NoWait(),
                     log=lambda *_: None)
    assert counts['members'] == {'already': 2}


def test_clients_time_out_and_retry_a_few_times():
    seen = {}

    class S:
        def client(self, service, region_name=None, config=None):
            seen.update(service=service, config=config)
    a._client(S(), 'dynamodb', 'us-west-2')
    cfg = seen['config']
    assert cfg.read_timeout == 30 and cfg.connect_timeout == 10
    assert cfg.retries == {'max_attempts': 5, 'mode': 'standard'}
    assert cfg.max_pool_connections >= 40


def test_a_service_error_is_not_transient():
    from botocore.exceptions import ClientError, ReadTimeoutError
    assert not a._transient(ClientError({'Error': {'Code': 'ConditionalCheckFailedException'}}, 'X'))
    assert not a._transient(ValueError())
    from botocore.exceptions import ParamValidationError
    assert not a._transient(ParamValidationError(report='x'))
    assert a._transient(ReadTimeoutError(endpoint_url='x'))


def test_backoff_is_capped_so_a_long_outage_is_polled_every_two_minutes():
    clk, slept = _FakeClock(), []

    def sleep(s):
        slept.append(s)
        clk.sleep(s)

    def down():
        raise EndpointConnectionError()
    with pytest.raises(_Ece):
        a.with_retry(down, sleep=sleep, clock=clk, budget_s=1800, log=lambda *_: None)
    assert max(slept) == 120.0 and slept[:4] == [10.0, 20.0, 40.0, 80.0]


# ── Concurrent writes (round trips are ~1.4 s from the operator's Mac) ───────


class _SlowDdb(_WriteDdb):
    """Thread-safe recorder that sleeps per call and tracks writes in flight."""

    def __init__(self, fail_on=None, **kw):
        import threading
        super().__init__(**kw)
        self.lock, self.inflight, self.peak, self.fail_on = threading.Lock(), 0, 0, fail_on

    def _call(self, op, kw, parent):
        import time as _t
        with self.lock:
            self.inflight += 1
            self.peak = max(self.peak, self.inflight)
        try:
            _t.sleep(0.01)
            key = (kw.get('Key') or {}).get('tripId', {}).get('S')
            if self.fail_on and key == self.fail_on:
                raise RuntimeError('boom')
            with self.lock:
                return parent(self, **kw)
        finally:
            with self.lock:
                self.inflight -= 1

    def put_item(self, **kw):
        return self._call('put', kw, _WriteDdb.put_item)

    def update_item(self, **kw):
        return self._call('update', kw, _WriteDdb.update_item)


class _CountingPacer:
    def __init__(self):
        import threading
        self.n, self.threads, self._main = 0, set(), threading.main_thread()

    def wait(self):
        import threading
        self.n += 1
        self.threads.add(threading.current_thread() is self._main)


def _big_plan(n_trips=60):
    trips = [_trip(f't{k}', f'CAR-{k % 6}', 2 * (k // 6), 2 * (k // 6) + 1) for k in range(n_trips)]
    events = [{'eventId': f'e{k}', 'tripId': f't{k}'} for k in range(0, n_trips, 3)]
    return a.plan_assignment(_cars(*{t['vehicleId'] for t in trips}), trips, events, live=set())


def test_concurrent_writes_are_all_paced_bounded_and_phase_ordered():
    plan = _big_plan()
    ddb, pacer = _SlowDdb(), _CountingPacer()
    counts = a.apply(ddb, 'staging', plan, {}, {v: {'locationId': ''} for _, v in plan['members']},
                     pacer, log=lambda *_: None, workers=8)
    n = len(plan['members']) + len(plan['trips']) + len(plan['events'])
    assert pacer.n == n, 'every write waits on the pacer (the one rate limit)'
    assert pacer.threads == {True}, 'the pacer (rate cap, pause, recheck) runs on the main thread'
    assert ddb.peak <= 8 and ddb.peak > 1
    assert counts == {'members': {'written': 12}, 'trips': {'written': 60},
                      'events': {'written': 20}}
    tables = [kw['TableName'].split('storage-')[1] for _, kw in ddb.calls]
    assert tables == sorted(tables, key=['drivers', 'trips', 'safety-events'].index), \
        'no trip before every member, no event before every trip'


def test_a_concurrent_write_error_stops_the_run_and_is_raised():
    plan = _big_plan()
    ddb = _SlowDdb(fail_on='t5')
    with pytest.raises(RuntimeError, match='boom'):
        a.apply(ddb, 'staging', plan, {}, {v: {'locationId': ''} for _, v in plan['members']},
                _CountingPacer(), log=lambda *_: None, workers=4)
    assert not any('eventId' in (kw.get('Key') or {}) for _, kw in ddb.calls), 'no event phase'
    trip_calls = sum(1 for _, kw in ddb.calls if 'tripId' in (kw.get('Key') or {}))
    assert trip_calls <= 12, 'submissions stop after the error (t5 + at most 4 in flight)'


def test_concurrent_events_of_a_skipped_trip_are_still_skipped():
    plan = _big_plan()
    ddb = _SlowDdb(driven={'t0', 't3'})
    counts = a.apply(ddb, 'staging', plan, {}, {v: {'locationId': ''} for _, v in plan['members']},
                     _CountingPacer(), log=lambda *_: None, workers=8)
    assert counts['trips'] == {'written': 58, 'skipped': 2}
    assert counts['events'] == {'written': 18, 'trip_skipped': 2}


def test_a_stop_during_the_pacer_wait_still_reports_a_write_error(capsys):
    plan = _big_plan()

    class StopLater(_CountingPacer):
        def wait(self):
            super().wait()
            if self.n == 30:
                import time as _t
                _t.sleep(0.05)               # let the failing write land first
                raise a.Refused('reader added')
    ddb = _SlowDdb(fail_on='t16')            # submitted at wait 29 (12 members + 17 trips)
    with pytest.raises(a.Refused):
        a.apply(ddb, 'staging', plan, {}, {v: {'locationId': ''} for _, v in plan['members']},
                StopLater(), log=lambda *_: None, workers=4)
    assert 'boom' in capsys.readouterr().err, 'the write error is reported, not lost'
