"""Plain fault text on the DTC and maintenance-alert read routes (dtc_text.py).

Issue: issues/2026-11-11-dl1-n1-diagnostics-session-detail/ (C2). The UDS fault path stores
"DTC C0035 reported via UDS 0x19 on signal_901" as the code's description; the routes show
the event catalog's description instead.

Mutants (each caught by the named test):
  M1 regex start anchor dropped (re.search)        -> test_text_that_only_contains_the_phrase_is_kept
  M2 code check dropped (any code's text replaced) -> test_text_naming_another_code_is_kept
  M3 failed catalog read cached                    -> test_failed_catalog_read_is_not_cached
  M4 /dtcs route call removed                      -> test_dtcs_route_returns_catalog_description
  M5 vehicle alerts route call removed             -> test_vehicle_alerts_route_returns_catalog_description
  M6 fleet alerts route call removed               -> test_fleet_alerts_route_returns_catalog_description

Run from modules/cms_ui/source/handlers/main_api/: python3 -m pytest test_dtc_text.py -q
"""
from __future__ import annotations

import json
import os
import sys
import unittest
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
os.environ.setdefault('USER_POOL_ID', 'us-east-1_EXAMPLE')
os.environ.setdefault('MAINTENANCE_ALERTS_TABLE_NAME', 'test-maintenance-alerts')

boto3_stub = MagicMock()
boto3_stub.resource = MagicMock(return_value=MagicMock())
boto3_stub.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', boto3_stub)
cache_stub = MagicMock()
cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', cache_stub)

import dtc_text  # noqa: E402
import index  # noqa: E402

_UDS = 'DTC C0035 reported via UDS 0x19 on signal_901'
_PLAIN = 'Left-front wheel speed sensor circuit issue — ABS degraded'
_CATALOG_TABLE = 'test-event-catalog'


def _catalog_table(items=None, pages=None):
    t = MagicMock()
    if pages is not None:
        t.scan.side_effect = pages
    else:
        t.scan.return_value = {'Items': items if items is not None else [
            {'dtc_code': 'C0035', 'description': _PLAIN},
            {'dtc_code': 'P0420', 'description': 'Catalytic converter efficiency below threshold'},
        ]}
    return t


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class TestPlainFaultText(unittest.TestCase):
    def setUp(self):
        dtc_text._reset_cache_for_tests()

    def test_uds_text_becomes_catalog_description(self):
        rows = [{'code': 'C0035', 'description': _UDS}]
        dtc_text.plain_fault_text(rows, 'code', 'description', lambda: _catalog_table())
        self.assertEqual(rows[0]['description'], _PLAIN)

    def test_unknown_signal_name_form_is_replaced_too(self):
        rows = [{'code': 'C0035', 'description': 'DTC C0035 reported via UDS 0x19 on unknown'}]
        dtc_text.plain_fault_text(rows, 'code', 'description', lambda: _catalog_table())
        self.assertEqual(rows[0]['description'], _PLAIN)

    def test_other_text_is_kept_and_catalog_not_read(self):
        table = _catalog_table()
        rows = [{'code': 'C0035', 'description': 'Brake pads worn below threshold'}]
        dtc_text.plain_fault_text(rows, 'code', 'description', lambda: table)
        self.assertEqual(rows[0]['description'], 'Brake pads worn below threshold')
        table.scan.assert_not_called()

    def test_text_that_only_contains_the_phrase_is_kept(self):
        text = 'Technician note: ' + _UDS
        rows = [{'code': 'C0035', 'description': text}]
        dtc_text.plain_fault_text(rows, 'code', 'description', lambda: _catalog_table())
        self.assertEqual(rows[0]['description'], text)

    def test_text_naming_another_code_is_kept(self):
        rows = [{'code': 'P0420', 'description': _UDS}]
        dtc_text.plain_fault_text(rows, 'code', 'description', lambda: _catalog_table())
        self.assertEqual(rows[0]['description'], _UDS)

    def test_code_missing_from_catalog_keeps_text(self):
        text = 'DTC P1B16 reported via UDS 0x19 on signal_77'
        rows = [{'code': 'P1B16', 'description': text}]
        dtc_text.plain_fault_text(rows, 'code', 'description', lambda: _catalog_table())
        self.assertEqual(rows[0]['description'], text)

    def test_failed_catalog_read_is_not_cached(self):
        broken = MagicMock()
        broken.scan.side_effect = RuntimeError('AccessDenied')
        rows = [{'code': 'C0035', 'description': _UDS}]
        dtc_text.plain_fault_text(rows, 'code', 'description', lambda: broken)
        self.assertEqual(rows[0]['description'], _UDS)
        rows = [{'code': 'C0035', 'description': _UDS}]
        dtc_text.plain_fault_text(rows, 'code', 'description', lambda: _catalog_table())
        self.assertEqual(rows[0]['description'], _PLAIN)

    def test_catalog_is_cached_for_five_minutes(self):
        table = _catalog_table()
        clock = _Clock()
        for _ in range(3):
            dtc_text.plain_fault_text([{'code': 'C0035', 'description': _UDS}],
                                      'code', 'description', lambda: table, clock=clock)
        self.assertEqual(table.scan.call_count, 1)
        clock.t += dtc_text.CACHE_SECONDS + 1
        dtc_text.plain_fault_text([{'code': 'C0035', 'description': _UDS}],
                                  'code', 'description', lambda: table, clock=clock)
        self.assertEqual(table.scan.call_count, 2)

    def test_catalog_scan_follows_every_page(self):
        table = _catalog_table(pages=[
            {'Items': [{'dtc_code': 'P0420', 'description': 'x'}], 'LastEvaluatedKey': {'event_id': 'a'}},
            {'Items': [{'dtc_code': 'C0035', 'description': _PLAIN}]},
        ])
        rows = [{'code': 'C0035', 'description': _UDS}]
        dtc_text.plain_fault_text(rows, 'code', 'description', lambda: table)
        self.assertEqual(rows[0]['description'], _PLAIN)
        self.assertEqual(table.scan.call_args_list[1].kwargs.get('ExclusiveStartKey'), {'event_id': 'a'})


def _claims_admin():
    return {'email': 'admin@example.com', 'custom:tenantId': 't', 'cognito:groups': 'platform-admin'}


def _event(path, query=None):
    return {'httpMethod': 'GET', 'path': path, 'body': None,
            'requestContext': {'authorizer': {'claims': _claims_admin()}},
            'queryStringParameters': query or {}, 'pathParameters': None, 'headers': {}}


def _dynamo(tables):
    d = MagicMock()
    d.Table.side_effect = lambda name: tables.get(name, MagicMock())
    return d


class TestRoutes(unittest.TestCase):
    def setUp(self):
        dtc_text._reset_cache_for_tests()
        self._env = patch.dict(os.environ, {'EVENT_CATALOG_TABLE': _CATALOG_TABLE,
                                            'DTC_HISTORY_TABLE_NAME': 'test-dtc-history'})
        self._env.start()

    def tearDown(self):
        self._env.stop()

    def test_dtcs_route_returns_catalog_description(self):
        dtc_table = MagicMock()
        dtc_table.query.return_value = {'Items': [
            {'vehicleId': 'V1', 'timestamp': 1794413621847, 'code': 'C0035', 'description': _UDS,
             'source': 'fwe-uds-dtc', 'status': 'ACTIVE'},
            {'vehicleId': 'V1', 'timestamp': 1794413000000, 'code': 'P0301',
             'description': 'Brake pads worn below threshold', 'source': 'flink-maintenance-processor'},
        ]}
        with patch.object(index, 'dynamodb', _dynamo({'test-dtc-history': dtc_table,
                                                      _CATALOG_TABLE: _catalog_table()})):
            resp = index.handler(_event('/api/v1/vehicles/V1/dtcs', {'status': 'ACTIVE'}), {})
        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        descs = [d['description'] for d in json.loads(resp['body'])['dtcs']]
        self.assertEqual(descs, [_PLAIN, 'Brake pads worn below threshold'])

    def test_vehicle_alerts_route_returns_catalog_description(self):
        alert = {'alertId': 'V1|1|C0035|MEDIUM', 'vehicleId': 'V1', 'dtcCode': 'C0035',
                 'message': _UDS, 'status': 'OPEN'}
        with patch.object(index, 'dynamodb', _dynamo({_CATALOG_TABLE: _catalog_table()})), \
             patch.object(index.maintenance_alerts_read, 'newest_first_page',
                          return_value=([dict(alert)], 1)):
            resp = index.handler(_event('/api/v1/vehicles/V1/maintenance-alerts'), {})
        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        self.assertEqual(json.loads(resp['body'])['alerts'][0]['message'], _PLAIN)

    def test_fleet_alerts_route_returns_catalog_description(self):
        alert = {'alertId': 'V1|1|C0035|MEDIUM', 'vehicleId': 'V1', 'dtcCode': 'C0035',
                 'message': _UDS, 'status': 'OPEN'}
        with patch.object(index, 'dynamodb', _dynamo({_CATALOG_TABLE: _catalog_table()})), \
             patch.object(index.maintenance_alerts_read, 'load_summary', return_value=None), \
             patch.object(index.maintenance_alerts_read, 'newest_first_page',
                          return_value=([dict(alert)], 1)):
            resp = index.handler(_event('/api/v1/maintenance-alerts'), {})
        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        self.assertEqual(json.loads(resp['body'])['alerts'][0]['message'], _PLAIN)



class TestReviewC1Suggestions(unittest.TestCase):
    """Review c1: the `$` anchor, and the vehicle detail route's alerts (Service & Recalls tab).

    Mutants: M7 `$` dropped from the regex -> test_text_with_trailing_words_is_kept;
             M8 fetch_maintenance call removed -> test_vehicle_detail_alerts_get_catalog_description.
    """

    def setUp(self):
        dtc_text._reset_cache_for_tests()

    def test_text_with_trailing_words_is_kept(self):
        text = _UDS + ' and then cleared by the dealer'
        rows = [{'code': 'C0035', 'description': text}]
        dtc_text.plain_fault_text(rows, 'code', 'description', lambda: _catalog_table())
        self.assertEqual(rows[0]['description'], text)

    def test_vehicle_detail_alerts_get_catalog_description(self):
        vehicles = MagicMock()
        vehicles.get_item.return_value = {'Item': {'vehicleId': 'V1', 'fleetId': 'F1', 'vin': 'V1'}}
        alerts = MagicMock()

        def _alerts_query(**kw):
            if kw.get('Select') == 'COUNT':
                return {'Count': 1}
            return {'Items': [{'alertId': 'V1|1|C0035|MEDIUM', 'vehicleId': 'V1', 'dtcCode': 'C0035',
                               'message': _UDS, 'status': 'OPEN', 'severity': 'MEDIUM'}]}
        alerts.query.side_effect = _alerts_query
        empty = MagicMock()
        empty.query.return_value = {'Items': [], 'Count': 0}
        empty.get_item.return_value = {}
        empty.scan.return_value = {'Items': []}
        tables = {os.environ['VEHICLES_TABLE_NAME']: vehicles,
                  os.environ['MAINTENANCE_ALERTS_TABLE_NAME']: alerts,
                  _CATALOG_TABLE: _catalog_table()}
        d = MagicMock()
        d.Table.side_effect = lambda name: tables.get(name, empty)
        with patch.dict(os.environ, {'EVENT_CATALOG_TABLE': _CATALOG_TABLE}), \
             patch.object(index, 'dynamodb', d):
            resp = index.handler(_event('/api/v1/vehicles/V1'), {})
        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        items = json.loads(resp['body'])['maintenanceAlerts']['items']
        messages = [i.get('message') for i in items if i.get('dtcCode') == 'C0035']
        self.assertEqual(messages, [_PLAIN], items)



_WORDS = 'Tire pressure critically low — pull over safely'
_READING = 'tire_pressure_fl < 15.0 (actual: 8.0)'


class TestFleetReadingText(unittest.TestCase):
    """Fleet routes keep the catalog alert's reading (issues/2026-12-08-alert-text-engineering-suffix/).

    Flink now stores the catalog's words as the text owners and drivers read, and the reading in
    ``triggerDetail``; the four fleet routes append it back.
    Mutants: F1 helper call removed from a route -> that route's test below; F2 the endswith guard
    dropped -> test_old_row_already_suffixed_is_not_doubled; F3 detail taken from another key
    -> test_words_and_reading_joined.
    """

    def setUp(self):
        dtc_text._reset_cache_for_tests()

    def test_words_and_reading_joined(self):
        rows = [{'code': 'C2206', 'description': _WORDS, 'triggerDetail': _READING}]
        dtc_text.fleet_reading_text(rows, 'description')
        self.assertEqual(rows[0]['description'], f'{_WORDS} — {_READING}')

    def test_old_row_already_suffixed_is_not_doubled(self):
        text = f'{_WORDS} — {_READING}'
        rows = [{'description': text, 'triggerDetail': _READING}]
        dtc_text.fleet_reading_text(rows, 'description')
        self.assertEqual(rows[0]['description'], text)

    def test_text_with_another_reading_keeps_its_own(self):
        # An older JAR rewrote the description with a fresh suffix; triggerDetail is stale.
        text = f'{_WORDS} — tire_pressure_fl < 15.0 (actual: 5.0)'
        rows = [{'description': text, 'triggerDetail': _READING}]
        dtc_text.fleet_reading_text(rows, 'description')
        self.assertEqual(rows[0]['description'], text)

    def test_rows_without_a_reading_are_kept(self):
        rows = [{'description': _WORDS}, {'description': _WORDS, 'triggerDetail': '  '},
                {'description': _WORDS, 'triggerDetail': 8.0}, 'not-a-row']
        dtc_text.fleet_reading_text(rows, 'description')
        self.assertEqual([r['description'] for r in rows[:3]], [_WORDS] * 3)
        self.assertEqual(rows[3], 'not-a-row')

    def test_blank_words_show_the_reading_alone(self):
        rows = [{'message': '', 'triggerDetail': _READING}, {'triggerDetail': _READING}]
        dtc_text.fleet_reading_text(rows, 'message')
        self.assertEqual([r['message'] for r in rows], [_READING, _READING])

    def _route_env(self):
        return patch.dict(os.environ, {'EVENT_CATALOG_TABLE': _CATALOG_TABLE,
                                       'DTC_HISTORY_TABLE_NAME': 'test-dtc-history'})

    def test_dtcs_route_shows_words_and_reading(self):
        dtc_table = MagicMock()
        dtc_table.query.return_value = {'Items': [
            {'vehicleId': 'V1', 'timestamp': 1794413621847, 'code': 'C2206', 'description': _WORDS,
             'triggerDetail': _READING, 'source': 'flink-maintenance-processor', 'status': 'ACTIVE'},
        ]}
        with self._route_env(), patch.object(index, 'dynamodb', _dynamo({'test-dtc-history': dtc_table,
                                                                         _CATALOG_TABLE: _catalog_table()})):
            resp = index.handler(_event('/api/v1/vehicles/V1/dtcs', {'status': 'ACTIVE'}), {})
        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        self.assertEqual([d['description'] for d in json.loads(resp['body'])['dtcs']], [f'{_WORDS} — {_READING}'])

    def test_vehicle_alerts_route_shows_words_and_reading(self):
        alert = {'alertId': 'a1', 'vehicleId': 'V1', 'dtcCode': 'C2206', 'message': _WORDS,
                 'triggerDetail': _READING, 'status': 'OPEN'}
        with self._route_env(), patch.object(index, 'dynamodb', _dynamo({_CATALOG_TABLE: _catalog_table()})), \
             patch.object(index.maintenance_alerts_read, 'newest_first_page', return_value=([dict(alert)], 1)):
            resp = index.handler(_event('/api/v1/vehicles/V1/maintenance-alerts'), {})
        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        self.assertEqual(json.loads(resp['body'])['alerts'][0]['message'], f'{_WORDS} — {_READING}')

    def test_fleet_alerts_route_shows_words_and_reading(self):
        alert = {'alertId': 'a1', 'vehicleId': 'V1', 'dtcCode': 'C2206', 'message': _WORDS,
                 'triggerDetail': _READING, 'status': 'OPEN'}
        with self._route_env(), patch.object(index, 'dynamodb', _dynamo({_CATALOG_TABLE: _catalog_table()})), \
             patch.object(index.maintenance_alerts_read, 'load_summary', return_value=None), \
             patch.object(index.maintenance_alerts_read, 'newest_first_page', return_value=([dict(alert)], 1)):
            resp = index.handler(_event('/api/v1/maintenance-alerts'), {})
        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        self.assertEqual(json.loads(resp['body'])['alerts'][0]['message'], f'{_WORDS} — {_READING}')

    def test_vehicle_detail_alerts_show_words_and_reading(self):
        vehicles = MagicMock()
        vehicles.get_item.return_value = {'Item': {'vehicleId': 'V1', 'fleetId': 'F1', 'vin': 'V1'}}
        alerts = MagicMock()

        def _alerts_query(**kw):
            if kw.get('Select') == 'COUNT':
                return {'Count': 1}
            return {'Items': [{'alertId': 'a1', 'vehicleId': 'V1', 'dtcCode': 'C2206', 'message': _WORDS,
                               'triggerDetail': _READING, 'status': 'OPEN', 'severity': 'CRITICAL'}]}
        alerts.query.side_effect = _alerts_query
        empty = MagicMock()
        empty.query.return_value = {'Items': [], 'Count': 0}
        empty.get_item.return_value = {}
        empty.scan.return_value = {'Items': []}
        tables = {os.environ['VEHICLES_TABLE_NAME']: vehicles,
                  os.environ['MAINTENANCE_ALERTS_TABLE_NAME']: alerts,
                  _CATALOG_TABLE: _catalog_table()}
        d = MagicMock()
        d.Table.side_effect = lambda name: tables.get(name, empty)
        with patch.dict(os.environ, {'EVENT_CATALOG_TABLE': _CATALOG_TABLE}), patch.object(index, 'dynamodb', d):
            resp = index.handler(_event('/api/v1/vehicles/V1'), {})
        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        items = json.loads(resp['body'])['maintenanceAlerts']['items']
        self.assertEqual([i.get('message') for i in items if i.get('dtcCode') == 'C2206'],
                         [f'{_WORDS} — {_READING}'], items)


if __name__ == '__main__':
    unittest.main()
