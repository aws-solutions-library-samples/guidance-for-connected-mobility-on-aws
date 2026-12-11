"""Fleet vehicle counts read every page of the vehicles table.

issues/2026-10-07-fleet-vehicle-counts-single-scan-page

``GET /api/v1/fleets/{id}`` and both paths of ``GET /api/v1/fleets`` counted with
one filtered Scan page: on staging demo-city-public read 87 of its 150 vehicles.
The vehicles fake below pages like DynamoDB (``page_size`` rows evaluated per
call, the filter applied to that page only, ``LastEvaluatedKey`` while rows
remain), and FLEET-A's vehicles are spread so that page 1 holds only a few of
them. Connected counts come from ``FakeRedis`` (a real local TCP server).
"""

from __future__ import annotations

import json
import os
import sys
import time
import unittest
from unittest.mock import MagicMock, patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')

boto3_stub = MagicMock()
boto3_stub.resource = MagicMock(return_value=MagicMock())
boto3_stub.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', boto3_stub)
cache_stub = MagicMock()
cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', cache_stub)
sys.modules.setdefault('event_catalog_helper', MagicMock())

import index  # noqa: E402
import fleet_vehicle_counts  # noqa: E402
from test_redis_pipeline import FakeRedis  # noqa: E402

ENV = {
    'VEHICLES_TABLE_NAME': 'fc-vehicles',
    'FLEETS_TABLE_NAME': 'fc-fleets',
    'TRIPS_TABLE_NAME': 'fc-trips',
    'SAFETY_EVENTS_TABLE_NAME': 'fc-safety-events',
    'MAINTENANCE_ALERTS_TABLE_NAME': 'fc-maintenance-alerts',
    'FLEET_ENROLLMENT_TABLE_NAME': 'fc-enrollment',
    'DASHBOARD_METRICS_CACHE_TABLE': 'fc-cache',
    'DRIVERS_TABLE_NAME': 'fc-drivers',
    'SERVICE_HISTORY_TABLE_NAME': 'fc-service-history',
    'USER_POOL_ID': 'us-east-1_EXAMPLE',
    'DEPLOYMENT_STAGE': 'test',
}

PAGE = 10


def _iso(seconds_ago, tz=''):
    # Computed when a test builds its rows, not at import: the connected-now rule has a
    # short staleness window (review cycle 2 S1: import-time stamps went stale after 3 min).
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(time.time() - seconds_ago)) + tz



# lastConnected within 30 days: every 5th vehicle.
RECENT_LC = {f'V-{i:02d}' for i in range(45) if i % 5 == 0}


def _rows():
    """45 vehicles: FLEET-A every 3rd (15), FLEET-B the rest (30), interleaved."""
    rows = []
    for i in range(45):
        fid = 'FLEET-A' if i % 3 == 0 else 'FLEET-B'
        row = {'vehicleId': f'V-{i:02d}', 'fleetId': fid, 'vin': f'VIN{i:014d}', 'make': 'Meridian'}
        # Active (seen in 30 days) on every 5th; the rest last seen long ago.
        row['lastConnected'] = _iso(3 * 86400) if row['vehicleId'] in RECENT_LC else _iso(90 * 86400)
        rows.append(row)
    # The "connected now" half of the active rule (review cycle 1 W): the live simulator
    # writes connectionStatus + lastSeenAt to the row and never lastConnected, so this half
    # is the only way a simulated vehicle counts as active. All FLEET-A, past page 1.
    by_id = {r['vehicleId']: r for r in rows}
    now, stale = _iso(0, '+00:00'), _iso(2 * 86400, '+00:00')
    by_id['V-18'].update(connectionStatus='connected', lastSeenAt=now)            # active now
    by_id['V-33'].update(connectionStatus='connected', lastSeenAt=now)            # active now,
    del by_id['V-33']['lastConnected']                                            # never lastConnected
    by_id['V-21'].update(connectionStatus='connected', lastSeenAt=now, oem_source='oem1')  # oem1: never connected
    by_id['V-24'].update(connectionStatus='connected', lastSeenAt=stale)          # stale heartbeat
    return rows


ACTIVE_NOW = {'V-18', 'V-33'}


ROWS = _rows()
A_ROWS = [r for r in ROWS if r['fleetId'] == 'FLEET-A']
# Connected in Redis: three FLEET-A vehicles past page 1, one FLEET-B vehicle.
CONNECTED = {'V-15', 'V-27', 'V-42', 'V-20'}


def _hashes():
    now_ms = int(time.time() * 1000)
    h = {f'vehicle:{vid}:meta': {'lastConnectedAt': str(now_ms), 'connectionStatus': 'connected'}
         for vid in CONNECTED}
    # A stale connection: meta present, last seen an hour ago.
    h['vehicle:V-30:meta'] = {'lastConnectedAt': str(now_ms - 3600 * 1000)}
    return h


def _expected(rows):
    return {
        'vehicleCount': len(rows),
        'connectedVehicles': sum(1 for r in rows if r['vehicleId'] in CONNECTED),
        'activeVehicles': sum(1 for r in rows
                              if r['vehicleId'] in RECENT_LC or r['vehicleId'] in ACTIVE_NOW),
    }


class _PagedVehicles:
    """Scan paged like DynamoDB: the filter applies within each evaluated page."""

    def __init__(self, items, page_size):
        self.items, self.page_size = items, page_size
        self.scan = MagicMock(side_effect=self._scan)

    def _scan(self, **kw):
        start = (kw.get('ExclusiveStartKey') or {}).get('vehicleId_i', 0)
        evaluated = self.items[start:start + self.page_size]
        page = [dict(i) for i in evaluated]
        if kw.get('FilterExpression'):
            fleet = kw['ExpressionAttributeValues'][':fleet_id']
            page = [i for i in page if i.get('fleetId') == fleet]
        if 'ProjectionExpression' in kw:
            names = kw.get('ExpressionAttributeNames', {})
            wanted = {names.get(p.strip(), p.strip()) for p in kw['ProjectionExpression'].split(',')}
            page = [{k: v for k, v in i.items() if k in wanted} for i in page]
        out = {'Count': len(page)} if kw.get('Select') == 'COUNT' else {'Items': page, 'Count': len(page)}
        if start + self.page_size < len(self.items):
            out['LastEvaluatedKey'] = {'vehicleId_i': start + self.page_size}
        return out


class _Fleets:
    def __init__(self, fleets):
        self.fleets = {f['fleetId']: f for f in fleets}

    def get_item(self, Key):
        f = self.fleets.get(Key['fleetId'])
        return {'Item': dict(f)} if f else {}

    def scan(self, **kw):
        return {'Items': [dict(f) for f in self.fleets.values()]}


def _call(path, claims, srv=None):
    vehicles = _PagedVehicles(_rows(), PAGE)
    fleets = _Fleets([{'fleetId': 'FLEET-A', 'name': 'A'}, {'fleetId': 'FLEET-B', 'name': 'B'},
                      {'fleetId': 'FLEET-EMPTY', 'name': 'E'}])
    cache = MagicMock()
    cache.get_item.return_value = {}
    dyn = MagicMock()
    dyn.Table.side_effect = lambda name: {ENV['VEHICLES_TABLE_NAME']: vehicles,
                                           ENV['FLEETS_TABLE_NAME']: fleets,
                                           ENV['DASHBOARD_METRICS_CACHE_TABLE']: cache}.get(name, MagicMock())
    event = {
        'httpMethod': 'GET', 'path': path, 'body': None,
        'requestContext': {'authorizer': {'claims': claims}},
        'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
    }
    client = index._RedisClient(srv.host, srv.port, timeout=2) if srv else None
    with patch.dict(os.environ, ENV), patch.object(index, 'dynamodb', dyn), \
            patch.object(index, '_get_redis', return_value=client):
        resp = index.handler(event, {})
    return resp['statusCode'], json.loads(resp['body']), vehicles


ADMIN = {'email': 'a@example.com', 'cognito:groups': 'platform-admin'}
OPERATOR = {'email': 'o@example.com', 'cognito:groups': 'fleet-operator', 'custom:fleetIds': 'FLEET-A'}


class TestFleetDetailCounts(unittest.TestCase):
    def test_counts_cover_every_page(self):
        with FakeRedis(_hashes()) as srv:
            status, body, vehicles = _call('/api/v1/fleets/FLEET-A', ADMIN, srv)
        self.assertEqual(status, 200, body)
        fleet = body['fleet']
        self.assertEqual({k: fleet[k] for k in ('vehicleCount', 'connectedVehicles', 'activeVehicles')},
                         _expected(A_ROWS))
        self.assertEqual(vehicles.scan.call_count, -(-len(ROWS) // PAGE))
        # Connected state from ONE pipelined connection, not one per vehicle.
        self.assertEqual(srv.commands.get('HMGET'), len(A_ROWS))
        self.assertLessEqual(srv.connections, 2)

    def test_without_redis_connected_is_zero_and_the_rest_still_count(self):
        status, body, _ = _call('/api/v1/fleets/FLEET-A', ADMIN)
        self.assertEqual(status, 200, body)
        self.assertEqual(body['fleet']['vehicleCount'], len(A_ROWS))
        self.assertEqual(body['fleet']['connectedVehicles'], 0)
        self.assertEqual(body['fleet']['activeVehicles'], _expected(A_ROWS)['activeVehicles'])


class TestFleetsListCounts(unittest.TestCase):
    def test_admin_list_counts_every_fleet_from_one_full_scan(self):
        with FakeRedis(_hashes()) as srv:
            status, body, vehicles = _call('/api/v1/fleets', ADMIN, srv)
        self.assertEqual(status, 200, body)
        got = {f['fleetId']: {k: f.get(k) for k in ('vehicleCount', 'connectedVehicles', 'activeVehicles')}
               for f in body['fleets']}
        self.assertEqual(got['FLEET-A'], _expected(A_ROWS))
        self.assertEqual(got['FLEET-B'], _expected([r for r in ROWS if r['fleetId'] == 'FLEET-B']))
        self.assertEqual(got['FLEET-EMPTY'], fleet_vehicle_counts.EMPTY_COUNTS)
        # One paged pass over the table, not three passes per fleet.
        self.assertEqual(vehicles.scan.call_count, -(-len(ROWS) // PAGE))
        self.assertLessEqual(srv.connections, 2)

    def test_operator_list_count_covers_every_page(self):
        status, body, vehicles = _call('/api/v1/fleets', OPERATOR)
        self.assertEqual(status, 200, body)
        self.assertEqual([(f['fleetId'], f['vehicleCount']) for f in body['fleets']], [('FLEET-A', len(A_ROWS))])
        self.assertEqual(vehicles.scan.call_count, -(-len(ROWS) // PAGE))


class TestFixture(unittest.TestCase):
    def test_a_single_page_would_undercount(self):
        # Guards the tests above: page 1 alone holds fewer FLEET-A vehicles than the fleet has,
        # and the connected FLEET-A vehicles all sit past page 1.
        self.assertLess(sum(1 for r in ROWS[:PAGE] if r['fleetId'] == 'FLEET-A'), len(A_ROWS))
        self.assertTrue(all(int(v.split('-')[1]) >= PAGE for v in CONNECTED))
        self.assertGreater(_expected(A_ROWS)['activeVehicles'], 0)
        self.assertLess(_expected(A_ROWS)['activeVehicles'], len(A_ROWS))

    def test_the_connected_now_rows_are_what_the_rule_says(self):
        # Pins the fixture against the real rule, so the expectation isn't only the test's own.
        from connection_status import resolve_connection_status
        by_id = {r['vehicleId']: r for r in _rows()}
        self.assertEqual({v for v in ('V-18', 'V-33', 'V-21', 'V-24')
                          if resolve_connection_status(by_id[v]) == 'connected'}, ACTIVE_NOW)
        self.assertFalse(ACTIVE_NOW & RECENT_LC)


if __name__ == '__main__':
    unittest.main()
