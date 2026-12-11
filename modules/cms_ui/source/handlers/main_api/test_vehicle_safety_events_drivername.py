# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests: GET /api/v1/vehicles/{id}/safety-events must include driverName.

Fix Group 24 (F24.1): the vehicle safety-events route returned only driverId.
The trips route resolves driver names (stored name if real, else driver-table
lookup, else driverId); the safety-events route must do the same.

Cases
-----
SE-DN1  stored driverName is real (not a DRV-* ID) → use stored name
SE-DN2  stored driverName looks like a driver ID → look up in drivers table, use resolved name
SE-DN3  no stored driverName, driverId resolves via drivers table → use resolved name
SE-DN4  driverId not in drivers table → fall back to driverId as driverName
SE-DN5  no driverId on event → driverName absent or null (no crash)

Run from repo root::
    python3 -m pytest modules/cms_ui/source/handlers/main_api/test_vehicle_safety_events_drivername.py -v
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

# ---------------------------------------------------------------------------
# Env + stub setup (must happen before `import index`)
# ---------------------------------------------------------------------------

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')
os.environ.setdefault('DEPLOYMENT_STAGE', 'test')

for _k, _v in {
    'VEHICLES_TABLE_NAME':              'dn-vehicles',
    'FLEETS_TABLE_NAME':                'dn-fleets',
    'TRIPS_TABLE_NAME':                 'dn-trips',
    'SAFETY_EVENTS_TABLE_NAME':         'dn-safety-events',
    'MAINTENANCE_ALERTS_TABLE_NAME':    'dn-maintenance',
    'TELEMETRY_TABLE_NAME':             'dn-telemetry',
    'DRIVERS_TABLE_NAME':               'dn-drivers',
    'VEHICLE_CERTIFICATES_TABLE_NAME':  'dn-certs',
    'LIVE_PLAN_TABLE_NAME':             'dn-live-plan',
    'CAMPAIGNS_TABLE_NAME':             'dn-campaigns',
    'DASHBOARD_METRICS_CACHE_TABLE':    'dn-cache',
    'MODEL_MANIFEST_TABLE_NAME':        'dn-model-manifest',
    'SERVICE_HISTORY_TABLE_NAME':       'dn-service-history',
    'VEHICLE_SNAPSHOT_TABLE_NAME':      'dn-vehicle-snapshot',
}.items():
    os.environ.setdefault(_k, _v)

boto3_stub = MagicMock()
boto3_stub.resource = MagicMock(return_value=MagicMock())
boto3_stub.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', boto3_stub)

cache_stub = MagicMock()
cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', cache_stub)
sys.modules.setdefault('event_catalog_helper', MagicMock())

import index  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_VID = 'VEH-DN-001'
_VIN = 'MRDNDNTEST001'

_BASE_HEADERS = {
    'Authorization': 'Bearer test-token',
    'Content-Type': 'application/json',
}

# Cognito claims with platform-admin (unscoped) access
_ADMIN_CLAIMS = {
    'sub': 'admin-user',
    'cognito:groups': 'platform-admin',   # grants has_unscoped_access
}


def _make_event(vehicle_id: str = _VID, page: int = 1, limit: int = 20) -> dict:
    return {
        'httpMethod': 'GET',
        'path': f'/api/v1/vehicles/{vehicle_id}/safety-events',
        'pathParameters': {'proxy': f'vehicles/{vehicle_id}/safety-events'},
        'queryStringParameters': {'page': str(page), 'limit': str(limit)},
        'headers': _BASE_HEADERS,
        'body': None,
        'requestContext': {
            'authorizer': {'claims': _ADMIN_CLAIMS},
        },
    }


def _build_dynamodb_mock(
    vehicle_row: dict | None = None,
    safety_events: list | None = None,
    driver_rows: dict | None = None,   # {driverId: {firstName, lastName}}
) -> MagicMock:
    """Build a DynamoDB resource mock for safety events tests."""
    ddb_resource = MagicMock()
    tables: dict[str, MagicMock] = {}

    def _table_factory(table_name: str) -> MagicMock:
        if table_name not in tables:
            tables[table_name] = MagicMock()
        return tables[table_name]

    ddb_resource.Table.side_effect = _table_factory

    # vehicles table: get_item returns the vehicle row
    v_tbl = _table_factory(os.environ['VEHICLES_TABLE_NAME'])
    v_row = vehicle_row or {
        'vehicleId': _VID, 'vin': _VIN, 'fleetId': 'FL-001',
        'dataSource': 'vehicle-telemetry',
    }
    v_tbl.get_item.return_value = {'Item': v_row}
    v_tbl.scan.return_value = {'Items': [v_row]}

    # safety-events table: scan returns events
    se_tbl = _table_factory(os.environ['SAFETY_EVENTS_TABLE_NAME'])
    evts = safety_events or []
    se_tbl.scan.return_value = {'Items': evts}

    # drivers table: batch_get_item for driver name lookup
    dr_tbl_name = os.environ['DRIVERS_TABLE_NAME']
    driver_rows = driver_rows or {}

    def _batch_get(RequestItems=None, **_kw):
        items = []
        if RequestItems:
            keys_list = (RequestItems.get(dr_tbl_name) or {}).get('Keys') or []
            for key in keys_list:
                did = key.get('driverId')
                if did and did in driver_rows:
                    row = {'driverId': did, **driver_rows[did]}
                    items.append(row)
        return {'Responses': {dr_tbl_name: items}, 'UnprocessedKeys': {}}

    # Wire batch_get_item on the resource (not the table), as driver_names.py uses it
    ddb_resource.batch_get_item.side_effect = _batch_get

    return ddb_resource


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestSafetyEventsDriverName(unittest.TestCase):
    """Safety-events route must include driverName on each event (FG24 F24.1)."""

    def _call(self, safety_events=None, driver_rows=None, vehicle_row=None):
        """Invoke the index handler for GET /vehicles/{id}/safety-events."""
        ddb = _build_dynamodb_mock(
            vehicle_row=vehicle_row,
            safety_events=safety_events,
            driver_rows=driver_rows,
        )
        with patch.object(index, 'dynamodb', ddb):
            resp = index.handler(_make_event(), {})
        body = json.loads(resp['body'])
        return resp, body

    def test_se_dn1_stored_real_name_is_used(self):
        """SE-DN1: stored driverName is real (not a DRV-* pattern) → use it as-is.

        The trips route checks: if stored_name and not _looks_like_driver_id(stored_name)
        → use stored_name.strip().  Safety events must do the same.
        Mutation: skip the stored-name check → always look up, name might change.
        """
        evts = [{
            'eventId': 'EVT-001', 'vehicleId': _VID,
            'driverId': 'DRV-FLD-0169',
            'driverName': 'Jessica Perez',   # real name stored on the event
            'eventType': 'HARD_BRAKE', 'severity': 'MEDIUM',
            'timestamp': 1_700_000_000_000,
        }]
        _, body = self._call(safety_events=evts,
                             driver_rows={'DRV-FLD-0169': {'firstName': 'Other', 'lastName': 'Person'}})
        events = body['events']
        self.assertEqual(len(events), 1)
        self.assertIn('driverName', events[0],
                      "driverName must be present in safety event response")
        self.assertEqual(events[0]['driverName'], 'Jessica Perez',
                         "stored real driverName must be used, not the resolved name")

    def test_se_dn2_stored_id_shaped_name_triggers_lookup(self):
        """SE-DN2: stored driverName looks like an ID → look up driver table.

        Some events have driverName='DRV-FLD-0169' (written as ID, not name).
        The route must detect this and use the resolved name from the drivers table.
        Mutation: skip the _looks_like_driver_id check → ID remains as driverName.
        """
        evts = [{
            'eventId': 'EVT-002', 'vehicleId': _VID,
            'driverId': 'DRV-FLD-0169',
            'driverName': 'DRV-FLD-0169',   # ID stored as driverName (the bug)
            'eventType': 'SPEEDING', 'severity': 'HIGH',
            'timestamp': 1_700_000_100_000,
        }]
        _, body = self._call(
            safety_events=evts,
            driver_rows={'DRV-FLD-0169': {'firstName': 'Jessica', 'lastName': 'Perez'}},
        )
        events = body['events']
        self.assertEqual(len(events), 1)
        self.assertIn('driverName', events[0])
        self.assertEqual(events[0]['driverName'], 'Jessica Perez',
                         "ID-shaped stored driverName must be resolved via drivers table")

    def test_se_dn3_no_stored_name_resolves_via_driver_table(self):
        """SE-DN3: no stored driverName, driverId in drivers table → use resolved name.

        Mutation: skip driver table lookup → driverId appears as driverName.
        """
        evts = [{
            'eventId': 'EVT-003', 'vehicleId': _VID,
            'driverId': 'DRV-FLD-0169',
            # no driverName field
            'eventType': 'HARD_BRAKE', 'severity': 'LOW',
            'timestamp': 1_700_000_200_000,
        }]
        _, body = self._call(
            safety_events=evts,
            driver_rows={'DRV-FLD-0169': {'firstName': 'Jessica', 'lastName': 'Perez'}},
        )
        events = body['events']
        self.assertEqual(len(events), 1)
        self.assertIn('driverName', events[0])
        self.assertEqual(events[0]['driverName'], 'Jessica Perez',
                         "driverId with a drivers-table row must resolve to driver's name")

    def test_se_dn4_unknown_driverid_falls_back_to_id(self):
        """SE-DN4: driverId not in drivers table → fall back to driverId as driverName.

        Mutation: fall back to None or empty string → driverName is absent/wrong.
        """
        evts = [{
            'eventId': 'EVT-004', 'vehicleId': _VID,
            'driverId': 'DRV-FLD-9999',
            # no driverName
            'eventType': 'SPEEDING', 'severity': 'MEDIUM',
            'timestamp': 1_700_000_300_000,
        }]
        _, body = self._call(
            safety_events=evts,
            driver_rows={},   # no driver record
        )
        events = body['events']
        self.assertEqual(len(events), 1)
        self.assertIn('driverName', events[0])
        self.assertEqual(events[0]['driverName'], 'DRV-FLD-9999',
                         "unknown driverId must appear as driverName (fallback to id)")

    def test_se_dn5_no_driver_id_event_does_not_crash(self):
        """SE-DN5: event with no driverId must not crash the route.

        The route must handle events without a driverId gracefully.
        """
        evts = [{
            'eventId': 'EVT-005', 'vehicleId': _VID,
            # no driverId, no driverName
            'eventType': 'HARD_BRAKE', 'severity': 'HIGH',
            'timestamp': 1_700_000_400_000,
        }]
        resp, body = self._call(safety_events=evts, driver_rows={})
        self.assertEqual(resp['statusCode'], 200)
        self.assertIn('events', body)
        self.assertEqual(len(body['events']), 1)
        # No crash — driverName may be None or absent, not required here

    def test_se_w1_no_stored_driver_name_key_in_response(self):
        """W1: _stored_driver_name must never appear in the API response.

        The event dict is built with a '_stored_driver_name' sentinel that must
        always be popped before the response is serialised.

        Mutation: skip popping the key for events without a driverId →
        '_stored_driver_name' appears in the response.
        """
        evts = [
            {
                'eventId': 'EVT-W1A', 'vehicleId': _VID,
                'driverId': 'DRV-FLD-0169',
                'driverName': 'Jessica Perez',
                'eventType': 'HARD_BRAKE', 'severity': 'MEDIUM',
                'timestamp': 1_700_000_000_000,
            },
            {
                'eventId': 'EVT-W1B', 'vehicleId': _VID,
                # no driverId — this is the path that was skipped by `continue`
                'driverName': 'Marcus Reyes',
                'eventType': 'SPEEDING', 'severity': 'LOW',
                'timestamp': 1_700_000_001_000,
            },
        ]
        _, body = self._call(safety_events=evts, driver_rows={})
        for evt in body['events']:
            self.assertNotIn(
                '_stored_driver_name', evt,
                f"_stored_driver_name must not appear in API response; evt={evt}"
            )

    def test_se_w1_no_driver_id_but_real_stored_name_used(self):
        """W1: event with no driverId but a real stored driverName → use stored name.

        The old code `continue`d on no driverId, leaving the key unpopped and
        the stored name unused.  Now the stored name must be surfaced.

        Mutation: `continue` before popping → stored name ignored, key leaks.
        """
        evts = [{
            'eventId': 'EVT-W1C', 'vehicleId': _VID,
            # no driverId
            'driverName': 'Jessica Perez',   # real stored name
            'eventType': 'HARD_BRAKE', 'severity': 'HIGH',
            'timestamp': 1_700_000_002_000,
        }]
        _, body = self._call(safety_events=evts, driver_rows={})
        events = body['events']
        self.assertEqual(len(events), 1)
        self.assertIn('driverName', events[0],
                      "driverName must be present for no-driverId event with stored name")
        self.assertEqual(events[0]['driverName'], 'Jessica Perez',
                         "real stored driverName must be used even without a driverId")

    def test_se_w1_event_key_sets_exact(self):
        """Review cycle 2 W1: each event's keys equal the response contract exactly.

        Covers an event resolved by the drivers-table lookup, one by its stored name,
        one whose lookup misses (falls back to the id) and one with neither (no
        driverName). Mutation M-a (`_evt.pop('_lookup_target')` → `.get`) leaks
        `_lookup_target` on the lookup events; mutation W1-key leaks
        `_stored_driver_name`. Both fail the set equality.
        """
        base = {
            'eventId', 'tripId', 'vehicleId', 'driverId', 'eventType', 'severity',
            'timestamp', 'detection', 'campaignSyncId', 'location', 'description',
            'speed', 'gForce',
        }
        evts = [
            {'eventId': 'EVT-K1', 'vehicleId': _VID, 'driverId': 'DRV-FLD-0169',
             'eventType': 'HARD_BRAKE', 'severity': 'LOW', 'timestamp': 1_700_000_010_000},
            {'eventId': 'EVT-K2', 'vehicleId': _VID, 'driverId': 'DRV-FLD-0170',
             'driverName': 'Marcus Reyes',
             'eventType': 'SPEEDING', 'severity': 'LOW', 'timestamp': 1_700_000_009_000},
            {'eventId': 'EVT-K3', 'vehicleId': _VID, 'driverId': 'DRV-FLD-9999',
             'eventType': 'SPEEDING', 'severity': 'LOW', 'timestamp': 1_700_000_008_000},
            {'eventId': 'EVT-K4', 'vehicleId': _VID,
             'eventType': 'HARD_BRAKE', 'severity': 'LOW', 'timestamp': 1_700_000_007_000},
        ]
        _, body = self._call(
            safety_events=evts,
            driver_rows={'DRV-FLD-0169': {'firstName': 'Jessica', 'lastName': 'Perez'}},
        )
        by_id = {e['eventId']: e for e in body['events']}
        self.assertEqual(set(by_id), {'EVT-K1', 'EVT-K2', 'EVT-K3', 'EVT-K4'})
        # Positive control: the names the keys carry.
        self.assertEqual(by_id['EVT-K1']['driverName'], 'Jessica Perez')
        self.assertEqual(by_id['EVT-K2']['driverName'], 'Marcus Reyes')
        self.assertEqual(by_id['EVT-K3']['driverName'], 'DRV-FLD-9999')
        for eid in ('EVT-K1', 'EVT-K2', 'EVT-K3'):
            self.assertEqual(set(by_id[eid].keys()), base | {'driverName'}, eid)
        self.assertEqual(set(by_id['EVT-K4'].keys()), base)


if __name__ == '__main__':
    unittest.main()
