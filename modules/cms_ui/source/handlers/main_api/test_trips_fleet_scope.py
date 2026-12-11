"""GET /api/v1/trips (no driverId): fleet scope and paging.

issues/2026-10-04-trips-list-no-fleet-scope

The route had no fleet scope: with no vehicle it scanned every fleet's trips, and
`?vehicleId=` skipped `_deny_vehicle_out_of_scope`. Now (ADP spec
2026-10-04-cms-adp-convergence-stage2, S6):
  - `?vehicleId=` / `?vehicle_id=`: a scoped caller must hold the vehicle's fleet;
  - no vehicle, scoped caller with one fleet: one `fleetId-startTime-index` query
    per request, its LastEvaluatedKey as the cursor (naming the caller's fleet);
  - no vehicle, scoped caller with several fleets, and unscoped callers over every
    fleet in the fleets table: a seek merge over the fleet index, cursor
    `{"t", "id"}` of the last trip returned;
  - scoped callers keep only trips whose vehicle row is in their fleets; no trips
    scan on any path.

The trips fake answers only the shapes DynamoDB would: `query` on either index
evaluates `<hash> = :x [AND startTime <= :y | < :y]`, honours ScanIndexForward and
Limit, and pages with that index's LastEvaluatedKey. A trip is in the fleet index
only if it carries `fleetId`. The fixture has a stale stamp (a FLEET-B vehicle's
trip still stamped FLEET-A), a stamped trip with no vehicle row, and an unstamped
trip.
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
import trips_list  # noqa: E402

INDEX_FILE = os.path.join(SCRIPT_DIR, 'index.py')

ENV = {
    'VEHICLES_TABLE_NAME': 'tfs-vehicles',
    'TRIPS_TABLE_NAME': 'tfs-trips',
    'FLEET_ENROLLMENT_TABLE_NAME': 'tfs-enrollment',
    'DRIVERS_TABLE_NAME': 'tfs-drivers',
    'SAFETY_EVENTS_TABLE_NAME': 'tfs-safety-events',
    'FLEETS_TABLE_NAME': 'tfs-fleets',
    'DASHBOARD_METRICS_CACHE_TABLE': 'tfs-cache',
    'SERVICE_HISTORY_TABLE_NAME': 'tfs-service-history',
    'USER_POOL_ID': 'us-east-1_EXAMPLE',
    'DEPLOYMENT_STAGE': 'test',
}

VEHICLES = [
    {'vehicleId': 'VEH-A-1', 'fleetId': 'FLEET-A'},
    {'vehicleId': 'VEH-A-2', 'fleetId': 'FLEET-A'},
    {'vehicleId': 'VEH-C-1', 'fleetId': 'FLEET-C'},
    {'vehicleId': 'VEH-B-1', 'fleetId': 'FLEET-B'},
    {'vehicleId': 'VEH-NOFLEET'},
    {'vehicleId': 'VEH-NOTRIPS', 'fleetId': 'FLEET-A'},
]


_FLEET_OF = {v['vehicleId']: v.get('fleetId') for v in VEHICLES}
_UNSET = object()


def _trip(vid, n, t, fleet=_UNSET):
    """A trip stamped with its vehicle's fleet (as the writers stamp it), or `fleet`.

    Each carries the heavy per-trip-detail attributes (`route`, `routeGeometry`): the
    fleet index projects ALL, so only the route's ProjectionExpression keeps them out
    of the list (S6 projection review W1).
    """
    row = {'tripId': f'{vid}-T{n:02d}', 'vehicleId': vid, 'startTime': t, 'totalDistance': 1,
           'route': [{'lat': 47.6, 'lng': -122.3, 't': t}], 'routeGeometry': 'LINESTRING(0 0, 1 1)'}
    stamp = _FLEET_OF.get(vid) if fleet is _UNSET else fleet
    if stamp:
        row['fleetId'] = stamp
    return row


HEAVY_ATTRIBUTES = ('route', 'routeGeometry')


# Several vehicles, unequal trip counts, and startTime ties: across vehicles (5000
# in A-1, A-2 and B-1; 3000 in A-1 and C-1) and within one vehicle (three A-2 trips
# at 4500), so a page boundary can fall inside a tie. In FLEET-A's partition: a
# stale stamp (VEH-B-1-T03, its vehicle now in FLEET-B, tied with A-1 at 7000) and
# VEH-GHOST, stamped FLEET-A with no vehicle row. VEH-NOFLEET's trip is unstamped.
TRIPS = (
    [_trip('VEH-A-1', i, t) for i, t in enumerate([9000, 7000, 5000, 4000, 3000, 2500, 1000])]
    + [_trip('VEH-A-2', i, t) for i, t in enumerate([8000, 5000, 4500, 1500, 100, 4500, 4500])]
    + [_trip('VEH-C-1', i, t) for i, t in enumerate([6000, 3000, 2000])]
    + [_trip('VEH-B-1', i, t) for i, t in enumerate([9500, 5000, 50])]
    + [_trip('VEH-B-1', 3, 7000, fleet='FLEET-A')]
    + [_trip('VEH-NOFLEET', 0, 8500)]
    + [_trip('VEH-GHOST', 0, 9900, fleet='FLEET-A')]
)
# Table (scan) order differs from time order, as DynamoDB's hash order does.
TRIPS = sorted(TRIPS, key=lambda r: r['tripId'][::-1])


def _newest_first(trips):
    return [t['tripId'] for t in sorted(trips, key=lambda r: (r['startTime'], r['tripId']), reverse=True)]


def _trips_of(*vids):
    return [t for t in TRIPS if t['vehicleId'] in vids]


FLEET_A_ORDER = _newest_first(_trips_of('VEH-A-1', 'VEH-A-2'))
FLEET_AC_ORDER = _newest_first(_trips_of('VEH-A-1', 'VEH-A-2', 'VEH-C-1'))
FLEET_B_ORDER = _newest_first([t for t in _trips_of('VEH-B-1') if t.get('fleetId') == 'FLEET-B'])
STALE_ID, GHOST_ID, UNSTAMPED_ID = 'VEH-B-1-T03', 'VEH-GHOST-T00', 'VEH-NOFLEET-T00'
# Unscoped callers merge every fleet's partition with no vehicle-row filter: every
# stamped trip, the stale and the ghost included, but not the unstamped one.
STAMPED_ORDER = _newest_first([t for t in TRIPS if 'fleetId' in t])
FLEETS = ['FLEET-A', 'FLEET-B', 'FLEET-C', 'FLEET-D']  # FLEET-D has no trips

_FLEET_CLAUSE = re.compile(r'fleetId = (:\w+)')
_KEY_CONDS = {
    'vehicleId-startTime-index': ('vehicleId', re.compile(r'^vehicleId = (:\w+)(?: AND startTime (<=|<) (:\w+))?$')),
    'fleetId-startTime-index': ('fleetId', re.compile(r'^fleetId = (:\w+)(?: AND startTime (<=|<) (:\w+))?$')),
}


class _Vehicles:
    """scan honouring `fleetId = :x` OR clauses, paged; get_item by vehicleId."""

    def __init__(self, page_size):
        self.page_size = page_size
        self.scan = MagicMock(side_effect=self._scan)
        self.get_item = MagicMock(side_effect=self._get_item)

    def _scan(self, **kw):
        start = (kw.get('ExclusiveStartKey') or {}).get('__i', 0)
        size = min(self.page_size, kw.get('Limit', self.page_size))
        page = [dict(v) for v in VEHICLES[start:start + size]]
        names = _FLEET_CLAUSE.findall(kw.get('FilterExpression', '') or '')
        if names:
            allowed = {kw['ExpressionAttributeValues'][n] for n in names}
            page = [v for v in page if v.get('fleetId') in allowed]
        out = {'Items': page}
        if start + size < len(VEHICLES):
            out['LastEvaluatedKey'] = {'__i': start + size}
        return out

    def _get_item(self, Key, **_):
        for v in VEHICLES:
            if v['vehicleId'] == Key['vehicleId']:
                return {'Item': dict(v)}
        return {}


class _Trips:
    def __init__(self, page_size, tie_order='desc', trips=None):
        # DynamoDB doesn't define the order of index items that share a sort key.
        # 'desc' returns tied trips by descending tripId (the order the merge
        # wants); 'asc' returns them the other way round.
        self.page_size, self.tie_order = page_size, tie_order
        self.data = TRIPS if trips is None else trips
        self.rows_returned = 0  # by query, across calls
        # No path may scan trips; a MagicMock so tests can assert it was not called.
        self.scan = MagicMock(side_effect=AssertionError('trips must never be scanned'))
        self.query = MagicMock(side_effect=self._query)

    def _query(self, **kw):
        if kw.get('IndexName') not in _KEY_CONDS:
            raise AssertionError('unexpected index: %r' % kw.get('IndexName'))
        hash_attr, key_cond = _KEY_CONDS[kw['IndexName']]
        m = key_cond.match(kw.get('KeyConditionExpression', ''))
        if not m:
            raise AssertionError('unexpected key condition: %r' % kw.get('KeyConditionExpression'))
        values = kw['ExpressionAttributeValues']
        if set(values) != {g for g in (m.group(1), m.group(3)) if g}:
            raise ValueError('ValidationException: unused or missing ExpressionAttributeValues')
        names = kw.get('ExpressionAttributeNames', {})
        for ref in names:
            if ref not in (kw.get('ProjectionExpression', '') + kw.get('KeyConditionExpression', '')):
                raise ValueError('ValidationException: unused ExpressionAttributeNames %s' % ref)
        if kw.get('Limit', 1) < 1:
            raise ValueError('ValidationException: Limit must be at least 1')
        vid = values[m.group(1)]
        rows = [t for t in self.data if t.get(hash_attr) == vid]
        if m.group(2):
            bound = values[m.group(3)]
            rows = [t for t in rows if (t['startTime'] <= bound if m.group(2) == '<=' else t['startTime'] < bound)]
        # GSI order: startTime (reversed when ScanIndexForward is False); ties in
        # the order `tie_order` chooses.
        rows.sort(key=lambda r: r['tripId'], reverse=self.tie_order == 'desc')
        rows.sort(key=lambda r: r['startTime'], reverse=not kw.get('ScanIndexForward', True))
        start = 0
        esk = kw.get('ExclusiveStartKey')
        if esk is not None:
            if set(esk) != {hash_attr, 'startTime', 'tripId'} or esk[hash_attr] != vid:
                raise ValueError('ValidationException: The provided starting key is invalid')
            ids = [r['tripId'] for r in rows]
            start = ids.index(esk['tripId']) + 1
        size = min(self.page_size, kw.get('Limit', self.page_size))
        page_rows = rows[start:start + size]
        projection = kw.get('ProjectionExpression')
        if kw['IndexName'] == 'fleetId-startTime-index' and not projection:
            # The fleet index projects ALL: without a projection a query returns
            # every attribute, route geometry included.
            raise AssertionError('fleet-index query without a ProjectionExpression')
        if projection:
            wanted = {names.get(a.strip(), a.strip()) for a in projection.split(',') if a.strip()}
            page = [{k: v for k, v in r.items() if k in wanted} for r in page_rows]
        else:
            page = [dict(r) for r in page_rows]
        self.rows_returned += len(page)
        out = {'Items': page, 'Count': len(page)}
        if start + size < len(rows):
            last = page_rows[-1]  # DynamoDB's LastEvaluatedKey carries the keys whatever is projected
            out['LastEvaluatedKey'] = {hash_attr: vid, 'startTime': last['startTime'], 'tripId': last['tripId']}
        return out


class _Fleets:
    """The fleets table: scan with `ProjectionExpression='fleetId'`, paged."""

    def __init__(self, page_size, fleets=None):
        self.page_size = page_size
        self.fleets = FLEETS if fleets is None else fleets
        self.scan = MagicMock(side_effect=self._scan)

    def _scan(self, **kw):
        if kw.get('ProjectionExpression') != 'fleetId' or 'FilterExpression' in kw:
            raise AssertionError('unexpected fleets scan: %r' % kw)
        start = (kw.get('ExclusiveStartKey') or {}).get('fleetId')
        i = self.fleets.index(start) + 1 if start else 0
        page = [{'fleetId': f} for f in self.fleets[i:i + self.page_size]]
        out = {'Items': page}
        if i + self.page_size < len(self.fleets):
            out['LastEvaluatedKey'] = {'fleetId': page[-1]['fleetId']}
        return out


class _Tables:
    def __init__(self, page_size=1000, tie_order='desc', trips=None, fleets=None):
        self.vehicles = _Vehicles(page_size)
        self.trips = _Trips(page_size, tie_order, trips)
        self.fleets = _Fleets(page_size, fleets)
        self.other = MagicMock(name='other')
        self.other.get_item.return_value = {}
        self.other.query.return_value = {'Items': []}
        self._by_name = {ENV['VEHICLES_TABLE_NAME']: self.vehicles, ENV['TRIPS_TABLE_NAME']: self.trips,
                         ENV['FLEETS_TABLE_NAME']: self.fleets}

    def dynamo(self):
        d = MagicMock()
        d.Table.side_effect = lambda name: self._by_name.get(name, self.other)
        return d

    def _calls(self, index_name):
        return [c.kwargs for c in self.trips.query.call_args_list if c.kwargs.get('IndexName') == index_name]

    def queried_vehicles(self):
        return sorted({kw['ExpressionAttributeValues'][':_tl_v'] for kw in self._calls('vehicleId-startTime-index')})

    def queried_fleets(self):
        return sorted({kw['ExpressionAttributeValues'][':_tl_f'] for kw in self._calls('fleetId-startTime-index')})

    def fleet_calls(self, fleet_id):
        return [kw for kw in self._calls('fleetId-startTime-index')
                if kw['ExpressionAttributeValues'][':_tl_f'] == fleet_id]


def _claims(groups, fleet_ids=None):
    c = {'email': 'user@example.com'}
    if groups:
        c['cognito:groups'] = groups
    if fleet_ids is not None:
        c['custom:fleetIds'] = fleet_ids
    return c


ADMIN = _claims('platform-admin')
VIEWER = _claims('fleet-viewer')
OPERATOR_A = _claims('fleet-operator', 'FLEET-A')
OPERATOR_AC = _claims('fleet-operator', 'FLEET-A,FLEET-C')
OPERATOR_C = _claims('fleet-operator', 'FLEET-C')
GUEST_A = _claims('fleet-guest', 'FLEET-A')
NO_FLEETS = _claims('fleet-operator')
SCOPED = (('operator A', OPERATOR_A), ('operator A,C', OPERATOR_AC), ('guest A', GUEST_A))


def _get(claims, qs=None, tables=None):
    tables = tables or _Tables()
    event = {
        'httpMethod': 'GET', 'path': '/api/v1/trips', 'body': None,
        'requestContext': {'authorizer': {'claims': claims}},
        'queryStringParameters': qs or {}, 'pathParameters': None, 'headers': {},
    }
    with patch.dict(os.environ, ENV), patch.object(index, 'dynamodb', tables.dynamo()), \
            patch.object(index, '_get_redis', return_value=None):
        resp = index.handler(event, {})
    return resp['statusCode'], json.loads(resp['body']), tables


def _walk(claims, limit, page_size=1000, qs=None, max_pages=100, full_pages=True, tie_order='desc'):
    """Follow lastKey to the end; return (trip ids in order, pages, tables of last call).

    `full_pages`: every page but the last holds exactly `limit` trips. True for the
    merged per-vehicle pages; a scan page can stop short (DynamoDB's 1 MB page),
    so the unscoped walk passes False.
    """
    ids, cursor, pages = [], None, 0
    while True:
        q = {'limit': str(limit), **(qs or {})}
        if cursor is not None:
            q['last_key'] = cursor
        status, body, t = _get(claims, q, _Tables(page_size, tie_order))
        assert status == 200, body
        pages += 1
        ids += [r['tripId'] for r in body['trips']]
        assert body['count'] == len(body['trips']) <= limit, body
        if body['hasMore']:
            if full_pages:
                assert body['count'] == limit, body
            assert isinstance(body['lastKey'], str)
            cursor = body['lastKey']
        else:
            assert body['lastKey'] is None, body
            return ids, pages, t
        assert pages < max_pages, 'pagination did not terminate'


class TestOneHandler(unittest.TestCase):
    def test_route_predicate_appears_once(self):
        src = open(INDEX_FILE, encoding='utf-8').read()
        self.assertEqual(src.count(
            "path == '/api/v1/trips' and method == 'GET' and 'driverId' not in query_params:"), 1)


def _start_of(trip_id):
    return next(t for t in TRIPS if t['tripId'] == trip_id)['startTime']


def _assert_index_order(case, ids, expected):
    """`ids` holds each of `expected` once, newest startTime first. Ties in any order:
    a one-fleet page keeps the index's own order, which DynamoDB leaves undefined
    for tied sort keys."""
    case.assertEqual(sorted(ids), sorted(expected))
    case.assertEqual(len(ids), len(set(ids)))
    starts = [_start_of(i) for i in ids]
    case.assertEqual(starts, sorted(starts, reverse=True))


class TestScopedFleetWide(unittest.TestCase):
    def test_scoped_callers_see_only_their_fleets_vehicle_rows_newest_first(self):
        # The stale stamp and the ghost sit in FLEET-A's partition; neither is a
        # FLEET-A vehicle row, so neither is shown (S6.3 Accept 4).
        for name, claims, expected in (('operator A', OPERATOR_A, FLEET_A_ORDER),
                                       ('guest A', GUEST_A, FLEET_A_ORDER),
                                       ('operator A,C', OPERATOR_AC, FLEET_AC_ORDER)):
            for page_size in (1000, 2, 1):
                for tie_order in ('desc', 'asc'):
                    with self.subTest(caller=name, page_size=page_size, tie_order=tie_order):
                        ids, _, _ = _walk(claims, 500, page_size, full_pages=False, tie_order=tie_order)
                        _assert_index_order(self, ids, expected)
                        if tie_order == 'desc' or claims is OPERATOR_AC:
                            self.assertEqual(ids, expected)
                        self.assertNotIn(STALE_ID, ids)
                        self.assertNotIn(GHOST_ID, ids)

    def test_a_stale_stamp_is_shown_to_neither_fleet(self):
        # VEH-B-1-T03 is stamped FLEET-A, its vehicle row says FLEET-B: FLEET-A's
        # operator must not see it (wrong fleet) and FLEET-B's index partition
        # does not hold it. It returns once the restamp moves it (S6.5/S6.6).
        operator_b = _claims('fleet-operator', 'FLEET-B')
        for name, claims in (('operator A', OPERATOR_A), ('operator B', operator_b)):
            with self.subTest(caller=name):
                status, body, _ = _get(claims, {'limit': '500'})
                self.assertEqual(status, 200, body)
                self.assertNotIn(STALE_ID, [r['tripId'] for r in body['trips']])
        status, body, _ = _get(operator_b, {'limit': '500'})
        self.assertEqual([r['tripId'] for r in body['trips']], FLEET_B_ORDER)
        # A caller holding the vehicle's own fleet may read it, wherever it is stamped.
        status, body, _ = _get(_claims('fleet-operator', 'FLEET-A,FLEET-B'), {'limit': '500'})
        self.assertEqual([r['tripId'] for r in body['trips']].count(STALE_ID), 1)

    def test_scoped_callers_never_scan_trips_and_query_only_their_fleets(self):
        for name, claims, fleets in (
            ('operator A', OPERATOR_A, ['FLEET-A']),
            ('operator A,C', OPERATOR_AC, ['FLEET-A', 'FLEET-C']),
            ('guest A', GUEST_A, ['FLEET-A']),
        ):
            with self.subTest(caller=name):
                status, _, t = _get(claims, {'limit': '3'})
                self.assertEqual(status, 200)
                t.trips.scan.assert_not_called()
                self.assertEqual(t.queried_fleets(), fleets)
                self.assertEqual(t.queried_vehicles(), [])
                t.fleets.scan.assert_not_called()

    def test_a_one_fleet_caller_makes_one_query_per_request_with_limit_and_the_index_cursor(self):
        # S6.3 Accept 2: one query, Limit = limit, cursor = its LastEvaluatedKey.
        status, body, t = _get(OPERATOR_A, {'limit': '4'})
        self.assertEqual(status, 200, body)
        calls = t.fleet_calls('FLEET-A')
        self.assertEqual(len(t.trips.query.call_args_list), 1)
        self.assertEqual((calls[0]['Limit'], calls[0]['ScanIndexForward']), (4, False))
        self.assertNotIn('ExclusiveStartKey', calls[0])
        self.assertTrue(body['hasMore'])
        cursor = json.loads(body['lastKey'])
        self.assertEqual(set(cursor), {'tripId', 'fleetId', 'startTime'})
        self.assertEqual(cursor['fleetId'], 'FLEET-A')
        status, body2, t = _get(OPERATOR_A, {'limit': '4', 'last_key': body['lastKey']})
        self.assertEqual(status, 200, body2)
        self.assertEqual(len(t.trips.query.call_args_list), 1)
        self.assertEqual(t.fleet_calls('FLEET-A')[0]['ExclusiveStartKey'], cursor)

    def test_default_page_is_the_newest_fifty(self):
        status, body, _ = _get(OPERATOR_AC)
        self.assertEqual(status, 200)
        self.assertEqual([r['tripId'] for r in body['trips']], FLEET_AC_ORDER[:50])

    def test_multi_fleet_cursor_walk_returns_each_trip_once_in_order(self):
        # S6.3 Accept 3: each fleet resumes after the last trip RETURNED. Small
        # limits make every page leave fetched-but-unreturned rows behind in some
        # fleet; a resume from the last row fetched would skip them.
        for tie_order in ('desc', 'asc'):
            for limit in (1, 2, 3, 5, 16):
                for page_size in (1000, 2, 1):
                    with self.subTest(tie_order=tie_order, limit=limit, page_size=page_size):
                        ids, pages, _ = _walk(OPERATOR_AC, limit, page_size, tie_order=tie_order)
                        self.assertEqual(ids, FLEET_AC_ORDER)
                        self.assertEqual(pages, max(1, -(-len(FLEET_AC_ORDER) // limit)))

    def test_one_fleet_cursor_walk_returns_each_trip_once(self):
        for tie_order in ('desc', 'asc'):
            for limit in (1, 2, 3, 5, 16):
                for page_size in (1000, 2, 1):
                    with self.subTest(tie_order=tie_order, limit=limit, page_size=page_size):
                        ids, _, _ = _walk(OPERATOR_A, limit, page_size, full_pages=False, tie_order=tie_order)
                        _assert_index_order(self, ids, FLEET_A_ORDER)

    def test_fixture_has_ties_within_one_vehicle_and_a_tied_stale_stamp(self):
        # Guards the walks above: three VEH-A-2 trips share a startTime, and the
        # stale stamp ties with a kept FLEET-A trip.
        a2 = [t['startTime'] for t in _trips_of('VEH-A-2')]
        self.assertGreaterEqual(max(a2.count(s) for s in a2), 3)
        self.assertIn(_start_of(STALE_ID), [t['startTime'] for t in _trips_of('VEH-A-1')])

    def test_operator_with_no_fleets_reads_no_trips(self):
        status, body, t = _get(NO_FLEETS)
        self.assertEqual(status, 200)
        self.assertEqual(body['trips'], [])
        self.assertFalse(body['hasMore'])
        t.trips.scan.assert_not_called()
        t.trips.query.assert_not_called()

    def test_a_seek_cursor_from_another_fleets_trip_does_not_widen_scope(self):
        # A seek cursor names only a position (startTime, tripId). Seeking from a
        # FLEET-B trip still returns only the caller's own older trips.
        cursor = json.dumps({'t': _start_of('VEH-B-1-T00'), 'id': 'VEH-B-1-T00'})
        status, body, t = _get(OPERATOR_AC, {'limit': '500', 'last_key': cursor})
        self.assertEqual(status, 200, body)
        self.assertEqual([r['tripId'] for r in body['trips']],
                         [i for i in FLEET_AC_ORDER if _start_of(i) <= 9500])
        self.assertEqual(t.queried_fleets(), ['FLEET-A', 'FLEET-C'])

    def test_a_one_fleet_cursor_naming_another_fleet_is_refused_before_any_read(self):
        # S6.3 Accept 2: else the caller could replay a cursor into a fleet they do
        # not hold (ExclusiveStartKey picks the partition).
        for fleet in ('FLEET-B', 'FLEET-C', '', None):
            cursor = {'tripId': 'VEH-B-1-T00', 'fleetId': fleet, 'startTime': 9500}
            with self.subTest(fleet=fleet):
                status, body, t = _get(OPERATOR_A, {'last_key': json.dumps(cursor)})
                self.assertEqual(status, 400, body)
                t.trips.query.assert_not_called()
                t.vehicles.scan.assert_not_called()

    def test_cursors_of_another_page_kind_are_refused(self):
        lek_a = {'tripId': 'VEH-A-1-T00', 'fleetId': 'FLEET-A', 'startTime': 9000}
        for name, claims, cursor in (
            ('one fleet', OPERATOR_A, {'tripId': 'VEH-B-1-T00'}),                 # old scan cursor
            ('one fleet', OPERATOR_A, {'t': 9500, 'id': 'VEH-B-1-T00'}),          # seek cursor
            ('one fleet', OPERATOR_A, {**lek_a, 'vehicleId': 'VEH-A-1'}),         # extra key
            ('one fleet', OPERATOR_A, {'vehicleId': 'VEH-A-1', 'startTime': 9000, 'tripId': 'VEH-A-1-T00'}),
            ('several', OPERATOR_AC, lek_a),                                      # fleet LEK
            ('several', OPERATOR_AC, {'tripId': 'VEH-B-1-T00'}),
            ('several', OPERATOR_AC, {'t': 9500, 'id': 'VEH-B-1-T00', 'fleetId': 'FLEET-B'}),
        ):
            with self.subTest(caller=name, cursor=cursor):
                status, _, t = _get(claims, {'last_key': json.dumps(cursor)})
                self.assertEqual(status, 400)
                t.trips.scan.assert_not_called()
                t.trips.query.assert_not_called()

    def test_malformed_cursor_or_limit_is_a_400_before_any_read(self):
        seek = (
            {'last_key': 'not json'}, {'last_key': '[1, 2]'}, {'last_key': '{}'},
            {'last_key': json.dumps({'t': '9000', 'id': 'x'})},
            {'last_key': json.dumps({'t': True, 'id': 'x'})},
            {'last_key': json.dumps({'t': -1, 'id': 'x'})},
            {'last_key': json.dumps({'t': 1.5, 'id': 'x'})},
            {'last_key': json.dumps({'t': 10 ** 16, 'id': 'x'})},
            {'last_key': json.dumps({'t': 10 ** 40, 'id': 'x'})},
            {'last_key': json.dumps({'t': 9000, 'id': ''})},
            {'last_key': json.dumps({'t': 9000, 'id': 7})},
            {'limit': 'abc'}, {'limit': '1.5'},
        )
        lek = {'tripId': 'VEH-A-1-T00', 'fleetId': 'FLEET-A', 'startTime': 9000}
        fleet = (
            {'last_key': 'not json'}, {'last_key': '{}'},
            *({'last_key': json.dumps({**lek, 'startTime': v})} for v in ('9000', True, -1, 1.5, 10 ** 16)),
            *({'last_key': json.dumps({**lek, 'tripId': v})} for v in ('', 7, 'x' * 513)),
            {'last_key': json.dumps({'tripId': 'x', 'fleetId': 'FLEET-A'})},
            {'limit': 'abc'},
        )
        for claims, cases in ((OPERATOR_AC, seek), (OPERATOR_A, fleet), (ADMIN, seek)):
            for qs in cases:
                with self.subTest(claims=claims, qs=qs):
                    status, body, t = _get(claims, qs)
                    self.assertEqual(status, 400, body)
                    t.trips.scan.assert_not_called()
                    t.trips.query.assert_not_called()
                    t.vehicles.scan.assert_not_called()
                    t.fleets.scan.assert_not_called()

    def test_limit_is_clamped(self):
        for claims in (OPERATOR_AC, ADMIN):
            for raw in ('0', '-5'):
                with self.subTest(claims=claims, limit=raw):
                    status, body, _ = _get(claims, {'limit': raw})
                    self.assertEqual((status, body['count']), (200, 1))
        # One fleet: Limit 1 reads one row, which may be filtered out (FLEET-A's
        # newest row is the ghost), so the page is short; the cursor moves on.
        for raw in ('0', '-5'):
            with self.subTest(claims='one fleet', limit=raw):
                status, body, t = _get(OPERATOR_A, {'limit': raw})
                self.assertEqual((status, body['count'], body['hasMore']), (200, 0, True))
                self.assertEqual([c.kwargs['Limit'] for c in t.trips.query.call_args_list], [1])

    def test_limit_is_capped_at_500(self):
        # The cap is the only per-request bound. On the merge each fleet's FIRST
        # query asks for at most (500 + 1) + 1 rows, +1 more behind a cursor; every
        # fixture fleet needs one call. The one-fleet query asks for exactly 500.
        for claims, fleets in ((OPERATOR_AC, 2), (ADMIN, 4)):
            for qs in ({'limit': '10000'}, {'limit': '10000', 'last_key': json.dumps({'t': 9999, 'id': 'x'})}):
                with self.subTest(claims=claims, qs=qs):
                    status, _, t = _get(claims, qs)
                    self.assertEqual(status, 200)
                    limits = [c.kwargs['Limit'] for c in t.trips.query.call_args_list]
                    self.assertEqual(len(limits), fleets)
                    self.assertLessEqual(max(limits), 503)
        status, _, t = _get(OPERATOR_A, {'limit': '10000'})
        self.assertEqual((status, [c.kwargs['Limit'] for c in t.trips.query.call_args_list]), (200, [500]))


class TestVehicleParameter(unittest.TestCase):
    def test_scoped_caller_naming_a_vehicle_outside_their_fleets_is_denied_before_the_read(self):
        for param in ('vehicleId', 'vehicle_id'):
            for name, claims in SCOPED:
                for vid in ('VEH-B-1', 'VEH-NOFLEET', 'VEH-GHOST', 'VEH-DOES-NOT-EXIST'):
                    if name == 'operator A,C' and vid == 'VEH-C-1':
                        continue
                    with self.subTest(param=param, caller=name, vehicle=vid):
                        status, body, t = _get(claims, {param: vid})
                        self.assertEqual(status, 403, body)
                        t.trips.scan.assert_not_called()
                        t.trips.query.assert_not_called()
        status, _, t = _get(OPERATOR_A, {'vehicleId': 'VEH-C-1'})
        self.assertEqual(status, 403)
        t.trips.query.assert_not_called()

    def test_scoped_caller_reads_their_own_vehicle_newest_first(self):
        for param in ('vehicleId', 'vehicle_id'):
            with self.subTest(param=param):
                status, body, t = _get(OPERATOR_AC, {param: 'VEH-C-1'})
                self.assertEqual(status, 200, body)
                self.assertEqual([r['tripId'] for r in body['trips']], _newest_first(_trips_of('VEH-C-1')))
                self.assertEqual(t.queried_vehicles(), ['VEH-C-1'])
                t.trips.scan.assert_not_called()

    def test_vehicle_cursor_walk_is_exact(self):
        for vid in ('VEH-A-1', 'VEH-A-2'):
            for tie_order in ('desc', 'asc'):
                for limit in (1, 2, 4):
                    with self.subTest(vehicle=vid, tie_order=tie_order, limit=limit):
                        ids, _, _ = _walk(OPERATOR_A, limit, page_size=1, qs={'vehicleId': vid},
                                          tie_order=tie_order)
                        self.assertEqual(ids, _newest_first(_trips_of(vid)))

    def test_unscoped_caller_pages_a_named_vehicle_with_the_vehicle_cursor(self):
        for claims in (ADMIN, VIEWER):
            for param in ('vehicleId', 'vehicle_id'):
                with self.subTest(claims=claims['cognito:groups'], param=param):
                    ids, pages, _ = _walk(claims, 1, page_size=1, qs={param: 'VEH-B-1'})
                    self.assertEqual(ids, _newest_first(_trips_of('VEH-B-1')))
                    self.assertEqual(pages, len(_trips_of('VEH-B-1')))

    def test_vehicle_cursor_from_another_vehicle_stays_on_the_named_vehicle(self):
        cursor = json.dumps({'t': 9500, 'id': 'VEH-B-1-T00'})
        status, body, t = _get(OPERATOR_A, {'vehicleId': 'VEH-A-1', 'last_key': cursor})
        self.assertEqual(status, 200, body)
        self.assertEqual({r['vehicleId'] for r in body['trips']}, {'VEH-A-1'})
        self.assertEqual(t.queried_vehicles(), ['VEH-A-1'])

    def test_unscoped_callers_may_name_any_vehicle(self):
        for claims in (ADMIN, VIEWER):
            for vid in ('VEH-B-1', 'VEH-NOFLEET', 'VEH-GHOST'):
                with self.subTest(claims=claims['cognito:groups'], vehicle=vid):
                    status, body, t = _get(claims, {'vehicleId': vid})
                    self.assertEqual(status, 200, body)
                    self.assertEqual([r['tripId'] for r in body['trips']], _newest_first(_trips_of(vid)))
                    t.vehicles.get_item.assert_not_called()


class TestReadBound(unittest.TestCase):
    """Each vehicle is read only as far as the page needs, not to its end."""

    MANY = [_trip('VEH-A-1', i, 100_000 - i) for i in range(300)]
    LONG_TIE = [_trip('VEH-A-1', i, 5000) for i in range(64)] + [_trip('VEH-A-1', 99, 10)]

    def test_one_query_per_vehicle_or_fleet_reading_about_a_page(self):
        cursor = json.dumps({'t': 100_000 - 10, 'id': 'VEH-A-1-T10'})
        for claims, qs, queries in (
            (OPERATOR_A, {'vehicleId': 'VEH-A-1', 'limit': '1'}, 1),
            (OPERATOR_A, {'vehicleId': 'VEH-A-1', 'limit': '50'}, 1),
            (OPERATOR_A, {'vehicleId': 'VEH-A-1', 'limit': '5', 'last_key': cursor}, 1),
            (OPERATOR_A, {'limit': '50'}, 1),            # one fleet: one query
            (OPERATOR_AC, {'limit': '50'}, 2),           # FLEET-A, FLEET-C
            (OPERATOR_AC, {'limit': '5', 'last_key': cursor}, 2),
            (ADMIN, {'limit': '50'}, 4),                 # every fleet in the fleets table
        ):
            with self.subTest(claims=claims, qs=qs):
                t = _Tables(trips=self.MANY)
                status, body, _ = _get(claims, qs, t)
                self.assertEqual(status, 200, body)
                self.assertEqual(t.trips.query.call_count, queries)
                self.assertLessEqual(t.trips.rows_returned, int(qs['limit']) + 3)

    # FLEET-A's partition: 200 stale stamps (a FLEET-B vehicle's trips), newer than
    # the one real FLEET-A trip at the bottom.
    STALE_RUN = [_trip('VEH-B-1', i, 100_000 - i, fleet='FLEET-A') for i in range(200)] + [_trip('VEH-A-1', 0, 10)]

    def test_filtered_rows_are_read_past_so_the_merge_page_still_fills(self):
        t = _Tables(trips=self.STALE_RUN)
        status, body, _ = _get(OPERATOR_AC, {'limit': '5'}, t)
        self.assertEqual(status, 200, body)
        self.assertEqual([r['tripId'] for r in body['trips']], ['VEH-A-1-T00'])
        self.assertFalse(body['hasMore'])
        self.assertLessEqual(len(t.fleet_calls('FLEET-A')), trips_list.MAX_FLEET_PARTITION_CALLS)

    def test_a_filtered_row_older_than_the_page_still_ends_the_read(self):
        # Six kept FLEET-A trips fill the page (limit 5 + 1); the next row is a
        # stale stamp, older. It must end the read like any older row, not be
        # skipped as filtered while the read runs on toward the budget.
        kept = [_trip('VEH-A-1', i, 200_000 - i) for i in range(6)]
        stale = [_trip('VEH-B-1', i, 100_000 - i, fleet='FLEET-A') for i in range(2000)]
        t = _Tables(page_size=50, trips=kept + stale)
        status, body, _ = _get(OPERATOR_AC, {'limit': '5'}, t)
        self.assertEqual(status, 200, body)
        self.assertEqual([r['tripId'] for r in body['trips']], [r['tripId'] for r in kept[:5]])
        self.assertTrue(body['hasMore'])
        self.assertEqual(len(t.fleet_calls('FLEET-A')), 1)

    def test_a_partition_past_the_read_budget_is_a_503_not_a_short_page(self):
        # 2,000 stale stamps: more than 32 growing queries can read past.
        stale = [_trip('VEH-B-1', i, 100_000 - i, fleet='FLEET-A') for i in range(2000)]
        many = stale + [_trip('VEH-A-1', 0, 10)]
        t = _Tables(page_size=50, trips=many)
        status, body, _ = _get(OPERATOR_AC, {'limit': '5'}, t)
        self.assertEqual(status, 503, body)
        self.assertEqual(body['reason'], 'read_budget')
        self.assertEqual(len(t.fleet_calls('FLEET-A')), trips_list.MAX_FLEET_PARTITION_CALLS)
        # The one-fleet path reads one page and moves on: a short page, no 503.
        t = _Tables(page_size=50, trips=many)
        status, body, _ = _get(OPERATOR_A, {'limit': '5'}, t)
        self.assertEqual((status, body['trips'], body['hasMore']), (200, [], True))
        self.assertEqual(t.trips.query.call_count, 1)
        # Unscoped callers are not filtered, so the same partition fills at once.
        t = _Tables(page_size=50, trips=many)
        status, body, _ = _get(ADMIN, {'limit': '5'}, t)
        self.assertEqual((status, len(body['trips'])), (200, 5))

    def test_a_long_tie_is_read_in_growing_steps_and_paged_exactly(self):
        for tie_order in ('desc', 'asc'):
            with self.subTest(tie_order=tie_order):
                t = _Tables(tie_order=tie_order, trips=self.LONG_TIE)
                status, body, _ = _get(OPERATOR_A, {'vehicleId': 'VEH-A-1', 'limit': '5'}, t)
                self.assertEqual(status, 200, body)
                self.assertLessEqual(t.trips.query.call_count, 8)
                ids, cursor = [r['tripId'] for r in body['trips']], body['lastKey']
                while cursor:
                    t = _Tables(tie_order=tie_order, trips=self.LONG_TIE)
                    _, body, _ = _get(OPERATOR_A, {'vehicleId': 'VEH-A-1', 'limit': '5', 'last_key': cursor}, t)
                    self.assertLessEqual(t.trips.query.call_count, 8)
                    ids += [r['tripId'] for r in body['trips']]
                    cursor = body['lastKey']
                self.assertEqual(ids, _newest_first(self.LONG_TIE))


class TestUnscopedFleetWide(unittest.TestCase):
    def test_unscoped_callers_walk_every_stamped_trip_once_newest_first(self):
        # One merged list over every fleet in the fleets table (S6.3 Accept 3),
        # without the vehicle-row filter: the stale stamp and the ghost are listed.
        for claims in (ADMIN, VIEWER):
            for tie_order in ('desc', 'asc'):
                for limit, page_size in ((5, 1000), (3, 2), (50, 1000), (1, 1)):
                    with self.subTest(claims=claims['cognito:groups'], tie_order=tie_order,
                                      limit=limit, page_size=page_size):
                        ids, pages, _ = _walk(claims, limit, page_size, tie_order=tie_order)
                        self.assertEqual(ids, STAMPED_ORDER)
                        self.assertEqual(pages, max(1, -(-len(STAMPED_ORDER) // limit)))

    def test_each_unscoped_request_queries_each_fleet_and_never_scans_trips(self):
        for fleet_page in (1000, 1):
            with self.subTest(fleet_page=fleet_page):
                t = _Tables()
                t.fleets.page_size = fleet_page
                status, body, _ = _get(ADMIN, {'limit': '4'}, t)
                self.assertEqual(status, 200, body)
                t.trips.scan.assert_not_called()
                self.assertEqual(t.queried_fleets(), FLEETS)
                self.assertEqual([len(t.fleet_calls(f)) for f in FLEETS], [1, 1, 1, 1])
                self.assertEqual(t.queried_vehicles(), [])
                self.assertEqual(json.loads(body['lastKey']),
                                 {'t': _start_of(STAMPED_ORDER[3]), 'id': STAMPED_ORDER[3]})

    def test_an_unstamped_trip_is_only_on_its_vehicle_page(self):
        # Accepted in decisions.md (S6 started): a trip with no fleetId stamp is
        # not in the fleet index, so it leaves the fleet-wide list; its vehicle's
        # page still has it.
        ids, _, _ = _walk(ADMIN, 50)
        self.assertNotIn(UNSTAMPED_ID, ids)
        status, body, _ = _get(ADMIN, {'vehicleId': 'VEH-NOFLEET'})
        self.assertEqual([r['tripId'] for r in body['trips']], [UNSTAMPED_ID])

    def test_unscoped_cursor_of_the_wrong_kind_is_refused(self):
        for cursor in ({'tripId': 'x'}, {'tripId': 'x', 'vehicleId': 'y'}, {'tripId': 5},
                       {'tripId': 'VEH-A-1-T00', 'fleetId': 'FLEET-A', 'startTime': 9000}):
            with self.subTest(cursor=cursor):
                status, _, t = _get(ADMIN, {'last_key': json.dumps(cursor)})
                self.assertEqual(status, 400)
                t.trips.scan.assert_not_called()
                t.trips.query.assert_not_called()


class TestFleetWideListOmitsRouteGeometry(unittest.TestCase):
    """The fleet index projects ALL, so the route's ProjectionExpression is the only
    thing keeping each trip's route geometry out of the list (~140 KB per 25 trips on
    the vehicle page; a 500-trip page could near Lambda's 6 MB response cap). S6
    projection review W1."""

    CASES = (('operator A (one fleet)', OPERATOR_A, None), ('operator A,C (merge)', OPERATOR_AC, None),
             ('platform-admin (merge)', ADMIN, None), ('fleet-viewer (merge)', VIEWER, None),
             ('platform-admin, one vehicle', ADMIN, 'VEH-A-1'))

    def test_list_items_carry_no_route_geometry_and_keep_the_listed_fields(self):
        for label, claims, vehicle in self.CASES:
            with self.subTest(caller=label):
                qs = {'limit': '50', **({'vehicleId': vehicle} if vehicle else {})}
                status, body, t = _get(claims, qs)
                self.assertEqual(status, 200, body)
                self.assertTrue(body['trips'], body)
                for item in body['trips']:
                    for heavy in HEAVY_ATTRIBUTES:
                        self.assertNotIn(heavy, item, (label, item['tripId']))
                    # The projection still lets the listed fields through.
                    self.assertEqual(item['totalDistance'], 1, item)
                    self.assertIn('vehicleId', item)
                fleet_calls = t._calls('fleetId-startTime-index')
                self.assertEqual(bool(fleet_calls), vehicle is None, label)
                for kw in fleet_calls:
                    self.assertNotIn('route', kw['ProjectionExpression'].replace(' ', '').split(','))

    def test_fixture_trips_carry_the_heavy_attributes(self):
        # Anti-vacuity: the absence above means the projection removed them.
        self.assertTrue(all(all(h in t for h in HEAVY_ATTRIBUTES) for t in TRIPS))


if __name__ == '__main__':
    unittest.main()
