# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""S6.5: a fleet move through PUT /api/v1/vehicles/{id} restamps the vehicle's trips.

ADP spec 2026-10-04-cms-adp-convergence-stage2. After the vehicle row's fleetId
update succeeds, every trip of that vehicle (vehicleId-startTime-index, all
pages) gets the new fleetId, or loses it when the new value is empty, with a
conditional update that never creates a row. A failure part-way logs
TRIP_RESTAMP_INCOMPLETE and does not fail the move. No restamp when the fleet
does not change.

Run (repo root):
    .venv/bin/python -m pytest modules/cms_ui/source/handlers/main_api/tests/test_trip_fleet_restamp.py -q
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
_boto3_stub = MagicMock()
sys.modules.setdefault('boto3', _boto3_stub)
sys.modules.setdefault('cache_client', MagicMock())
sys.modules.setdefault('event_catalog_helper', MagicMock())

import index  # noqa: E402

_ENV = {
    'TRIPS_TABLE_NAME': 'rs-trips',
    'VEHICLES_TABLE_NAME': 'rs-vehicles',
    'FLEET_ENROLLMENT_TABLE_NAME': 'rs-enrollment',
    'FLEETS_TABLE_NAME': 'rs-fleets',
    'DRIVERS_TABLE_NAME': 'rs-drivers',
    'SAFETY_EVENTS_TABLE_NAME': 'rs-safety',
    'MAINTENANCE_ALERTS_TABLE_NAME': 'rs-maint',
    'DASHBOARD_METRICS_CACHE_TABLE': 'rs-dash-cache',
    'SERVICE_HISTORY_TABLE_NAME': 'rs-service',
    'DEPLOYMENT_STAGE': 'test',
    'USER_POOL_ID': 'us-east-1_TEST',
    'DRIVER_SELF_GUARD_ENABLED': 'false',
}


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


class _ConditionFailed(Exception):
    response = {'Error': {'Code': 'ConditionalCheckFailedException'}}


class _World:
    """Vehicles, enrollment and trips fakes sharing one call log."""

    def __init__(self, vehicle_fleet='FLEET-A', trips_per_vehicle=5, page_size=2,
                 vehicle_update_raises=False):
        self.log = []
        self.vehicle = {'vehicleId': 'VEH-1'}
        if vehicle_fleet is not None:
            self.vehicle['fleetId'] = vehicle_fleet
        self.trips = {f'VEH-1-T{i}': {'tripId': f'VEH-1-T{i}', 'vehicleId': 'VEH-1', 'fleetId': vehicle_fleet}
                      for i in range(trips_per_vehicle)}
        self.trips['VEH-2-T0'] = {'tripId': 'VEH-2-T0', 'vehicleId': 'VEH-2', 'fleetId': 'FLEET-A'}
        self.page_size = page_size
        self.vehicle_update_raises = vehicle_update_raises
        self.trip_update_raises = {}  # tripId -> exception
        self.trip_updates = []

        vehicles = MagicMock(name='vehicles')
        vehicles.get_item.side_effect = lambda **kw: {'Item': dict(self.vehicle)}
        vehicles.update_item.side_effect = self._vehicle_update
        trips = MagicMock(name='trips')
        trips.query.side_effect = self._trip_query
        trips.update_item.side_effect = self._trip_update
        trips.scan.side_effect = AssertionError('trips must not be scanned')
        enrollment = MagicMock(name='enrollment')
        self.tables = {'rs-vehicles': vehicles, 'rs-trips': trips, 'rs-enrollment': enrollment}
        self.trips_table = trips
        self.other = MagicMock(name='other')
        self.other.get_item.return_value = {}

    def dynamo(self):
        d = MagicMock()
        d.Table.side_effect = lambda n: self.tables.get(n, self.other)
        return d

    def _vehicle_update(self, **kw):
        self.log.append('vehicle_update')
        if self.vehicle_update_raises:
            raise RuntimeError('simulated vehicle update failure')
        return {'Attributes': {'vehicleId': 'VEH-1', 'fleetId': kw['ExpressionAttributeValues'].get(':fleet_id')}}

    def _trip_query(self, **kw):
        self.log.append('trip_query')
        assert kw['IndexName'] == 'vehicleId-startTime-index', kw
        assert kw['KeyConditionExpression'] == 'vehicleId = :_rs_v', kw
        vid = kw['ExpressionAttributeValues'][':_rs_v']
        rows = sorted(t for t, r in self.trips.items() if r['vehicleId'] == vid)
        start = rows.index(kw['ExclusiveStartKey']['tripId']) + 1 if 'ExclusiveStartKey' in kw else 0
        page = rows[start:start + self.page_size]
        out = {'Items': [{'tripId': t} for t in page]}
        if start + self.page_size < len(rows):
            out['LastEvaluatedKey'] = {'tripId': page[-1], 'vehicleId': vid, 'startTime': 1}
        return out

    def _trip_update(self, **kw):
        self.log.append('trip_update')
        trip_id = kw['Key']['tripId']
        assert kw['ConditionExpression'] == 'attribute_exists(tripId)', kw
        if trip_id in self.trip_update_raises:
            raise self.trip_update_raises[trip_id]
        if trip_id not in self.trips:
            raise _ConditionFailed()
        self.trip_updates.append(kw)
        row = self.trips[trip_id]
        if kw['UpdateExpression'] == 'REMOVE fleetId':
            row.pop('fleetId', None)
        else:
            assert kw['UpdateExpression'] == 'SET fleetId = :_rs_f', kw
            row['fleetId'] = kw['ExpressionAttributeValues'][':_rs_f']
        return {}


def _put(world, body, groups='platform-admin', fleet_ids=None):
    claims = {'cognito:groups': groups, 'email': 'u@example.com'}
    if fleet_ids is not None:
        claims['custom:fleetIds'] = fleet_ids
    event = {'httpMethod': 'PUT', 'path': '/api/v1/vehicles/VEH-1', 'body': json.dumps(body),
             'requestContext': {'authorizer': {'claims': claims}},
             'queryStringParameters': None, 'pathParameters': None, 'headers': {}}
    with patch.object(index, 'dynamodb', world.dynamo()), patch.object(index, '_get_redis', return_value=None):
        resp = index.handler(event, {})
    return resp['statusCode'], json.loads(resp['body'])


def _vehicle_trip_fleets(world):
    return {t: r.get('fleetId') for t, r in world.trips.items() if r['vehicleId'] == 'VEH-1'}


def test_a_move_restamps_every_trip_of_the_vehicle_across_pages_after_the_row_update():
    w = _World(trips_per_vehicle=5, page_size=2)
    status, body = _put(w, {'fleetId': 'FLEET-B'})
    assert status == 200, body
    assert set(_vehicle_trip_fleets(w).values()) == {'FLEET-B'}
    assert len(w.trip_updates) == 5
    assert w.trips['VEH-2-T0']['fleetId'] == 'FLEET-A'  # another vehicle's trip is untouched
    assert w.log.index('vehicle_update') < w.log.index('trip_query')


def test_a_scoped_operator_moving_between_their_fleets_restamps():
    w = _World()
    status, body = _put(w, {'fleetId': 'FLEET-B'}, groups='fleet-operator', fleet_ids='FLEET-A,FLEET-B')
    assert status == 200, body
    assert set(_vehicle_trip_fleets(w).values()) == {'FLEET-B'}


@pytest.mark.parametrize('new_fleet', ['', None])
def test_a_move_to_no_fleet_removes_the_stamp(new_fleet):
    w = _World()
    status, body = _put(w, {'fleetId': new_fleet})
    assert status == 200, body
    assert all('fleetId' not in r for r in w.trips.values() if r['vehicleId'] == 'VEH-1')
    assert {u['UpdateExpression'] for u in w.trip_updates} == {'REMOVE fleetId'}


@pytest.mark.parametrize('body', [{'fleetId': 'FLEET-A'}, {'make': 'Meridian'}])
def test_no_restamp_when_the_fleet_does_not_change(body):
    w = _World()
    status, resp = _put(w, body)
    assert status == 200, resp
    assert 'vehicle_update' in w.log
    w.trips_table.query.assert_not_called()
    w.trips_table.update_item.assert_not_called()


def test_a_move_from_no_fleet_stamps():
    w = _World(vehicle_fleet=None)
    status, body = _put(w, {'fleetId': 'FLEET-B'})
    assert status == 200, body
    assert set(_vehicle_trip_fleets(w).values()) == {'FLEET-B'}


def test_a_failure_part_way_logs_and_does_not_fail_the_move(capsys):
    w = _World(trips_per_vehicle=5, page_size=2)
    w.trip_update_raises['VEH-1-T2'] = RuntimeError('simulated throttle')
    status, body = _put(w, {'fleetId': 'FLEET-B'})
    assert status == 200, body
    assert body['vehicle']['fleetId'] == 'FLEET-B'
    out = capsys.readouterr().out
    assert 'TRIP_RESTAMP_INCOMPLETE vehicleId=VEH-1' in out
    assert _vehicle_trip_fleets(w)['VEH-1-T0'] == 'FLEET-B'
    assert _vehicle_trip_fleets(w)['VEH-1-T4'] == 'FLEET-A'  # not reached; the script repairs it


def test_a_trip_deleted_meanwhile_is_skipped_and_never_created(capsys):
    w = _World(trips_per_vehicle=3)
    w.trip_update_raises['VEH-1-T1'] = _ConditionFailed()
    status, body = _put(w, {'fleetId': 'FLEET-B'})
    assert status == 200, body
    assert 'TRIP_RESTAMP_INCOMPLETE' not in capsys.readouterr().out
    assert _vehicle_trip_fleets(w)['VEH-1-T2'] == 'FLEET-B'
    assert [u['Key']['tripId'] for u in w.trip_updates] == ['VEH-1-T0', 'VEH-1-T2']


def test_no_restamp_when_the_vehicle_update_fails():
    w = _World(vehicle_update_raises=True)
    status, _ = _put(w, {'fleetId': 'FLEET-B'})
    assert status == 500
    w.trips_table.query.assert_not_called()
    w.trips_table.update_item.assert_not_called()


def test_no_restamp_when_the_move_is_refused():
    w = _World()
    status, _ = _put(w, {'fleetId': 'FLEET-B'}, groups='fleet-operator', fleet_ids='FLEET-A')
    assert status == 403
    assert 'vehicle_update' not in w.log
    w.trips_table.query.assert_not_called()
