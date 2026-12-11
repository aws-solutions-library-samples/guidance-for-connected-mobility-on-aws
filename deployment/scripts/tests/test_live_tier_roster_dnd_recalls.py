# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Roster A2c: a vehicle with an open do-not-drive recall is not live.

Backlog row "Live tier honours groundings" (2026-10-16). Roster vehicle
MRDAZ01S0PC00KH5S carried recall MRD-2026-004 (do_not_drive true) and was planned for
four drives a day. The roster reads open do-not-drive recalls once per run from the source
the recall agent cites (ADP recall_vehicle_status joined with recall_campaigns_received)
and leaves such a vehicle out, naming the campaign.

Athena fakes return GetQueryResults' real shapes: page 1 starts with the header row, every
cell is {'VarCharValue': <str>}, and a NULL cell is {}.

Run (from deployment/, AWS credentials unset)::

    env -u AWS_PROFILE AWS_ACCESS_KEY_ID=testing AWS_SECRET_ACCESS_KEY=testing \\
        ../.venv/bin/python -m pytest scripts/tests/test_live_tier_roster_dnd_recalls.py -q
"""
from __future__ import annotations

import os
import sqlite3
import sys

import boto3
import pytest
from moto import mock_aws

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import live_tier_roster as _mod  # noqa: E402

STAGE = 'staging'
DB = 'adp_staging_fleet_recall'
WORKGROUP = 'cms-staging-analytics'
KH5S = 'MRDAZ01S0PC00KH5S'


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for key in list(os.environ):
        if key.startswith('AWS_'):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_DEFAULT_REGION', 'us-west-2')


@pytest.fixture(autouse=True)
def _unguard():
    yield
    try:
        import readonly_guard as _rg
        _rg._uninstall_process_guard_for_tests()
    except Exception:
        pass


# ── a fake Athena with GetQueryResults' real shapes ────────────────────────────

def _cell(v):
    return {} if v is None else {'VarCharValue': v}


def _row(*vals):
    return {'Data': [_cell(v) for v in vals]}


_HEADER = _row('vin', 'campaign_id', 'do_not_drive')


class FakeAthena:
    def __init__(self, pages, *, states=('SUCCEEDED',)):
        self.pages = pages              # list of row lists; page 0 must carry the header
        self.states = list(states)
        self.started: list[dict] = []
        self.result_calls: list[dict] = []

    def start_query_execution(self, **kw):
        self.started.append(kw)
        return {'QueryExecutionId': 'qe-1'}

    def get_query_execution(self, QueryExecutionId):
        self.status_calls = getattr(self, 'status_calls', 0) + 1
        if self.status_calls > 1000:
            raise AssertionError('status polling has no deadline')
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return {'QueryExecution': {'Status': {'State': state, 'StateChangeReason': 'why'}}}

    def get_query_results(self, **kw):
        self.result_calls.append(kw)
        if len(self.result_calls) > 50:
            raise AssertionError('result paging does not advance')
        i = int(kw.get('NextToken') or 0)
        page = {'ResultSet': {'Rows': self.pages[i]}}
        if i + 1 < len(self.pages):
            page['NextToken'] = str(i + 1)
        return page


class FakeSession:
    def __init__(self, athena):
        self.athena = athena
        self.client_calls: list = []

    def client(self, name, **kw):
        self.client_calls.append((name, kw))
        assert name == 'athena', name
        return self.athena


class Clock:
    """A clock that moves 1 s per read, and a sleep that records."""

    def __init__(self):
        self.t = 0.0
        self.sleeps = 0

    def __call__(self):
        self.t += 1.0
        return self.t

    def sleep(self, _s):
        self.sleeps += 1


# ── _open_dnd_recalls ──────────────────────────────────────────────────────────

def test_reads_every_page_and_names_each_open_campaign():
    athena = FakeAthena([
        [_HEADER, _row(KH5S, 'MRD-2026-004', 'true'), _row('VIN-B', 'MRD-2026-009', 'true')],
        [_row(KH5S, 'MRD-2026-004', 'true'), _row(KH5S, 'MRD-2026-001', 'true'),
         _row('VIN-C', 'MRD-2026-002', None)],
    ])
    session = FakeSession(athena)
    out = _mod._open_dnd_recalls(session, STAGE, _clock=Clock(), _sleep=lambda s: None)
    assert out == {
        KH5S: ['MRD-2026-001', 'MRD-2026-004'],
        'VIN-B': ['MRD-2026-009'],
        'VIN-C': ['MRD-2026-002 (do-not-drive flag unreadable)'],
    }, out
    assert athena.started == [{
        'QueryString': _mod._DND_RECALL_QUERY.format(database=DB),
        'QueryExecutionContext': {'Database': DB},
        'WorkGroup': WORKGROUP,
    }], athena.started
    assert session.client_calls == [('athena', {'region_name': 'us-east-1'})]
    assert [c.get('NextToken') for c in athena.result_calls] == [None, '1']


def test_waits_for_the_query_to_finish():
    athena = FakeAthena([[_HEADER, _row(KH5S, 'MRD-2026-004', 'true')]],
                        states=('QUEUED', 'RUNNING', 'SUCCEEDED'))
    clock = Clock()
    out = _mod._open_dnd_recalls(FakeSession(athena), STAGE, _clock=clock, _sleep=clock.sleep)
    assert out == {KH5S: ['MRD-2026-004']}
    assert clock.sleeps == 2


@pytest.mark.parametrize('state', ['FAILED', 'CANCELLED'])
def test_a_failed_query_raises(state):
    athena = FakeAthena([[_HEADER]], states=(state,))
    with pytest.raises(Exception) as ei:
        _mod._open_dnd_recalls(FakeSession(athena), STAGE, _clock=Clock(), _sleep=lambda s: None)
    assert type(ei.value) is RuntimeError and state in str(ei.value), ei.value
    assert athena.result_calls == []


def test_a_query_that_never_finishes_raises_at_the_deadline():
    athena = FakeAthena([[_HEADER]], states=('RUNNING',))
    clock = Clock()
    with pytest.raises(Exception) as ei:
        _mod._open_dnd_recalls(FakeSession(athena), STAGE, _clock=clock, _sleep=clock.sleep)
    assert type(ei.value) is RuntimeError and 'not done' in str(ei.value), ei.value
    assert clock.t <= _mod._DND_RECALL_TIMEOUT_S + 5


@pytest.mark.parametrize('pages', [
    [[]],                                                       # no header row at all
    [[_row('vin', 'campaign_id')]],                             # a column missing
    [[_row('campaign_id', 'vin', 'do_not_drive')]],             # columns reordered
])
def test_an_unexpected_result_shape_raises(pages):
    with pytest.raises(Exception) as ei:
        _mod._open_dnd_recalls(FakeSession(FakeAthena(pages)), STAGE,
                               _clock=Clock(), _sleep=lambda s: None)
    assert type(ei.value) is RuntimeError and 'columns' in str(ei.value), ei.value


def test_an_unexpected_flag_value_raises():
    athena = FakeAthena([[_HEADER, _row(KH5S, 'MRD-2026-004', 'yes')]])
    with pytest.raises(Exception) as ei:
        _mod._open_dnd_recalls(FakeSession(athena), STAGE, _clock=Clock(), _sleep=lambda s: None)
    assert type(ei.value) is RuntimeError and "'yes'" in str(ei.value), ei.value


def test_a_false_flag_is_never_listed():
    athena = FakeAthena([[_HEADER, _row(KH5S, 'MRD-2026-004', 'false')]])
    assert _mod._open_dnd_recalls(FakeSession(athena), STAGE, _clock=Clock(),
                                  _sleep=lambda s: None) == {}


# ── the query selects the right rows (SQLite runs the same SQL text) ───────────

def test_query_selects_unremedied_do_not_drive_rows():
    """Run _DND_RECALL_QUERY itself over every remedied x do_not_drive combination
    (TRUE/FALSE/NULL each). It must return exactly the rows that are not remedied and
    whose campaign is not explicitly do_not_drive FALSE, joined on campaign_id."""
    con = sqlite3.connect(':memory:')
    con.execute(f"ATTACH ':memory:' AS {DB}")
    con.execute(f'CREATE TABLE {DB}.recall_campaigns_received (campaign_id TEXT, do_not_drive BOOLEAN)')
    con.execute(f'CREATE TABLE {DB}.recall_vehicle_status (campaign_id TEXT, vin TEXT, remedied BOOLEAN)')
    flags = {'T': True, 'F': False, 'N': None}
    for d in flags:
        con.execute(f'INSERT INTO {DB}.recall_campaigns_received VALUES (?, ?)', (f'C-{d}', flags[d]))
        for r in flags:
            con.execute(f'INSERT INTO {DB}.recall_vehicle_status VALUES (?, ?, ?)',
                        (f'C-{d}', f'V-{d}{r}', flags[r]))
    con.execute(f"INSERT INTO {DB}.recall_vehicle_status VALUES ('C-unknown', 'V-orphan', 0)")
    rows = con.execute(_mod._DND_RECALL_QUERY.format(database=DB)).fetchall()
    got = sorted((vin, cid) for vin, cid, _flag in rows)
    assert got == [('V-NF', 'C-N'), ('V-NN', 'C-N'), ('V-TF', 'C-T'), ('V-TN', 'C-T')], got
    assert [c[0] for c in con.execute(_mod._DND_RECALL_QUERY.format(database=DB)).description] \
        == _mod._DND_RECALL_COLUMNS


# ── _check_eligibility A2c ─────────────────────────────────────────────────────

@pytest.fixture
def tables():
    with mock_aws():
        ddb = boto3.resource('dynamodb', region_name='us-west-2')
        ddb.create_table(
            TableName=f'cms-{STAGE}-storage-dtc-history',
            KeySchema=[{'AttributeName': 'vehicleId', 'KeyType': 'HASH'},
                       {'AttributeName': 'timestamp', 'KeyType': 'RANGE'}],
            AttributeDefinitions=[{'AttributeName': 'vehicleId', 'AttributeType': 'S'},
                                  {'AttributeName': 'timestamp', 'AttributeType': 'N'}],
            BillingMode='PAY_PER_REQUEST')
        ddb.create_table(
            TableName=f'cms-{STAGE}-storage-vehicle-groundings',
            KeySchema=[{'AttributeName': 'vehicleId', 'KeyType': 'HASH'},
                       {'AttributeName': 'actionId', 'KeyType': 'RANGE'}],
            AttributeDefinitions=[{'AttributeName': 'vehicleId', 'AttributeType': 'S'},
                                  {'AttributeName': 'actionId', 'AttributeType': 'S'}],
            BillingMode='PAY_PER_REQUEST')
        # A2a reads the stored faultState (issue 2026-10-30-uds-dtc-path, F2).
        ddb.create_table(
            TableName=f'cms-{STAGE}-storage-vehicles',
            KeySchema=[{'AttributeName': 'vehicleId', 'KeyType': 'HASH'}],
            AttributeDefinitions=[{'AttributeName': 'vehicleId', 'AttributeType': 'S'}],
            BillingMode='PAY_PER_REQUEST')
        yield boto3.Session(region_name='us-west-2')


def _vehicle(vid, vin=None, fwe=False):
    return {'vehicleId': vid, 'vin': vid if vin is None else vin, 'locationId': 'loc-0',
            'fuelType': 'electric', 'batteryCapacityKwh': 75.0, 'fweProvisioned': fwe}


def test_a_vehicle_with_an_open_do_not_drive_recall_is_not_eligible(tables):
    recalls = {KH5S: ['MRD-2026-004']}
    assert _mod._check_eligibility(tables, STAGE, _vehicle(KH5S), dnd_recalls=recalls) \
        == 'open do-not-drive recall MRD-2026-004'
    # control: another VIN on the same run is eligible
    assert _mod._check_eligibility(tables, STAGE, _vehicle('MRDOTHER000000001'),
                                   dnd_recalls=recalls) is None


def test_the_recall_is_matched_on_the_vin_not_the_vehicle_id(tables):
    recalls = {'VIN-OF-VEH-1': ['MRD-2026-004']}
    assert _mod._check_eligibility(tables, STAGE, _vehicle('VEH-1', vin='VIN-OF-VEH-1'),
                                   dnd_recalls=recalls) == 'open do-not-drive recall MRD-2026-004'
    assert _mod._check_eligibility(tables, STAGE, _vehicle('VIN-OF-VEH-1', vin='OTHER'),
                                   dnd_recalls=recalls) is None


def test_a_failed_recall_read_fails_every_check(tables):
    err = RuntimeError('do-not-drive recall query FAILED: denied')
    with pytest.raises(RuntimeError) as ei:
        _mod._check_eligibility(tables, STAGE, _vehicle(KH5S), dnd_recalls=err)
    assert ei.value is err


def test_a_vehicle_without_a_vin_cannot_be_checked(tables):
    with pytest.raises(Exception) as ei:
        _mod._check_eligibility(tables, STAGE, _vehicle('VEH-NOVIN', vin=''), dnd_recalls={})
    assert type(ei.value) is ValueError and 'no VIN' in str(ei.value), ei.value


# ── run(): the dry run and --apply leave the vehicle out ───────────────────────

FLEET = 'demo-field-service'


def _setup_run(monkeypatch, vehicles, recalls):
    monkeypatch.setattr(_mod, 'discover', lambda s, st: {
        f: (vehicles if f == FLEET else []) for f in _mod.DEMO_FLEETS})
    monkeypatch.setattr(_mod, 'SIZE_SPLIT', {25: {f: (2 if f == FLEET else 0)
                                                  for f in _mod.DEMO_FLEETS}})
    monkeypatch.setattr(_mod, '_install_dry_run_guard', lambda s, st: None)
    seen = []

    def _recalls(session, stage):
        seen.append(stage)
        if isinstance(recalls, Exception):
            raise recalls
        return recalls

    monkeypatch.setattr(_mod, '_open_dnd_recalls', _recalls)
    return seen


def _make_plan_table():
    """Create the live-plan table plus the FWE-mode tables A3/A5 always read."""
    ddb = boto3.resource('dynamodb', region_name='us-west-2')
    ddb.create_table(
        TableName=f'cms-{STAGE}-storage-live-plan',
        KeySchema=[{'AttributeName': 'planDate', 'KeyType': 'HASH'},
                   {'AttributeName': 'sk', 'KeyType': 'RANGE'}],
        AttributeDefinitions=[{'AttributeName': 'planDate', 'AttributeType': 'S'},
                              {'AttributeName': 'sk', 'AttributeType': 'S'}],
        BillingMode='PAY_PER_REQUEST')
    # A3: certificate table (cert check) and campaigns table (campaign coverage).
    ddb.create_table(
        TableName=f'cms-{STAGE}-storage-vehicle-certificates',
        KeySchema=[{'AttributeName': 'vehicleId', 'KeyType': 'HASH'}],
        AttributeDefinitions=[{'AttributeName': 'vehicleId', 'AttributeType': 'S'}],
        BillingMode='PAY_PER_REQUEST')
    ddb.create_table(
        TableName=f'cms-{STAGE}-campaigns',
        KeySchema=[{'AttributeName': 'campaignId', 'KeyType': 'HASH'}],
        AttributeDefinitions=[{'AttributeName': 'campaignId', 'AttributeType': 'S'},
                               {'AttributeName': 'targetArn', 'AttributeType': 'S'}],
        GlobalSecondaryIndexes=[{
            'IndexName': 'targetArn-index',
            'KeySchema': [{'AttributeName': 'targetArn', 'KeyType': 'HASH'}],
            'Projection': {'ProjectionType': 'ALL'}}],
        BillingMode='PAY_PER_REQUEST')
    # A5: snapshot table (odometer check).
    ddb.create_table(
        TableName=f'cms-{STAGE}-storage-vehicle-snapshot',
        KeySchema=[{'AttributeName': 'vehicleId', 'KeyType': 'HASH'}],
        AttributeDefinitions=[{'AttributeName': 'vehicleId', 'AttributeType': 'S'}],
        BillingMode='PAY_PER_REQUEST')
    # D9 (task 10.1): the add path reads each candidate's coverage for an open agent interval.
    ddb.create_table(
        TableName=f'cms-{STAGE}-storage-record-coverage',
        KeySchema=[{'AttributeName': 'vehicleId', 'KeyType': 'HASH'},
                   {'AttributeName': 'coverageKey', 'KeyType': 'RANGE'}],
        AttributeDefinitions=[{'AttributeName': 'vehicleId', 'AttributeType': 'S'},
                              {'AttributeName': 'coverageKey', 'AttributeType': 'S'}],
        BillingMode='PAY_PER_REQUEST')
    return ddb


def _fwe_seed(vids, fleet):
    """Populate cert, campaign and snapshot rows so A3/A5 pass for each vid.

    Changed in lane L cycle 2: FWE-only roster (A3) requires a certificate row, a
    RUNNING campaign covering the vehicle, and a snapshot odometer for every eligible
    vehicle.  The campaign uses targetArn='all' so it covers vehicles regardless of
    their fleetId field (the stub discover() in these tests omits fleetId).
    """
    from decimal import Decimal as _D
    ddb = boto3.resource('dynamodb', region_name='us-west-2')
    certs = ddb.Table(f'cms-{STAGE}-storage-vehicle-certificates')
    camps = ddb.Table(f'cms-{STAGE}-campaigns')
    snaps = ddb.Table(f'cms-{STAGE}-storage-vehicle-snapshot')
    for vid in vids:
        certs.put_item(Item={'vehicleId': vid, 'certificateArn': f'arn:cert/test/{vid}'})
        snaps.put_item(Item={
            'vehicleId': vid,
            'odometer': {'value': _D('37000'), 'asOf': '2026-10-01', 'basis': 'telematics'},
        })
    camps.put_item(Item={
        'campaignId': f'live-{fleet}', 'targetArn': 'all',
        'status': 'RUNNING', 'signalsToCollect': [269],
    })


def test_dry_run_skips_the_recalled_vehicle_and_fills_its_slot(tables, monkeypatch, capsys):
    """Changed in lane L cycle 2: mode=mqtt_direct → mode=fwe (FWE-only roster)."""
    _make_plan_table()
    vehicles = [_vehicle(f'MRDTEST0000000{i:03d}') for i in range(3)]
    ranked = [v['vehicleId'] for v in _mod.rank_vehicles(vehicles, n=3)]
    _fwe_seed([v['vehicleId'] for v in vehicles], FLEET)
    seen = _setup_run(monkeypatch, vehicles, {ranked[0]: ['MRD-2026-004']})
    with pytest.raises(SystemExit) as ei:
        _mod.run(['--size', '25'])
    out = capsys.readouterr().out
    assert ei.value.code == 0, out
    assert seen == [STAGE], seen
    assert f'[!] {ranked[0]} skipped: open do-not-drive recall MRD-2026-004' in out, out
    assert f'  {ranked[0]} mode=' not in out, out
    for vid in ranked[1:]:
        assert f'  {vid} mode=fwe' in out, out
    assert f'{FLEET}: 2/2' in out, out


def test_dry_run_with_an_unreadable_recall_source_exits_1(tables, monkeypatch, capsys):
    _make_plan_table()
    vehicles = [_vehicle(f'MRDTEST0000000{i:03d}') for i in range(3)]
    _setup_run(monkeypatch, vehicles, RuntimeError('do-not-drive recall query FAILED: denied'))
    with pytest.raises(SystemExit) as ei:
        _mod.run(['--size', '25'])
    out = capsys.readouterr().out
    assert ei.value.code == 1, out
    assert '[!] do-not-drive recalls could not be read: RuntimeError' in out, out
    assert ' mode=' not in out, out
    for v in vehicles:
        assert f'[!] {v["vehicleId"]}: eligibility check failed: RuntimeError' in out, out


def test_apply_removes_a_live_vehicle_that_has_a_do_not_drive_recall(tables, monkeypatch, capsys):
    """A live vehicle whose recall opened after it joined leaves on the next --apply,
    and the next ranked vehicle takes its slot."""
    _make_plan_table()
    vehicles = [_vehicle(f'MRDTEST0000000{i:03d}') for i in range(3)]
    ranked = [v['vehicleId'] for v in _mod.rank_vehicles(vehicles, n=3)]
    _fwe_seed([v['vehicleId'] for v in vehicles], FLEET)
    plan = boto3.resource('dynamodb', region_name='us-west-2').Table(f'cms-{STAGE}-storage-live-plan')
    for rank, vid in enumerate(ranked[:2], 1):
        plan.put_item(Item={'planDate': 'roster', 'sk': vid, 'vehicleId': vid, 'vin': vid,
                            'fleetId': FLEET, 'mode': 'mqtt_direct', 'rank': rank,
                            'addedAt': '2026-10-14', 'state': 'live', 'mintedByRoster': False,
                            'locationId': 'loc-0', 'fuelType': 'electric'})
    _setup_run(monkeypatch, vehicles, {ranked[0]: ['MRD-2026-004']})
    monkeypatch.setattr(boto3, 'client', lambda *a, **kw: type(
        'S', (), {'get_caller_identity': lambda self: {'Account': '123456789012'}})())
    removed, added = [], []
    monkeypatch.setattr(_mod, '_execute_removal', lambda s, st, vid, *a: removed.append(vid))
    monkeypatch.setattr(_mod, '_add_vehicle', lambda **kw: added.append(kw['v']['vehicleId']) or False)
    import _lib.record_coverage as _rc
    monkeypatch.setattr(_rc, 'read_intervals', lambda tbl, vid: [])
    _mod.run(['--apply', '--account-id', '123456789012', '--size', '25'])
    out = capsys.readouterr().out
    assert removed == [ranked[0]], (removed, out)
    assert added == [ranked[2]], (added, out)
    assert f'[!] {ranked[0]} skipped: open do-not-drive recall MRD-2026-004' in out, out


def test_apply_never_adds_a_vehicle_that_has_a_do_not_drive_recall(tables, monkeypatch, capsys):
    """An empty roster: the recalled first-ranked vehicle is not added; the next two are."""
    _make_plan_table()
    vehicles = [_vehicle(f'MRDTEST0000000{i:03d}') for i in range(3)]
    ranked = [v['vehicleId'] for v in _mod.rank_vehicles(vehicles, n=3)]
    _fwe_seed([v['vehicleId'] for v in vehicles], FLEET)
    _setup_run(monkeypatch, vehicles, {ranked[0]: ['MRD-2026-004']})
    monkeypatch.setattr(boto3, 'client', lambda *a, **kw: type(
        'S', (), {'get_caller_identity': lambda self: {'Account': '123456789012'}})())
    added = []
    monkeypatch.setattr(_mod, '_execute_removal', lambda *a: None)
    monkeypatch.setattr(_mod, '_add_vehicle', lambda **kw: added.append(kw['v']['vehicleId']) or False)
    import _lib.record_coverage as _rc
    monkeypatch.setattr(_rc, 'read_intervals', lambda tbl, vid: [])
    _mod.run(['--apply', '--account-id', '123456789012', '--size', '25'])
    out = capsys.readouterr().out
    assert added == ranked[1:], (added, out)
    assert f'[!] {ranked[0]} skipped: open do-not-drive recall MRD-2026-004' in out, out


# ── the dry-run guard admits the recall query, exactly ─────────────────────────

def _guarded_athena():
    from botocore.config import Config
    session = boto3.Session(region_name='us-west-2')
    _mod._install_dry_run_guard(session, STAGE)
    return session.client('athena', region_name='us-east-1', endpoint_url='http://127.0.0.1:1',
                          config=Config(retries={'max_attempts': 1}, connect_timeout=1,
                                        read_timeout=1))


def test_dry_run_guard_admits_the_exact_recall_query():
    import botocore.exceptions
    athena = _guarded_athena()
    with pytest.raises(botocore.exceptions.EndpointConnectionError):
        athena.start_query_execution(
            QueryString=_mod._DND_RECALL_QUERY.format(database=DB),
            QueryExecutionContext={'Database': DB}, WorkGroup=WORKGROUP)


@pytest.mark.parametrize('query', [
    _mod._DND_RECALL_QUERY.format(database=DB) + ' LIMIT 1',
    _mod._DND_RECALL_QUERY.format(database='adp_staging_fleet_rebalance'),
    'DROP TABLE adp_staging_fleet_recall.recall_vehicle_status',
])
def test_dry_run_guard_refuses_any_other_query(query):
    from readonly_guard import ReadOnlyViolation
    athena = _guarded_athena()
    with pytest.raises(ReadOnlyViolation):
        athena.start_query_execution(QueryString=query, WorkGroup=WORKGROUP)


def test_apply_with_an_unreadable_recall_source_exits_1_and_changes_nothing(
        tables, monkeypatch, capsys):
    """Review A-W1: a full roster whose recall read fails keeps every live slot (A4) and
    adds nothing, and the run exits 1: a recalled live vehicle would stay live."""
    _make_plan_table()
    vehicles = [_vehicle(f'MRDTEST0000000{i:03d}') for i in range(3)]
    ranked = [v['vehicleId'] for v in _mod.rank_vehicles(vehicles, n=3)]
    plan = boto3.resource('dynamodb', region_name='us-west-2').Table(f'cms-{STAGE}-storage-live-plan')
    for rank, vid in enumerate(ranked[:2], 1):
        plan.put_item(Item={'planDate': 'roster', 'sk': vid, 'vehicleId': vid, 'vin': vid,
                            'fleetId': FLEET, 'mode': 'mqtt_direct', 'rank': rank,
                            'addedAt': '2026-10-14', 'state': 'live', 'mintedByRoster': False,
                            'locationId': 'loc-0', 'fuelType': 'electric'})
    _setup_run(monkeypatch, vehicles, RuntimeError('do-not-drive recall query FAILED: denied'))
    monkeypatch.setattr(boto3, 'client', lambda *a, **kw: type(
        'S', (), {'get_caller_identity': lambda self: {'Account': '123456789012'}})())
    removed, added = [], []
    monkeypatch.setattr(_mod, '_execute_removal', lambda s, st, vid, *a: removed.append(vid))
    monkeypatch.setattr(_mod, '_add_vehicle', lambda **kw: added.append(kw['v']['vehicleId']) or False)
    import _lib.record_coverage as _rc
    monkeypatch.setattr(_rc, 'read_intervals', lambda tbl, vid: [])
    with pytest.raises(SystemExit) as ei:
        _mod.run(['--apply', '--account-id', '123456789012', '--size', '25'])
    out = capsys.readouterr().out
    assert ei.value.code == 1, out
    assert removed == [] and added == [], (removed, added, out)
    assert f'{FLEET}: 2/2 (added 0, minted 0, removed 0, refused 0)' in out, out
    rows = {r['sk'] for r in plan.query(KeyConditionExpression=__import__(
        'boto3.dynamodb.conditions').dynamodb.conditions.Key('planDate').eq('roster'))['Items']}
    assert rows == set(ranked[:2]), rows


@pytest.mark.parametrize('row,open_', [
    ({'openFleetId': 'demo-field-service', 'groundedAt': '2026-10-16T09:00:00+00:00'}, True),
    ({'returnedAt': '2026-10-16T09:30:00+00:00'}, False),
    ({}, True),                                                     # half-written
    ({'openFleetId': 'demo-field-service', 'returnedAt': '2026-10-16T09:30:00+00:00'}, True),
])
def test_roster_and_dispatcher_agree_on_what_an_open_grounding_is(tables, row, open_):
    """Review A-S1: A2b uses the dispatcher's rule, so the roster never keeps a vehicle the
    dispatcher would skip on every drive (or drops one it would drive)."""
    from simulation.live_tier.groundings_reader import open_grounding_ids
    gt = boto3.resource('dynamodb', region_name='us-west-2').Table(
        f'cms-{STAGE}-storage-vehicle-groundings')
    vid = 'VEH-AGREE-1'
    gt.put_item(Item=dict({'vehicleId': vid, 'actionId': 'act-1'}, **row))
    reason = _mod._check_eligibility(tables, STAGE, _vehicle(vid), dnd_recalls={})
    assert bool(open_grounding_ids(gt, vid)) is open_
    assert (reason == 'open grounding act-1') is open_ and (reason is None) is (not open_), reason


# ── D9 (task 10.1): a car with an open agent interval is a named skip in run() ──
# These go through run() (dry run and --apply), so removing either call site of
# _check_agent_interval fails them; the helper-only tests in
# test_agent_fault_coverage.py cannot see a removed call.

def _open_agent_interval(vid, from_date='2026-11-05'):
    import _lib.record_coverage as _rc
    _rc.put_interval(
        boto3.resource('dynamodb', region_name='us-west-2').Table(
            f'cms-{STAGE}-storage-record-coverage'),
        vehicle_id=vid, source='agent', from_date=from_date,
        writer='test', writer_version='1')


def test_dry_run_skips_a_car_with_an_open_agent_interval_and_fills_its_slot(
        tables, monkeypatch, capsys):
    _make_plan_table()
    vehicles = [_vehicle(f'MRDTEST0000000{i:03d}') for i in range(3)]
    ranked = [v['vehicleId'] for v in _mod.rank_vehicles(vehicles, n=3)]
    _fwe_seed([v['vehicleId'] for v in vehicles], FLEET)
    _setup_run(monkeypatch, vehicles, {})
    _open_agent_interval(ranked[0])
    with pytest.raises(SystemExit) as ei:
        _mod.run(['--size', '25'])
    out = capsys.readouterr().out
    assert ei.value.code == 0, out
    # W1: message now says 'agent interval from ...' (covers both open and closed-but-holding cases).
    assert f'[!] {ranked[0]} skipped: agent interval from 2026-11-05' in out, out
    assert f'  {ranked[0]} mode=' not in out, out
    for vid in ranked[1:]:
        assert f'  {vid} mode=fwe' in out, out
    assert f'{FLEET}: 2/2' in out, out


def test_apply_never_adds_a_car_with_an_open_agent_interval(tables, monkeypatch, capsys):
    _make_plan_table()
    vehicles = [_vehicle(f'MRDTEST0000000{i:03d}') for i in range(3)]
    ranked = [v['vehicleId'] for v in _mod.rank_vehicles(vehicles, n=3)]
    _fwe_seed([v['vehicleId'] for v in vehicles], FLEET)
    _setup_run(monkeypatch, vehicles, {})
    monkeypatch.setattr(boto3, 'client', lambda *a, **kw: type(
        'S', (), {'get_caller_identity': lambda self: {'Account': '123456789012'}})())
    _open_agent_interval(ranked[0])
    added = []
    monkeypatch.setattr(_mod, '_execute_removal', lambda *a: None)
    monkeypatch.setattr(_mod, '_add_vehicle', lambda **kw: added.append(kw['v']['vehicleId']) or False)
    _mod.run(['--apply', '--account-id', '123456789012', '--size', '25'])
    out = capsys.readouterr().out
    assert added == ranked[1:], (added, out)
    assert f'[!] {ranked[0]} skipped: agent interval from 2026-11-05' in out, out


def test_a_closed_agent_interval_before_add_date_does_not_skip_the_car(
        tables, monkeypatch, capsys):
    """W1 control: a closed agent interval whose untilDate <= args.date is not skipped.
    untilDate='2026-11-03', args.date='2026-11-05' → untilDate < date → no skip."""
    import _lib.record_coverage as _rc
    _make_plan_table()
    vehicles = [_vehicle(f'MRDTEST0000000{i:03d}') for i in range(3)]
    ranked = [v['vehicleId'] for v in _mod.rank_vehicles(vehicles, n=3)]
    _fwe_seed([v['vehicleId'] for v in vehicles], FLEET)
    _setup_run(monkeypatch, vehicles, {})
    _open_agent_interval(ranked[0], from_date='2026-11-01')
    _rc.close_interval(
        boto3.resource('dynamodb', region_name='us-west-2').Table(
            f'cms-{STAGE}-storage-record-coverage'),
        vehicle_id=ranked[0], source='agent', from_date='2026-11-01',
        until_date='2026-11-03', writer='test', writer_version='1')
    with pytest.raises(SystemExit) as ei:
        # '--date 2026-11-05': untilDate 2026-11-03 ≤ args.date → interval does not hold the add day.
        _mod.run(['--size', '25', '--date', '2026-11-05'])
    out = capsys.readouterr().out
    assert ei.value.code == 0, out
    assert f'  {ranked[0]} mode=fwe' in out, out
    assert 'agent interval from' not in out, out


def test_dry_run_skips_a_car_with_a_closed_agent_interval_that_covers_add_date(
        tables, monkeypatch, capsys):
    """W1: a closed agent interval whose untilDate > add_date must also skip.
    untilDate='2026-11-07', args.date='2026-11-05' → interval still covers the add day."""
    import _lib.record_coverage as _rc
    _make_plan_table()
    vehicles = [_vehicle(f'MRDTEST0000000{i:03d}') for i in range(3)]
    ranked = [v['vehicleId'] for v in _mod.rank_vehicles(vehicles, n=3)]
    _fwe_seed([v['vehicleId'] for v in vehicles], FLEET)
    _setup_run(monkeypatch, vehicles, {})
    _open_agent_interval(ranked[0], from_date='2026-11-01')
    _rc.close_interval(
        boto3.resource('dynamodb', region_name='us-west-2').Table(
            f'cms-{STAGE}-storage-record-coverage'),
        vehicle_id=ranked[0], source='agent', from_date='2026-11-01',
        until_date='2026-11-07', writer='test', writer_version='1')
    with pytest.raises(SystemExit) as ei:
        _mod.run(['--size', '25', '--date', '2026-11-05'])
    out = capsys.readouterr().out
    assert ei.value.code == 0, out
    assert f'[!] {ranked[0]} skipped: agent interval from 2026-11-01' in out, out
    assert f'  {ranked[0]} mode=' not in out, out
    for vid in ranked[1:]:
        assert f'  {vid} mode=fwe' in out, out
    assert f'{FLEET}: 2/2' in out, out


def test_apply_skips_a_car_with_a_closed_agent_interval_covering_add_date(
        tables, monkeypatch, capsys):
    """W1 apply: same closed-interval skip in --apply path."""
    import _lib.record_coverage as _rc
    _make_plan_table()
    vehicles = [_vehicle(f'MRDTEST0000000{i:03d}') for i in range(3)]
    ranked = [v['vehicleId'] for v in _mod.rank_vehicles(vehicles, n=3)]
    _fwe_seed([v['vehicleId'] for v in vehicles], FLEET)
    _setup_run(monkeypatch, vehicles, {})
    monkeypatch.setattr(boto3, 'client', lambda *a, **kw: type(
        'S', (), {'get_caller_identity': lambda self: {'Account': '123456789012'}})())
    _open_agent_interval(ranked[0], from_date='2026-11-01')
    _rc.close_interval(
        boto3.resource('dynamodb', region_name='us-west-2').Table(
            f'cms-{STAGE}-storage-record-coverage'),
        vehicle_id=ranked[0], source='agent', from_date='2026-11-01',
        until_date='2026-11-07', writer='test', writer_version='1')
    added = []
    monkeypatch.setattr(_mod, '_execute_removal', lambda *a: None)
    monkeypatch.setattr(_mod, '_add_vehicle', lambda **kw: added.append(kw['v']['vehicleId']) or False)
    _mod.run(['--apply', '--account-id', '123456789012', '--size', '25',
              '--date', '2026-11-05'])
    out = capsys.readouterr().out
    assert ranked[0] not in added, (added, out)
    assert f'[!] {ranked[0]} skipped: agent interval from 2026-11-01' in out, out


def test_dry_run_provisioning_car_uses_addedat_for_agent_interval_check(
        tables, monkeypatch, capsys):
    """W3 dry run: a resumed 'provisioning' car must use its addedAt (not --date) as
    the effective from-date when checking agent intervals.  R4 mutant uses args.date
    instead, so the boundary check produces a different answer.

    Setup: provisioning row addedAt='2026-11-04', interval [2026-11-01, '2026-11-05'),
    --date '2026-11-05'.  With addedAt: until '2026-11-05' > '2026-11-04' → SKIP.
    With R4 (args.date): '2026-11-05' > '2026-11-05' is False → NOT skipped."""
    import _lib.record_coverage as _rc
    _make_plan_table()
    vehicles = [_vehicle(f'MRDTEST0000000{i:03d}') for i in range(3)]
    ranked = [v['vehicleId'] for v in _mod.rank_vehicles(vehicles, n=3)]
    _fwe_seed([v['vehicleId'] for v in vehicles], FLEET)
    _setup_run(monkeypatch, vehicles, {})

    # Provisioning row with addedAt one day before --date.
    boto3.resource('dynamodb', region_name='us-west-2').Table(
        f'cms-{STAGE}-storage-live-plan').put_item(Item={
        'planDate': 'roster', 'sk': ranked[0], 'fleetId': FLEET,
        'state': 'provisioning', 'mode': 'fwe', 'addedAt': '2026-11-04',
    })
    # Agent interval whose untilDate falls between addedAt and --date.
    _open_agent_interval(ranked[0], from_date='2026-11-01')
    _rc.close_interval(
        boto3.resource('dynamodb', region_name='us-west-2').Table(
            f'cms-{STAGE}-storage-record-coverage'),
        vehicle_id=ranked[0], source='agent', from_date='2026-11-01',
        until_date='2026-11-05', writer='test', writer_version='1')

    with pytest.raises(SystemExit) as ei:
        _mod.run(['--size', '25', '--date', '2026-11-05'])
    out = capsys.readouterr().out
    assert ei.value.code == 0, out
    # R4 catch: ranked[0] must be skipped because its addedAt='2026-11-04' is covered.
    assert f'[!] {ranked[0]} skipped: agent interval from 2026-11-01' in out, (
        f"R4 uncaught: provisioning car should be skipped using addedAt; out={out!r}"
    )
    assert f'  {ranked[0]} mode=' not in out, out
    # ranked[1] and ranked[2] fill the two slots.
    assert f'{FLEET}: 2/2' in out, out


def test_apply_provisioning_car_uses_addedat_for_agent_interval_check(
        tables, monkeypatch, capsys):
    """W3 apply: same addedAt-based check in the --apply path.  R4 uses args.date."""
    import _lib.record_coverage as _rc
    _make_plan_table()
    vehicles = [_vehicle(f'MRDTEST0000000{i:03d}') for i in range(3)]
    ranked = [v['vehicleId'] for v in _mod.rank_vehicles(vehicles, n=3)]
    _fwe_seed([v['vehicleId'] for v in vehicles], FLEET)
    _setup_run(monkeypatch, vehicles, {})
    monkeypatch.setattr(boto3, 'client', lambda *a, **kw: type(
        'S', (), {'get_caller_identity': lambda self: {'Account': '123456789012'}})())

    # Provisioning row with addedAt one day before --date.
    boto3.resource('dynamodb', region_name='us-west-2').Table(
        f'cms-{STAGE}-storage-live-plan').put_item(Item={
        'planDate': 'roster', 'sk': ranked[0], 'fleetId': FLEET,
        'state': 'provisioning', 'mode': 'fwe', 'addedAt': '2026-11-04',
    })
    # Agent interval whose untilDate falls between addedAt and --date.
    _open_agent_interval(ranked[0], from_date='2026-11-01')
    _rc.close_interval(
        boto3.resource('dynamodb', region_name='us-west-2').Table(
            f'cms-{STAGE}-storage-record-coverage'),
        vehicle_id=ranked[0], source='agent', from_date='2026-11-01',
        until_date='2026-11-05', writer='test', writer_version='1')

    added = []
    monkeypatch.setattr(_mod, '_execute_removal', lambda *a: None)
    monkeypatch.setattr(_mod, '_add_vehicle',
                        lambda **kw: added.append(kw['v']['vehicleId']) or False)
    _mod.run(['--apply', '--account-id', '123456789012', '--size', '25',
              '--date', '2026-11-05'])
    out = capsys.readouterr().out
    # R4 catch: ranked[0] must be skipped; ranked[1] fills the slot.
    assert ranked[0] not in added, (
        f"R4 uncaught: provisioning car should be skipped using addedAt; added={added}"
    )
    assert f'[!] {ranked[0]} skipped: agent interval from 2026-11-01' in out, (
        f"R4 uncaught: expected skip message not found; out={out!r}"
    )


def test_apply_agent_check_failure_keeps_slot_for_provisioning_car(
        tables, monkeypatch, capsys):
    """S4: a resumed 'provisioning' car keeps its slot when the agent check fails,
    same as eligibility failures (A4). Without the fix the car loses its slot."""
    import _lib.record_coverage as _rc
    _make_plan_table()
    vehicles = [_vehicle(f'MRDTEST0000000{i:03d}') for i in range(2)]
    ranked = [v['vehicleId'] for v in _mod.rank_vehicles(vehicles, n=2)]
    _fwe_seed([v['vehicleId'] for v in vehicles], FLEET)
    _setup_run(monkeypatch, vehicles, {})
    monkeypatch.setattr(boto3, 'client', lambda *a, **kw: type(
        'S', (), {'get_caller_identity': lambda self: {'Account': '123456789012'}})())

    # Seed a 'provisioning' row for ranked[0] — it looks like a prior run left it.
    boto3.resource('dynamodb', region_name='us-west-2').Table(
        f'cms-{STAGE}-storage-live-plan').put_item(Item={
        'planDate': 'roster', 'sk': ranked[0], 'fleetId': FLEET,
        'state': 'provisioning', 'mode': 'fwe', 'addedAt': '2026-11-04',
    })

    # Agent check raises for ranked[0] only.
    def _boom(tbl, vid, from_date):
        if vid == ranked[0]:
            raise RuntimeError('coverage read denied')
        return None

    added = []

    def _tracked_add_vehicle(**kw):
        added.append(kw['v']['vehicleId'])
        return False

    monkeypatch.setattr(_mod, '_check_agent_interval', _boom)
    monkeypatch.setattr(_mod, '_execute_removal', lambda *a: None)
    monkeypatch.setattr(_mod, '_add_vehicle', _tracked_add_vehicle)

    with pytest.raises(SystemExit) as ei:
        _mod.run(['--apply', '--account-id', '123456789012', '--size', '25'])
    # _had_error=True because of the failed agent check → exit 1.
    assert ei.value.code == 1, ei.value.code
    out = capsys.readouterr().out
    # S4: ranked[0] (provisioning) keeps its slot → 2/2 rather than 1/2.
    assert f'[!] {ranked[0]}: agent interval check failed' in out, out
    # R3 catch: ranked[0]'s failed check must NOT call _add_vehicle for it;
    # only ranked[1] is added (added 1, not added 2).
    assert ranked[0] not in added, (
        f"R3 uncaught: provisioning car with failed agent check was added: {added}"
    )
    assert ranked[1] in added, (
        f"R3 uncaught: ranked[1] should fill the slot but was not added: {added}"
    )
    assert 'added 1' in out, (
        f"R3 uncaught: output should show 'added 1' not 'added 2': {out!r}"
    )
    assert f'{FLEET}: 2/2' in out, out


def test_dry_run_with_an_unreadable_coverage_table_skips_the_car_and_exits_1(
        tables, monkeypatch, capsys):
    """Fail closed: a failed agent-interval read never admits the car."""
    _make_plan_table()
    vehicles = [_vehicle(f'MRDTEST0000000{i:03d}') for i in range(3)]
    ranked = [v['vehicleId'] for v in _mod.rank_vehicles(vehicles, n=3)]
    _fwe_seed([v['vehicleId'] for v in vehicles], FLEET)
    _setup_run(monkeypatch, vehicles, {})

    def _boom(tbl, vid, from_date=''):
        raise RuntimeError('coverage read denied')

    monkeypatch.setattr(_mod, '_check_agent_interval', _boom)
    with pytest.raises(SystemExit) as ei:
        _mod.run(['--size', '25'])
    out = capsys.readouterr().out
    assert ei.value.code == 1, out
    for vid in ranked:
        assert f'  {vid} mode=' not in out, out


def test_apply_never_adds_a_new_car_whose_agent_check_fails(tables, monkeypatch, capsys):
    """Review g10 cms cycle 3 W1 (mutant R3b): in --apply, a NEW car whose agent-interval
    read fails is never passed to _add_vehicle (fail closed); the next ranked car takes the
    slot and the run exits 1. The provisioning-car case is the test above."""
    _make_plan_table()
    vehicles = [_vehicle(f'MRDTEST0000000{i:03d}') for i in range(3)]
    ranked = [v['vehicleId'] for v in _mod.rank_vehicles(vehicles, n=3)]
    _fwe_seed([v['vehicleId'] for v in vehicles], FLEET)
    _setup_run(monkeypatch, vehicles, {})
    monkeypatch.setattr(boto3, 'client', lambda *a, **kw: type(
        'S', (), {'get_caller_identity': lambda self: {'Account': '123456789012'}})())

    def _boom(tbl, vid, from_date):
        if vid == ranked[0]:
            raise RuntimeError('coverage read denied')
        return None

    added = []
    monkeypatch.setattr(_mod, '_check_agent_interval', _boom)
    monkeypatch.setattr(_mod, '_execute_removal', lambda *a: None)
    monkeypatch.setattr(_mod, '_add_vehicle',
                        lambda **kw: added.append(kw['v']['vehicleId']) or False)
    with pytest.raises(SystemExit) as ei:
        _mod.run(['--apply', '--account-id', '123456789012', '--size', '25'])
    out = capsys.readouterr().out
    assert ei.value.code == 1, out
    assert ranked[0] not in added, (added, out)
    assert added == ranked[1:], (added, out)
    assert f'[!] {ranked[0]}: agent interval check failed' in out, out
