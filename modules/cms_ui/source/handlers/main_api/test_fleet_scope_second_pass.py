"""Fleet scope, second pass: vehicle list, vehicle create, and the fleet-wide alert routes.

issues/2026-10-01-fleet-scope-second-pass

Routes:
  GET   /api/v1/vehicles                         (multi-fleet caller saw every fleet)
  POST  /api/v1/vehicles                         (could create into any fleet, or none)
  GET   /api/v1/safety-alerts                    (fleet-wide list, unscoped)
  GET   /api/v1/maintenance-alerts               (fleet-wide list and total, unscoped)
  GET   /api/v1/maintenance-alerts/stats         (counts across all fleets)
  PATCH /api/v1/maintenance-alerts/{alertId}     (any alert's status)
  GET   /api/v1/safety-events                    (fleet-wide: unscoped with no params;
                                                  ?vehicleId= skipped the per-vehicle
                                                  guard; ?driverId= allowed a missing driver)

The vehicles table fake evaluates the `fleetId = :x` clauses of a FilterExpression,
so the list tests assert which vehicles come back rather than how the expression
is spelled. Alert rows carry no fleetId; their fleet is their vehicle's.
"""

from __future__ import annotations

import json
import os
import re
import sys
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

INDEX_FILE = os.path.join(SCRIPT_DIR, 'index.py')

ENV = {
    'VEHICLES_TABLE_NAME': 'fs2-vehicles',
    'SAFETY_EVENTS_TABLE_NAME': 'fs2-safety-events',
    'MAINTENANCE_ALERTS_TABLE_NAME': 'fs2-maintenance-alerts',
    'MODEL_MANIFEST_TABLE_NAME': 'fs2-model-manifest',
    'FLEET_ENROLLMENT_TABLE_NAME': 'fs2-enrollment',
    'VEHICLE_CERTIFICATES_TABLE_NAME': 'fs2-certificates',
    'FLEETS_TABLE_NAME': 'fs2-fleets',
    'DRIVERS_TABLE_NAME': 'fs2-drivers',
    'SERVICE_HISTORY_TABLE_NAME': 'fs2-service-history',
    'DASHBOARD_METRICS_CACHE_TABLE': 'fs2-cache',
    'USER_POOL_ID': 'us-east-1_EXAMPLE',
    'DEPLOYMENT_STAGE': 'test',
}

# VEH-MRDN-0099 sits in FLEET-C but does not match the old `VEH-<code>-` prefix
# filter (`VEH-C-`), like every real staging vehicle, so a scoped path that still
# applies that filter returns nothing for it.
VEHICLES = [
    {'vehicleId': 'VEH-A-1', 'vin': 'VINA0000000000001', 'fleetId': 'FLEET-A'},
    {'vehicleId': 'VEH-MRDN-0099', 'vin': 'VINC0000000000001', 'fleetId': 'FLEET-C'},
    {'vehicleId': 'VEH-B-1', 'vin': 'VINB0000000000001', 'fleetId': 'FLEET-B'},
    {'vehicleId': 'VEH-NOFLEET', 'vin': 'VINN0000000000001'},
]
SAFETY = [
    # fleetId: the stamp SafetyProcessor writes from the vehicle row (cs2 FG7), which
    # the scoped /safety-events read keys on. The safety-alerts paths ignore it.
    {'eventId': 'E-A', 'vehicleId': 'VEH-A-1', 'fleetId': 'FLEET-A', 'timestamp': 2_000_000_000_000},
    {'eventId': 'E-MRDN', 'vehicleId': 'VEH-MRDN-0099', 'fleetId': 'FLEET-C', 'timestamp': 2_000_000_000_003},
    {'eventId': 'E-B', 'vehicleId': 'VEH-B-1', 'fleetId': 'FLEET-B', 'timestamp': 2_000_000_000_001},
    {'eventId': 'E-NOVEH', 'timestamp': 2_000_000_000_002},
    # Older than any time window the safety-alerts list accepts.
    {'eventId': 'E-A-OLD', 'vehicleId': 'VEH-A-1', 'fleetId': 'FLEET-A', 'timestamp': 10},
]
RECENT_SAFETY = {e['eventId'] for e in SAFETY if e['timestamp'] > 1_000_000_000}
MAINT = [
    {'alertId': 'M-A', 'vehicleId': 'VEH-A-1', 'severity': 'HIGH', 'status': 'OPEN', 'timestamp': 1_000},
    {'alertId': 'M-A-OLD', 'vehicleId': 'VEH-A-1', 'severity': 'LOW', 'status': 'CLOSED', 'timestamp': 10},
    {'alertId': 'M-C', 'vehicleId': 'VEH-MRDN-0099', 'severity': 'LOW', 'status': 'OPEN', 'timestamp': 1_000},
    {'alertId': 'M-B', 'vehicleId': 'VEH-B-1', 'severity': 'LOW', 'status': 'OPEN', 'timestamp': 1_001},
    {'alertId': 'M-NOVEH', 'severity': 'LOW', 'status': 'OPEN', 'timestamp': 1_002},
    # Its vehicle is gone (DELETE does not cascade to every alert path).
    {'alertId': 'M-GHOST', 'vehicleId': 'VEH-GHOST', 'severity': 'LOW', 'status': 'OPEN', 'timestamp': 1_003},
]

DRIVERS = [
    {'driverId': 'DRV-A', 'fleetId': 'FLEET-A'},
    {'driverId': 'DRV-B', 'fleetId': 'FLEET-B'},
    {'driverId': 'DRV-NOFLEET'},
]

_FLEET_CLAUSE = re.compile(r'fleetId = (:\w+)')
_BETWEEN = re.compile(r'(#\w+) BETWEEN (:\w+) AND (:\w+)')
_AT_LEAST = re.compile(r'(#\w+) >= (:\w+)')
_BEGINS = re.compile(r'begins_with\((\w+), (:\w+)\)')


class _FakeTable:
    """scan/get_item over a fixed item list, paged like DynamoDB.

    scan honours the `fleetId = :x` clauses of a FilterExpression (OR'ed), plus
    `#n BETWEEN :a AND :b`, `#n >= :a` and `begins_with(a, :p)`; other clauses
    are ignored. Each call reads `min(page_size, Limit)` items (`page_size` stands
    in for DynamoDB's 1 MB page) and returns a LastEvaluatedKey until the list is
    used up, so a caller that reads only the first page sees only part of the data,
    and a caller that passes a small `Limit` makes many calls. Select=COUNT returns
    a count per page, as DynamoDB does.
    """

    def __init__(self, items, key, page_size=1000):
        self.items, self.key, self.page_size = items, key, page_size
        self.scan = MagicMock(side_effect=self._scan)
        self.get_item = MagicMock(side_effect=self._get_item)
        self.update_item = MagicMock(return_value={})
        self.put_item = MagicMock(return_value={})
        self.query = MagicMock(side_effect=self._query)

    def _scan(self, **kw):
        start = (kw.get('ExclusiveStartKey') or {}).get('__i', 0)
        size = min(self.page_size, kw.get('Limit', self.page_size))
        page = [dict(i) for i in self.items[start:start + size]]
        expr = kw.get('FilterExpression', '') or ''
        values = kw.get('ExpressionAttributeValues', {})
        names = kw.get('ExpressionAttributeNames', {})
        fleet_names = _FLEET_CLAUSE.findall(expr)
        if fleet_names:
            allowed = {values[n] for n in fleet_names}
            page = [r for r in page if r.get('fleetId') in allowed]
        for attr, lo, hi in _BETWEEN.findall(expr):
            page = [r for r in page if values[lo] <= r.get(names[attr], float('-inf')) <= values[hi]]
        for attr, lo in _AT_LEAST.findall(expr):
            page = [r for r in page if r.get(names[attr], float('-inf')) >= values[lo]]
        for attr, prefix in _BEGINS.findall(expr):
            page = [r for r in page if str(r.get(attr, '')).startswith(values[prefix])]
        out = {'Count': len(page)} if kw.get('Select') == 'COUNT' else {'Items': page}
        if start + size < len(self.items):
            out['LastEvaluatedKey'] = {'__i': start + size}
        return out

    def _query(self, **kw):
        # Index reads of the alert lists (issues/2026-10-05-fleet-alert-routes-scan)
        # name their partition `#pk = :pk`; the scoped safety-alerts path uses `:v`.
        if ':pk' in kw.get('ExpressionAttributeValues', {}):
            return self._query_pk(**kw)
        # Only the vehicleId-timestamp-index shape the scoped safety-alerts path
        # uses: `vehicleId = :v AND #ts >= :t`, newest first when
        # ScanIndexForward is False, at most `Limit` rows. Anything else (the
        # driverId-index count query on /safety-events) returns no rows.
        # Pages like DynamoDB: at most min(page_size, Limit) rows per call, with a
        # LastEvaluatedKey while rows remain. `#ts` must be named in
        # ExpressionAttributeNames, as DynamoDB requires.
        values = kw.get('ExpressionAttributeValues', {})
        # The scoped /safety-events read (cs2 FG7): `fleetId = :f` on
        # fleetId-timestamp-index, newest first, paged like the shape below. Only
        # rows stamped with fleetId are in that sparse index.
        if kw.get('IndexName') == 'fleetId-timestamp-index':
            if kw.get('KeyConditionExpression') != 'fleetId = :f' or ':f' not in values:
                raise AssertionError('unexpected fleet query: %r' % kw)
            rows = [dict(i) for i in self.items if i.get('fleetId') == values[':f']]
            rows.sort(key=lambda r: (r.get('timestamp', 0), r.get('eventId', '')),
                      reverse=not kw.get('ScanIndexForward', True))
            if kw.get('Limit', 1) < 1:
                raise ValueError('ValidationException: Limit must be at least 1')
            start = 0
            if kw.get('ExclusiveStartKey'):
                sk = kw['ExclusiveStartKey']
                start = next(n + 1 for n, r in enumerate(rows) if r.get('eventId') == sk['eventId'])
            size = min(self.page_size, kw.get('Limit', self.page_size))
            out = {'Items': rows[start:start + size]}
            if start + size < len(rows):
                last = rows[start + size - 1]
                out['LastEvaluatedKey'] = {'fleetId': values[':f'], 'timestamp': last['timestamp'],
                                           'eventId': last['eventId']}
            return out
        if kw.get('IndexName') != 'vehicleId-timestamp-index' or ':v' not in values:
            return {'Items': [], 'Count': 0}
        if '#ts >= :t' in kw.get('KeyConditionExpression', ''):
            attr, threshold = kw['ExpressionAttributeNames']['#ts'], values[':t']
        else:
            attr, threshold = 'timestamp', float('-inf')
        rows = [dict(i) for i in self.items
                if i.get('vehicleId') == values[':v'] and i.get(attr, float('-inf')) >= threshold]
        rows.sort(key=lambda r: r['timestamp'], reverse=not kw.get('ScanIndexForward', True))
        start = (kw.get('ExclusiveStartKey') or {}).get('__q', 0)
        if kw.get('Limit', 1) < 1:
            raise ValueError('ValidationException: Limit must be at least 1')  # as DynamoDB
        size = min(self.page_size, kw.get('Limit', self.page_size))
        out = {'Items': rows[start:start + size]}
        if start + size < len(rows):
            out['LastEvaluatedKey'] = {'__q': start + size}
        return out

    #: Partition attribute of each index the alert lists read.
    _INDEX_PK = {'vehicleId-timestamp-index': 'vehicleId', 'severity-timestamp-index': 'severity'}
    _PK_COND = re.compile(r'^#pk = :pk(?: AND #ts BETWEEN :lo AND :hi)?$')
    _FILTER_CLAUSE = re.compile(r'^(#f\d+) = (:f\d+)$')
    #: Order of index items tied on timestamp. DynamoDB doesn't define it; 'asc'
    #: (ascending alertId) is the opposite of the order the readers merge in.
    tie_order = 'asc'

    def _query_pk(self, **kw):
        """`#pk = :pk [AND #ts BETWEEN :lo AND :hi]` on either alert index, as DynamoDB
        does it: sparse index (rows lacking the partition attribute or a numeric
        timestamp are absent), Limit applied BEFORE FilterExpression, Select=COUNT,
        LastEvaluatedKey paging, every name and value must be used."""
        index = kw.get('IndexName')
        if index not in self._INDEX_PK:
            raise AssertionError('unexpected index: %r' % index)
        cond = kw.get('KeyConditionExpression', '')
        if not self._PK_COND.match(cond):
            raise AssertionError('unexpected key condition: %r' % cond)
        names, values = kw.get('ExpressionAttributeNames', {}), kw['ExpressionAttributeValues']
        if names.get('#pk') != self._INDEX_PK[index]:
            raise ValueError('ValidationException: Query condition missed key schema element')
        if '#ts' in names and names['#ts'] != 'timestamp':
            raise ValueError('ValidationException: Query condition missed key schema element')
        filt = kw.get('FilterExpression', '')
        clauses = [self._FILTER_CLAUSE.match(c) for c in filt.split(' AND ')] if filt else []
        if any(m is None for m in clauses):
            raise AssertionError('unexpected filter: %r' % filt)
        used = cond + ' ' + filt + ' ' + kw.get('ProjectionExpression', '')
        for ref in list(names) + list(values):
            if ref not in used:
                raise ValueError('ValidationException: unused expression attribute %s' % ref)
        if kw.get('Select') == 'COUNT' and 'ProjectionExpression' in kw:
            raise ValueError('ValidationException: Select=COUNT with ProjectionExpression')
        if kw.get('Limit', 1) < 1:
            raise ValueError('ValidationException: Limit must be at least 1')
        pk_attr = self._INDEX_PK[index]
        rows = [dict(i) for i in self.items
                if i.get(pk_attr) == values[':pk']
                and isinstance(i.get('timestamp'), (int, float)) and not isinstance(i.get('timestamp'), bool)]
        if ':lo' in values:
            rows = [r for r in rows if values[':lo'] <= r['timestamp'] <= values[':hi']]
        rows.sort(key=lambda r: r['alertId'], reverse=self.tie_order == 'desc')
        rows.sort(key=lambda r: r['timestamp'], reverse=not kw.get('ScanIndexForward', True))
        start = (kw.get('ExclusiveStartKey') or {}).get('__q', 0)
        size = min(self.page_size, kw.get('Limit', self.page_size))
        page = rows[start:start + size]
        for m in clauses:
            attr, val = names[m.group(1)], values[m.group(2)]
            page = [r for r in page if r.get(attr) == val]
        out = {'Count': len(page)} if kw.get('Select') == 'COUNT' else {'Items': page, 'Count': len(page)}
        if start + size < len(rows):
            out['LastEvaluatedKey'] = {'__q': start + size}
        return out

    def _get_item(self, Key, **_):
        for i in self.items:
            if i.get(self.key) == Key[self.key]:
                return {'Item': dict(i)}
        return {}


class _Tables:
    def __init__(self, page_size=1000):
        self.vehicles = _FakeTable(VEHICLES, 'vehicleId', page_size)
        self.safety = _FakeTable(SAFETY, 'eventId', page_size)
        self.maint = _FakeTable(MAINT, 'alertId', page_size)
        self.drivers = _FakeTable(DRIVERS, 'driverId', page_size)
        self.manifest = MagicMock(name='manifest')
        self.manifest.scan.return_value = {'Items': []}
        self.other = MagicMock(name='other')
        self.other.get_item.return_value = {}
        self._by_name = {
            ENV['VEHICLES_TABLE_NAME']: self.vehicles,
            ENV['SAFETY_EVENTS_TABLE_NAME']: self.safety,
            ENV['MAINTENANCE_ALERTS_TABLE_NAME']: self.maint,
            ENV['MODEL_MANIFEST_TABLE_NAME']: self.manifest,
            ENV['DRIVERS_TABLE_NAME']: self.drivers,
        }

    def dynamo(self):
        d = MagicMock()
        d.Table.side_effect = lambda name: self._by_name.get(name, self.other)
        return d


def _claims(groups, fleet_ids=None):
    c = {'email': 'user@example.com', 'custom:tenantId': 'test-tenant'}
    if groups:
        c['cognito:groups'] = groups
    if fleet_ids is not None:
        c['custom:fleetIds'] = fleet_ids
    return c


ADMIN = _claims('platform-admin')
VIEWER = _claims('fleet-viewer')
OPERATOR_A = _claims('fleet-operator', 'FLEET-A')
OPERATOR_AC = _claims('fleet-operator', 'FLEET-A,FLEET-C')
NO_FLEETS = _claims('fleet-operator')


def _call(method, path, claims, body=None, qs=None, tables=None):
    tables = tables or _Tables()
    event = {
        'httpMethod': method, 'path': path,
        'body': json.dumps(body) if body is not None else None,
        'requestContext': {'authorizer': {'claims': claims}},
        'queryStringParameters': qs or {}, 'pathParameters': None, 'headers': {},
    }
    with patch.dict(os.environ, ENV), patch.object(index, 'dynamodb', tables.dynamo()), \
            patch.object(index, '_get_redis', return_value=None):
        resp = index.handler(event, {})
    return resp['statusCode'], json.loads(resp['body']), tables


class TestOneHandlerPerRoute(unittest.TestCase):
    def test_each_route_predicate_appears_once(self):
        src = open(INDEX_FILE, encoding='utf-8').read()
        for pattern in (
            "(path == '/api/v1/vehicles' or path == '//api/v1/vehicles') and method == 'GET'",
            "path == '/api/v1/vehicles' and method == 'POST'",
            "(path == '/api/v1/safety-alerts' or path == '//api/v1/safety-alerts') and method == 'GET'",
            "(path == '/api/v1/maintenance-alerts' or path == '//api/v1/maintenance-alerts') and method == 'GET'",
            "path.startswith('/api/v1/maintenance-alerts/') and method == 'PATCH'",
            "path == '/api/v1/maintenance-alerts/stats' and method == 'GET'",
            "path == '/api/v1/safety-events' and method == 'GET':",
            "path == '/api/v1/safety-events' and method == 'GET' and 'driverId' in query_params:",
        ):
            self.assertEqual(src.count(pattern), 1, pattern)


class TestVehicleList(unittest.TestCase):
    def _get(self, claims, qs=None, page_size=1000):
        status, body, _ = _call('GET', '/api/v1/vehicles', claims, qs=qs, tables=_Tables(page_size))
        self.assertEqual(status, 200, body)
        return {v['vehicleId'] for v in body['vehicles']}, body['total']

    def test_multi_fleet_operator_sees_only_their_fleets(self):
        for page_size in (1000, 1):
            with self.subTest(page_size=page_size):
                self.assertEqual(self._get(OPERATOR_AC, page_size=page_size), ({'VEH-A-1', 'VEH-MRDN-0099'}, 2))

    def test_multi_fleet_operator_all_means_their_fleets(self):
        self.assertEqual(self._get(OPERATOR_AC, {'fleetId': 'all'}), ({'VEH-A-1', 'VEH-MRDN-0099'}, 2))

    def test_multi_fleet_operator_can_narrow_to_one_held_fleet(self):
        self.assertEqual(self._get(OPERATOR_AC, {'fleetId': 'FLEET-C'}), ({'VEH-MRDN-0099'}, 1))

    def test_operator_naming_another_fleet_is_denied(self):
        status, _, _ = _call('GET', '/api/v1/vehicles', OPERATOR_AC, qs={'fleetId': 'FLEET-B'})
        self.assertEqual(status, 403)

    def test_single_fleet_operator_unchanged(self):
        self.assertEqual(self._get(OPERATOR_A), ({'VEH-A-1'}, 1))

    def test_admin_and_viewer_see_every_vehicle(self):
        everything = ({v['vehicleId'] for v in VEHICLES}, len(VEHICLES))
        self.assertEqual(self._get(ADMIN), everything)
        self.assertEqual(self._get(VIEWER), everything)


class TestVehicleCreate(unittest.TestCase):
    # A valid VIN (no I/O/Q): POST /vehicles now validates it before the model-manifest lookup these tests
    # use as proof the fleet guard passed (spec 2026-10-28-vehicleid-equals-vin D1).
    BODY = {'producer': 'meridian', 'modelManifestName': 'CMS-Fleet-Default', 'vin': 'MRDX0000000000001'}

    def _post(self, claims, **fields):
        return _call('POST', '/api/v1/vehicles', claims, {'entry': {**self.BODY, **fields}})

    def _assert_refused_before_any_lookup(self, status, t):
        self.assertEqual(status, 403)
        t.manifest.scan.assert_not_called()
        t.vehicles.put_item.assert_not_called()

    def test_operator_cannot_create_in_other_fleet(self):
        status, body, t = self._post(OPERATOR_A, fleetId='FLEET-B')
        self._assert_refused_before_any_lookup(status, t)
        self.assertIn('target fleet', body['error'])

    def test_operator_cannot_create_fleetless_vehicle(self):
        for fields in ({}, {'fleetId': ''}, {'fleetId': None}, {'fleetId': ['FLEET-A']}):
            with self.subTest(fields=fields):
                status, _, t = self._post(OPERATOR_A, **fields)
                self._assert_refused_before_any_lookup(status, t)

    def test_operator_creating_in_own_fleet_passes_the_guard(self):
        # Passing the guard is shown by reaching the model-manifest lookup.
        status, _, t = self._post(OPERATOR_A, fleetId='FLEET-A')
        self.assertNotEqual(status, 403)
        t.manifest.scan.assert_called()

    def test_admin_may_create_in_any_fleet(self):
        status, _, t = self._post(ADMIN, fleetId='FLEET-Z')
        self.assertNotEqual(status, 403)
        t.manifest.scan.assert_called()

    def test_sold_to_is_still_rejected_first(self):
        status, _, _ = self._post(OPERATOR_A, fleetId='FLEET-B', sold_to='CUST-00000001')
        self.assertEqual(status, 400)


class TestSafetyAlertList(unittest.TestCase):
    """Scoped callers are served from per-vehicle index queries, never a scan
    (issues/2026-10-01-safety-alerts-operator-scan); unscoped callers keep the
    table scan."""

    def _get(self, claims, qs=None, tables=None):
        status, body, t = _call('GET', '/api/v1/safety-alerts', claims, qs=qs, tables=tables)
        self.assertEqual(status, 200, body)
        return body, t

    def _ids(self, claims, qs=None):
        body, _ = self._get(claims, qs)
        return {a['eventId'] for a in body['alerts']}

    def test_operator_sees_only_their_vehicles_events(self):
        self.assertEqual(self._ids(OPERATOR_A), {'E-A'})
        self.assertEqual(self._ids(OPERATOR_A, {'fleetId': 'all'}), {'E-A'})
        self.assertEqual(self._ids(OPERATOR_AC), {'E-A', 'E-MRDN'})

    def test_operator_never_scans_the_table(self):
        _, t = self._get(OPERATOR_AC)
        t.safety.scan.assert_not_called()
        queried = sorted(c.kwargs['ExpressionAttributeValues'][':v'] for c in t.safety.query.call_args_list)
        self.assertEqual(queried, ['VEH-A-1', 'VEH-MRDN-0099'])
        self.assertTrue(all(c.kwargs['IndexName'] == 'vehicleId-timestamp-index'
                            for c in t.safety.query.call_args_list))

    def test_operator_can_narrow_to_one_held_fleet(self):
        self.assertEqual(self._ids(OPERATOR_AC, {'fleetId': 'FLEET-C'}), {'E-MRDN'})

    def test_operator_with_no_fleets_sees_nothing_and_reads_nothing(self):
        body, t = self._get(NO_FLEETS)
        self.assertEqual(body['alerts'], [])
        t.safety.scan.assert_not_called()
        t.safety.query.assert_not_called()

    def test_operator_naming_another_fleet_is_denied_before_the_read(self):
        status, _, t = _call('GET', '/api/v1/safety-alerts', OPERATOR_A, qs={'fleetId': 'FLEET-B'})
        self.assertEqual(status, 403)
        t.safety.scan.assert_not_called()
        t.safety.query.assert_not_called()

    def test_operator_time_window_still_applies(self):
        # E-A-OLD is VEH-A-1's but outside the 7d window.
        self.assertNotIn('E-A-OLD', self._ids(OPERATOR_A))

    def _paged_tables(self):
        # Five events on each of the operator's two vehicles, interleaved in
        # time, plus another fleet's newer events that must never appear.
        tables = _Tables()
        tables.safety.items = (
            [{'eventId': f'A{i}', 'vehicleId': 'VEH-A-1', 'timestamp': 2_000_000_000_000 + 2 * i} for i in range(5)]
            + [{'eventId': f'M{i}', 'vehicleId': 'VEH-MRDN-0099', 'timestamp': 2_000_000_000_001 + 2 * i} for i in range(5)]
            + [{'eventId': f'B{i}', 'vehicleId': 'VEH-B-1', 'timestamp': 2_000_100_000_000 + i} for i in range(5)])
        return tables

    def test_pages_merge_both_vehicles_newest_first(self):
        tables = self._paged_tables()
        body, t = self._get(OPERATOR_AC, {'limit': '3', 'page': '2'}, tables)
        # Newest first across both vehicles: M4 A4 M3 | A3 M2 A2 | ...
        self.assertEqual([a['eventId'] for a in body['alerts']], ['A3', 'M2', 'A2'])
        self.assertTrue(body['hasNextPage'])
        # Each vehicle is asked for exactly this page plus one, newest first.
        for c in t.safety.query.call_args_list:
            self.assertEqual((c.kwargs['Limit'], c.kwargs['ScanIndexForward']), (7, False))

    def test_last_page_has_no_next(self):
        body, _ = self._get(OPERATOR_AC, {'limit': '5', 'page': '1'}, self._paged_tables())
        self.assertEqual(([a['eventId'] for a in body['alerts']], body['hasNextPage']),
                         (['M4', 'A4', 'M3', 'A3', 'M2'], True))
        body, _ = self._get(OPERATOR_AC, {'limit': '5', 'page': '2'}, self._paged_tables())
        self.assertEqual(([a['eventId'] for a in body['alerts']], body['hasNextPage']),
                         (['A2', 'M1', 'A1', 'M0', 'A0'], False))

    def test_each_vehicle_returns_its_newest_events(self):
        # More events per vehicle than the per-vehicle Limit (4 for limit=3,
        # page 1), so oldest-first queries would build the wrong page.
        tables = _Tables()
        tables.safety.items = (
            [{'eventId': f'A{i}', 'vehicleId': 'VEH-A-1', 'timestamp': 2_000_000_000_000 + 2 * i} for i in range(10)]
            + [{'eventId': f'M{i}', 'vehicleId': 'VEH-MRDN-0099', 'timestamp': 2_000_000_000_001 + 2 * i} for i in range(10)])
        body, _ = self._get(OPERATOR_AC, {'limit': '3', 'page': '1'}, tables)
        self.assertEqual([a['eventId'] for a in body['alerts']], ['M9', 'A9', 'M8'])

    def test_next_page_known_for_a_single_vehicle(self):
        # One vehicle with limit + 1 events: only the extra row read per
        # vehicle shows there is a next page.
        tables = _Tables()
        tables.safety.items = [
            {'eventId': f'A{i}', 'vehicleId': 'VEH-A-1', 'timestamp': 2_000_000_000_000 + i} for i in range(6)]
        body, _ = self._get(OPERATOR_A, {'limit': '5', 'page': '1'}, tables)
        self.assertEqual((len(body['alerts']), body['hasNextPage']), (5, True))

    def test_deep_pages_are_exact(self):
        # Review cycle 1 W1: a per-vehicle cap returned the wrong rows past it.
        # One vehicle with 1,005 events, query pages of 300 rows.
        tables = _Tables(page_size=300)
        tables.safety.items = [
            {'eventId': f'A{i}', 'vehicleId': 'VEH-A-1', 'timestamp': 2_000_000_000_000 + i} for i in range(1005)]
        body, _ = self._get(OPERATOR_A, {'limit': '100', 'page': '10'}, tables)
        self.assertEqual((len(body['alerts']), body['hasNextPage']), (100, True))
        self.assertEqual(body['alerts'][0]['eventId'], 'A104')
        body, _ = self._get(OPERATOR_A, {'limit': '100', 'page': '11'}, tables)
        self.assertEqual(([a['eventId'] for a in body['alerts']], body['hasNextPage']),
                         (['A4', 'A3', 'A2', 'A1', 'A0'], False))

    def test_deep_pages_are_exact_across_vehicles(self):
        tables = _Tables(page_size=300)
        tables.safety.items = (
            [{'eventId': f'A{i}', 'vehicleId': 'VEH-A-1', 'timestamp': 2_000_000_000_000 + 2 * i} for i in range(1100)]
            + [{'eventId': f'M{i}', 'vehicleId': 'VEH-MRDN-0099', 'timestamp': 2_000_000_000_001 + 2 * i} for i in range(50)])
        # Newest first: A1099 ... A50 (1,050 rows), then M and A interleave.
        body, _ = self._get(OPERATOR_AC, {'limit': '50', 'page': '21'}, tables)
        self.assertEqual([a['eventId'] for a in body['alerts']], [f'A{i}' for i in range(99, 49, -1)])
        body, _ = self._get(OPERATOR_AC, {'limit': '50', 'page': '22'}, tables)
        self.assertEqual(body['alerts'][0]['eventId'], 'M49')

    def test_reads_stop_at_what_the_page_needs(self):
        # 1,000 events on the vehicle, pages of 10: page 1 of 5 needs 6 rows,
        # one query call.
        tables = _Tables(page_size=10)
        tables.safety.items = [
            {'eventId': f'A{i}', 'vehicleId': 'VEH-A-1', 'timestamp': 2_000_000_000_000 + i} for i in range(1000)]
        _, t = self._get(OPERATOR_A, {'limit': '5', 'page': '1'}, tables)
        self.assertEqual(t.safety.query.call_count, 1)
        self.assertEqual(t.safety.query.call_args.kwargs['Limit'], 6)
        # Pages of 4: the follow-up call asks only for the 2 rows still needed.
        tables = _Tables(page_size=4)
        tables.safety.items = [
            {'eventId': f'A{i}', 'vehicleId': 'VEH-A-1', 'timestamp': 2_000_000_000_000 + i} for i in range(1000)]
        _, t = self._get(OPERATOR_A, {'limit': '5', 'page': '1'}, tables)
        self.assertEqual([c.kwargs['Limit'] for c in t.safety.query.call_args_list], [6, 2])

    def test_non_positive_limit_reads_as_one(self):
        for limit in ('0', '-5'):
            with self.subTest(limit=limit):
                body, _ = self._get(OPERATOR_AC, {'limit': limit}, self._paged_tables())
                self.assertEqual(([a['eventId'] for a in body['alerts']], body['hasNextPage']), (['M4'], True))

    def test_huge_page_keeps_each_call_in_range(self):
        # A page past _SAFETY_ALERTS_MAX_PAGE is a 400 before any read, so no call
        # can carry a huge Limit; the largest accepted page stays in range.
        status, body, t = _call('GET', '/api/v1/safety-alerts', OPERATOR_A,
                                qs={'limit': '100', 'page': str(10 ** 9)})
        self.assertEqual(status, 400)
        self.assertIn('page', body['error'])
        t.safety.query.assert_not_called()
        _, t = self._get(OPERATOR_A, {'limit': '100', 'page': '1000'})
        self.assertTrue(all(1 <= c.kwargs['Limit'] <= 1000 for c in t.safety.query.call_args_list))

    def test_non_positive_page_is_400(self):
        # Was: page 0 / -3 read as page 1. Since the params hardening
        # (issues/2026-10-18-safety-alerts-time-range-and-severity) a page below 1
        # is a 400 that names `page`, before any read.
        for page in ('0', '-3'):
            with self.subTest(page=page):
                status, body, t = _call('GET', '/api/v1/safety-alerts', OPERATOR_A, qs={'page': page})
                self.assertEqual(status, 400)
                self.assertIn('page', body['error'])
                t.safety.query.assert_not_called()

    def test_admin_and_viewer_unchanged(self):
        self.assertEqual(self._ids(ADMIN), RECENT_SAFETY)
        self.assertEqual(self._ids(VIEWER), RECENT_SAFETY)
        _, t = self._get(ADMIN)
        t.safety.query.assert_not_called()


class TestMaintenanceAlertList(unittest.TestCase):
    def _get(self, claims, qs=None, page_size=1000):
        status, body, _ = _call('GET', '/api/v1/maintenance-alerts', claims, qs=qs, tables=_Tables(page_size))
        self.assertEqual(status, 200, body)
        return {a['alertId'] for a in body['alerts']}, body['total']

    def test_operator_sees_only_their_vehicles_alerts_and_total(self):
        own = ({'M-A', 'M-A-OLD'}, 2)
        self.assertEqual(self._get(OPERATOR_A), own)
        self.assertEqual(self._get(OPERATOR_A, {'fleetId': 'all'}), own)

    def test_operator_reads_every_page(self):
        self.assertEqual(self._get(OPERATOR_A, page_size=1), ({'M-A', 'M-A-OLD'}, 2))

    def test_operator_time_range_still_applies(self):
        # 13-digit bounds are milliseconds, the stored unit (10 digits or fewer are
        # seconds; issues/2026-10-05-fleet-alert-routes-scan). These fixtures'
        # timestamps are small millisecond values.
        self.assertEqual(self._get(OPERATOR_A, {'startTime': '0000000000100', 'endTime': '0000000002000'}),
                         ({'M-A'}, 1))

    def test_operator_can_narrow_to_one_held_fleet(self):
        self.assertEqual(self._get(OPERATOR_AC, {'fleetId': 'FLEET-C'}), ({'M-C'}, 1))

    def test_operator_with_no_fleets_sees_nothing_and_reads_nothing(self):
        status, body, t = _call('GET', '/api/v1/maintenance-alerts', NO_FLEETS)
        self.assertEqual((status, body['alerts'], body['total']), (200, [], 0))
        t.maint.scan.assert_not_called()
        t.maint.query.assert_not_called()

    def test_operator_naming_another_fleet_is_denied_before_the_read(self):
        status, _, t = _call('GET', '/api/v1/maintenance-alerts', OPERATOR_A, qs={'fleetId': 'FLEET-B'})
        self.assertEqual(status, 403)
        t.maint.scan.assert_not_called()

    def test_operator_paging(self):
        tables = _Tables(page_size=1)
        tables.maint.items = MAINT + [
            {'alertId': f'M-A{i}', 'vehicleId': 'VEH-A-1', 'status': 'OPEN', 'timestamp': 2_000 + i}
            for i in range(2)]
        status, body, _ = _call('GET', '/api/v1/maintenance-alerts', OPERATOR_A,
                                qs={'limit': '2', 'page': '2'}, tables=tables)
        self.assertEqual(status, 200)
        self.assertEqual((body['total'], body['totalPages'], len(body['alerts'])), (4, 2, 2))
        self.assertFalse(body['hasNextPage'])
        self.assertTrue(all(a['vehicleId'] == 'VEH-A-1' for a in body['alerts']))

    def test_admin_and_viewer_unchanged(self):
        everything = ({a['alertId'] for a in MAINT}, len(MAINT))
        self.assertEqual(self._get(ADMIN), everything)
        self.assertEqual(self._get(VIEWER), everything)


class TestMaintenanceAlertStats(unittest.TestCase):
    def _total(self, claims, page_size=1000):
        status, body, _ = _call('GET', '/api/v1/maintenance-alerts/stats', claims, tables=_Tables(page_size))
        self.assertEqual(status, 200, body)
        return body['total'], body['critical']

    def test_operator_counts_only_their_vehicles(self):
        self.assertEqual(self._total(OPERATOR_A), (2, 1))
        self.assertEqual(self._total(OPERATOR_A, page_size=1), (2, 1))

    def test_operator_with_no_fleets_counts_nothing(self):
        self.assertEqual(self._total(NO_FLEETS), (0, 0))

    def test_admin_and_viewer_unchanged(self):
        self.assertEqual(self._total(ADMIN), (len(MAINT), 1))
        self.assertEqual(self._total(VIEWER), (len(MAINT), 1))


class TestFleetWideSafetyEvents(unittest.TestCase):
    PATH = '/api/v1/safety-events'

    def _ids(self, claims, qs=None, page_size=1000):
        status, body, _ = _call('GET', self.PATH, claims, qs=qs, tables=_Tables(page_size))
        self.assertEqual(status, 200, body)
        return {e['eventId'] for e in body['events']}

    def test_operator_with_no_params_sees_only_their_vehicles_events(self):
        self.assertEqual(self._ids(OPERATOR_A), {'E-A', 'E-A-OLD'})
        self.assertEqual(self._ids(OPERATOR_AC, page_size=1), {'E-A', 'E-A-OLD', 'E-MRDN'})

    def test_operator_limit_is_honoured(self):
        status, body, _ = _call('GET', self.PATH, OPERATOR_A, qs={'limit': '1'})
        self.assertEqual(status, 200)
        self.assertEqual(len(body['events']), 1)
        self.assertEqual(body['events'][0]['vehicleId'], 'VEH-A-1')

    def test_scoped_scan_stops_once_limit_is_found(self):
        # The scoped read is a fleetId-timestamp-index query per caller fleet (cs2
        # FG7), not a scan. With one row per page, the first query finds
        # `limit=1` and the read must stop there.
        status, body, t = _call('GET', self.PATH, OPERATOR_A, qs={'limit': '1'}, tables=_Tables(page_size=1))
        self.assertEqual((status, len(body['events'])), (200, 1))
        t.safety.scan.assert_not_called()
        self.assertEqual(t.safety.query.call_count, 1)

    def test_scoped_scan_uses_full_pages(self):
        # 5,000 events, two of them the caller's, pages of 500 for 1 MB. The fleet
        # query reads only the caller's fleet, so the 4,998 other rows cost nothing:
        # one call, no scan, no other fleet queried.
        tables = _Tables(page_size=500)
        tables.safety.items = (
            [{'eventId': 'E-A-FIRST', 'vehicleId': 'VEH-A-1', 'fleetId': 'FLEET-A', 'timestamp': 2}]
            + [{'eventId': f'E-B{i}', 'vehicleId': 'VEH-B-1', 'fleetId': 'FLEET-B', 'timestamp': 3 + i}
               for i in range(4998)]
            + [{'eventId': 'E-A-LAST', 'vehicleId': 'VEH-A-1', 'fleetId': 'FLEET-A', 'timestamp': 1}])
        status, body, t = _call('GET', self.PATH, OPERATOR_A, qs={'limit': '20'}, tables=tables)
        self.assertEqual(status, 200)
        self.assertEqual({e['eventId'] for e in body['events']}, {'E-A-FIRST', 'E-A-LAST'})
        t.safety.scan.assert_not_called()
        self.assertLessEqual(t.safety.query.call_count, 2)
        self.assertEqual({c.kwargs['ExpressionAttributeValues'][':f'] for c in t.safety.query.call_args_list},
                         {'FLEET-A'})

    def test_operator_with_no_fleets_sees_nothing_and_reads_nothing(self):
        status, body, t = _call('GET', self.PATH, NO_FLEETS)
        self.assertEqual((status, body['events']), (200, []))
        t.safety.scan.assert_not_called()

    def test_operator_vehicle_param_is_fleet_checked(self):
        for vehicle_id in ('VEH-B-1', 'VEH-NOFLEET', 'VEH-DOES-NOT-EXIST'):
            with self.subTest(vehicle_id=vehicle_id):
                status, _, t = _call('GET', self.PATH, OPERATOR_A, qs={'vehicleId': vehicle_id})
                self.assertEqual(status, 403)
                t.safety.query.assert_not_called()
        status, _, t = _call('GET', self.PATH, OPERATOR_A, qs={'vehicleId': 'VEH-A-1'})
        self.assertEqual(status, 200)
        t.safety.query.assert_called_once()

    def test_operator_driver_param_must_prove_the_fleet(self):
        for driver_id in ('DRV-B', 'DRV-NOFLEET', 'DRV-DOES-NOT-EXIST'):
            with self.subTest(driver_id=driver_id):
                status, _, t = _call('GET', self.PATH, OPERATOR_A, qs={'driverId': driver_id})
                self.assertEqual(status, 403)
                t.safety.query.assert_not_called()
        status, _, t = _call('GET', self.PATH, OPERATOR_A, qs={'driverId': 'DRV-A'})
        self.assertEqual(status, 200)
        t.safety.query.assert_called()

    def test_admin_and_viewer_unchanged(self):
        everything = {e['eventId'] for e in SAFETY}
        self.assertEqual(self._ids(ADMIN), everything)
        self.assertEqual(self._ids(VIEWER), everything)
        status, _, _ = _call('GET', self.PATH, ADMIN, qs={'driverId': 'DRV-DOES-NOT-EXIST'})
        self.assertEqual(status, 200)


class TestMaintenanceAlertPatch(unittest.TestCase):
    def _patch(self, alert_id, claims):
        return _call('PATCH', f'/api/v1/maintenance-alerts/{alert_id}', claims, {'status': 'SCHEDULED'})

    def test_operator_updates_own_vehicles_alert(self):
        status, _, t = self._patch('M-A', OPERATOR_A)
        self.assertEqual(status, 200)
        t.maint.update_item.assert_called_once()

    def test_operator_refused(self):
        # Other fleet's alert, unknown alert, alert with no vehicleId, alert whose
        # vehicle no longer exists.
        for alert_id in ('M-B', 'M-DOES-NOT-EXIST', 'M-NOVEH', 'M-GHOST'):
            with self.subTest(alert_id=alert_id):
                status, _, t = self._patch(alert_id, OPERATOR_A)
                self.assertEqual(status, 403)
                t.maint.update_item.assert_not_called()

    def test_admin_updates_any_alert(self):
        status, _, t = self._patch('M-B', ADMIN)
        self.assertEqual(status, 200)
        t.maint.update_item.assert_called_once()

    def test_viewer_still_read_only(self):
        status, body, t = self._patch('M-A', VIEWER)
        self.assertEqual(status, 403)
        self.assertEqual(body['error'], 'Read-only access')
        t.maint.update_item.assert_not_called()


if __name__ == '__main__':
    unittest.main()
