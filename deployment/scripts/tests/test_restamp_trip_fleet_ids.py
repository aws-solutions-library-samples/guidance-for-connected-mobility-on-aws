# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""S6.6: restamp_trip_fleet_ids.py (ADP spec 2026-10-04-cms-adp-convergence-stage2).

Dry run by default under readonly_guard; the plan is set / change / remove /
unchanged / no vehicle row from full paged scans; --apply needs --account-id
(checked against STS) and --backup-name naming an AVAILABLE on-demand backup of
the trips table; each write is conditional on the trip's fleetId being what the
plan read.

Run (repo root): .venv/bin/python -m pytest deployment/scripts/tests/test_restamp_trip_fleet_ids.py -q
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import boto3
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import readonly_guard  # noqa: E402
import restamp_trip_fleet_ids as rs  # noqa: E402

ACCOUNT = '123456789012'  # AWS-documentation placeholder
WRONG_ACCOUNT = ACCOUNT[::-1]  # computed, so no second 12-digit literal ships


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    for key in [k for k in os.environ if k.startswith('AWS_')]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_DEFAULT_REGION', 'us-west-2')
    monkeypatch.setenv('AWS_ENDPOINT_URL', 'http://127.0.0.1:1')
    saved_default = boto3.DEFAULT_SESSION
    yield
    # A dry-run main() leaves the process guard on, and sets boto3's default session
    # (through the patched Session). Undo both so later modules can write to stubs.
    readonly_guard._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = saved_default
    if boto3.DEFAULT_SESSION is not None:
        boto3.DEFAULT_SESSION.events.unregister('before-call.*.*', unique_id='readonly-guard')


VEHICLES = [
    {'vehicleId': 'V-A', 'fleetId': 'FLEET-A'},
    {'vehicleId': 'V-B', 'fleetId': 'FLEET-B'},
    {'vehicleId': 'V-NONE'},
    {'vehicleId': 'V-EMPTY', 'fleetId': ''},
]


def _trips():
    return {
        'T-set': {'tripId': 'T-set', 'vehicleId': 'V-A'},
        'T-change': {'tripId': 'T-change', 'vehicleId': 'V-B', 'fleetId': 'FLEET-A'},
        'T-remove': {'tripId': 'T-remove', 'vehicleId': 'V-NONE', 'fleetId': 'FLEET-A'},
        'T-remove-empty': {'tripId': 'T-remove-empty', 'vehicleId': 'V-EMPTY', 'fleetId': 'FLEET-A'},
        'T-same': {'tripId': 'T-same', 'vehicleId': 'V-A', 'fleetId': 'FLEET-A'},
        'T-same-none': {'tripId': 'T-same-none', 'vehicleId': 'V-NONE'},
        'T-ghost': {'tripId': 'T-ghost', 'vehicleId': 'V-GONE', 'fleetId': 'FLEET-A'},
    }


EXPECTED_KINDS = {'T-set': 'set', 'T-change': 'change', 'T-remove': 'remove', 'T-remove-empty': 'remove',
                  'T-same': 'unchanged', 'T-same-none': 'unchanged', 'T-ghost': 'no_vehicle_row'}


class _ConditionFailed(Exception):
    response = {'Error': {'Code': 'ConditionalCheckFailedException'}}


class _Table:
    """A table fake: paged scans; update_item evaluates the script's conditions as DynamoDB would."""

    def __init__(self, items, page_size=2):
        self.items = items  # key -> item
        self.page_size = page_size
        self.scans = []
        self.updates = []

    def scan(self, **kw):
        self.scans.append(kw)
        keys = sorted(self.items)
        start = keys.index(kw['ExclusiveStartKey']['k']) + 1 if 'ExclusiveStartKey' in kw else 0
        page = keys[start:start + self.page_size]
        out = {'Items': [dict(self.items[k]) for k in page]}
        if start + self.page_size < len(keys):
            out['LastEvaluatedKey'] = {'k': page[-1]}
        return out

    def update_item(self, **kw):
        self.updates.append(kw)
        trip = self.items.get(kw['Key']['tripId'])
        cond, values = kw.get('ConditionExpression'), kw.get('ExpressionAttributeValues', {})
        if cond == 'attribute_exists(tripId) AND attribute_not_exists(fleetId)':
            ok = trip is not None and 'fleetId' not in trip
        elif cond == 'fleetId = :old':
            ok = trip is not None and trip.get('fleetId') == values[':old']
        elif cond is None:
            ok = True  # unconditional: DynamoDB writes (and would create a missing row)
        else:
            raise AssertionError(f'unexpected condition {cond!r}')
        if not ok:
            raise _ConditionFailed()
        trip = self.items.setdefault(kw['Key']['tripId'], dict(kw['Key']))
        if kw['UpdateExpression'] == 'REMOVE fleetId':
            trip.pop('fleetId', None)
        else:
            assert kw['UpdateExpression'] == 'SET fleetId = :new', kw
            trip['fleetId'] = values[':new']
        return {}


class _Events:
    def register(self, *a, **kw):
        pass


class _Client:
    def __init__(self, world, service):
        self.world, self.service = world, service

    def get_caller_identity(self):
        return {'Account': self.world.account}

    def list_backups(self, **kw):
        self.world.backup_calls.append(kw)
        pages = self.world.backup_pages
        i = 0 if 'ExclusiveStartBackupArn' not in kw else int(kw['ExclusiveStartBackupArn'])
        out = {'BackupSummaries': pages[i]}
        if i + 1 < len(pages):
            out['LastEvaluatedBackupArn'] = str(i + 1)
        return out


class _World:
    def __init__(self, backup_status='AVAILABLE', account=ACCOUNT):
        self.trips = _Table(_trips())
        self.vehicles = _Table({v['vehicleId']: dict(v) for v in VEHICLES})
        self.account = account
        self.sessions = 0
        self.backup_calls = []
        self.backup_pages = [[{'BackupName': 'other', 'TableName': 'cms-test-storage-trips',
                               'BackupStatus': 'AVAILABLE'}],
                             [{'BackupName': 'pre-restamp', 'TableName': 'cms-test-storage-trips',
                               'BackupStatus': backup_status}]]

    def session_class(self):
        world = self

        class _Session:
            events = _Events()

            def __init__(self, **kw):
                world.sessions += 1

            def client(self, service):
                return _Client(world, service)

            def resource(self, service):
                tables = {'cms-test-storage-trips': world.trips, 'cms-test-storage-vehicles': world.vehicles}

                class _Resource:
                    def Table(self, name):
                        return tables[name]
                return _Resource()
        return _Session


def _main(world, monkeypatch, *args):
    monkeypatch.setattr(boto3, 'Session', world.session_class())
    return rs.main(['--stage', 'test', *args])


APPLY = ('--apply', '--account-id', ACCOUNT, '--backup-name', 'pre-restamp')


def test_plan_classifies_each_trip():
    plan = rs.build_plan(list(_trips().values()), VEHICLES)
    assert {e['tripId']: e['kind'] for e in plan} == EXPECTED_KINDS
    by_id = {e['tripId']: e for e in plan}
    assert (by_id['T-change']['old'], by_id['T-change']['new']) == ('FLEET-A', 'FLEET-B')
    assert by_id['T-remove-empty']['new'] is None


def test_dry_run_reads_every_page_writes_nothing_and_records_the_plan(monkeypatch, tmp_path, capsys):
    w = _World()
    out = tmp_path / 'restamp' / 'plan.json'
    assert _main(w, monkeypatch, '--out', str(out)) == 0
    assert w.trips.updates == []
    assert len(w.trips.scans) == 4 and len(w.vehicles.scans) == 2  # 7 trips, 4 vehicles, pages of 2
    assert w.trips.scans[0]['ProjectionExpression'] == 'tripId, vehicleId, fleetId'
    assert w.backup_calls == []
    expected = {'set': 1, 'change': 1, 'remove': 2, 'unchanged': 2, 'no_vehicle_row': 1}
    assert json.loads(capsys.readouterr().out)['plan'] == expected
    record = json.loads(out.read_text())
    assert record['plan'] == expected and record['mode'] == 'dry-run'
    assert {e['tripId'] for e in record['entries']} == {t for t, k in EXPECTED_KINDS.items() if k != 'unchanged'}


def test_a_dry_run_leaves_the_process_refusing_real_writes(monkeypatch, tmp_path):
    assert _main(_World(), monkeypatch) == 0
    assert readonly_guard.process_guard_installed()
    real = boto3.session.Session(region_name='us-west-2').client('dynamodb')
    with pytest.raises(readonly_guard.ReadOnlyViolation):
        real.update_item(TableName='cms-test-storage-trips', Key={'tripId': {'S': 'T-set'}},
                         UpdateExpression='REMOVE fleetId')


def test_apply_stamps_every_trip_from_its_row_and_a_rerun_plans_no_writes(monkeypatch, capsys):
    w = _World()
    assert _main(w, monkeypatch, *APPLY) == 0
    applied = json.loads(capsys.readouterr().out)['applied']
    assert applied == {'written_set': 1, 'written_change': 1, 'written_remove': 2}
    fleets = {t: r.get('fleetId') for t, r in w.trips.items.items()}
    assert fleets == {'T-set': 'FLEET-A', 'T-change': 'FLEET-B', 'T-remove': None, 'T-remove-empty': None,
                      'T-same': 'FLEET-A', 'T-same-none': None, 'T-ghost': 'FLEET-A'}
    assert len(w.backup_calls) == 2  # the named backup is on the second page
    readonly_guard._uninstall_process_guard_for_tests()
    assert _main(w, monkeypatch) == 0
    plan = json.loads(capsys.readouterr().out)['plan']
    assert plan['set'] == plan['change'] == plan['remove'] == 0


def test_each_write_is_conditional_on_the_value_the_plan_read():
    w = _World()
    plan = rs.build_plan(list(w.trips.items.values()), VEHICLES)
    # Concurrent writers change three trips between the plan and the write.
    w.trips.items['T-set']['fleetId'] = 'FLEET-X'
    w.trips.items['T-change']['fleetId'] = 'FLEET-C'
    w.trips.items['T-remove']['fleetId'] = 'FLEET-Z'
    del w.trips.items['T-remove-empty']  # deleted meanwhile: never recreated
    counts = rs.apply_plan(w.trips, plan)
    assert counts == {'conflict': 4}
    assert (w.trips.items['T-set']['fleetId'], w.trips.items['T-change']['fleetId'],
            w.trips.items['T-remove']['fleetId']) == ('FLEET-X', 'FLEET-C', 'FLEET-Z')
    assert 'T-remove-empty' not in w.trips.items


def test_no_vehicle_row_and_unchanged_trips_are_never_written():
    w = _World()
    rs.apply_plan(w.trips, rs.build_plan(list(w.trips.items.values()), VEHICLES))
    written = {u['Key']['tripId'] for u in w.trips.updates}
    assert written == {'T-set', 'T-change', 'T-remove', 'T-remove-empty'}


@pytest.mark.parametrize('args', [
    ('--apply',),
    ('--apply', '--account-id', ACCOUNT),
    ('--apply', '--backup-name', 'pre-restamp'),
])
def test_apply_needs_account_and_backup_before_any_aws_call(monkeypatch, args):
    w = _World()
    assert _main(w, monkeypatch, *args) == 1
    assert w.sessions == 0 and w.trips.updates == [] and w.trips.scans == []


@pytest.mark.parametrize('world, reason', [
    (_World(account=WRONG_ACCOUNT), 'wrong account'),
    (_World(backup_status='CREATING'), 'backup not AVAILABLE'),
])
def test_apply_refuses_without_writing(monkeypatch, world, reason):
    assert _main(world, monkeypatch, *APPLY) == 1, reason
    assert world.trips.updates == [] and world.trips.scans == []


def test_apply_refuses_a_backup_that_does_not_exist_or_is_of_another_table(monkeypatch):
    for pages in ([[]], [[{'BackupName': 'pre-restamp', 'TableName': 'cms-test-storage-vehicles',
                           'BackupStatus': 'AVAILABLE'}]]):
        w = _World()
        w.backup_pages = pages
        assert _main(w, monkeypatch, *APPLY) == 1
        assert w.trips.updates == []
