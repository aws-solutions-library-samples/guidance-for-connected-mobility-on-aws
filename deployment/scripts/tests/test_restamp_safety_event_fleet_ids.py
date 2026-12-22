# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fix Group 7 task 7F.3: restamp_safety_event_fleet_ids.py.

ADP spec ``2026-10-04-cms-adp-convergence-stage2``. Dry run by default under
``readonly_guard``; the plan is set / change / remove / unchanged / no vehicle
row from full paged scans; ``--apply`` needs ``--account-id`` (checked against
STS) and ``--backup-name`` naming an AVAILABLE on-demand backup of the
safety-events table; each write is conditional on the event's ``fleetId``
being what the plan read.

Mirrors ``test_restamp_trip_fleet_ids.py`` (S6.6) in shape and intent — any
change that fails there probably fails here too; keep them in step on fixes.

Run (repo root):
    .venv/bin/python -m pytest deployment/scripts/tests/test_restamp_safety_event_fleet_ids.py -q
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
import restamp_safety_event_fleet_ids as rs  # noqa: E402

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


def _events():
    return {
        'E-set': {'eventId': 'E-set', 'vehicleId': 'V-A'},
        'E-change': {'eventId': 'E-change', 'vehicleId': 'V-B', 'fleetId': 'FLEET-A'},
        'E-remove': {'eventId': 'E-remove', 'vehicleId': 'V-NONE', 'fleetId': 'FLEET-A'},
        'E-remove-empty': {'eventId': 'E-remove-empty', 'vehicleId': 'V-EMPTY',
                           'fleetId': 'FLEET-A'},
        'E-same': {'eventId': 'E-same', 'vehicleId': 'V-A', 'fleetId': 'FLEET-A'},
        'E-same-none': {'eventId': 'E-same-none', 'vehicleId': 'V-NONE'},
        'E-ghost': {'eventId': 'E-ghost', 'vehicleId': 'V-GONE', 'fleetId': 'FLEET-A'},
    }


EXPECTED_KINDS = {
    'E-set': 'set', 'E-change': 'change', 'E-remove': 'remove',
    'E-remove-empty': 'remove', 'E-same': 'unchanged', 'E-same-none': 'unchanged',
    'E-ghost': 'no_vehicle_row',
}


class _ConditionFailed(Exception):
    response = {'Error': {'Code': 'ConditionalCheckFailedException'}}


class _Table:
    """A table fake: paged scans; update_item evaluates the script's
    conditions as DynamoDB would, keyed on ``eventId`` or ``vehicleId``."""

    def __init__(self, items, page_size=2, key_attr='eventId'):
        self.items = items  # key value -> item
        self.page_size = page_size
        self.key_attr = key_attr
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
        key_val = kw['Key'][self.key_attr]
        row = self.items.get(key_val)
        cond = kw.get('ConditionExpression')
        values = kw.get('ExpressionAttributeValues', {})
        if cond == f'attribute_exists({self.key_attr}) AND attribute_not_exists(fleetId)':
            ok = row is not None and 'fleetId' not in row
        elif cond == 'fleetId = :old':
            ok = row is not None and row.get('fleetId') == values[':old']
        elif cond is None:
            ok = True  # unconditional: DynamoDB writes, create missing row — mutant target
        else:
            raise AssertionError(f'unexpected condition {cond!r}')
        if not ok:
            raise _ConditionFailed()
        row = self.items.setdefault(key_val, dict(kw['Key']))
        if kw['UpdateExpression'] == 'REMOVE fleetId':
            row.pop('fleetId', None)
        else:
            assert kw['UpdateExpression'] == 'SET fleetId = :new', kw
            row['fleetId'] = values[':new']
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
    def __init__(self, backup_status='AVAILABLE', account=ACCOUNT,
                 backup_table='cms-test-storage-safety-events'):
        self.events = _Table(_events(), key_attr='eventId')
        self.vehicles = _Table({v['vehicleId']: dict(v) for v in VEHICLES},
                               key_attr='vehicleId')
        self.account = account
        self.sessions = 0
        self.backup_calls = []
        # First page a decoy (wrong name), second page carries the match.
        self.backup_pages = [
            [{'BackupName': 'other', 'TableName': 'cms-test-storage-safety-events',
              'BackupStatus': 'AVAILABLE'}],
            [{'BackupName': 'pre-restamp', 'TableName': backup_table,
              'BackupStatus': backup_status}],
        ]

    def session_class(self):
        world = self

        class _Session:
            events = _Events()

            def __init__(self, **kw):
                world.sessions += 1

            def client(self, service):
                return _Client(world, service)

            def resource(self, service):
                tables = {
                    'cms-test-storage-safety-events': world.events,
                    'cms-test-storage-vehicles': world.vehicles,
                }

                class _Resource:
                    def Table(self, name):
                        return tables[name]

                return _Resource()

        return _Session


def _main(world, monkeypatch, *args):
    monkeypatch.setattr(boto3, 'Session', world.session_class())
    return rs.main(['--stage', 'test', *args])


APPLY = ('--apply', '--account-id', ACCOUNT, '--backup-name', 'pre-restamp')


# ── classification ────────────────────────────────────────────────────────────

def test_plan_classifies_each_event():
    plan = rs.build_plan(list(_events().values()), VEHICLES)
    assert {e['eventId']: e['kind'] for e in plan} == EXPECTED_KINDS
    by_id = {e['eventId']: e for e in plan}
    assert (by_id['E-change']['old'], by_id['E-change']['new']) == ('FLEET-A', 'FLEET-B')
    assert by_id['E-remove-empty']['new'] is None


# ── dry run / readonly posture ────────────────────────────────────────────────

def test_dry_run_reads_every_page_writes_nothing_and_records_the_plan(monkeypatch, tmp_path, capsys):
    w = _World()
    out = tmp_path / 'restamp' / 'plan.json'
    assert _main(w, monkeypatch, '--out', str(out)) == 0
    assert w.events.updates == []
    # 7 events / 4 vehicles, pages of 2 → 4 scans / 2 scans
    assert len(w.events.scans) == 4 and len(w.vehicles.scans) == 2
    # The projection includes fleetId — a mutant that drops it would read every
    # row as unstamped and plan a world of 'set' entries.
    assert w.events.scans[0]['ProjectionExpression'] == 'eventId, vehicleId, fleetId'
    # No backup check on a dry run.
    assert w.backup_calls == []
    expected = {'set': 1, 'change': 1, 'remove': 2, 'unchanged': 2, 'no_vehicle_row': 1}
    stdout = json.loads(capsys.readouterr().out)
    assert stdout['plan'] == expected
    assert stdout['mode'] == 'dry-run'
    record = json.loads(out.read_text())
    assert record['plan'] == expected and record['mode'] == 'dry-run'
    assert {e['eventId'] for e in record['entries']} == {
        t for t, k in EXPECTED_KINDS.items() if k != 'unchanged'
    }


def test_a_dry_run_leaves_the_process_refusing_real_writes(monkeypatch, tmp_path):
    assert _main(_World(), monkeypatch) == 0
    assert readonly_guard.process_guard_installed()
    real = boto3.session.Session(region_name='us-west-2').client('dynamodb')
    with pytest.raises(readonly_guard.ReadOnlyViolation):
        real.update_item(
            TableName='cms-test-storage-safety-events',
            Key={'eventId': {'S': 'E-set'}},
            UpdateExpression='REMOVE fleetId',
        )


# ── apply ─────────────────────────────────────────────────────────────────────

def test_apply_stamps_every_event_from_its_row_and_a_rerun_plans_no_writes(monkeypatch, capsys):
    w = _World()
    assert _main(w, monkeypatch, *APPLY) == 0
    applied = json.loads(capsys.readouterr().out)['applied']
    assert applied == {'written_set': 1, 'written_change': 1, 'written_remove': 2}
    fleets = {t: r.get('fleetId') for t, r in w.events.items.items()}
    assert fleets == {
        'E-set': 'FLEET-A', 'E-change': 'FLEET-B', 'E-remove': None,
        'E-remove-empty': None, 'E-same': 'FLEET-A', 'E-same-none': None,
        'E-ghost': 'FLEET-A',
    }
    # The named backup is on the second page: the search followed pagination.
    assert len(w.backup_calls) == 2
    readonly_guard._uninstall_process_guard_for_tests()
    assert _main(w, monkeypatch) == 0
    plan = json.loads(capsys.readouterr().out)['plan']
    assert plan['set'] == plan['change'] == plan['remove'] == 0


def test_each_write_is_conditional_on_the_value_the_plan_read():
    """A concurrent writer that moves the event between plan and write is a
    counted ``conflict``, not an overwrite. The guard is the mutation target
    for 'drop the ConditionExpression'."""
    w = _World()
    plan = rs.build_plan(list(w.events.items.values()), VEHICLES)
    # Three events change between plan and write; one is deleted entirely.
    w.events.items['E-set']['fleetId'] = 'FLEET-X'       # no longer unstamped
    w.events.items['E-change']['fleetId'] = 'FLEET-C'    # old != read-at-plan value
    w.events.items['E-remove']['fleetId'] = 'FLEET-Z'    # old != read-at-plan value
    del w.events.items['E-remove-empty']                 # row gone; conditional set never recreates
    counts = rs.apply_plan(w.events, plan)
    assert counts == {'conflict': 4}
    assert (w.events.items['E-set']['fleetId'],
            w.events.items['E-change']['fleetId'],
            w.events.items['E-remove']['fleetId']) == ('FLEET-X', 'FLEET-C', 'FLEET-Z')
    assert 'E-remove-empty' not in w.events.items


def test_no_vehicle_row_and_unchanged_events_are_never_written():
    w = _World()
    rs.apply_plan(w.events, rs.build_plan(list(w.events.items.values()), VEHICLES))
    written = {u['Key']['eventId'] for u in w.events.updates}
    assert written == {'E-set', 'E-change', 'E-remove', 'E-remove-empty'}


# ── apply guards ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize('args', [
    ('--apply',),
    ('--apply', '--account-id', ACCOUNT),
    ('--apply', '--backup-name', 'pre-restamp'),
])
def test_apply_needs_account_and_backup_before_any_aws_call(monkeypatch, args):
    w = _World()
    assert _main(w, monkeypatch, *args) == 1
    assert w.sessions == 0 and w.events.updates == [] and w.events.scans == []


@pytest.mark.parametrize('world, reason', [
    (_World(account=WRONG_ACCOUNT), 'wrong account'),
    (_World(backup_status='CREATING'), 'backup not AVAILABLE'),
])
def test_apply_refuses_without_writing(monkeypatch, world, reason):
    assert _main(world, monkeypatch, *APPLY) == 1, reason
    assert world.events.updates == [] and world.events.scans == []


def test_apply_refuses_a_backup_that_does_not_exist_or_is_of_another_table(monkeypatch):
    """Mutant 'accept a backup of another table' is caught here: an AVAILABLE
    backup of the trips table must not be accepted as a safety-events backup."""
    for pages in ([[]], [[{'BackupName': 'pre-restamp',
                           'TableName': 'cms-test-storage-trips',  # another table!
                           'BackupStatus': 'AVAILABLE'}]]):
        w = _World()
        w.backup_pages = pages
        assert _main(w, monkeypatch, *APPLY) == 1
        assert w.events.updates == []
