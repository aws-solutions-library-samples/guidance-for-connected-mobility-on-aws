"""GET /api/v1/trips/count: fleet scope via precomputed cache.

issues/2026-10-05-trips-count-unscoped

The route now reads the refresher's precomputed per-scope figures; it never
scans or queries the trips table.

Scenarios preserved:
  - admin / fleet-viewer read only the `all` item
  - fleet-operator reads only their fleet(s)' items (get_item key asserted)
  - two-fleet operator sums both items
  - fleet-guest is scoped like an operator
  - caller with no fleets → 0 without touching the cache
  - NO trips-table scan/query (trips fake raises on any access)
  - non-numeric totalTrips in cache item → 503 unexpected_shape

"Every page of a vehicle is counted" becomes a compute test (scan_all with
page_size=1 distributes every trip into its fleet).
"Mock-shaped response fails instead of looping" becomes a cache-shape test.
"""

from __future__ import annotations

import json
import os
import time
import unittest
from unittest.mock import MagicMock, patch

import test_trips_fleet_scope as tfs
import dashboard_aggregates

index = tfs.index

FLEET_A_COUNT  = len(tfs._trips_of('VEH-A-1', 'VEH-A-2'))
FLEET_C_COUNT  = len(tfs._trips_of('VEH-C-1'))
FLEET_AC_COUNT = len(tfs._trips_of('VEH-A-1', 'VEH-A-2', 'VEH-C-1'))
TABLE_COUNT    = len(tfs.TRIPS)

_GEN = 'g-tc-001'
_TS  = time.time()
_ALL = dashboard_aggregates.ALL_SCOPE


def _ci(scope, total_trips):
    """Minimal valid cache item for scope (W1: includes totalFleets/fleetPerformance/fleetName)."""
    row = {
        'generationId': _GEN, 'scope': scope,
        'totalTrips': total_trips, 'totalMiles': 0.0,
        'maintenanceAlerts': 0, 'totalVehicles': 0, 'activeVehicles': 0,
        'safety30d':    {s: 0 for s in dashboard_aggregates.SEVERITIES},
        'safetyCounts': {r: 0 for r in dashboard_aggregates.SAFETY_RANGES},
    }
    if scope == dashboard_aggregates.ALL_SCOPE:
        row['totalFleets'] = 0
        row['fleetPerformance'] = {}
    else:
        row['fleetName'] = scope
    return row


_BASE = {
    dashboard_aggregates.MANIFEST_KEY: {
        'generationId': _GEN, 'refreshedAt': _TS,
        'scopes': [_ALL, 'FLEET-A', 'FLEET-C'], 'notComputed': [],
    },
    dashboard_aggregates.item_key(_GEN, _ALL):     _ci(_ALL,      TABLE_COUNT),
    dashboard_aggregates.item_key(_GEN, 'FLEET-A'): _ci('FLEET-A', FLEET_A_COUNT),
    dashboard_aggregates.item_key(_GEN, 'FLEET-C'): _ci('FLEET-C', FLEET_C_COUNT),
}


class _Tables:
    """Cache table serves _BASE items; trips table raises on any access."""

    def __init__(self, cache=None):
        self._cache = dict(_BASE) if cache is None else cache
        self.cache_keys = []

        def _get(Key, **_):
            self.cache_keys.append(Key['metricKey'])
            return {'Item': self._cache.get(Key['metricKey'])}

        self._cache_tbl = MagicMock()
        self._cache_tbl.get_item.side_effect = _get
        self._trips_tbl = MagicMock()
        self._trips_tbl.scan  = MagicMock(
            side_effect=AssertionError('trips table must not be scanned'))
        self._trips_tbl.query = MagicMock(
            side_effect=AssertionError('trips table must not be queried'))

    def dynamo(self):
        d = MagicMock()
        by = {tfs.ENV['DASHBOARD_METRICS_CACHE_TABLE']: self._cache_tbl,
              tfs.ENV['TRIPS_TABLE_NAME']:              self._trips_tbl}
        d.Table.side_effect = lambda name: by.get(name, MagicMock())
        return d


def _count(claims, t=None):
    t = t or _Tables()
    event = {
        'httpMethod': 'GET', 'path': '/api/v1/trips/count', 'body': None,
        'requestContext': {'authorizer': {'claims': claims}},
        'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
    }
    with patch.dict(os.environ, tfs.ENV), patch.object(index, 'dynamodb', t.dynamo()), \
            patch.object(index, '_get_redis', return_value=None):
        resp = index.handler(event, {})
    return resp['statusCode'], json.loads(resp['body']), t


# ─── route tests ─────────────────────────────────────────────────────────────

class TestScopedCount(unittest.TestCase):
    def test_operator_counts_only_their_fleets_trips(self):
        status, body, _ = _count(tfs.OPERATOR_A)
        self.assertEqual(status, 200, body)
        self.assertEqual(body['total'], FLEET_A_COUNT)
        self.assertEqual(body['count'], FLEET_A_COUNT)

    def test_two_fleets_are_summed(self):
        status, body, _ = _count(tfs.OPERATOR_AC)
        self.assertEqual(status, 200, body)
        self.assertEqual(body['total'], FLEET_AC_COUNT)

    def test_guest_is_scoped_too(self):
        status, body, _ = _count(tfs.GUEST_A)
        self.assertEqual(status, 200, body)
        self.assertEqual(body['total'], FLEET_A_COUNT)

    def test_one_query_per_fleet_in_scope_only(self):
        """get_item reads FLEET-A and manifest; never reads `all` or FLEET-C."""
        t = _Tables()
        _count(tfs.OPERATOR_A, t)
        fleet_a_key = dashboard_aggregates.item_key(_GEN, 'FLEET-A')
        all_key     = dashboard_aggregates.item_key(_GEN, _ALL)
        self.assertIn(fleet_a_key, t.cache_keys)
        self.assertNotIn(all_key,  t.cache_keys,
                         'fleet-operator must not read the `all` item')

    def test_caller_with_no_fleets_counts_zero_without_reading_cache(self):
        status, body, t = _count(tfs.NO_FLEETS)
        self.assertEqual(status, 200, body)
        self.assertEqual(body['total'], 0)
        t._cache_tbl.get_item.assert_not_called()

    def test_mock_shaped_response_fails_instead_of_looping(self):
        """Non-numeric totalTrips in a cache item → 503 unexpected_shape.

        MagicMock().__float__ returns 1.0 by default and would pass _is_number;
        configure __float__ to raise TypeError so _check_item correctly rejects
        the item as unexpected_shape rather than silently returning a wrong count.
        """
        bad = MagicMock()
        bad.__float__ = MagicMock(side_effect=TypeError)
        cache = dict(_BASE)
        cache[dashboard_aggregates.item_key(_GEN, 'FLEET-A')] = _ci('FLEET-A', bad)
        status, body, _ = _count(tfs.OPERATOR_A, _Tables(cache=cache))
        self.assertEqual(status, 503, body)
        self.assertEqual(body['reason'], 'unexpected_shape')

    def test_fleet_a_plus_all_claim_serves_fleet_a_only(self):
        """W3/n7: A scoped operator with 'FLEET-A,all' gets FLEET-A's total only.

        The 'all' cache key is never fetched (decision 2, n7 mutant).
        """
        status, body, t = _count(
            {'cognito:groups': 'fleet-operator', 'custom:fleetIds': 'FLEET-A,all'}
        )
        self.assertEqual(status, 200, body)
        # FLEET-A's figure, not the platform-wide total.
        self.assertEqual(body['total'], FLEET_A_COUNT)
        self.assertNotEqual(body['total'], TABLE_COUNT,
                            'total must be FLEET-A only, not the platform-wide count')
        # The 'all' key must never be fetched.
        all_key = dashboard_aggregates.item_key(_GEN, _ALL)
        self.assertNotIn(all_key, t.cache_keys,
                         "fleet-operator with 'FLEET-A,all' must not read the 'all' item")


class TestUnscopedCount(unittest.TestCase):
    def test_admin_gets_the_table_count(self):
        status, body, _ = _count(tfs.ADMIN)
        self.assertEqual(status, 200, body)
        self.assertEqual(body['total'], TABLE_COUNT)

    def test_viewer_gets_the_table_count(self):
        status, body, _ = _count(tfs.VIEWER)
        self.assertEqual(status, 200, body)
        self.assertEqual(body['total'], TABLE_COUNT)


# ─── compute test (replaces route-level pagination test) ─────────────────────

class _TripsPage:
    """Paginated trips table for scan_all + compute tests."""
    def __init__(self, trips, page_size):
        self._trips, self._ps = list(trips), page_size
        self.pages = 0

    def scan(self, **kw):
        self.pages += 1
        start = (kw.get('ExclusiveStartKey') or {}).get('__i', 0)
        out = {'Items': self._trips[start:start + self._ps]}
        if start + self._ps < len(self._trips):
            out['LastEvaluatedKey'] = {'__i': start + self._ps}
        return out


class TestScanAllCounts(unittest.TestCase):
    """scan_all with page_size=1 distributes every trip into its fleet."""

    def test_3_page_trips_counted_per_fleet(self):
        # 3 FLEET-A trips (2 pages via VEH-A-1, 1 via VEH-A-2) + 1 FLEET-C trip
        trips = [
            {'vehicleId': 'VEH-A-1', 'totalDistance': 5, 'durationMs': 600_000},
            {'vehicleId': 'VEH-A-1', 'totalDistance': 5, 'durationMs': 600_000},
            {'vehicleId': 'VEH-A-2', 'totalDistance': 5, 'durationMs': 600_000},
            {'vehicleId': 'VEH-C-1', 'totalDistance': 5, 'durationMs': 600_000},
        ]
        vehicles = [{'vehicleId': 'VEH-A-1', 'fleetId': 'FLEET-A'},
                    {'vehicleId': 'VEH-A-2', 'fleetId': 'FLEET-A'},
                    {'vehicleId': 'VEH-C-1', 'fleetId': 'FLEET-C'}]
        fleets   = [{'fleetId': 'FLEET-A'}, {'fleetId': 'FLEET-C'}]
        tbl = _TripsPage(trips, page_size=1)
        items, _ = dashboard_aggregates.compute(
            vehicles, fleets, dashboard_aggregates.scan_all(tbl), [], [],
            time.time())
        self.assertGreater(tbl.pages, 3,
                           'page_size=1 with 4 trips must read more than 3 pages')
        self.assertEqual(items['FLEET-A']['totalTrips'], 3)
        self.assertEqual(items['FLEET-C']['totalTrips'], 1)
        self.assertEqual(items[_ALL]['totalTrips'],     4)


if __name__ == '__main__':
    unittest.main()
