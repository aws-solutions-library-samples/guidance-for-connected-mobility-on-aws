#!/usr/bin/env python3
"""GET /api/v1/vehicles/{id}/dtcs?status=... returns every matching row up to `limit`.

Issue 2026-09-25-dtcs-api-status-filter-after-limit: DynamoDB applies a FilterExpression
after `Limit` rows are read, and the route read one page. A car whose newest rows were
mostly CLEARED got back fewer ACTIVE rows than it had, with no sign the list was short.
The route now follows LastEvaluatedKey (bounded) when a filter is set, and says
`truncated` when rows may remain.

Run from the repo root::

    python3 -m pytest modules/cms_ui/source/handlers/main_api/test_dtcs_status_filter_paging.py -v
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')
os.environ.setdefault('VEHICLES_TABLE_NAME', 'test-vehicles')
os.environ.setdefault('FLEETS_TABLE_NAME', 'test-fleets')
os.environ.setdefault('DASHBOARD_METRICS_CACHE_TABLE', 'test-cache')
os.environ.setdefault('TRIPS_TABLE_NAME', 'test-trips')
os.environ.setdefault('SAFETY_EVENTS_TABLE_NAME', 'test-safety-events')
os.environ.setdefault('MAINTENANCE_ALERTS_TABLE_NAME', 'test-maintenance')
os.environ.setdefault('DRIVERS_TABLE_NAME', 'test-drivers')
os.environ.setdefault('DEPLOYMENT_STAGE', 'test')

boto3_stub = MagicMock()
boto3_stub.resource = MagicMock(return_value=MagicMock())
boto3_stub.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', boto3_stub)

cache_stub = MagicMock()
cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', cache_stub)

event_catalog_stub = MagicMock()
event_catalog_stub.enrich_event_with_catalog = MagicMock()
event_catalog_stub.normalize_event_response = MagicMock()
sys.modules.setdefault('event_catalog_helper', event_catalog_stub)

import index  # noqa: E402

VID = 'VEH-DTC-PAGE-001'


class FakeDtcHistory:
    """dtc-history partition newest-first, with DynamoDB's Limit-then-filter order."""

    def __init__(self, rows):
        self.rows = sorted(rows, key=lambda r: r['timestamp'], reverse=True)
        self.calls = []

    def query(self, **kw):
        self.calls.append(dict(kw))
        start = 0
        esk = kw.get('ExclusiveStartKey')
        if esk is not None:
            start = next(i for i, r in enumerate(self.rows) if r['timestamp'] == esk['timestamp']) + 1
        limit = kw['Limit']
        read = self.rows[start:start + limit]
        values = kw['ExpressionAttributeValues']
        out = [r for r in read
               if (':status' not in values or r['status'] == values[':status'])
               and (':src' not in values or r.get('source') == values[':src'])]
        resp = {'Items': [dict(r) for r in out]}
        if start + limit < len(self.rows):
            resp['LastEvaluatedKey'] = {'vehicleId': VID, 'timestamp': read[-1]['timestamp']}
        return resp


def _rows(n_cleared_newest, n_active_older):
    rows = []
    ts = 1_765_000_000_000
    for i in range(n_cleared_newest):
        rows.append({'vehicleId': VID, 'timestamp': Decimal(ts - i), 'code': f'C{i:04d}',
                     'dtcId': f'cl-{i}', 'status': 'CLEARED', 'source': 'fwe-uds-dtc'})
    for j in range(n_active_older):
        rows.append({'vehicleId': VID, 'timestamp': Decimal(ts - n_cleared_newest - j),
                     'code': f'P{j:04d}', 'dtcId': f'ac-{j}', 'status': 'ACTIVE',
                     'source': 'fwe-uds-dtc'})
    return rows


class DtcStatusFilterPagingTest(unittest.TestCase):
    def setUp(self):
        self.generic = MagicMock()
        self.generic.get_item.return_value = {}
        self.generic.query.return_value = {'Items': []}
        self.generic.scan.return_value = {'Items': []}
        self.dtc_table = None

        def _table(name):
            return self.dtc_table if 'dtc-history' in (name or '') else self.generic

        ddb = MagicMock()
        ddb.Table.side_effect = _table
        self._env = patch.dict(os.environ, {
            'DTC_HISTORY_TABLE_NAME': 'cms-test-storage-dtc-history',
            'SERVICE_HISTORY_TABLE_NAME': 'test-service-history',
        })
        self._env.start()
        self._p1 = patch.object(index, 'dynamodb', ddb)
        self._p1.start()

    def tearDown(self):
        self._p1.stop()
        self._env.stop()

    def _get(self, **qs):
        resp = index.handler({
            'httpMethod': 'GET', 'path': f'/api/v1/vehicles/{VID}/dtcs', 'body': None,
            'requestContext': {'authorizer': {'claims': {'cognito:groups': 'platform-admin',
                                                         'email': 'admin@example.com'}}},
            'queryStringParameters': {k: str(v) for k, v in qs.items()} or None,
            'pathParameters': {'vehicleId': VID}, 'headers': {},
        }, {})
        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        return json.loads(resp['body'])

    def test_active_rows_behind_a_page_of_cleared_rows_are_returned(self):
        # 450 newest rows CLEARED, 7 older ACTIVE: one 200-row page holds no ACTIVE row.
        self.dtc_table = FakeDtcHistory(_rows(450, 7))
        body = self._get(status='ACTIVE', limit=200)
        self.assertEqual([d['dtcId'] for d in body['dtcs']], [f'ac-{j}' for j in range(7)])
        self.assertEqual(body['total'], 7)
        self.assertFalse(body['truncated'])
        self.assertEqual(len(self.dtc_table.calls), 3)

    def test_filtered_pages_stop_at_limit_and_say_truncated(self):
        self.dtc_table = FakeDtcHistory(_rows(10, 300))
        body = self._get(status='ACTIVE', limit=50)
        self.assertEqual(body['total'], 50)
        self.assertEqual([d['dtcId'] for d in body['dtcs']], [f'ac-{j}' for j in range(50)])
        self.assertTrue(body['truncated'])

    def test_page_bound_holds_and_says_truncated(self):
        bound = index._DTC_FILTER_MAX_PAGES * index._DTC_FILTER_PAGE_ROWS
        self.dtc_table = FakeDtcHistory(_rows(bound + 100, 3))
        body = self._get(status='ACTIVE', limit=200)
        self.assertEqual(len(self.dtc_table.calls), index._DTC_FILTER_MAX_PAGES)
        self.assertEqual(body['total'], 0)
        self.assertTrue(body['truncated'])

    def test_unfiltered_read_is_one_page_of_limit_rows(self):
        self.dtc_table = FakeDtcHistory(_rows(30, 30))
        body = self._get(limit=20)
        self.assertEqual(len(self.dtc_table.calls), 1)
        self.assertEqual(self.dtc_table.calls[0]['Limit'], 20)
        self.assertNotIn('FilterExpression', self.dtc_table.calls[0])
        self.assertEqual(body['total'], 20)
        self.assertTrue(body['truncated'])

    def test_source_filter_pages_too(self):
        rows = _rows(450, 0)
        for r in rows[:440]:
            r['source'] = 'flink-maintenance-processor'
        self.dtc_table = FakeDtcHistory(rows)
        body = self._get(source='fwe-uds-dtc', limit=200)
        self.assertEqual([d['dtcId'] for d in body['dtcs']], [f'cl-{i}' for i in range(440, 450)])
        self.assertFalse(body['truncated'])

    def test_limit_below_one_is_one(self):
        self.dtc_table = FakeDtcHistory(_rows(0, 5))
        body = self._get(status='ACTIVE', limit=-5)
        self.assertEqual(body['limit'], 1)
        self.assertEqual(body['total'], 1)

    def test_small_partition_is_complete_and_not_truncated(self):
        self.dtc_table = FakeDtcHistory(_rows(5, 4))
        body = self._get(status='ACTIVE', limit=200)
        self.assertEqual(body['total'], 4)
        self.assertFalse(body['truncated'])
        self.assertEqual(len(self.dtc_table.calls), 1)
        body = self._get(limit=200)
        self.assertEqual(body['total'], 9)
        self.assertFalse(body['truncated'])


if __name__ == '__main__':
    unittest.main()
