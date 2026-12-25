"""GET /api/v1/vehicles/{vehicleId}/findings — AVX health findings read through
main_api (spec 2026-09-30-cms-vehicle-detail-ia, Task 5.3.alt), plus the
fleet-scope guard added to GET /api/v1/vehicles/{vehicleId}/trips (Task 5.2b).

Properties under test:
  * "no findings" (`findingsStatus: "ok"`, empty list) only when every row for the
    VIN was read; a read error, a capped read, a malformed matching row or a vehicle
    with no VIN is `"unavailable"` with a `reason`, and the bodies differ;
  * only this vehicle's unexpired findings, and none stamped with another fleet;
  * no scope or storage attribute leaves the route;
  * `computedAt` is the stored value or null, never the request time;
  * scoped callers outside the vehicle's fleet are refused before AVX's table is read.

Run from ``modules/cms_ui/source/handlers/main_api/``::

    python3 -m pytest test_findings_proxy.py -v
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')
os.environ.setdefault('SAFETY_EVENTS_TABLE_NAME', 'test-safety-events')
os.environ.setdefault('VEHICLES_TABLE_NAME', 'test-vehicles')
os.environ.setdefault('FLEETS_TABLE_NAME', 'test-fleets')
os.environ.setdefault('DASHBOARD_METRICS_CACHE_TABLE', 'test-cache')
os.environ.setdefault('DRIVERS_TABLE_NAME', 'test-drivers')
os.environ.setdefault('SERVICE_HISTORY_TABLE_NAME', 'test-service-history')
os.environ.setdefault('FLEET_ENROLLMENT_TABLE_NAME', 'test-enrollment')
os.environ.setdefault('TRIPS_TABLE_NAME', 'test-trips')
os.environ.setdefault('USER_POOL_ID', 'us-east-1_EXAMPLE')

boto3_stub = MagicMock()
boto3_stub.resource = MagicMock(return_value=MagicMock())
boto3_stub.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', boto3_stub)
cache_stub = MagicMock()
cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', cache_stub)
sys.modules.setdefault('event_catalog_helper', MagicMock())

import index  # noqa: E402
import avx_findings  # noqa: E402

INDEX_FILE = os.path.join(SCRIPT_DIR, 'index.py')
FINDINGS_TABLE = 'test-avx-findings'
NOW = datetime(2026, 10, 1, 12, 0, 0, tzinfo=timezone.utc)
NOW_ISO = '2026-10-01T12:00:00Z'

IN_FLEET = {'vehicleId': 'MRDN0000000000015', 'vin': 'MRDN0000000000015', 'fleetId': 'FLEET-A'}
NO_VIN = {'vehicleId': 'VEH-NO-VIN', 'fleetId': 'FLEET-A'}
FLEETLESS = {'vehicleId': 'VEH-FLEETLESS', 'vin': 'MRDN0000000000099'}
OTHER_FLEET = {'vehicleId': 'MRDN0000000000007', 'vin': 'MRDN0000000000007', 'fleetId': 'FLEET-B'}
VEHICLES = {v['vehicleId']: v for v in (IN_FLEET, NO_VIN, FLEETLESS, OTHER_FLEET)}

STORAGE_ONLY = ('owner_id', 'scope', 'fleet_id', 'vehicle_id', 'vin', 'finding_key',
                'inputs_hash', 'audit_trail', 'cost_usd', 'tokens_used', 'dealership_id',
                'district_id')


def _finding(**over):
    row = {
        'finding_id': 'FIND-1',
        'finding_kind': 'health.diagnostics',
        'headline': 'Vehicle diagnostics: 3 fault codes are active',
        'detail': '3 fault codes are active on this vehicle.',
        'severity': 'soon',
        'confidence': 'high',
        'computed_at': '2026-10-01T11:50:00Z',
        'expires_at': '2026-10-01T12:20:00Z',
        'agent_id': 'agent-2-vehicle-health',
        'agent_version': '0.1.0',
        'evidence': [{'kind': 'cms.dtc.active', 'source': 'cms.dtc_history', 'source_ref': 'dtc:P0300',
                      'value': {'code': 'P0300', 'level': Decimal('1')}, 'computed_at': '2026-10-01T11:50:00Z',
                      'provenance': 'live'}],
        'vin': IN_FLEET['vin'],
        'scope': {'vin': IN_FLEET['vin']},
        'fleet_id': 'FLEET-A',
        'vehicle_id': 'MRDN0000000000015',
        'owner_id': 'CUST-004000DD',
        'finding_key': 'k', 'inputs_hash': 'h', 'audit_trail': [{'at': 'x'}],
        'cost_usd': Decimal('0'), 'tokens_used': Decimal('0'),
    }
    row.update(over)
    return {k: v for k, v in row.items() if v is not _DROP}


_DROP = object()


def _claims(groups, fleet_ids=None):
    c = {'email': 'user@example.com', 'custom:tenantId': 'test-tenant', 'cognito:groups': groups}
    if fleet_ids is not None:
        c['custom:fleetIds'] = fleet_ids
    return c


ADMIN = _claims('platform-admin')
VIEWER = _claims('fleet-viewer')
OPERATOR_A = _claims('fleet-operator', 'FLEET-A')


def _event(path, claims):
    return {
        'httpMethod': 'GET', 'path': path, 'body': None,
        'requestContext': {'authorizer': {'claims': claims}},
        'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
    }


def _findings_table(items=None, pages=None, error=None):
    t = MagicMock()
    if error is not None:
        t.query.side_effect = error
    elif pages is not None:
        t.query.side_effect = pages
    else:
        t.query.return_value = {'Items': list(items or [])}
    return t


def _dynamo(findings_table, other=None):
    vehicles = MagicMock()
    vehicles.get_item.side_effect = lambda Key, **_kw: (
        {'Item': VEHICLES[Key['vehicleId']]} if Key['vehicleId'] in VEHICLES else {}
    )
    other = other or MagicMock()

    def table(name):
        if name == os.environ['VEHICLES_TABLE_NAME']:
            return vehicles
        if name == FINDINGS_TABLE:
            return findings_table
        return other

    d = MagicMock()
    d.Table.side_effect = table
    return d


class _Route(unittest.TestCase):
    def _get(self, vehicle_id, claims=ADMIN, table=None, env=None):
        table = table if table is not None else _findings_table([])
        environ = {'AVX_FINDINGS_TABLE_NAME': FINDINGS_TABLE} if env is None else env
        with patch.object(index, 'dynamodb', _dynamo(table)), \
                patch.dict(os.environ, environ, clear=False), \
                patch.object(avx_findings, 'datetime', _FixedDatetime):
            if env is not None and 'AVX_FINDINGS_TABLE_NAME' not in env:
                os.environ.pop('AVX_FINDINGS_TABLE_NAME', None)
            resp = index.handler(_event(f'/api/v1/vehicles/{vehicle_id}/findings', claims), {})
        return resp['statusCode'], json.loads(resp['body'])


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):  # noqa: D401 - test clock
        return NOW if tz is None else NOW.astimezone(tz)


class TestFindingsRoute(_Route):
    def test_vehicle_with_a_finding(self):
        status, body = self._get(IN_FLEET['vehicleId'], table=_findings_table([_finding()]))
        self.assertEqual(status, 200)
        self.assertEqual(body['findingsStatus'], 'ok')
        self.assertEqual(body['sourcesChecked'], ['avx-findings'])
        self.assertEqual(body['vehicleId'], IN_FLEET['vehicleId'])
        self.assertEqual([f['findingId'] for f in body['findings']], ['FIND-1'])
        f = body['findings'][0]
        self.assertEqual(f['headline'], 'Vehicle diagnostics: 3 fault codes are active')
        self.assertEqual(f['severity'], 'soon')
        self.assertEqual(f['computedAt'], '2026-10-01T11:50:00Z')
        self.assertEqual(f['evidence'][0]['sourceRef'], 'dtc:P0300')
        self.assertEqual(f['evidence'][0]['value'], {'code': 'P0300', 'level': 1})
        self.assertNotIn('reason', body)

    def test_queries_the_vins_partition_not_the_vehicle_id(self):
        t = _findings_table([])
        self._get(IN_FLEET['vehicleId'], table=t)
        kwargs = t.query.call_args.kwargs
        self.assertEqual(kwargs['IndexName'], 'by_vin')
        self.assertEqual(kwargs['ExpressionAttributeValues'], {':vin': IN_FLEET['vin']})

    def test_no_findings_names_source_and_time(self):
        status, body = self._get(IN_FLEET['vehicleId'], table=_findings_table([]))
        self.assertEqual(status, 200)
        self.assertEqual(body['findingsStatus'], 'ok')
        self.assertEqual(body['findings'], [])
        self.assertEqual(body['checkedAt'], NOW_ISO)
        self.assertNotIn('reason', body)

    def test_read_error_is_unavailable_not_clear(self):
        t = _findings_table(error=RuntimeError('ResourceNotFoundException'))
        status, body = self._get(IN_FLEET['vehicleId'], table=t)
        self.assertEqual(status, 200)
        self.assertEqual(body['findingsStatus'], 'unavailable')
        self.assertEqual(body['reason'], 'findings_unreadable')
        self.assertEqual(body['findings'], [])

    def test_unavailable_and_clear_bodies_differ(self):
        _, clear = self._get(IN_FLEET['vehicleId'], table=_findings_table([]))
        _, down = self._get(IN_FLEET['vehicleId'], table=_findings_table(error=RuntimeError('x')))
        self.assertNotEqual(clear['findingsStatus'], down['findingsStatus'])

    def test_every_page_is_read(self):
        pages = [
            {'Items': [_finding(finding_id='FIND-1')], 'LastEvaluatedKey': {'finding_id': 'FIND-1'}},
            {'Items': [_finding(finding_id='FIND-2')]},
        ]
        status, body = self._get(IN_FLEET['vehicleId'], table=_findings_table(pages=pages))
        self.assertEqual(body['findingsStatus'], 'ok')
        self.assertEqual(sorted(f['findingId'] for f in body['findings']), ['FIND-1', 'FIND-2'])

    def test_the_cursor_is_passed_on(self):
        # Without ExclusiveStartKey, real DynamoDB repeats page 1 until the cap.
        pages = [
            {'Items': [_finding(finding_id='FIND-1')], 'LastEvaluatedKey': {'finding_id': 'FIND-1', 'vin': 'V'}},
            {'Items': [_finding(finding_id='FIND-2')]},
        ]
        t = _findings_table(pages=pages)
        self._get(IN_FLEET['vehicleId'], table=t)
        first, second = t.query.call_args_list
        self.assertNotIn('ExclusiveStartKey', first.kwargs)
        self.assertEqual(second.kwargs['ExclusiveStartKey'], {'finding_id': 'FIND-1', 'vin': 'V'})

    def test_read_error_after_the_first_page_is_unavailable_not_partial(self):
        pages = [
            {'Items': [_finding(finding_id='FIND-1')], 'LastEvaluatedKey': {'finding_id': 'FIND-1'}},
            RuntimeError('ProvisionedThroughputExceededException'),
        ]
        status, body = self._get(IN_FLEET['vehicleId'], table=_findings_table(pages=pages))
        self.assertEqual(body['findingsStatus'], 'unavailable')
        self.assertEqual(body['reason'], 'findings_unreadable')
        self.assertEqual(body['findings'], [])

    def test_page_cap_withholds_the_answer(self):
        endless = [{'Items': [], 'LastEvaluatedKey': {'finding_id': f'F{i}'}} for i in range(avx_findings.MAX_PAGES)]
        status, body = self._get(IN_FLEET['vehicleId'], table=_findings_table(pages=endless))
        self.assertEqual(body['findingsStatus'], 'unavailable')
        self.assertEqual(body['reason'], 'findings_incomplete')

    def test_vehicle_without_vin_is_unavailable(self):
        t = _findings_table([_finding()])
        status, body = self._get(NO_VIN['vehicleId'], table=t)
        self.assertEqual(body['findingsStatus'], 'unavailable')
        self.assertEqual(body['reason'], 'vehicle_has_no_vin')
        t.query.assert_not_called()

    def test_unconfigured_stage_is_unavailable(self):
        status, body = self._get(IN_FLEET['vehicleId'], env={'DEPLOYMENT_STAGE': ''})
        self.assertEqual(body['findingsStatus'], 'unavailable')
        self.assertEqual(body['reason'], 'findings_unreadable')

    def test_malformed_matching_row_is_unavailable(self):
        t = _findings_table([_finding(finding_id='FIND-OK'), _finding(finding_id='FIND-BAD', headline=_DROP)])
        status, body = self._get(IN_FLEET['vehicleId'], table=t)
        self.assertEqual(body['findingsStatus'], 'unavailable')
        self.assertEqual(body['findings'], [])

    def test_expired_finding_is_hidden(self):
        t = _findings_table([_finding(finding_id='OLD', expires_at='2026-10-01T11:59:59Z'),
                             _finding(finding_id='EDGE', expires_at=NOW_ISO),
                             _finding(finding_id='LIVE')])
        _, body = self._get(IN_FLEET['vehicleId'], table=t)
        self.assertEqual([f['findingId'] for f in body['findings']], ['LIVE'])

    def test_finding_without_expiry_is_shown(self):
        _, body = self._get(IN_FLEET['vehicleId'], table=_findings_table([_finding(expires_at=_DROP)]))
        self.assertEqual(len(body['findings']), 1)
        self.assertIsNone(body['findings'][0]['expiresAt'])

    def test_finding_stamped_with_another_fleet_is_hidden(self):
        t = _findings_table([_finding(finding_id='MINE'), _finding(finding_id='THEIRS', fleet_id='FLEET-B'),
                             _finding(finding_id='UNSTAMPED', fleet_id=_DROP)])
        _, body = self._get(IN_FLEET['vehicleId'], table=t)
        self.assertEqual(sorted(f['findingId'] for f in body['findings']), ['MINE', 'UNSTAMPED'])

    def test_other_fleet_finding_hidden_from_unscoped_callers_too(self):
        t = _findings_table([_finding(finding_id='THEIRS', fleet_id='FLEET-B')])
        _, body = self._get(IN_FLEET['vehicleId'], VIEWER, table=t)
        self.assertEqual(body['findings'], [])

    def test_row_for_a_different_vin_is_hidden(self):
        t = _findings_table([_finding(finding_id='STRAY', vin='MRDN0000000000016')])
        _, body = self._get(IN_FLEET['vehicleId'], table=t)
        self.assertEqual(body['findings'], [])

    def test_no_storage_attribute_is_returned(self):
        _, body = self._get(IN_FLEET['vehicleId'], table=_findings_table([_finding()]))
        f = body['findings'][0]
        snake = {'finding_id', 'finding_kind', 'computed_at', 'expires_at', 'agent_id', 'agent_version'}
        for key in STORAGE_ONLY + tuple(snake):
            self.assertNotIn(key, f, key)
        self.assertNotIn('CUST-004000DD', json.dumps(body))
        self.assertEqual(set(f['evidence'][0]), {'kind', 'source', 'sourceRef', 'value', 'computedAt'})

    def test_missing_computed_at_is_null_not_now(self):
        _, body = self._get(IN_FLEET['vehicleId'], table=_findings_table([_finding(computed_at=_DROP)]))
        self.assertIsNone(body['findings'][0]['computedAt'])
        self.assertNotIn(NOW_ISO, json.dumps(body['findings']))

    def test_evidence_is_capped_with_a_total(self):
        ev = [{'kind': 'adp.tires.replacement_flagged', 'value': str(i % 2 == 0)} for i in range(240)]
        _, body = self._get(IN_FLEET['vehicleId'], table=_findings_table([_finding(evidence=ev)]))
        f = body['findings'][0]
        self.assertEqual(len(f['evidence']), avx_findings.MAX_EVIDENCE)
        self.assertEqual(f['evidenceTotal'], 240)

    def test_most_severe_first_then_most_recent(self):
        t = _findings_table([
            _finding(finding_id='ROUTINE', severity='routine', computed_at='2026-10-01T11:59:00Z'),
            _finding(finding_id='SOON-OLD', severity='soon', computed_at='2026-09-25T00:00:00Z'),
            _finding(finding_id='ATTN', severity='attention', computed_at='2026-09-24T00:00:00Z'),
            _finding(finding_id='SOON-NEW', severity='soon', computed_at='2026-10-01T11:00:00Z'),
        ])
        _, body = self._get(IN_FLEET['vehicleId'], table=t)
        self.assertEqual([f['findingId'] for f in body['findings']], ['ATTN', 'SOON-NEW', 'SOON-OLD', 'ROUTINE'])

    def test_all_five_schema_severities_rank_and_unknown_is_last(self):
        t = _findings_table([
            _finding(finding_id='ODD', severity='weird'),
            _finding(finding_id='INFO', severity='informational'),
            _finding(finding_id='P0', severity='p0'),
            _finding(finding_id='ROUTINE', severity='routine'),
            _finding(finding_id='ATTN', severity='attention'),
        ])
        _, body = self._get(IN_FLEET['vehicleId'], table=t)
        self.assertEqual([f['findingId'] for f in body['findings']], ['P0', 'ATTN', 'ROUTINE', 'INFO', 'ODD'])


class TestFindingsFleetScope(_Route):
    def test_operator_in_fleet_is_allowed(self):
        status, body = self._get(IN_FLEET['vehicleId'], OPERATOR_A, _findings_table([_finding()]))
        self.assertEqual(status, 200)
        self.assertEqual(len(body['findings']), 1)

    def test_operator_on_other_fleet_is_denied_before_the_table_is_read(self):
        t = _findings_table([_finding()])
        status, body = self._get(OTHER_FLEET['vehicleId'], OPERATOR_A, t)
        self.assertEqual(status, 403)
        self.assertNotIn('findings', body)
        t.query.assert_not_called()

    def test_scoped_caller_cannot_probe_vehicle_existence(self):
        t = _findings_table([])
        status, _ = self._get('VEH-DOES-NOT-EXIST', OPERATOR_A, t)
        self.assertEqual(status, 403)
        t.query.assert_not_called()

    def test_scoped_caller_denied_on_a_vehicle_with_no_fleet(self):
        # The vehicle exists, so only the fleetless branch can deny it.
        t = _findings_table([_finding(vin=FLEETLESS['vin'], fleet_id=_DROP)])
        status, _ = self._get(FLEETLESS['vehicleId'], OPERATOR_A, t)
        self.assertEqual(status, 403)
        t.query.assert_not_called()

    def test_unscoped_caller_gets_404_for_unknown_vehicle(self):
        status, _ = self._get('VEH-DOES-NOT-EXIST', VIEWER)
        self.assertEqual(status, 404)

    def test_admin_is_unscoped(self):
        t = _findings_table([_finding(vin=OTHER_FLEET['vin'], fleet_id='FLEET-B')])
        status, body = self._get(OTHER_FLEET['vehicleId'], ADMIN, t)
        self.assertEqual(status, 200)
        self.assertEqual(len(body['findings']), 1)

    def test_exactly_one_handler_per_route(self):
        src = open(INDEX_FILE, encoding='utf-8').read()
        for suffix in ('/findings', '/trips'):
            pattern = f"path.startswith('/api/v1/vehicles/') and path.endswith('{suffix}') and method == 'GET'"
            self.assertEqual(src.count(pattern), 1, suffix)


class TestTableName(unittest.TestCase):
    def test_derived_from_stage(self):
        self.assertEqual(avx_findings.table_name({'DEPLOYMENT_STAGE': 'staging'}), 'vsa-staging-avx-findings')

    def test_override_wins(self):
        self.assertEqual(avx_findings.table_name({'DEPLOYMENT_STAGE': 'staging', 'AVX_FINDINGS_TABLE_NAME': 't'}), 't')

    def test_no_stage_is_none(self):
        self.assertIsNone(avx_findings.table_name({}))


class TestTripsFleetScope(unittest.TestCase):
    """Task 5.2b: GET /vehicles/{id}/trips had no fleet-scope guard."""

    def _get(self, vehicle_id, claims):
        other = MagicMock()
        other.get_item.return_value = {}
        other.query.return_value = {'Items': [], 'Count': 0}
        with patch.object(index, 'dynamodb', _dynamo(MagicMock(), other)):
            resp = index.handler(_event(f'/api/v1/vehicles/{vehicle_id}/trips', claims), {})
        return resp['statusCode'], other

    def test_operator_on_other_fleet_is_denied_before_any_read(self):
        status, other = self._get(OTHER_FLEET['vehicleId'], OPERATOR_A)
        self.assertEqual(status, 403)
        other.get_item.assert_not_called()
        other.query.assert_not_called()

    def test_operator_on_unknown_vehicle_is_denied(self):
        status, other = self._get('VEH-DOES-NOT-EXIST', OPERATOR_A)
        self.assertEqual(status, 403)
        other.query.assert_not_called()

    def test_operator_on_vehicle_with_no_fleet_is_denied(self):
        status, other = self._get(FLEETLESS['vehicleId'], OPERATOR_A)
        self.assertEqual(status, 403)
        other.query.assert_not_called()

    def test_operator_in_fleet_reaches_the_trips_table(self):
        status, other = self._get(IN_FLEET['vehicleId'], OPERATOR_A)
        self.assertNotEqual(status, 403)
        self.assertTrue(other.query.called or other.get_item.called)

    def test_admin_is_unscoped(self):
        status, other = self._get(OTHER_FLEET['vehicleId'], ADMIN)
        self.assertNotEqual(status, 403)


class TestTripDetailFleetScope(unittest.TestCase):
    """Task 5.2b (PO addition): GET /vehicles/{id}/trips/{tripId} authorizes on the
    trip's own vehicle, read after the lookup, not on the vehicle named in the URL."""

    def _get(self, url_vehicle, trip_vehicle, claims, found=True):
        other = MagicMock()
        other.get_item.return_value = {}
        trip = {'tripId': 'TRIP-1', 'vehicleId': trip_vehicle, 'startTime': 1, 'endTime': 2}
        other.query.return_value = {'Items': [trip] if found else []}
        with patch.object(index, 'dynamodb', _dynamo(MagicMock(), other)):
            resp = index.handler(_event(f'/api/v1/vehicles/{url_vehicle}/trips/TRIP-1', claims), {})
        return resp['statusCode']

    def test_url_naming_an_in_fleet_vehicle_does_not_authorize_another_fleets_trip(self):
        self.assertEqual(self._get(IN_FLEET['vehicleId'], OTHER_FLEET['vehicleId'], OPERATOR_A), 403)

    def test_trip_on_other_fleet_is_denied(self):
        self.assertEqual(self._get(OTHER_FLEET['vehicleId'], OTHER_FLEET['vehicleId'], OPERATOR_A), 403)

    def test_trip_on_a_fleetless_vehicle_is_denied(self):
        self.assertEqual(self._get(FLEETLESS['vehicleId'], FLEETLESS['vehicleId'], OPERATOR_A), 403)

    def test_trip_on_an_unknown_vehicle_is_denied(self):
        self.assertEqual(self._get(IN_FLEET['vehicleId'], 'VEH-DOES-NOT-EXIST', OPERATOR_A), 403)

    def test_scoped_caller_cannot_probe_trip_ids(self):
        self.assertEqual(self._get(IN_FLEET['vehicleId'], None, OPERATOR_A, found=False), 403)

    def test_unscoped_caller_still_gets_404_for_a_missing_trip(self):
        self.assertEqual(self._get(IN_FLEET['vehicleId'], None, ADMIN, found=False), 404)

    # The stubbed tables return MagicMocks past the guard, so the response body
    # cannot serialise; these assert only that the guard let the caller through.
    def test_operator_reads_own_fleets_trip(self):
        self.assertNotEqual(self._get(IN_FLEET['vehicleId'], IN_FLEET['vehicleId'], OPERATOR_A), 403)

    def test_admin_reads_any_trip(self):
        self.assertNotEqual(self._get(OTHER_FLEET['vehicleId'], OTHER_FLEET['vehicleId'], ADMIN), 403)

    def test_exactly_one_trip_detail_handler(self):
        src = open(INDEX_FILE, encoding='utf-8').read()
        self.assertEqual(src.count("path.startswith('/api/v1/vehicles/') and '/trips/' in path and method == 'GET'"), 1)


class TestSafetyEventSeverity(unittest.TestCase):
    """Task 6.6: GET /vehicles/{id}/safety-events returns severity as-is.
    A row with no severity field must come back as null, not 'medium'.
    Only this route is in scope; other routes that default severity are not changed.
    Mutation: restore item.get('severity', 'medium') -> the null test fails.
    """
    def _get_events(self, se_items, vehicle_id=IN_FLEET['vehicleId'], claims=ADMIN):
        """Call the safety-events route with a stubbed DynamoDB table."""
        vehicles_table = MagicMock()
        vehicles_table.get_item.side_effect = lambda Key, **_kw: (
            {'Item': VEHICLES[Key['vehicleId']]} if Key['vehicleId'] in VEHICLES else {}
        )
        se_table = MagicMock()
        se_table.scan.return_value = {'Items': se_items}
        other_table = MagicMock()
        other_table.get_item.return_value = {}

        def table(name):
            if name == os.environ.get('VEHICLES_TABLE_NAME', 'test-vehicles'):
                return vehicles_table
            if name == os.environ.get('SAFETY_EVENTS_TABLE_NAME', 'test-safety-events'):
                return se_table
            return other_table

        d = MagicMock()
        d.Table.side_effect = table
        with patch.object(index, 'dynamodb', d):
            resp = index.handler(
                _event(f'/api/v1/vehicles/{vehicle_id}/safety-events', claims), {}
            )
        return resp['statusCode'], json.loads(resp['body'])

    def test_event_with_no_severity_field_returns_null(self):
        """A DynamoDB row that has no severity key must produce severity: null."""
        row = {'eventId': 'E-1', 'vehicleId': IN_FLEET['vehicleId'], 'eventType': 'hard_braking', 'timestamp': 1727784000}
        # row has no 'severity' key at all
        self.assertNotIn('severity', row)
        status, body = self._get_events([row])
        self.assertEqual(status, 200)
        events = body.get('events', [])
        self.assertEqual(len(events), 1)
        # Must be null (Python None), not 'medium'
        self.assertIsNone(events[0]['severity'], "missing severity must be null, not 'medium'")

    def test_event_with_severity_field_returns_it(self):
        row = {'eventId': 'E-2', 'vehicleId': IN_FLEET['vehicleId'], 'eventType': 'speeding', 'severity': 'high', 'timestamp': 1727784001}
        status, body = self._get_events([row])
        self.assertEqual(status, 200)
        self.assertEqual(body['events'][0]['severity'], 'high')

    def test_route_does_not_default_severity_to_medium(self):
        """Source guard: the only severity default on the safety-events route must be
        absent (not 'medium'). Other routes defaulting severity are out of scope."""
        src = open(INDEX_FILE, encoding='utf-8').read()
        # Find the safety-events handler section
        handler_start = src.index("path.startswith('/api/v1/vehicles/') and path.endswith('/safety-events')")
        # Find the next handler boundary (the safety-alerts route that follows)
        handler_end = src.index("path.startswith('/api/v1/vehicles/') and path.endswith('/safety-alerts')", handler_start)
        section = src[handler_start:handler_end]
        # No default of 'medium' in this handler
        self.assertNotIn("'severity', 'medium'", section, "severity must not default to 'medium' in the safety-events handler")


if __name__ == '__main__':
    unittest.main()
