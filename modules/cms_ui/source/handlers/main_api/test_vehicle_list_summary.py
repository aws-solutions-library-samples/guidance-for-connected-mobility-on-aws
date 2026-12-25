#!/usr/bin/env python3
"""Fleet-wide KPI counts on GET /api/v1/vehicles.

issues/2026-10-01-cms-ig-capture-defects/

The Vehicles page showed "Connected 0" and "Needs Service 100" because the UI
counted connected vehicles over the 25 rows of the current page, and derived
Needs Service as `total - connected`. These tests pin the server-side summary:

* `connected` counts every vehicle matching the filters, on any page, by the
  connection_status rule (stale stored 'connected' does not count).
* `needsService` counts vehicles with an OPEN maintenance alert, matched by
  vehicleId or VIN; it is None (unavailable) when the alerts table can't be read.

Run::

    python3 -m pytest modules/cms_ui/source/handlers/main_api/test_vehicle_list_summary.py -v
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
os.environ.setdefault('VEHICLES_TABLE_NAME', 'test-vehicles')
os.environ.setdefault('FLEETS_TABLE_NAME', 'test-fleets')
os.environ.setdefault('DASHBOARD_METRICS_CACHE_TABLE', 'test-cache')
os.environ.setdefault('MAINTENANCE_ALERTS_TABLE_NAME', 'test-maint')
for _var in ('SAFETY_EVENTS_TABLE_NAME', 'DRIVERS_TABLE_NAME', 'SERVICE_HISTORY_TABLE_NAME',
             'MODEL_MANIFEST_TABLE_NAME', 'VEHICLE_CERTIFICATES_TABLE_NAME', 'CAMPAIGNS_TABLE_NAME'):
    os.environ.setdefault(_var, f'test-{_var.lower()}')

boto3_stub = MagicMock()
boto3_stub.resource = MagicMock(return_value=MagicMock())
boto3_stub.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', boto3_stub)
cache_stub = MagicMock()
cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', cache_stub)
event_catalog_stub = MagicMock()
sys.modules.setdefault('event_catalog_helper', event_catalog_stub)

import index  # noqa: E402
import vehicle_list_summary as vls  # noqa: E402

NOW_MS = int(time.time() * 1000)


def _iso(ms: int) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def _vehicle(n: int, *, connected: bool = False, stale: bool = False) -> dict:
    v = {
        'vehicleId': f'VEH-TEST-{n:04d}',
        'vin': f'MRDN{n:013d}',
        'fleetId': 'FLEET-A',
        # Newer vehicles sort first under the default createdAt desc order.
        'createdAt': f'2026-09-{(n % 28) + 1:02d}T00:00:00+00:00',
    }
    if connected:
        v['connectionStatus'] = 'connected'
        v['lastSeenAt'] = _iso(NOW_MS - (600_000 if stale else 10_000))
    else:
        v['connectionStatus'] = 'disconnected'
    return v


class _FakeTable:
    def __init__(self, items, fail=False):
        self.items = items
        self.fail = fail
        self.scan_calls = 0

    def scan(self, **kwargs):
        self.scan_calls += 1
        if self.fail:
            raise RuntimeError('AccessDenied')
        items = self.items
        # Honour the alerts scan's status filter (#s = :open) so a test can
        # check that a RESOLVED alert does not count as needing service.
        vals = kwargs.get('ExpressionAttributeValues') or {}
        if ':open' in vals:
            items = [i for i in items if i.get('status') == vals[':open']]
        # Honour the list route's search filter (contains(vin, :search)) so a
        # test can check the summary describes the filtered set.
        term = (kwargs.get('ExpressionAttributeValues') or {}).get(':search')
        if term is not None:
            items = [i for i in items if term in i.get('vin', '')]
        if kwargs.get('Select') == 'COUNT':
            return {'Count': len(items)}
        return {'Items': list(items)}


def _list_event(qs=None):
    return {
        'httpMethod': 'GET',
        'path': '/api/v1/vehicles',
        'queryStringParameters': qs or {'limit': '25', 'page': '1'},
        'pathParameters': None,
        'headers': {},
        'requestContext': {'authorizer': {'claims': {'cognito:groups': 'platform-admin'}}},
    }


class SummarizeUnitTest(unittest.TestCase):
    def test_counts_fresh_connected_only(self):
        vs = [_vehicle(1, connected=True), _vehicle(2, connected=True, stale=True), _vehicle(3)]
        self.assertEqual(vls.summarize(vs, set(), now_ms=NOW_MS)['connected'], 1)

    def test_needs_service_matches_vehicle_id_or_vin(self):
        vs = [_vehicle(1), _vehicle(2), _vehicle(3)]
        ids = {'MRDN0000000000001', 'MRDN0000000000002'}
        self.assertEqual(vls.summarize(vs, ids, now_ms=NOW_MS)['needsService'], 2)

    def test_needs_service_is_independent_of_connection(self):
        """The old figure was total - connected. A disconnected vehicle with no
        open alert does not need service."""
        vs = [_vehicle(n) for n in range(1, 11)]
        self.assertEqual(vls.summarize(vs, set(), now_ms=NOW_MS)['needsService'], 0)

    def test_unreadable_alerts_is_none_not_zero(self):
        out = vls.summarize([_vehicle(1)], None, now_ms=NOW_MS)
        self.assertIsNone(out['needsService'])

    def test_alert_scan_pages_to_the_end(self):
        pages = [
            {'Items': [{'vehicleId': 'A'}], 'LastEvaluatedKey': {'alertId': '1'}},
            {'Items': [{'vehicleId': 'B'}]},
        ]
        t = MagicMock()
        t.scan.side_effect = pages
        self.assertEqual(vls.open_alert_vehicle_ids(t), {'A', 'B'})
        self.assertEqual(t.scan.call_args_list[0].kwargs['ExpressionAttributeValues'], {':open': 'OPEN'})

    def test_cache_returns_none_on_read_error(self):
        vls._alerts_cache.update({'at': 0.0, 'ids': None})
        self.assertIsNone(vls.cached_open_alert_vehicle_ids(lambda: _FakeTable([], fail=True)))

    def test_non_dynamodb_responses_end_the_scan(self):
        # A MagicMock table returns a MagicMock response whose
        # LastEvaluatedKey is a truthy MagicMock; paging on it looped forever
        # and hung the full main_api run.
        # issues/2026-10-01-main-api-suite-hangs-on-mock-alert-scan
        def bounded(responses):
            calls = iter(responses)

            def scan(**_):
                try:
                    return next(calls)
                except StopIteration:
                    raise AssertionError('scan kept paging on a non-DynamoDB response')
            t = MagicMock()
            t.scan.side_effect = scan
            return t

        for responses in ([MagicMock()] * 3, [{'Items': [], 'LastEvaluatedKey': MagicMock()}] * 3):
            with self.subTest(first=type(responses[0]).__name__):
                with self.assertRaises(TypeError):
                    vls.open_alert_vehicle_ids(bounded(responses))
                vls._alerts_cache.update({'at': 0.0, 'ids': None})
                self.assertIsNone(vls.cached_open_alert_vehicle_ids(lambda: bounded(responses)))


class VehicleListRouteSummaryTest(unittest.TestCase):
    def setUp(self):
        vls._alerts_cache.update({'at': 0.0, 'ids': None})
        vls._snapshot_cache.clear()   # avoid contamination from other test modules
        # 30 vehicles; the only connected one (n=1) has the OLDEST createdAt,
        # so with default sort and limit=25 it is NOT on page 1. That is the
        # live defect: the page-1 count was 0.
        self.vehicles = [_vehicle(1, connected=True)] + [_vehicle(n) for n in range(2, 31)]
        self.vehicles[0]['createdAt'] = '2026-01-01T00:00:00+00:00'
        self.alerts = [{'vehicleId': 'MRDN0000000000005', 'status': 'OPEN'},
                       {'vehicleId': 'MRDN0000000000007', 'status': 'OPEN'}]
        # Keyed by whatever the env vars hold now, not the names this module
        # setdefault()s: another module imported first may already have set
        # them (test_vehicle_detail_projection.py sets 'test-maintenance'), and
        # a hardcoded name then routes the alerts read to an empty table.
        # issues/2026-10-01-main-api-suite-hangs-on-mock-alert-scan
        self.tables = {
            os.environ['VEHICLES_TABLE_NAME']: _FakeTable(self.vehicles),
            os.environ['MAINTENANCE_ALERTS_TABLE_NAME']: _FakeTable(self.alerts),
        }
        fake_ddb = MagicMock()
        fake_ddb.Table.side_effect = lambda name: self.tables.get(name, _FakeTable([]))
        self._patches = [
            patch.object(index, 'dynamodb', fake_ddb),
            patch.object(index, '_get_redis', return_value=None),
            # Ensure snapshot table is not set so the list route doesn't call
            # cached_snapshot_data (test_vehicle_detail_snapshot.py sets it via
            # setdefault at import time, which bleeds across test modules).
            patch.dict(os.environ, {'VEHICLE_SNAPSHOT_TABLE_NAME': ''}),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()

    def _call(self, qs=None):
        resp = index.handler(_list_event(qs), {})
        self.assertEqual(resp['statusCode'], 200, resp['body'])
        return json.loads(resp['body'])

    def test_connected_counts_vehicles_off_the_current_page(self):
        body = self._call()
        page_ids = {v['vehicleId'] for v in body['vehicles']}
        self.assertNotIn('MRDN0000000000001', page_ids, 'fixture: connected vehicle must be off page 1')
        self.assertEqual(body['summary']['connected'], 1)

    def test_needs_service_counts_open_alerts_not_offline_vehicles(self):
        body = self._call()
        # 29 of 30 vehicles are offline; the old figure would have been 29.
        self.assertEqual(body['summary']['needsService'], 2)

    def test_summary_follows_the_search_filter(self):
        """Search narrows the set; the summary describes the narrowed set."""
        body = self._call({'limit': '25', 'page': '1', 'search': '0000000000005'})
        self.assertEqual(body['total'], 1)
        self.assertEqual(body['summary']['connected'], 0)
        self.assertEqual(body['summary']['needsService'], 1)
        body = self._call({'limit': '25', 'page': '1', 'search': '0000000000001'})
        self.assertEqual(body['summary']['connected'], 1)
        self.assertEqual(body['summary']['needsService'], 0)

    def test_row_status_uses_the_same_rule_as_the_count(self):
        stale = _vehicle(40, connected=True, stale=True)
        stale['createdAt'] = '2026-12-31T00:00:00+00:00'  # first on page 1
        self.vehicles.append(stale)
        body = self._call()
        row = next(v for v in body['vehicles'] if v['vehicleId'] == 'VEH-TEST-0040')
        self.assertEqual(row['connectionStatus'], 'disconnected')
        self.assertEqual(body['summary']['connected'], 1)

    def test_resolved_alerts_do_not_count(self):
        self.alerts.append({'vehicleId': 'MRDN0000000000009', 'status': 'RESOLVED'})
        body = self._call()
        self.assertEqual(body['summary']['needsService'], 2)

    def test_redis_cannot_change_row_status_or_count(self):
        """Redis only adds a display lastConnected; a fresh Redis stamp on a
        vehicle stored as disconnected must not make it connected."""
        fresh_ms = str(NOW_MS)
        redis = MagicMock()
        redis.hgetall.return_value = {'lastSeenAt': fresh_ms}
        with patch.object(index, '_get_redis', return_value=redis):
            body = self._call()
        self.assertEqual(body['summary']['connected'], 1)
        self.assertTrue(all(v['connectionStatus'] == 'disconnected'
                            for v in body['vehicles']))

    def test_alerts_unreadable_reports_needs_service_unavailable(self):
        self.tables[os.environ['MAINTENANCE_ALERTS_TABLE_NAME']] = _FakeTable([], fail=True)
        body = self._call()
        self.assertIsNone(body['summary']['needsService'])


if __name__ == '__main__':
    unittest.main()


# ── Stage B tests (should FAIL before the B implementation) ─────────────────

class SummarizeWithSnapshotsTest(unittest.TestCase):
    """B.1: summarize() with snapshot data → avgMileage, needsService, unknown."""

    def _snap(self, vid, odo_miles=None, svc_open=0):
        """Build a minimal snapshot item."""
        from decimal import Decimal
        return {
            'vehicleId': vid,
            'odometer': {
                'value': Decimal(str(odo_miles)) if odo_miles is not None else None,
                'asOf': '2025-10-21',
                'basis': 'history',
            },
            'service': {
                'open': Decimal(str(svc_open)),
                'openAsOf': '2025-10-21',
            },
        }

    def _veh(self, vid):
        return {'vehicleId': vid, 'vin': f'VIN{vid}', 'connectionStatus': 'disconnected'}

    def test_avg_mileage_computed_from_snapshots(self):
        """B.1: avgMileage = avg of snapshot odometer values for cars with readings."""
        vs = [self._veh('V1'), self._veh('V2'), self._veh('V3')]
        snaps = {
            'V1': self._snap('V1', odo_miles=10000),
            'V2': self._snap('V2', odo_miles=20000),
            'V3': None,   # no snapshot row for V3
        }
        result = vls.summarize(vs, set(), snapshots=snaps, snapshots_attempted=True, now_ms=NOW_MS)
        self.assertEqual(result['avgMileageCount'], 2)
        self.assertEqual(result['avgMileage'], 15000)

    def test_avg_mileage_none_when_no_snapshots_provided(self):
        """B.1: avgMileage/Count/AsOf are None when snapshots not passed."""
        vs = [self._veh('V1')]
        result = vls.summarize(vs, set(), snapshots=None, now_ms=NOW_MS)
        self.assertIsNone(result['avgMileage'])
        self.assertIsNone(result['avgMileageCount'])
        self.assertIsNone(result['avgMileageAsOf'])

    def test_needs_service_includes_snapshot_service_open(self):
        """B.1: needsService counts cars with snapshot service.open > 0."""
        vs = [self._veh('V1'), self._veh('V2')]
        snaps = {
            'V1': self._snap('V1', svc_open=2),  # service.open=2 → needs service
            'V2': self._snap('V2', svc_open=0),  # service.open=0 → fine
        }
        result = vls.summarize(vs, set(), snapshots=snaps, snapshots_attempted=True, now_ms=NOW_MS)
        self.assertEqual(result['needsService'], 1)

    def test_needs_service_unknown_when_no_snapshot_and_no_alert(self):
        """B.1: car with no snapshot row and no OPEN alert → needsServiceUnknown."""
        vs = [self._veh('V1'), self._veh('V2')]
        snaps = {
            'V1': self._snap('V1', svc_open=0),  # has snapshot, no open service
            'V2': None,                            # no snapshot row
        }
        result = vls.summarize(vs, set(), snapshots=snaps, snapshots_attempted=True, now_ms=NOW_MS)
        self.assertEqual(result['needsServiceUnknown'], 1)

    def test_avg_mileage_asof_is_most_recent(self):
        """B.1: avgMileageAsOf is the max asOf among included readings."""
        vs = [self._veh('V1'), self._veh('V2')]
        from decimal import Decimal
        snaps = {
            'V1': {'vehicleId': 'V1', 'odometer': {'value': Decimal('10000'),
                   'asOf': '2025-10-20', 'basis': 'history'}, 'service': {'open': Decimal('0')}},
            'V2': {'vehicleId': 'V2', 'odometer': {'value': Decimal('20000'),
                   'asOf': '2025-10-22', 'basis': 'history'}, 'service': {'open': Decimal('0')}},
        }
        result = vls.summarize(vs, set(), snapshots=snaps, snapshots_attempted=True, now_ms=NOW_MS)
        self.assertEqual(result['avgMileageAsOf'], '2025-10-22')


class BatchGetSnapshotsTest(unittest.TestCase):
    """B.1: batch_get_snapshots batches keys and retries UnprocessedKeys."""

    def test_returns_found_items_by_vehicle_id(self):
        """B.1: batch_get_snapshots returns dict keyed by vehicleId."""
        resource = MagicMock()
        resource.batch_get_item.return_value = {
            'Responses': {
                'snap-table': [
                    {'vehicleId': 'V1', 'odometer': {'value': 100}},
                    {'vehicleId': 'V2', 'odometer': {'value': 200}},
                ]
            },
            'UnprocessedKeys': {},
        }
        result = vls.batch_get_snapshots(resource, 'snap-table', ['V1', 'V2', 'V3'])
        self.assertIn('V1', result)
        self.assertIn('V2', result)
        self.assertNotIn('V3', result)  # V3 had no row

    def test_unprocessed_keys_retried(self):
        """B.1: UnprocessedKeys are retried up to 3 times."""
        resource = MagicMock()
        resource.batch_get_item.side_effect = [
            {'Responses': {'t': []}, 'UnprocessedKeys': {'t': {'Keys': [{'vehicleId': 'V1'}]}}},
            {'Responses': {'t': [{'vehicleId': 'V1', 'odometer': {'value': 100}}]}, 'UnprocessedKeys': {}},
        ]
        result = vls.batch_get_snapshots(resource, 't', ['V1'])
        self.assertIn('V1', result)
        self.assertEqual(resource.batch_get_item.call_count, 2)

    def test_projection_expression_limits_fields(self):
        """B.1: BatchGetItem ProjectionExpression restricts fields to vehicleId, odometer, service."""
        resource = MagicMock()
        resource.batch_get_item.return_value = {'Responses': {'t': []}, 'UnprocessedKeys': {}}
        vls.batch_get_snapshots(resource, 't', ['V1'])
        call_kw = resource.batch_get_item.call_args[1]
        proj = call_kw['RequestItems']['t']['ProjectionExpression']
        self.assertIn('vehicleId', proj)
        self.assertIn('odometer', proj)


class VehicleListRouteSnapshotTest(unittest.TestCase):
    """B.1: GET /api/v1/vehicles with snapshot-enriched summary."""

    def setUp(self):
        vls._alerts_cache.update({'at': 0.0, 'ids': None})
        vls._snapshot_cache.clear()
        self.vehicles = [_vehicle(n) for n in range(1, 6)]
        self.alerts = [{'vehicleId': 'MRDN0000000000001', 'status': 'OPEN'}]

        from decimal import Decimal
        # V2 has snapshot with service.open=1; V3 has no snapshot row
        self._snaps = {
            'VEH-TEST-0002': {
                'vehicleId': 'VEH-TEST-0002',
                'odometer': {'value': Decimal('10000'), 'asOf': '2025-10-21', 'basis': 'history'},
                'service': {'open': Decimal('1'), 'openAsOf': '2025-10-21'},
            },
            'VEH-TEST-0003': {
                'vehicleId': 'VEH-TEST-0003',
                'odometer': {'value': Decimal('20000'), 'asOf': '2025-10-21', 'basis': 'history'},
                'service': {'open': Decimal('0'), 'openAsOf': '2025-10-21'},
            },
        }

        self.tables = {
            os.environ['VEHICLES_TABLE_NAME']: _FakeTable(self.vehicles),
            os.environ['MAINTENANCE_ALERTS_TABLE_NAME']: _FakeTable(self.alerts),
        }
        fake_ddb = MagicMock()
        fake_ddb.Table.side_effect = lambda name: self.tables.get(name, _FakeTable([]))
        # batch_get_item returns V2+V3 snapshot items; V1,V4,V5 have no snapshot row
        fake_ddb.batch_get_item.return_value = {
            'Responses': {
                # Hardcode 'test-snap' (matches the env patch below) rather than
                # os.environ.get(...) which may resolve to 'sds-vehicle-snapshot'
                # when test_vehicle_detail_snapshot.py was imported first.
                'test-snap': list(self._snaps.values())
            },
            'UnprocessedKeys': {},
        }
        self._patches = [
            patch.object(index, 'dynamodb', fake_ddb),
            patch.object(index, '_get_redis', return_value=None),
            patch.dict(os.environ, {'VEHICLE_SNAPSHOT_TABLE_NAME': 'test-snap'}),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        vls._snapshot_cache.clear()

    def _call(self, qs=None):
        resp = index.handler(_list_event(qs), {})
        self.assertEqual(resp['statusCode'], 200, resp['body'])
        return json.loads(resp['body'])

    def test_avg_mileage_in_summary(self):
        """B.1: summary.avgMileage is computed from snapshot data."""
        body = self._call()
        self.assertIn('avgMileage', body['summary'])
        # V2=10000 and V3=20000 → avg=15000
        self.assertEqual(body['summary']['avgMileage'], 15000)

    def test_needs_service_includes_snapshot_open(self):
        """B.1: needsService includes V1 (OPEN alert) and V2 (snapshot service.open=1)."""
        body = self._call()
        # V1 has OPEN alert, V2 has snapshot service.open=1 → needsService=2
        self.assertEqual(body['summary']['needsService'], 2)


# ── C6: null odometer not counted in average (catches S2-13 mutant) ──────────

class NullOdometerAverageTest(unittest.TestCase):
    """C6 / S2-13: avgMileage excludes cars whose snapshot odometer.value is null.

    Mutant S2-13: ``odo_val = _to_float(odo_field.get("value")) or 0.0``
    turns a null odometer into 0 and counts it, making the average wrong.
    This test catches that mutant and ensures null stays null (not 0).
    """

    def _veh(self, vid):
        return {'vehicleId': vid, 'vin': f'VIN{vid}', 'connectionStatus': 'disconnected'}

    def test_null_odometer_not_counted_in_average(self):
        """C6: a snapshot item with odometer.value=null must not count toward avgMileage."""
        from decimal import Decimal
        snaps = {
            'V1': {'vehicleId': 'V1',
                   'odometer': {'value': None, 'asOf': '2025-10-21', 'basis': 'history'},
                   'service': {'open': Decimal('0')}},
            'V2': {'vehicleId': 'V2',
                   'odometer': {'value': Decimal('50000'), 'asOf': '2025-10-21', 'basis': 'history'},
                   'service': {'open': Decimal('0')}},
        }
        result = vls.summarize(
            [self._veh('V1'), self._veh('V2')], set(), snapshots=snaps,
            snapshots_attempted=True, now_ms=NOW_MS
        )
        # V1 has null odometer → excluded; average is V2 only
        self.assertEqual(result['avgMileageCount'], 1,
                         "null odometer must not count; avgMileageCount should be 1 not 2")
        self.assertEqual(result['avgMileage'], 50000,
                         "null odometer must not be treated as 0 in the average")

    def test_null_odometer_count_is_correct(self):
        """C6 complement: three cars, two null, one 30000 → count=1, avg=30000."""
        from decimal import Decimal
        def _snap_null(vid):
            return {'vehicleId': vid,
                    'odometer': {'value': None, 'asOf': None, 'basis': 'history'},
                    'service': {'open': Decimal('0')}}
        def _snap_val(vid, val):
            return {'vehicleId': vid,
                    'odometer': {'value': Decimal(str(val)), 'asOf': '2025-10-21', 'basis': 'history'},
                    'service': {'open': Decimal('0')}}
        snaps = {'V1': _snap_null('V1'), 'V2': _snap_null('V2'), 'V3': _snap_val('V3', 30000)}
        result = vls.summarize(
            [self._veh('V1'), self._veh('V2'), self._veh('V3')],
            set(), snapshots=snaps, snapshots_attempted=True, now_ms=NOW_MS,
        )
        self.assertEqual(result['avgMileageCount'], 1)
        self.assertEqual(result['avgMileage'], 30000)


# ── C2: list summary null on failed reads (fail before fix) ──────────────────

class SummaryFailedReadsTest(unittest.TestCase):
    """C2: either read failing → needsService and needsServiceUnknown null.

    Decisions.md: "either read failing → needsService and needsServiceUnknown null".
    The old code: if alerts=None but snapshots={...}, needsService = count, not null.
    """

    def _veh(self, vid):
        return {'vehicleId': vid, 'vin': f'VIN{vid}', 'connectionStatus': 'disconnected'}

    def _snap(self, vid, svc_open=0):
        from decimal import Decimal
        return {
            'vehicleId': vid,
            'odometer': {'value': Decimal('10000'), 'asOf': '2025-10-21', 'basis': 'history'},
            'service': {'open': Decimal(str(svc_open)), 'openAsOf': '2025-10-21'},
        }

    def test_needs_service_null_when_alerts_failed_but_snapshots_ok(self):
        """C2: alerts=None (failed) + snapshots={...} → needsService null.

        Old code: (None is not None = F) or ({} is not None = T) → returns count.
        New code: alert read was attempted and failed → needsService null.
        """
        snaps = {'V1': self._snap('V1', svc_open=2), 'V2': self._snap('V2', svc_open=0)}
        result = vls.summarize(
            [self._veh('V1'), self._veh('V2')],
            open_alert_ids=None,       # alerts failed
            snapshots=snaps,           # snapshots ok
            snapshots_attempted=True,  # env var was set
            now_ms=NOW_MS,
        )
        self.assertIsNone(result['needsService'],
                          f"alerts failed → needsService must be null, got {result['needsService']!r}")
        self.assertIsNone(result['needsServiceUnknown'],
                          "alerts failed → needsServiceUnknown must be null")

    def test_needs_service_null_when_snapshots_failed(self):
        """C2: snapshots=None (attempted but failed) → needsService null."""
        result = vls.summarize(
            [self._veh('V1'), self._veh('V2')],
            open_alert_ids={'V1'},     # alerts ok
            snapshots=None,            # snapshots attempted but failed
            snapshots_attempted=True,  # env var was set
            now_ms=NOW_MS,
        )
        self.assertIsNone(result['needsService'],
                          "snapshots failed → needsService must be null")
        self.assertIsNone(result['needsServiceUnknown'],
                          "snapshots failed → needsServiceUnknown must be null")

    def test_alerts_only_when_env_var_unset(self):
        """C2: when env var unset (snapshots_attempted=False), use alerts-only behavior."""
        result = vls.summarize(
            [self._veh('V1'), self._veh('V2')],
            open_alert_ids={'V1'},       # V1 has OPEN alert
            snapshots=None,              # env var unset → not attempted
            snapshots_attempted=False,   # default
            now_ms=NOW_MS,
        )
        # alerts-only: V1 has alert → needsService=1
        self.assertEqual(result['needsService'], 1,
                         "env var unset → alerts-only behavior, V1 has alert → 1")

    def test_unprocessed_keys_remaining_is_failed_read(self):
        """C2: UnprocessedKeys remaining after retry bound → batch_get_snapshots raises.

        The old code silently dropped remaining keys, caching them as 'no row'.
        The new code raises so the caller shows null figures instead of 0-counts.
        """
        resource = MagicMock()
        # Always return UnprocessedKeys (never processed)
        always_unprocessed = {
            'Responses': {'t': []},
            'UnprocessedKeys': {'t': {'Keys': [{'vehicleId': 'V1'}]}},
        }
        resource.batch_get_item.return_value = always_unprocessed
        with self.assertRaises(Exception,
                               msg="remaining UnprocessedKeys must raise, not silently drop"):
            vls.batch_get_snapshots(resource, 't', ['V1'])


# ── W4: needsServiceUnknown includes null service.open (fail before fix) ──────

class NeedsServiceUnknownTest(unittest.TestCase):
    """W4: needsServiceUnknown counts cars with no item OR item with null service.open.

    Decisions.md: unknown = 'cars whose open count is null'.
    The old code only counted 'no item' as unknown.  A car WITH an item but
    service.open=null (unknown booking status) was silently treated as
    'doesn't need service'.
    """

    def _veh(self, vid):
        return {'vehicleId': vid, 'vin': f'VIN{vid}', 'connectionStatus': 'disconnected'}

    def test_item_with_null_open_counts_as_unknown(self):
        """W4: snapshot item exists but service.open is null → needsServiceUnknown."""
        snaps = {
            'V1': {'vehicleId': 'V1', 'service': {'open': None, 'basis': 'history'},
                   'odometer': None},
            'V2': None,                  # no item → also unknown
        }
        result = vls.summarize(
            [self._veh('V1'), self._veh('V2')],
            open_alert_ids=set(),
            snapshots=snaps,
            snapshots_attempted=True,
            now_ms=NOW_MS,
        )
        self.assertEqual(result['needsServiceUnknown'], 2,
                         "item with null service.open + no item → both unknown; "
                         f"got {result['needsServiceUnknown']!r}")

    def test_null_open_not_counted_as_not_needing_service(self):
        """W4: null service.open must not count as 'fine' (not unknown, not service)."""
        snaps = {
            'V1': {'vehicleId': 'V1', 'service': {'open': None}, 'odometer': None},
        }
        result = vls.summarize(
            [self._veh('V1')],
            open_alert_ids=set(),
            snapshots=snaps,
            snapshots_attempted=True,
            now_ms=NOW_MS,
        )
        self.assertEqual(result['needsService'], 0,
                         "null open must not count as needs_service")
        self.assertEqual(result['needsServiceUnknown'], 1,
                         "null open must count as unknown")


# ── W5: missing property tests (R2-R4, R5, R6, R7 — catches stage-2 mutants) ─

class BatchGetSnapshotsGuardsTest(unittest.TestCase):
    """W5: property tests for BatchGetItem chunking, cache, and projection.

    Each test guards a property that reviewer mutants R2-R7 survived.
    """

    def _resource(self, items_by_key=None):
        """Return a fake batch_get_item resource."""
        resource = MagicMock()
        def _batch_get(**kwargs):
            resp_items = []
            for table_kw in kwargs.get('RequestItems', {}).values():
                for key in table_kw.get('Keys', []):
                    vid = key.get('vehicleId', '')
                    if items_by_key and vid in items_by_key:
                        resp_items.append(items_by_key[vid])
            return {'Responses': {'t': resp_items}, 'UnprocessedKeys': {}}
        resource.batch_get_item.side_effect = _batch_get
        return resource

    def test_101_ids_use_two_batches_of_at_most_100(self):
        """R2: ≤100 keys per BatchGetItem call (mutant: chunk 1000 → single call)."""
        ids = [f'V{i:03d}' for i in range(101)]
        resource = self._resource()
        vls.batch_get_snapshots(resource, 't', ids)
        calls = resource.batch_get_item.call_args_list
        self.assertGreaterEqual(len(calls), 2, "101 ids must make at least 2 calls")
        for call in calls:
            keys = call[1]['RequestItems']['t']['Keys']
            self.assertLessEqual(len(keys), 100,
                                 f"a single call had {len(keys)} keys (max 100)")

    def test_cache_hit_avoids_refetch(self):
        """R3: cached entry is reused; a second call for the same id skips BatchGet."""
        vls._snapshot_cache.clear()
        resource = self._resource({'V1': {'vehicleId': 'V1', 'odometer': {'value': 100}}})
        _now = [0.0]  # frozen clock

        def _time():
            return _now[0]

        vls.cached_snapshot_data(lambda: resource, 't', ['V1'], now=_time)
        first_count = resource.batch_get_item.call_count

        vls.cached_snapshot_data(lambda: resource, 't', ['V1'], now=_time)
        second_count = resource.batch_get_item.call_count

        self.assertEqual(first_count, second_count,
                         "cache hit must not trigger another BatchGetItem call")
        vls._snapshot_cache.clear()

    def test_cache_expires_after_ttl(self):
        """R4: cache entry expires after TTL_S seconds and refetches.

        Must use a fixed time value, not vls._SNAPSHOT_CACHE_TTL_S + 1:
        using the constant would adapt to the mutant's 10**12 value and survive.
        The real TTL is 300 s; advancing by 301 s catches a mutation to a
        larger constant.
        """
        vls._snapshot_cache.clear()
        resource = self._resource({'V1': {'vehicleId': 'V1', 'odometer': {'value': 100}}})
        _now = [0.0]

        def _time():
            return _now[0]

        vls.cached_snapshot_data(lambda: resource, 't', ['V1'], now=_time)
        first_count = resource.batch_get_item.call_count

        _now[0] = 301.0  # Fixed: 301 s > real 300 s TTL; < mutant 10**12 TTL
        vls.cached_snapshot_data(lambda: resource, 't', ['V1'], now=_time)
        second_count = resource.batch_get_item.call_count

        self.assertGreater(second_count, first_count,
                           "after 301 s the cache must expire and refetch "
                           "(mutant S2-16 makes TTL = 10**12 → never expires)")
        vls._snapshot_cache.clear()

    def test_projection_is_exactly_vehicleid_odometer_service(self):
        """R7/S2: ProjectionExpression and ExpressionAttributeNames must be exact.

        S2 fix: assert projection field list and ExpressionAttributeNames by equality.
        Mutant N18: adds 'batteryCharge' to projection → equality fails (caught).
        """
        resource = MagicMock()
        resource.batch_get_item.return_value = {'Responses': {'t': []}, 'UnprocessedKeys': {}}
        vls.batch_get_snapshots(resource, 't', ['V1'])
        call_kw = resource.batch_get_item.call_args[1]
        ri = call_kw['RequestItems']['t']
        proj = ri['ProjectionExpression']
        expr_names = ri.get('ExpressionAttributeNames', {})
        # S2: exact field list
        self.assertEqual(
            set(proj.replace(' ', '').split(',')),
            {'vehicleId', 'odometer', '#svc'},
            f"ProjectionExpression must be exactly 'vehicleId, odometer, #svc'; got {proj!r}. "
            "S2/N18 mutant: extra field added."
        )
        self.assertEqual(
            expr_names,
            {'#svc': 'service'},
            f"ExpressionAttributeNames must be exactly {{'#svc': 'service'}}; got {expr_names!r}"
        )


# ── W5: R5 feedLastMsgAt + R6 asOf end-of-day + R9 source normalisation ─────
# These are route-level properties; see test_vehicle_detail_snapshot.py

# ── W5: S2-14, S2-15, S2-16, S2-17 mutants are now all guarded by the above.


# ── W6/N12: backoff between retries is tested ─────────────────────────────────

class BackoffBetweenRetriesTest(unittest.TestCase):
    """W6/N12: exponential backoff (0.1 s, 0.2 s) must fire between retries.

    N12 mutant: replaces ``_time.sleep(wait)`` with ``pass`` → no sleep,
    no backoff → test fails because sleep was never called.
    """

    def test_backoff_called_between_retries(self):
        """N12: time.sleep is called with 0.1 and 0.2 on two retries."""
        import time as _time_module
        resource = MagicMock()
        # First call: all keys unprocessed; second call: still unprocessed;
        # third call: still unprocessed → RuntimeError raised after 3 retries.
        resource.batch_get_item.side_effect = [
            {'Responses': {'t': []},
             'UnprocessedKeys': {'t': {'Keys': [{'vehicleId': 'V1'}]}}},
            {'Responses': {'t': []},
             'UnprocessedKeys': {'t': {'Keys': [{'vehicleId': 'V1'}]}}},
            {'Responses': {'t': []},
             'UnprocessedKeys': {'t': {'Keys': [{'vehicleId': 'V1'}]}}},
        ]
        with self.assertRaises(RuntimeError):
            with patch.object(_time_module, 'sleep') as mock_sleep:
                vls.batch_get_snapshots(resource, 't', ['V1'])
        # Should have been called twice: once for wait=0.1, once for wait=0.2
        sleep_calls = [c[0][0] for c in mock_sleep.call_args_list]
        self.assertIn(0.1, sleep_calls,
                      f"sleep(0.1) must be called on first retry; got {sleep_calls}")
        self.assertIn(0.2, sleep_calls,
                      f"sleep(0.2) must be called on second retry; got {sleep_calls}")


# ── W6/N15: failing BatchGetItem gives null needsService/avgMileage ───────────

class SnapshotBatchFailRouteTest(unittest.TestCase):
    """W6/N15: when batch_get_item raises, summary.needsService and avgMileage are null.

    N15 mutant: ``snapshots_attempted = _snapshots_list is not None``
    (instead of ``bool(_snap_table_name_list)``).
    When batch_get_item raises, _snapshots_list is None but _snap_table_name_list
    is non-empty → mutant says snapshots_attempted=False → figures silently revert
    to alerts-only (non-null), hiding the snapshot failure.
    With the correct code: snapshots_attempted=True even when the call failed,
    so the summarize function properly null-s out the figures.
    """

    def setUp(self):
        vls._snapshot_cache.clear()
        vls._alerts_cache.update({'at': 0.0, 'ids': None})

    def tearDown(self):
        vls._snapshot_cache.clear()

    def test_batch_get_item_raises_gives_null_needs_service(self):
        """N15: when BatchGetItem raises, needsService and avgMileage must be null."""
        vehicles = [_vehicle(n) for n in range(1, 4)]
        alerts = []  # no alerts either

        class _RaisingDdb:
            def Table(self, name):
                if name == os.environ.get('VEHICLES_TABLE_NAME'):
                    return _FakeTable(vehicles)
                if name == os.environ.get('MAINTENANCE_ALERTS_TABLE_NAME'):
                    return _FakeTable(alerts)
                return MagicMock()

            def batch_get_item(self, **_kw):
                raise RuntimeError("DynamoDB BatchGetItem: simulated failure")

        fake_ddb = _RaisingDdb()

        event = {
            'httpMethod': 'GET',
            'path': '/api/v1/vehicles',
            'body': None,
            'requestContext': {'authorizer': {'claims': {
                'email': 'a@b.com', 'cognito:groups': 'platform-admin',
            }}},
            'queryStringParameters': {},
            'pathParameters': None,
            'headers': {},
        }
        patches = [
            patch.object(index, 'dynamodb', fake_ddb),
            patch.object(index, '_get_redis', return_value=None),
            patch.dict(os.environ, {'VEHICLE_SNAPSHOT_TABLE_NAME': 'test-snap-fail'}),
        ]
        for p in patches:
            p.start()
        try:
            resp = index.handler(event, {})
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(resp['statusCode'], 200)
        body = json.loads(resp['body'])
        summary = body.get('summary', {})
        self.assertIsNone(
            summary.get('needsService'),
            f"needsService must be null when BatchGetItem raises; "
            f"got {summary.get('needsService')!r}. N15 mutant."
        )
        self.assertIsNone(
            summary.get('avgMileage'),
            f"avgMileage must be null when BatchGetItem raises; "
            f"got {summary.get('avgMileage')!r}. N15 mutant."
        )

