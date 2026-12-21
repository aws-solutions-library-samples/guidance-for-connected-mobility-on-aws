"""GET /api/v1/dashboard/metrics: maintenance-alert count covers every scan page.

issues/2026-10-04-dashboard-maintenance-alert-undercount

Property 1: scan_all + compute drains all pages of the maintenance table and
            counts every alert regardless of page size.
Property 2: fleet-scoped compute counts only alerts whose vehicleId is in
            that fleet (membership from vehicleId→fleetId on vehicle rows,
            not an enrollment table — the old test used ENROLLMENT; the
            refresher uses fleetId on vehicle rows, so the tests do too).
Route test: a fleet-operator on FLEET-A receives maintenanceAlerts.total from
            the FLEET-A cache item only (all=200, FLEET-B=99 are not included).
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
boto3_stub.client  = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', boto3_stub)
cache_stub = MagicMock()
cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', cache_stub)
sys.modules.setdefault('event_catalog_helper', MagicMock())

import dashboard_aggregates  # noqa: E402
import index                 # noqa: E402

ENV = {
    'VEHICLES_TABLE_NAME':          'dmc-vehicles',
    'FLEETS_TABLE_NAME':            'dmc-fleets',
    'TRIPS_TABLE_NAME':             'dmc-trips',
    'SAFETY_EVENTS_TABLE_NAME':     'dmc-safety-events',
    'MAINTENANCE_ALERTS_TABLE_NAME':'dmc-maintenance-alerts',
    'FLEET_ENROLLMENT_TABLE_NAME':  'dmc-enrollment',
    'DASHBOARD_METRICS_CACHE_TABLE':'dmc-cache',
    'DRIVERS_TABLE_NAME':           'dmc-drivers',
    'SERVICE_HISTORY_TABLE_NAME':   'dmc-service-history',
    'USER_POOL_ID':   'us-east-1_EXAMPLE',
    'DEPLOYMENT_STAGE': 'test',
}

# 11 alerts on FLEET-A vehicles, 6 on FLEET-B, 2 with no vehicle; interleaved
# so every page holds a mix.
_OWNERS = (['VEH-A-1', 'VEH-B-1', 'VEH-A-2'] * 6)[:17] + [None, None]
MAINT = [{'alertId': f'M-{i:02d}', **({'vehicleId': v} if v else {})}
         for i, v in enumerate(_OWNERS)]
FLEET_A_ALERTS = sum(1 for m in MAINT if m.get('vehicleId') in ('VEH-A-1', 'VEH-A-2'))

# Membership from vehicle rows' fleetId.  The old test built membership from
# an enrollment table; compute() uses vehicleId→fleetId on vehicle rows instead.
VEHICLES = [
    {'vehicleId': 'VEH-A-1', 'fleetId': 'FLEET-A'},
    {'vehicleId': 'VEH-A-2', 'fleetId': 'FLEET-A'},
    {'vehicleId': 'VEH-B-1', 'fleetId': 'FLEET-B'},
]
FLEETS = [{'fleetId': 'FLEET-A', 'name': 'A'}, {'fleetId': 'FLEET-B', 'name': 'B'}]


class _Paged:
    """scan() over a fixed list, paged like DynamoDB."""
    def __init__(self, items, page_size):
        self.items, self.page_size = items, page_size
        self.scan = MagicMock(side_effect=self._scan)

    def _scan(self, **kw):
        start = (kw.get('ExclusiveStartKey') or {}).get('__i', 0)
        size  = self.page_size
        page  = [dict(i) for i in self.items[start:start + size]]
        out   = {'Items': page, 'Count': len(page)}
        if start + size < len(self.items):
            out['LastEvaluatedKey'] = {'__i': start + size}
        return out


# ─── compute tests (Properties 1 + 2) ────────────────────────────────────────

class TestMaintenanceCount(unittest.TestCase):
    def _compute(self, page_size):
        maint_tbl = _Paged(MAINT, page_size)
        alerts = dashboard_aggregates.scan_all(maint_tbl)
        items, failed = dashboard_aggregates.compute(
            VEHICLES, FLEETS, [], [], alerts, time.time())
        return items, failed

    def test_unscoped_count_covers_every_page(self):
        for page_size in (1000, 5, 1):
            with self.subTest(page_size=page_size):
                items, failed = self._compute(page_size)
                self.assertNotIn('all', failed)
                self.assertEqual(items['all']['maintenanceAlerts'], len(MAINT))

    def test_scoped_count_covers_only_callers_vehicles(self):
        """FLEET-A scope == FLEET_A_ALERTS regardless of page size."""
        for page_size in (1000, 5, 1):
            with self.subTest(page_size=page_size):
                items, _ = self._compute(page_size)
                self.assertEqual(items['FLEET-A']['maintenanceAlerts'], FLEET_A_ALERTS)

    def test_fixture_spans_several_pages(self):
        self.assertGreater(len(MAINT), 5)
        self.assertLess(FLEET_A_ALERTS, len(MAINT))
        self.assertGreater(
            FLEET_A_ALERTS,
            sum(1 for m in MAINT[:5] if m.get('vehicleId', '').startswith('VEH-A')))


# ─── route test ───────────────────────────────────────────────────────────────

_GEN = 'g-rtest-001'
_NOW = time.time()

_ALL_SCOPE = dashboard_aggregates.ALL_SCOPE


def _fresh_item(scope, **kw):
    base = {
        'generationId': _GEN, 'scope': scope,
        'totalTrips': 0, 'totalMiles': 0.0, 'maintenanceAlerts': 0,
        'totalVehicles': 0, 'activeVehicles': 0,
        'safety30d':    {s: 0 for s in dashboard_aggregates.SEVERITIES},
        'safetyCounts': {r: 0 for r in dashboard_aggregates.SAFETY_RANGES},
    }
    if scope != _ALL_SCOPE:
        base['fleetName'] = scope
    base.update(kw)
    return base


_CACHE = {
    dashboard_aggregates.MANIFEST_KEY: {
        'generationId': _GEN, 'refreshedAt': _NOW,
        'scopes': [_ALL_SCOPE, 'FLEET-A', 'FLEET-B'], 'notComputed': [],
    },
    dashboard_aggregates.item_key(_GEN, _ALL_SCOPE):
        _fresh_item(_ALL_SCOPE, maintenanceAlerts=200, totalFleets=2,
                    fleetPerformance={}),
    dashboard_aggregates.item_key(_GEN, 'FLEET-A'):
        _fresh_item('FLEET-A', maintenanceAlerts=7, totalVehicles=2),
    dashboard_aggregates.item_key(_GEN, 'FLEET-B'):
        _fresh_item('FLEET-B', maintenanceAlerts=99, totalVehicles=1),
}


class TestRouteReadsFleetItemOnly(unittest.TestCase):
    """Route: fleet-operator on FLEET-A gets maintenanceAlerts.total from that
    fleet's item only; the all=200 and FLEET-B=99 figures are never returned."""

    def _metrics(self, claims):
        d = MagicMock()
        d.Table.return_value.get_item.side_effect = (
            lambda Key, **_: {'Item': _CACHE.get(Key['metricKey'])})
        event = {
            'httpMethod': 'GET', 'path': '/api/v1/dashboard/metrics', 'body': None,
            'requestContext': {'authorizer': {'claims': claims}},
            'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
        }
        with patch.dict(os.environ, ENV), patch.object(index, 'dynamodb', d), \
                patch.object(index, '_get_redis', return_value=None):
            resp = index.handler(event, {})
        return resp['statusCode'], json.loads(resp['body'])

    def test_fleet_operator_gets_fleet_a_count_not_all(self):
        claims = {'email': 'u@example.com', 'cognito:groups': 'fleet-operator',
                  'custom:fleetIds': 'FLEET-A'}
        status, body = self._metrics(claims)
        self.assertEqual(status, 200, body)
        self.assertEqual(body['maintenanceAlerts']['total'], 7,
                         'expected FLEET-A=7, not all=200 or FLEET-B=99')

    def test_two_fleet_operator_gets_both_fleets_summed(self):
        # Mutation f2 (2.1, 2026-10-07): a route that reads only the caller's
        # first fleet passed every other test. Both fleets' items, never `all`.
        claims = {'email': 'u@example.com', 'cognito:groups': 'fleet-operator',
                  'custom:fleetIds': 'FLEET-A,FLEET-B'}
        status, body = self._metrics(claims)
        self.assertEqual(status, 200, body)
        self.assertEqual(body['maintenanceAlerts']['total'], 7 + 99,
                         'expected FLEET-A=7 plus FLEET-B=99, not all=200 or one fleet')
        self.assertEqual(body['totalVehicles'], 2 + 1)


if __name__ == '__main__':
    unittest.main()
