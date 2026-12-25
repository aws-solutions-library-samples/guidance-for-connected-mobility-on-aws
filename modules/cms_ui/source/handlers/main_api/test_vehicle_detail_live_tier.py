# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Red-phase tests for ``fleetType`` and ``liveTier`` on GET /api/v1/vehicles/{id}.

Issue: issues/2026-10-21-vehicle-page-no-tire-pressure/report.md

Two fields are added to the vehicle-detail response:

  ``fleetType``
      The fleet record's ``fleetType`` attribute (non-empty string), sourced
      from the existing ``fetch_fleet`` read.  Omitted when the attribute is
      absent or the empty string.

  ``liveTier``
      ``{'onRoster': bool}`` from ONE ``GetItem`` on the live-plan table, key
      ``{'planDate': 'roster', 'sk': <vehicleId>}``, projected to ``state``
      only.  ``onRoster`` is ``True`` iff the item exists AND ``state ==
      'live'`` (a ``provisioning`` row does not count).  Any ``GetItem`` error
      → ``liveTier=None`` (logged); the route still answers 200.

Cases (named LT1–LT8):
  LT1: item exists, state='live' → liveTier={'onRoster': True}
  LT2: item exists, state='provisioning' → liveTier={'onRoster': False}
  LT3: no item in table → liveTier={'onRoster': False}
  LT4: GetItem raises → liveTier=None, 200 still returned
  LT5: GetItem called with exact key {'planDate':'roster','sk':<id>} +
       ProjectionExpression covers 'state'
  LT6: fleet record has fleetType='delivery' → vehicle['fleetType']='delivery'
  LT7: fleet record has no fleetType key → 'fleetType' not in vehicle
  LT8: fleet record has fleetType='' → 'fleetType' not in vehicle

Run (from repo root)::
    python3 -m pytest modules/cms_ui/source/handlers/main_api/test_vehicle_detail_live_tier.py -v
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, call, patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

# ---------------------------------------------------------------------------
# Env vars — must be set BEFORE importing index
# ---------------------------------------------------------------------------
os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')
os.environ.setdefault('VEHICLES_TABLE_NAME', 'test-vehicles')
os.environ.setdefault('FLEETS_TABLE_NAME', 'test-fleets')
os.environ.setdefault('DASHBOARD_METRICS_CACHE_TABLE', 'test-cache')
os.environ.setdefault('MODEL_MANIFEST_TABLE_NAME', 'test-model-manifest')
os.environ.setdefault('VEHICLE_CERTIFICATES_TABLE_NAME', 'test-vehicle-certificates')
os.environ.setdefault('TRIPS_TABLE_NAME', 'test-trips')
os.environ.setdefault('SAFETY_EVENTS_TABLE_NAME', 'test-safety-events')
os.environ.setdefault('MAINTENANCE_ALERTS_TABLE_NAME', 'test-maintenance')
os.environ.setdefault('TELEMETRY_TABLE_NAME', 'test-telemetry')
os.environ.setdefault('DRIVERS_TABLE_NAME', 'test-drivers')
os.environ.setdefault('DEPLOYMENT_STAGE', 'test')
os.environ.setdefault('CAMPAIGNS_TABLE_NAME', 'test-campaigns')
os.environ.setdefault('LIVE_PLAN_TABLE_NAME', 'test-live-plan')

# ---------------------------------------------------------------------------
# Stub heavy imports (same harness as test_fleet_scope_second_pass.py)
# ---------------------------------------------------------------------------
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
_VID = 'VEH-MRDN-ROSTER-01'
_VIN = '1HGCM82633A004352'


def _make_event(vehicle_id: str = _VID) -> dict:
    """Minimal GET /api/v1/vehicles/{id} event, caller is platform-admin."""
    return {
        'httpMethod': 'GET',
        'path': f'/api/v1/vehicles/{vehicle_id}',
        'body': None,
        'requestContext': {
            'authorizer': {
                'claims': {'cognito:groups': 'platform-admin'},
            }
        },
        'queryStringParameters': None,
        'pathParameters': {'vehicleId': vehicle_id},
        'headers': {},
    }


def _vehicle_row(fleet_id: str = 'FLEET-LT') -> dict:
    return {
        'vehicleId': _VID,
        'vin': _VIN,
        'fleetId': fleet_id,
        'make': 'Meridian',
        'model': 'EV',
        'year': '2024',
        'status': 'active',
        'connectionStatus': 'disconnected',
        'enrollmentStatus': 'ENROLLED',
        'dataSource': 'vehicle-telemetry',
    }


# ---------------------------------------------------------------------------
# Shared setUp/tearDown mixin — no test methods so discovery doesn't double-run
# ---------------------------------------------------------------------------

class _LiveTierSetUpMixin:
    """setUp/tearDown shared by LiveTierAndFleetTypeTest and FleetTypeSourceTest.

    Keeping setUp in one place ensures both suites use exactly the same table
    stubs.  This class intentionally has no test methods so unittest discovery
    does not run its own copy.
    """

    def setUp(self):
        self.mock_dynamodb = MagicMock()

        # --- vehicles table ---
        self.mock_vehicles_table = MagicMock()
        self.mock_vehicles_table.get_item.return_value = {'Item': _vehicle_row()}
        self.mock_vehicles_table.query.return_value = {'Items': [], 'Count': 0}

        # --- fleets table: default returns a fleet with a fleetType ---
        self.mock_fleets_table = MagicMock()
        self.mock_fleets_table.get_item.return_value = {
            'Item': {
                'fleetId': 'FLEET-LT',
                'name': 'Live Tier Fleet',
                'fleetType': 'delivery',
                'default_vehicle_model_id': None,
            }
        }

        # --- live-plan table: default returns state='live' (overridden per test) ---
        self.mock_live_plan_table = MagicMock()
        self.mock_live_plan_table.get_item.return_value = {
            'Item': {'planDate': 'roster', 'sk': _VID, 'state': 'live'}
        }

        # --- generic stub for everything else ---
        self.mock_generic_table = MagicMock()
        self.mock_generic_table.get_item.return_value = {}
        self.mock_generic_table.scan.return_value = {'Items': []}
        self.mock_generic_table.query.return_value = {'Items': [], 'Count': 0}

        def _table_factory(name):
            if not name:
                return self.mock_generic_table
            n = name.lower()
            if 'vehicles' in n and 'certificate' not in n and 'link' not in n:
                return self.mock_vehicles_table
            if 'fleets' in n:
                return self.mock_fleets_table
            if 'live-plan' in n or 'live_plan' in n:
                return self.mock_live_plan_table
            return self.mock_generic_table

        self.mock_dynamodb.Table.side_effect = _table_factory

        self._ddb_patch = patch.object(index, 'dynamodb', self.mock_dynamodb)
        self._ddb_patch.start()

        self._boto3_client_patch = patch.object(
            index.boto3, 'client', return_value=MagicMock()
        )
        self._boto3_client_patch.start()

        self._env_patch = patch.dict(os.environ, {
            'SERVICE_HISTORY_TABLE_NAME': 'test-service-history',
            'LIVE_PLAN_TABLE_NAME': 'test-live-plan',
        })
        self._env_patch.start()

    def tearDown(self):
        self._ddb_patch.stop()
        self._boto3_client_patch.stop()
        self._env_patch.stop()


class LiveTierAndFleetTypeTest(_LiveTierSetUpMixin, unittest.TestCase):
    """LT1–LT8 (+LT2b, LT2c): liveTier and fleetType on the vehicle-detail endpoint."""

    # ------------------------------------------------------------------
    # LT1: roster item with state='live' → onRoster=True
    # ------------------------------------------------------------------
    def test_lt1_roster_live_sets_on_roster_true(self):
        """LT1: GetItem returns item with state='live' → liveTier={'onRoster': True, 'mode': None}."""
        self.mock_live_plan_table.get_item.return_value = {
            'Item': {'planDate': 'roster', 'sk': _VID, 'state': 'live'}
        }
        resp = index.handler(_make_event(), {})
        self.assertEqual(resp['statusCode'], 200)
        body = json.loads(resp['body'])
        self.assertIn('vehicle', body)
        vehicle = body['vehicle']
        self.assertIn('liveTier', vehicle)
        self.assertEqual(vehicle['liveTier'], {'onRoster': True, 'mode': None})

    # ------------------------------------------------------------------
    # LT2: roster item with state='provisioning' → onRoster=False
    # ------------------------------------------------------------------
    def test_lt2_roster_provisioning_sets_on_roster_false(self):
        """LT2: GetItem returns item with state='provisioning' → liveTier={'onRoster': False, 'mode': None}."""
        self.mock_live_plan_table.get_item.return_value = {
            'Item': {'planDate': 'roster', 'sk': _VID, 'state': 'provisioning'}
        }
        resp = index.handler(_make_event(), {})
        self.assertEqual(resp['statusCode'], 200)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        self.assertIn('liveTier', vehicle)
        self.assertEqual(vehicle['liveTier'], {'onRoster': False, 'mode': None})

    # ------------------------------------------------------------------
    # LT2b: roster item with no 'state' attribute → onRoster=False
    # (catches MB2: state != 'provisioning' denylist passes None, 'paused',
    # 'failed', …  as truthy → onRoster=True when it should be False)
    # ------------------------------------------------------------------
    def test_lt2b_roster_no_state_sets_on_roster_false(self):
        """LT2b: GetItem returns item without 'state' key → liveTier={'onRoster': False, 'mode': None}.

        A projected GetItem on a row that was written before 'state' existed
        may return {'Item': {}} with no 'state' attribute.  Only state='live'
        counts (allowlist); absence must be treated as False.
        """
        self.mock_live_plan_table.get_item.return_value = {
            'Item': {'planDate': 'roster', 'sk': _VID}
            # no 'state' key — simulates a projected GetItem on an old row
        }
        resp = index.handler(_make_event(), {})
        self.assertEqual(resp['statusCode'], 200)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        self.assertIn('liveTier', vehicle)
        self.assertEqual(vehicle['liveTier'], {'onRoster': False, 'mode': None},
                         "a row with no 'state' must yield onRoster=False "
                         "(allowlist: only 'live' is True)")

    # ------------------------------------------------------------------
    # LT2c: roster item with unknown state ('paused') → onRoster=False
    # (catches MB2: state != 'provisioning' denylist passes 'paused' as True)
    # ------------------------------------------------------------------
    def test_lt2c_roster_unknown_state_sets_on_roster_false(self):
        """LT2c: GetItem returns item with state='paused' → liveTier={'onRoster': False, 'mode': None}.

        'paused' is not a defined state but could be introduced.  Only
        state='live' should yield onRoster=True (allowlist contract).
        """
        self.mock_live_plan_table.get_item.return_value = {
            'Item': {'planDate': 'roster', 'sk': _VID, 'state': 'paused'}
        }
        resp = index.handler(_make_event(), {})
        self.assertEqual(resp['statusCode'], 200)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        self.assertIn('liveTier', vehicle)
        self.assertEqual(vehicle['liveTier'], {'onRoster': False, 'mode': None},
                         "an unknown state must yield onRoster=False "
                         "(only state='live' is True)")

    # ------------------------------------------------------------------
    # LT3: no item → onRoster=False
    # ------------------------------------------------------------------
    def test_lt3_no_item_sets_on_roster_false(self):
        """LT3: GetItem returns no Item key → liveTier={'onRoster': False, 'mode': None}."""
        self.mock_live_plan_table.get_item.return_value = {}
        resp = index.handler(_make_event(), {})
        self.assertEqual(resp['statusCode'], 200)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        self.assertIn('liveTier', vehicle)
        self.assertEqual(vehicle['liveTier'], {'onRoster': False, 'mode': None})

    # ------------------------------------------------------------------
    # LT4: GetItem raises → liveTier=None, 200 still returned
    # ------------------------------------------------------------------
    def test_lt4_get_item_raises_live_tier_none_200(self):
        """LT4: GetItem raises ClientError → liveTier=None, route still 200."""
        self.mock_live_plan_table.get_item.side_effect = Exception('Table not found')
        resp = index.handler(_make_event(), {})
        self.assertEqual(resp['statusCode'], 200)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        # liveTier must be explicitly None (not omitted, not {})
        self.assertIn('liveTier', vehicle)
        self.assertIsNone(vehicle['liveTier'])

    # ------------------------------------------------------------------
    # LT5: GetItem called with exact key {'planDate':'roster','sk':<id>}
    #       and ProjectionExpression covers 'state'
    # ------------------------------------------------------------------
    def test_lt5_exact_key_and_projection(self):
        """LT5: GetItem uses key {'planDate':'roster','sk':<vid>} + projects state.

        assert_called_once() pins that the roster table is read exactly once
        per request — no double-GetItem, no accidental second call.
        """
        self.mock_live_plan_table.get_item.return_value = {}
        index.handler(_make_event(), {})

        # Must have been called exactly once
        self.mock_live_plan_table.get_item.assert_called_once()

        # Extract the first call's kwargs
        call_kwargs = self.mock_live_plan_table.get_item.call_args
        kwargs = call_kwargs.kwargs if call_kwargs.kwargs else (call_kwargs[1] if call_kwargs[1] else {})
        args = call_kwargs.args if call_kwargs.args else (call_kwargs[0] if call_kwargs[0] else ())

        # Key check
        key = kwargs.get('Key') or (args[0] if args else None)
        self.assertIsNotNone(key, "GetItem called without a Key argument")
        self.assertEqual(key.get('planDate'), 'roster',
                         f"planDate must be 'roster', got {key!r}")
        self.assertEqual(key.get('sk'), _VID,
                         f"sk must be vehicle_id={_VID!r}, got {key!r}")

        # ProjectionExpression must reference 'state'
        proj = kwargs.get('ProjectionExpression') or ''
        expr_names = kwargs.get('ExpressionAttributeNames') or {}
        # Either the literal string 'state' appears, or a placeholder maps to 'state'
        aliases_to_state = {
            k for k, v in expr_names.items() if v == 'state'
        }
        state_named = 'state' in proj or any(a in proj for a in aliases_to_state)
        self.assertTrue(
            state_named,
            f"ProjectionExpression {proj!r} does not cover 'state'; "
            f"ExpressionAttributeNames={expr_names!r}",
        )
        # ProjectionExpression must also reference 'mode'
        aliases_to_mode = {
            k for k, v in expr_names.items() if v == 'mode'
        }
        mode_named = 'mode' in proj or any(a in proj for a in aliases_to_mode)
        self.assertTrue(
            mode_named,
            f"ProjectionExpression {proj!r} does not cover 'mode'; "
            f"ExpressionAttributeNames={expr_names!r}",
        )

    # ------------------------------------------------------------------
    # LT5b: roster item with state='live' and mode set → liveTier carries mode
    # ------------------------------------------------------------------
    def test_lt5b_mode_present_when_on_roster(self):
        """LT5b: roster item carries 'mode' → liveTier.mode is that value."""
        self.mock_live_plan_table.get_item.return_value = {
            'Item': {'planDate': 'roster', 'sk': _VID, 'state': 'live', 'mode': 'fwe'}
        }
        resp = index.handler(_make_event(), {})
        self.assertEqual(resp['statusCode'], 200)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        self.assertIn('liveTier', vehicle)
        self.assertEqual(vehicle['liveTier'], {'onRoster': True, 'mode': 'fwe'})

    # ------------------------------------------------------------------
    # LT6: fleet has fleetType='delivery' → vehicle['fleetType']='delivery'
    # ------------------------------------------------------------------
    def test_lt6_fleet_type_present_added_to_response(self):
        """LT6: fleet record carries fleetType → surfaced on vehicle response."""
        self.mock_fleets_table.get_item.return_value = {
            'Item': {
                'fleetId': 'FLEET-LT',
                'name': 'LT Fleet',
                'fleetType': 'delivery',
            }
        }
        resp = index.handler(_make_event(), {})
        self.assertEqual(resp['statusCode'], 200)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        self.assertIn('fleetType', vehicle)
        self.assertEqual(vehicle['fleetType'], 'delivery')

    # ------------------------------------------------------------------
    # LT7: fleet has no fleetType key → field omitted
    # ------------------------------------------------------------------
    def test_lt7_fleet_type_absent_omitted(self):
        """LT7: fleet record has no fleetType attribute → not in vehicle response."""
        self.mock_fleets_table.get_item.return_value = {
            'Item': {
                'fleetId': 'FLEET-LT',
                'name': 'LT Fleet',
                # no fleetType
            }
        }
        resp = index.handler(_make_event(), {})
        self.assertEqual(resp['statusCode'], 200)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        self.assertNotIn('fleetType', vehicle)

    # ------------------------------------------------------------------
    # LT8: fleet has fleetType='' → field omitted (non-empty guard)
    # ------------------------------------------------------------------
    def test_lt8_fleet_type_empty_string_omitted(self):
        """LT8: fleet record has fleetType='' → not in vehicle response."""
        self.mock_fleets_table.get_item.return_value = {
            'Item': {
                'fleetId': 'FLEET-LT',
                'name': 'LT Fleet',
                'fleetType': '',
            }
        }
        resp = index.handler(_make_event(), {})
        self.assertEqual(resp['statusCode'], 200)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        self.assertNotIn('fleetType', vehicle)




class FleetTypeSourceTest(_LiveTierSetUpMixin, unittest.TestCase):
    """LT9-LT11: fleetType comes from the fleet record only (architect addition)."""

    def test_lt9_stale_row_fleet_type_dropped_when_fleet_has_none(self):
        row = _vehicle_row()
        row['fleetType'] = 'rental'
        self.mock_vehicles_table.get_item.return_value = {'Item': row}
        self.mock_fleets_table.get_item.return_value = {
            'Item': {'fleetId': 'FLEET-LT', 'name': 'Live Tier Fleet'}
        }
        resp = index.handler(_make_event(), {})
        self.assertEqual(resp['statusCode'], 200)
        self.assertNotIn('fleetType', json.loads(resp['body'])['vehicle'])

    def test_lt10_fleet_record_wins_over_row_copy(self):
        row = _vehicle_row()
        row['fleetType'] = 'rental'
        self.mock_vehicles_table.get_item.return_value = {'Item': row}
        resp = index.handler(_make_event(), {})
        self.assertEqual(json.loads(resp['body'])['vehicle']['fleetType'], 'delivery')

    def test_lt11_non_string_fleet_type_omitted(self):
        self.mock_fleets_table.get_item.return_value = {
            'Item': {'fleetId': 'FLEET-LT', 'name': 'Live Tier Fleet', 'fleetType': ['rental']}
        }
        resp = index.handler(_make_event(), {})
        self.assertNotIn('fleetType', json.loads(resp['body'])['vehicle'])


if __name__ == '__main__':
    unittest.main()
