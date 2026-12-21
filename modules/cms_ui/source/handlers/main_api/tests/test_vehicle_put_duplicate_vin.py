# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Vehicle ``PUT`` refuses a VIN another vehicle already holds.

Spec ``2026-12-10-one-cloud-connection-per-car``, security review Group 3
cycle 1 Warning 2 (fix S3.2). Two rows holding one VIN make the lifecycle
processor drop every event for that car (D7). ``PUT`` now runs the same
normalisation and duplicate check as ``POST`` (``vin-index`` Query on every
page, plus GetItem on ``vehicleId == vin``) and stores the normalised VIN.

Run (repo root):
    .venv/bin/python -m pytest \\
      modules/cms_ui/source/handlers/main_api/tests/test_vehicle_put_duplicate_vin.py -q
"""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

_HANDLER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _HANDLER_DIR)
os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')
sys.modules.setdefault('boto3', MagicMock())
sys.modules.setdefault('cache_client', MagicMock())
sys.modules.setdefault('event_catalog_helper', MagicMock())

import index  # noqa: E402

_ENV = {
    'VEHICLES_TABLE_NAME': 'dv-vehicles',
    'FLEET_ENROLLMENT_TABLE_NAME': 'dv-enrollment',
    'TRIPS_TABLE_NAME': 'dv-trips',
    'FLEETS_TABLE_NAME': 'dv-fleets',
    'DRIVERS_TABLE_NAME': 'dv-drivers',
    'SAFETY_EVENTS_TABLE_NAME': 'dv-safety',
    'MAINTENANCE_ALERTS_TABLE_NAME': 'dv-maint',
    'SERVICE_HISTORY_TABLE_NAME': 'dv-service',
    'DASHBOARD_METRICS_CACHE_TABLE': 'dv-dash-cache',
    'DEPLOYMENT_STAGE': 'test',
    'USER_POOL_ID': 'us-east-1_TEST',
    'DRIVER_SELF_GUARD_ENABLED': 'false',
}

MINE = 'MRDAZ01S0RC000001'
OTHER = 'MRDAZ01S0RC000002'
FREE = 'MRDAZ01S0RC000003'


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for key in [k for k in os.environ if k.startswith('AWS_')]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_REGION', 'us-west-2')
    monkeypatch.setenv('AWS_ENDPOINT_URL', 'http://127.0.0.1:1')
    for k, v in _ENV.items():
        monkeypatch.setenv(k, v)


class _Vehicles:
    """Vehicles table fake: rows by vehicleId, vin-index Query one row per page."""

    def __init__(self, rows):
        self.rows = {r['vehicleId']: dict(r) for r in rows}
        self.updates: list[dict] = []
        self.queries: list[dict] = []
        t = MagicMock(name='vehicles')
        t.get_item.side_effect = self._get
        t.query.side_effect = self._query
        t.update_item.side_effect = self._update
        t.put_item.side_effect = AssertionError('PUT must not put_item')
        t.scan.side_effect = AssertionError('PUT must not scan')
        self.table = t

    def _get(self, **kw):
        row = self.rows.get(kw['Key']['vehicleId'])
        return {'Item': dict(row)} if row else {}

    def _query(self, **kw):
        self.queries.append(kw)
        assert kw['IndexName'] == 'vin-index', kw
        vin = kw['ExpressionAttributeValues'][':v']
        hits = sorted(vid for vid, r in self.rows.items() if r.get('vin') == vin)
        start = hits.index(kw['ExclusiveStartKey']['vehicleId']) + 1 if 'ExclusiveStartKey' in kw else 0
        page = hits[start:start + 1]
        out = {'Items': [{'vehicleId': v} for v in page]}
        if start + 1 < len(hits):
            out['LastEvaluatedKey'] = {'vehicleId': page[-1], 'vin': vin}
        return out

    def _update(self, **kw):
        self.updates.append(kw)
        row = self.rows[kw['Key']['vehicleId']]
        if ':vin' in kw['ExpressionAttributeValues']:
            row['vin'] = kw['ExpressionAttributeValues'][':vin']
        return {'Attributes': dict(row)}


def _put(vehicles, vehicle_id, body):
    other = MagicMock(name='other')
    other.get_item.return_value = {}
    dyn = MagicMock()
    dyn.Table.side_effect = lambda n: vehicles.table if n == 'dv-vehicles' else other
    event = {
        'httpMethod': 'PUT', 'path': f'/api/v1/vehicles/{vehicle_id}', 'body': json.dumps(body),
        'requestContext': {'authorizer': {'claims': {
            'cognito:groups': 'platform-admin', 'email': 'u@example.com'}}},
        'queryStringParameters': None, 'pathParameters': None, 'headers': {},
    }
    with patch.object(index, 'dynamodb', dyn), patch.object(index, '_get_redis', return_value=None):
        resp = index.handler(event, {})
    return resp['statusCode'], json.loads(resp['body'])


def _vin_writes(v):
    return [u['ExpressionAttributeValues'][':vin'] for u in v.updates if ':vin' in u['ExpressionAttributeValues']]


def test_put_vin_held_by_another_vehicle_via_index_is_409_and_writes_nothing():
    # Other vehicle keyed by a legacy id, so only the vin-index Query finds it.
    v = _Vehicles([
        {'vehicleId': 'VEH-1', 'vin': FREE},
        {'vehicleId': 'VEH-LEGACY-9', 'vin': OTHER},
    ])
    status, body = _put(v, 'VEH-1', {'vin': OTHER.lower() + '  '})
    assert status == 409, body
    assert v.updates == []
    assert v.rows['VEH-1']['vin'] == FREE


def test_put_vin_found_on_a_later_index_page_is_409():
    # The vehicle's own row and another holder share the VIN; own row sorts
    # first, so a single-page probe would see only itself.
    v = _Vehicles([
        {'vehicleId': 'AAA-SELF', 'vin': OTHER},
        {'vehicleId': 'ZZZ-OTHER', 'vin': OTHER},
    ])
    status, body = _put(v, 'AAA-SELF', {'vin': OTHER})
    assert status == 409, body
    assert v.updates == []


def test_put_vin_held_as_vehicle_id_only_is_409():
    # A row keyed by the VIN whose vin attribute is missing: the GetItem
    # (vehicleId == vin) is the only check that finds it.
    v = _Vehicles([
        {'vehicleId': 'VEH-1', 'vin': FREE},
        {'vehicleId': OTHER},
    ])
    status, body = _put(v, 'VEH-1', {'vin': OTHER.lower()})
    assert status == 409, body
    assert v.updates == []


def test_put_own_current_vin_again_is_allowed():
    v = _Vehicles([{'vehicleId': MINE, 'vin': MINE}])
    status, body = _put(v, MINE, {'vin': MINE.lower()})
    assert status == 200, body
    assert _vin_writes(v) == [MINE]


def test_put_new_free_vin_is_stored_normalized():
    v = _Vehicles([
        {'vehicleId': 'VEH-1', 'vin': MINE},
        {'vehicleId': 'VEH-2', 'vin': OTHER},
    ])
    status, body = _put(v, 'VEH-1', {'vin': '  ' + FREE.lower() + ' '})
    assert status == 200, body
    assert _vin_writes(v) == [FREE]
    assert v.rows['VEH-1']['vin'] == FREE
    assert {q['ExpressionAttributeValues'][':v'] for q in v.queries} == {FREE}


def test_put_invalid_new_vin_is_400_and_writes_nothing():
    v = _Vehicles([{'vehicleId': 'VEH-1', 'vin': MINE}])
    status, body = _put(v, 'VEH-1', {'vin': 'NOT-A-VIN'})
    assert status == 400, body
    assert v.updates == []


def test_put_without_vin_is_unchanged_and_runs_no_vin_lookup():
    v = _Vehicles([
        {'vehicleId': 'VEH-1', 'vin': MINE},
        {'vehicleId': 'VEH-2', 'vin': MINE},
    ])
    status, body = _put(v, 'VEH-1', {'color': 'red'})
    assert status == 200, body
    assert v.queries == []
    assert _vin_writes(v) == []
    assert len(v.updates) == 1
    assert v.updates[0]['ExpressionAttributeValues'][':color'] == 'red'
