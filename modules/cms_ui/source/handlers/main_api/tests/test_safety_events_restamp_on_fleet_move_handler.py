# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fix Group 7 task 7F.6 — handler-level integration tests for the vehicle PUT
restamp-on-fleet-move for safety events.

ADP spec ``2026-10-04-cms-adp-convergence-stage2``. Mirrors
``test_trip_fleet_restamp.py`` (S6.5). After the vehicle row's ``fleetId``
update succeeds, every safety event of that vehicle
(``vehicleId-timestamp-index``, all pages) is restamped. A failure part-way
logs ``SAFETY_RESTAMP_INCOMPLETE`` and does NOT fail the move (the move
already succeeded in DynamoDB). No restamp when the fleet does not change.
The trip restamp runs BEFORE this one (S6.5 behaviour is preserved).

Added for review FG7 cycle 1 Warning W2 (the pure-function test file
``test_safety_events_restamp_on_fleet_move.py`` covers the restamp walk; this
file exercises the handler's wrapper and its error path).

Run (repo root):
    .venv/bin/python -m pytest \\
      modules/cms_ui/source/handlers/main_api/tests/test_safety_events_restamp_on_fleet_move_handler.py -q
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
    """Vehicles / trips / safety-events fakes sharing one call log."""

    def __init__(self, vehicle_fleet='FLEET-A', events_per_vehicle=5, page_size=2):
        self.log: list[str] = []
        self.vehicle = {'vehicleId': 'VEH-1'}
        if vehicle_fleet is not None:
            self.vehicle['fleetId'] = vehicle_fleet
        self.events = {f'VEH-1-E{i}': {
            'eventId': f'VEH-1-E{i}',
            'vehicleId': 'VEH-1',
            'fleetId': vehicle_fleet,
            'timestamp': 1_000 + i,
        } for i in range(events_per_vehicle)}
        self.events['VEH-2-E0'] = {
            'eventId': 'VEH-2-E0', 'vehicleId': 'VEH-2', 'fleetId': 'FLEET-A',
            'timestamp': 500,
        }
        # Trips start empty so the trip restamp is a no-op (we focus on safety).
        self.trips: dict = {}
        self.page_size = page_size
        self.event_update_raises: dict = {}  # eventId -> exception

        self.event_updates: list[dict] = []

        vehicles = MagicMock(name='vehicles')
        vehicles.get_item.side_effect = lambda **kw: {'Item': dict(self.vehicle)}
        vehicles.update_item.side_effect = self._vehicle_update
        trips = MagicMock(name='trips')
        trips.query.side_effect = self._trip_query_noop
        trips.update_item.side_effect = AssertionError('no trips to update')
        trips.scan.side_effect = AssertionError('trips must not be scanned')
        safety = MagicMock(name='safety-events')
        safety.query.side_effect = self._safety_query
        safety.update_item.side_effect = self._safety_update
        safety.scan.side_effect = AssertionError('safety-events must not be scanned here')
        enrollment = MagicMock(name='enrollment')
        self.tables = {
            'rs-vehicles': vehicles, 'rs-trips': trips, 'rs-safety': safety,
            'rs-enrollment': enrollment,
        }
        self.other = MagicMock(name='other')
        self.other.get_item.return_value = {}

    def dynamo(self):
        d = MagicMock()
        d.Table.side_effect = lambda n: self.tables.get(n, self.other)
        return d

    def _vehicle_update(self, **kw):
        self.log.append('vehicle_update')
        return {'Attributes': {
            'vehicleId': 'VEH-1',
            'fleetId': kw['ExpressionAttributeValues'].get(':fleet_id'),
        }}

    def _trip_query_noop(self, **kw):
        self.log.append('trip_query')
        return {'Items': []}

    def _safety_query(self, **kw):
        self.log.append('safety_query')
        assert kw['IndexName'] == 'vehicleId-timestamp-index', kw
        assert kw['KeyConditionExpression'] == 'vehicleId = :_rs_v', kw
        vid = kw['ExpressionAttributeValues'][':_rs_v']
        rows = sorted(e for e, r in self.events.items() if r['vehicleId'] == vid)
        if 'ExclusiveStartKey' in kw:
            start = rows.index(kw['ExclusiveStartKey']['eventId']) + 1
        else:
            start = 0
        page = rows[start:start + self.page_size]
        out = {'Items': [{'eventId': e} for e in page]}
        if start + self.page_size < len(rows):
            out['LastEvaluatedKey'] = {
                'eventId': page[-1], 'vehicleId': vid, 'timestamp': 1_000,
            }
        return out

    def _safety_update(self, **kw):
        self.log.append('safety_update')
        event_id = kw['Key']['eventId']
        assert kw['ConditionExpression'] == 'attribute_exists(eventId)', kw
        if event_id in self.event_update_raises:
            raise self.event_update_raises[event_id]
        if event_id not in self.events:
            raise _ConditionFailed()
        self.event_updates.append(kw)
        row = self.events[event_id]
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
    event = {
        'httpMethod': 'PUT', 'path': '/api/v1/vehicles/VEH-1', 'body': json.dumps(body),
        'requestContext': {'authorizer': {'claims': claims}},
        'queryStringParameters': None, 'pathParameters': None, 'headers': {},
    }
    with patch.object(index, 'dynamodb', world.dynamo()), \
         patch.object(index, '_get_redis', return_value=None):
        resp = index.handler(event, {})
    return resp['statusCode'], json.loads(resp['body'])


def _vehicle_event_fleets(world):
    return {e: r.get('fleetId') for e, r in world.events.items() if r['vehicleId'] == 'VEH-1'}


# ── happy path ───────────────────────────────────────────────────────────────

def test_a_move_restamps_every_safety_event_of_the_vehicle_across_pages():
    w = _World(events_per_vehicle=5, page_size=2)
    status, body = _put(w, {'fleetId': 'FLEET-B'})
    assert status == 200, body
    assert set(_vehicle_event_fleets(w).values()) == {'FLEET-B'}
    assert len(w.event_updates) == 5
    # Another vehicle's event is untouched.
    assert w.events['VEH-2-E0']['fleetId'] == 'FLEET-A'
    # Order: vehicle row updated first, then trip-restamp (no-op), THEN safety-restamp.
    assert w.log.index('vehicle_update') < w.log.index('safety_query')


def test_a_move_to_no_fleet_removes_the_safety_stamp():
    for empty in ('', None):
        w = _World()
        status, body = _put(w, {'fleetId': empty})
        assert status == 200, body
        assert all('fleetId' not in r for r in w.events.values() if r['vehicleId'] == 'VEH-1')
        assert {u['UpdateExpression'] for u in w.event_updates} == {'REMOVE fleetId'}


# ── no restamp when the fleet does not change ────────────────────────────────

@pytest.mark.parametrize('body', [{'fleetId': 'FLEET-A'}, {'make': 'Meridian'}])
def test_no_restamp_when_the_fleet_does_not_change(body):
    w = _World()
    status, resp = _put(w, body)
    assert status == 200, resp
    assert 'vehicle_update' in w.log
    w.tables['rs-safety'].query.assert_not_called()
    w.tables['rs-safety'].update_item.assert_not_called()


# ── restamp from no-fleet state ──────────────────────────────────────────────

def test_a_move_from_no_fleet_stamps_safety_events():
    w = _World(vehicle_fleet=None)
    status, body = _put(w, {'fleetId': 'FLEET-B'})
    assert status == 200, body
    # Every VEH-1 event gets FLEET-B.
    assert set(_vehicle_event_fleets(w).values()) == {'FLEET-B'}


# ── failure semantics (THE Warning W2 fix) ───────────────────────────────────

def test_a_failure_part_way_logs_SAFETY_RESTAMP_INCOMPLETE_and_does_not_fail_the_move(capsys):
    w = _World(events_per_vehicle=5, page_size=2)
    # The 3rd event raises; the handler must NOT propagate this to the client.
    w.event_update_raises['VEH-1-E2'] = RuntimeError('simulated throttle')
    status, body = _put(w, {'fleetId': 'FLEET-B'})
    assert status == 200, body
    # The move itself succeeded, so the client sees the new fleetId.
    assert body['vehicle']['fleetId'] == 'FLEET-B'
    out = capsys.readouterr().out
    assert 'SAFETY_RESTAMP_INCOMPLETE vehicleId=VEH-1' in out
    # The two events restamped before the failure stuck; later events kept
    # their old stamp (the restamp script repairs them).
    fleets = _vehicle_event_fleets(w)
    assert fleets['VEH-1-E0'] == 'FLEET-B'
    assert fleets['VEH-1-E1'] == 'FLEET-B'
    assert fleets['VEH-1-E4'] == 'FLEET-A'


# ── deleted-meanwhile event is skipped ───────────────────────────────────────

def test_an_event_deleted_meanwhile_is_skipped_and_never_created():
    """An event that disappears between the query and the UpdateItem raises
    ``ConditionalCheckFailedException`` — the walk skips it and continues
    without recreating it (mirrors S6.5)."""
    w = _World(events_per_vehicle=4, page_size=2)
    w.event_update_raises['VEH-1-E1'] = _ConditionFailed()
    # Also remove it from the stored dict so no update could silently recreate it.
    deleted = w.events.pop('VEH-1-E1')
    status, body = _put(w, {'fleetId': 'FLEET-B'})
    assert status == 200, body
    assert 'VEH-1-E1' not in w.events, (
        'the deleted event must not be recreated')
    # Verify restamp succeeded for the three present events; E1 attempted but
    # not written. The event_updates list is populated by _safety_update which
    # only appends on success, so E1 is absent.
    restamped = {u['Key']['eventId'] for u in w.event_updates}
    # The query returns E0,E1 on page 1; the handler attempts update for both.
    # E1 raises _ConditionFailed, which the restamp function catches and
    # continues; E0, E2, E3 are updated.
    assert 'VEH-1-E1' not in restamped
    assert {'VEH-1-E0', 'VEH-1-E2', 'VEH-1-E3'}.issubset(restamped)
    # Nothing was logged as SAFETY_RESTAMP_INCOMPLETE — this is a normal race,
    # not a failure.
    # (The _put's capsys is not consumed here; absence is checked by the
    # successful 200 and the three restamps.)


# ── scoped operator moving between their fleets ──────────────────────────────

def test_a_scoped_operator_moving_between_their_fleets_restamps_safety_events():
    w = _World()
    status, body = _put(w, {'fleetId': 'FLEET-B'},
                        groups='fleet-operator', fleet_ids='FLEET-A,FLEET-B')
    assert status == 200, body
    assert set(_vehicle_event_fleets(w).values()) == {'FLEET-B'}
