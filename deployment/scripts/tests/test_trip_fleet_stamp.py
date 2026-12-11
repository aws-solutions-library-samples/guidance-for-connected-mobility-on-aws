# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""S6.1: every trip-creating script stamps ``fleetId`` from the vehicle row.

ADP spec ``2026-10-04-cms-adp-convergence-stage2``. A created trip carries
``fleetId`` equal to its vehicle row's ``fleetId`` at write time, and no
``fleetId`` attribute at all when the row has none or is missing (a GSI key
cannot be an empty string). Flink's half is ``TripProcessorFleetStampTest``.

Run (repo root): .venv/bin/python -m pytest deployment/scripts/tests/test_trip_fleet_stamp.py -q
"""
from __future__ import annotations

import ast
import os
import sys
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_SCRIPTS))

import trip_fleet  # noqa: E402

_INJECTOR = _SCRIPTS.parent.parent / 'services/simulation/enhanced_historical_data_injector.py'


@pytest.fixture(autouse=True)
def _no_aws(monkeypatch):
    """Dummy credentials and a dead endpoint: a fake that is bypassed fails, never reaches AWS."""
    for key in [k for k in os.environ if k.startswith('AWS_')]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_DEFAULT_REGION', 'us-west-2')
    monkeypatch.setenv('AWS_ENDPOINT_URL', 'http://127.0.0.1:1')


# ── trip_fleet ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('row, expected', [
    ({'fleetId': 'FLEET-A'}, 'FLEET-A'),
    ({'fleetId': ''}, None),
    ({'fleetId': None}, None),
    ({'fleetId': 7}, None),
    ({}, None),
    (None, None),
])
def test_stamp_sets_the_rows_fleet_or_no_attribute(row, expected):
    trip = trip_fleet.stamp({'tripId': 'T', 'fleetId': 'STALE'}, row)
    if expected is None:
        assert 'fleetId' not in trip
    else:
        assert trip['fleetId'] == expected


def test_vehicle_row_is_one_get_item_by_vehicle_id():
    table = MagicMock()
    table.get_item.return_value = {'Item': {'fleetId': 'FLEET-A'}}
    assert trip_fleet.vehicle_row(table, 'VEH-1') == {'fleetId': 'FLEET-A'}
    table.get_item.assert_called_once_with(Key={'vehicleId': 'VEH-1'}, ProjectionExpression='fleetId')
    table.get_item.return_value = {}
    assert trip_fleet.vehicle_row(table, 'VEH-1') is None


# ── seed_trip_history.py ───────────────────────────────────────────────────────

def test_seed_trip_history_stamps_each_trip_from_its_vehicle_row(monkeypatch):
    import seed_trip_history as sth

    base = {'purchaseDate': '2026-06-01', 'purchaseOdometer': Decimal('1000'),
            'mileage': Decimal('3000'), 'registrationCity': 'Dallas'}
    vehicles = MagicMock()
    vehicles.scan.return_value = {'Items': [
        {**base, 'vehicleId': 'VEH-A', 'fleetId': 'FLEET-A'},
        {**base, 'vehicleId': 'VEH-B', 'fleetId': 'FLEET-B'},
        {**base, 'vehicleId': 'VEH-NONE'},
        {**base, 'vehicleId': 'VEH-EMPTY', 'fleetId': ''},
    ]}
    written = []
    trips = MagicMock()
    trips.put_item.side_effect = lambda Item: written.append(Item)
    fake = MagicMock()
    fake.Table.side_effect = lambda name: vehicles if name == sth.VEHICLES_TABLE else trips
    monkeypatch.setattr(sth, 'ddb', fake)

    sth.main()

    by_vehicle = {}
    for t in written:
        by_vehicle.setdefault(t['vehicleId'], []).append(t)
    assert set(by_vehicle) == {'VEH-A', 'VEH-B', 'VEH-NONE', 'VEH-EMPTY'}
    assert {t['fleetId'] for t in by_vehicle['VEH-A']} == {'FLEET-A'}
    assert {t['fleetId'] for t in by_vehicle['VEH-B']} == {'FLEET-B'}
    for vid in ('VEH-NONE', 'VEH-EMPTY'):
        assert all('fleetId' not in t for t in by_vehicle[vid]), vid


# ── seed_meridian_owner_data.py ────────────────────────────────────────────────

def _run_meridian(monkeypatch, vehicle_item):
    import seed_meridian_owner_data as seed

    written = {}
    gets = []

    class _Batch:
        def __init__(self, name):
            self.name = name

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def put_item(self, Item):
            written.setdefault(self.name, []).append(Item)

    def table(name):
        t = MagicMock(name=name)
        t.batch_writer.side_effect = lambda **kw: _Batch(name)

        def get_item(**kw):
            gets.append((name, kw))
            return {'Item': dict(vehicle_item)} if vehicle_item is not None else {}
        t.get_item.side_effect = get_item
        return t

    fake = MagicMock()
    fake.Table.side_effect = table
    monkeypatch.setattr(seed.boto3, 'resource', lambda *a, **kw: fake)
    monkeypatch.setattr(sys, 'argv', ['seed_meridian_owner_data.py', '--stage', 'test'])
    assert seed.main() == 0
    return written['cms-test-storage-trips'], gets


def test_meridian_seed_stamps_the_vehicle_rows_fleet(monkeypatch):
    trips, gets = _run_meridian(monkeypatch, {'fleetId': 'FLEET-M'})
    assert len(trips) == 56
    assert {t['fleetId'] for t in trips} == {'FLEET-M'}
    assert gets == [('cms-test-storage-vehicles',
                     {'Key': {'vehicleId': 'MRDN0000000000015'}, 'ProjectionExpression': 'fleetId'})]


@pytest.mark.parametrize('vehicle_item', [None, {}, {'fleetId': ''}])
def test_meridian_seed_without_a_fleet_writes_no_fleet_attribute(monkeypatch, vehicle_item):
    trips, _ = _run_meridian(monkeypatch, vehicle_item)
    assert len(trips) == 56
    assert all('fleetId' not in t for t in trips)


# ── the injector (not edited: Group 5's 5.2 constraint, stage E 7.4) ──────────

def test_injector_trips_carry_the_generated_vehicles_fleet():
    """Pinned, not run: the injector routes through Amazon Location. Its trip dict
    in ``generate_enhanced_trip_data`` sets ``fleetId`` from the vehicle it was
    generated for, the same run that writes that vehicle's row."""
    tree = ast.parse(_INJECTOR.read_text(encoding='utf-8'))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == 'generate_enhanced_trip_data')
    trip_dicts = [d for d in ast.walk(fn) if isinstance(d, ast.Dict)
                  and any(isinstance(k, ast.Constant) and k.value == 'tripId' for k in d.keys)]
    assert len(trip_dicts) == 1, len(trip_dicts)
    fields = {k.value: v for k, v in zip(trip_dicts[0].keys, trip_dicts[0].values) if isinstance(k, ast.Constant)}
    value = fields.get('fleetId')
    assert isinstance(value, ast.Subscript) and ast.unparse(value) == "vehicle['fleetId']", (
        ast.unparse(value) if value is not None else None)
    loop_vars = {ast.unparse(n.target) for n in ast.walk(fn) if isinstance(n, ast.For)}
    assert 'vehicle' in loop_vars
