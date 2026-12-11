# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""`seed_fleet_enrollment.py` reconciles the fleet-enrollment table with vehicles.fleetId.

issues/2026-09-30-meridian-fleets-have-no-fleet-enrollment-rows/: a fleet reshape moved 99
vehicles without touching the table. New fleets had no rows (operators saw nothing) and old rows
still granted the old fleets access. The invariant these tests pin is ONE row per vehicle, at its
current fleetId, because `resolve_vins_to_fleets` reads a single GSI item (`Limit=1`).
"""
from __future__ import annotations

import json
import os
import sys

import pytest

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

from seed_fleet_enrollment import apply_plan, build_plan  # noqa: E402


def _row(fleet_id, vehicle_id, enrolled_at='2026-09-13T00:24:27+00:00'):
    return {'PK': f'FLEET#{fleet_id}', 'SK': f'VEHICLE#{vehicle_id}',
            'fleetId': fleet_id, 'vehicleId': vehicle_id, 'enrolledAt': enrolled_at}


class ConditionalCheckFailedException(Exception):
    pass


class _FakeTable:
    """Keyed by (PK, SK). Honours `attribute_not_exists(PK)` like DynamoDB and logs call order."""

    def __init__(self, rows=()):
        self.items = {(r['PK'], r['SK']): dict(r) for r in rows}
        self.calls: list[tuple[str, str, str]] = []

    def put_item(self, Item, ConditionExpression=None):  # noqa: N803
        key = (Item['PK'], Item['SK'])
        self.calls.append(('put', *key))
        if ConditionExpression == 'attribute_not_exists(PK)' and key in self.items:
            raise ConditionalCheckFailedException()
        self.items[key] = dict(Item)

    def delete_item(self, Key):  # noqa: N803
        key = (Key['PK'], Key['SK'])
        self.calls.append(('delete', *key))
        self.items.pop(key, None)

    def fleets_of(self, vehicle_id):
        return sorted(i['fleetId'] for i in self.items.values() if i['vehicleId'] == vehicle_id)


# The staging shape on 2026-09-30, reduced: moved vehicles, a new fleet with no rows, a correct row.
_VEHICLES = [
    {'vehicleId': 'MRDN0000000000001', 'fleetId': 'FLEET-MERIDIAN-ONBOARD'},   # moved from flt-meridian-range-001
    {'vehicleId': 'VEH-MRDN-0050', 'fleetId': 'FLEET-MERIDIAN-ONBOARD'},   # never had a row
    {'vehicleId': 'MRDN0000000000014', 'fleetId': 'FLEET-MERIDIAN-ONBOARD'},    # two stale rows
    {'vehicleId': '1FDBF6PG2RKA97292', 'fleetId': 'oem1-staging-fleet'},   # already correct
    {'vehicleId': 'VEH-NO-FLEET'},                                         # no fleetId
]
_ROWS = [
    _row('flt-meridian-range-001', 'MRDN0000000000001'),
    _row('ACME-FLEET', 'MRDN0000000000014'),
    _row('MICHELIN-FLEET', 'MRDN0000000000014'),
    _row('oem1-staging-fleet', '1FDBF6PG2RKA97292'),
    _row('FLEET-GONE', 'VEH-DELETED'),       # vehicle row no longer exists
    _row('FLEET-X', 'VEH-NO-FLEET'),          # vehicle exists but has no fleetId
]


class TestBuildPlan:
    def test_adds_a_row_for_every_vehicle_missing_one_at_its_fleet(self):
        plan = build_plan(_VEHICLES, _ROWS)
        assert plan['to_add'] == [
            ('FLEET-MERIDIAN-ONBOARD', 'MRDN0000000000001'),
            ('FLEET-MERIDIAN-ONBOARD', 'MRDN0000000000014'),
            ('FLEET-MERIDIAN-ONBOARD', 'VEH-MRDN-0050'),
        ]

    def test_removes_rows_for_vehicles_that_moved_fleet(self):
        plan = build_plan(_VEHICLES, _ROWS)
        assert [(r['fleetId'], r['vehicleId']) for r in plan['to_remove']] == [
            ('ACME-FLEET', 'MRDN0000000000014'),
            ('MICHELIN-FLEET', 'MRDN0000000000014'),
            ('flt-meridian-range-001', 'MRDN0000000000001'),
        ]

    def test_leaves_a_correct_row_alone(self):
        plan = build_plan(_VEHICLES, _ROWS)
        assert ('oem1-staging-fleet', '1FDBF6PG2RKA97292') not in plan['to_add']
        assert all(r['vehicleId'] != '1FDBF6PG2RKA97292' for r in plan['to_remove'])

    def test_rows_with_nothing_to_reconcile_against_are_reported_not_removed(self):
        plan = build_plan(_VEHICLES, _ROWS)
        assert {(r['fleetId'], r['vehicleId']) for r in plan['unmatched']} == {
            ('FLEET-GONE', 'VEH-DELETED'), ('FLEET-X', 'VEH-NO-FLEET'),
        }
        assert all(r['vehicleId'] not in {'VEH-DELETED', 'VEH-NO-FLEET'} for r in plan['to_remove'])

    def test_in_sync_table_has_an_empty_plan(self):
        vehicles = [{'vehicleId': 'V1', 'fleetId': 'F1'}]
        plan = build_plan(vehicles, [_row('F1', 'V1')])
        assert plan['to_add'] == [] and plan['to_remove'] == []


class TestApplyPlan:
    def test_leaves_exactly_one_row_per_vehicle_at_its_fleet(self, tmp_path):
        table = _FakeTable(_ROWS)
        apply_plan(build_plan(_VEHICLES, _ROWS), table, now_iso='NOW',
                   backup_path=str(tmp_path / 'removed.json'))
        for v in _VEHICLES:
            if v.get('fleetId'):
                assert table.fleets_of(v['vehicleId']) == [v['fleetId']], v['vehicleId']

    def test_is_idempotent(self, tmp_path):
        table = _FakeTable(_ROWS)
        apply_plan(build_plan(_VEHICLES, _ROWS), table, now_iso='NOW', backup_path=None)
        second = build_plan(_VEHICLES, list(table.items.values()))
        assert second['to_add'] == [] and second['to_remove'] == []

    def test_puts_are_conditional_and_never_overwrite_enrolled_at(self, tmp_path):
        existing = _row('FLEET-MERIDIAN-ONBOARD', 'VEH-MRDN-0050', enrolled_at='ORIGINAL')
        table = _FakeTable(_ROWS + [existing])
        # A stale plan that still thinks the row is missing (written concurrently since the scan).
        apply_plan({'to_add': [('FLEET-MERIDIAN-ONBOARD', 'VEH-MRDN-0050')],
                    'to_remove': [], 'unmatched': []},
                   table, now_iso='NOW', backup_path=None)
        key = ('FLEET#FLEET-MERIDIAN-ONBOARD', 'VEHICLE#VEH-MRDN-0050')
        assert table.items[key]['enrolledAt'] == 'ORIGINAL'

    def test_adds_happen_before_removals(self):
        table = _FakeTable(_ROWS)
        apply_plan(build_plan(_VEHICLES, _ROWS), table, now_iso='NOW', backup_path=None)
        kinds = [c[0] for c in table.calls]
        assert kinds.index('delete') > max(i for i, k in enumerate(kinds) if k == 'put')

    def test_removed_rows_are_backed_up_before_deletion(self, tmp_path):
        backup = tmp_path / 'sub' / 'removed.json'
        table = _FakeTable(_ROWS)
        plan = build_plan(_VEHICLES, _ROWS)
        apply_plan(plan, table, now_iso='NOW', backup_path=str(backup))
        saved = json.loads(backup.read_text())
        assert saved == plan['to_remove']
        # Every saved item is a full row that can be put back as-is.
        assert all({'PK', 'SK', 'fleetId', 'vehicleId'} <= set(r) for r in saved)

    def test_unmatched_rows_survive(self):
        table = _FakeTable(_ROWS)
        apply_plan(build_plan(_VEHICLES, _ROWS), table, now_iso='NOW', backup_path=None)
        assert ('FLEET#FLEET-GONE', 'VEHICLE#VEH-DELETED') in table.items
        assert ('FLEET#FLEET-X', 'VEHICLE#VEH-NO-FLEET') in table.items



class _FakeResource:
    """Stands in for a boto3 DynamoDB resource: `.Table(name)` with `scan` on both tables."""

    def __init__(self, vehicles, enrollment: _FakeTable):
        self.vehicles = vehicles
        self.enrollment = enrollment

    def Table(self, name):  # noqa: N802 — boto3's casing
        if name.endswith('-storage-vehicles'):
            rows = self.vehicles

            class _V:
                def scan(self, **_kw):
                    return {'Items': list(rows)}
            return _V()
        if name.endswith('-storage-fleet-enrollment'):
            enrollment = self.enrollment

            class _E:
                def scan(self, **_kw):
                    return {'Items': list(enrollment.items.values())}

                def put_item(self, **kw):
                    return enrollment.put_item(**kw)

                def delete_item(self, **kw):
                    return enrollment.delete_item(**kw)
            return _E()
        raise AssertionError(f'unexpected table {name}')


class TestReconcileModes:
    """`reconcile()` is shared with `reshape_demo_fleets.py`; only `apply` may write."""

    @pytest.mark.parametrize('mode', ['dry-run', 'check'])
    def test_read_only_modes_write_nothing(self, mode, tmp_path):
        from seed_fleet_enrollment import reconcile
        table = _FakeTable(_ROWS)
        out = reconcile(_FakeResource(_VEHICLES, table), 'staging', mode=mode,
                        backup_dir=str(tmp_path))
        assert table.calls == []
        assert out['drift'] is True and out['result'] is None

    def test_apply_writes_and_leaves_the_table_in_sync(self, tmp_path):
        from seed_fleet_enrollment import reconcile
        table = _FakeTable(_ROWS)
        resource = _FakeResource(_VEHICLES, table)
        out = reconcile(resource, 'staging', mode='apply', backup_dir=str(tmp_path))
        assert out['result'] == {'added': 3, 'removed': 3}
        again = reconcile(resource, 'staging', mode='check', backup_dir=str(tmp_path))
        assert again['drift'] is False

    def test_unknown_mode_is_refused(self, tmp_path):
        from seed_fleet_enrollment import reconcile
        with pytest.raises(ValueError):
            reconcile(_FakeResource([], _FakeTable()), 'staging', mode='yes', backup_dir=str(tmp_path))
