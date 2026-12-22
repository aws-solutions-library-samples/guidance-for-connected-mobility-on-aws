# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for the LKS read route and merge (spec 2026-12-01-fwe-last-known-state, T4.1).

Coverage
--------
Route handler (last_known_state.get_lks_route_data):
  R1: fleet-viewer (has_unscoped_access) can read the route
  R2: fleet-operator for another fleet gets 403
  R3: car with no VIN returns empty shape (not 404)
  R4: car with no LKS items returns empty shape
  R5: car with LKS items returns populated shape
  R6: onboardAgent=True when liveTier mode='fwe' and state='live'
  R6b: onboardAgent=True when liveTier mode='fwe' and state='provisioning' (FG4.1)
  R7: onboardAgent=False when liveTier mode=None
  R8: onboardAgent=False when liveTier GetItem fails (fail-open)
  R9: SIGNAL# items appear in signals list; signalId parsed from sk (not signalId attr)
  R10: TEMPLATE# items appear in templates list
  R11: SESSION# items appear in sessions list
  R12: commandStatus and reasonCode filled from commands table (FG4.1)
  R13: commandStatus/reasonCode both null when commands row is missing (FG4.1)
  R14: commandStatus/reasonCode both null when commands_table is None (FG4.1)
  R15: undecodableSignals is a list of ints (FG4.1)
  R16: undecodableSignals is [] when field absent (FG4.1)
  R17: sentAt populated from SYNC sent[syncId].sentAt (FG4.3)
  R17b: sentAt None when SYNC has no matching sent entry (FG4.3)
  R18: signalCount from SYNC sent[syncId].signalIds length (B-W7)
  R18b: signalCount None when SYNC has no sent entry (B-W7)
  R19: signals[].unit from signal_catalog by ID (B-W6)
  R19b: signals[].unit null when catalog has no entry (B-W6)
  R20: heldSince <= 0 → null in agent (suggestion)

Time-field source pinning (A-W1):
  TF1: session time fields come from the correct source DDB attributes
  TF2: agent time fields (heldSince, lastCheckinAt) come from their source attrs
  TF3: signal time fields (carTimeMs, receivedAt) come from their source attrs
  TF4: query_lks_signal_items queries by VIN (not vehicle_id)
  TF5: route queries LKS table by VIN (not vehicle_id)

Signal merge (_build_live_vehicle_state with vin):
  M1: newer LKS carTimeMs > Redis timestamp → LKS value wins (source="last-known-state")
  M2: newer Redis arrival_time >= LKS carTimeMs → Redis wins (source="campaign")
  M2b: LKS carTimeMs equal to Redis timestamp → Redis wins (tie: > not >=)  (A-S)
  M2c: LKS carTimeMs older but receivedAt newer → Redis wins (comparison is carTimeMs, not receivedAt)  (A-W2)
  M3: LKS signal absent from Redis → added with source="last-known-state"
  M4: Redis signal absent from LKS → kept with source="campaign"
  M5: vehicleTimeMs is set on LKS values, absent on Redis values
  M6: when no LKS table configured (env var absent), Redis signals get no merge
  M7: LKS wins → catalog name preserved, not overwritten by FQN  (A-C2)
  M8: LKS wins → derived field (speed/odometer) uses merged value  (A-C2: merge before sig_by_name)
  M9: LKS-only extra uses catalog name when ID is in catalog  (A-C2: extras lookup)

Parity:
  P1: mirrored constants in last_known_state match services/_shared/lks_items.py

Mutants (scratch copies, verified before commit; each must FAIL without the fix):
  MUT1: older LKS replaces newer Redis → M2 fails
  MUT2: fleet check removed from route → R2 fails
  MUT3: grant table/* → stack test fails (see test_ui_stack_lks_read.py)
  MUT4 (FG4.1): state=='live' guard restored → R6b fails
  MUT5 (FG4.1): commandStatus read from wrong command ID → R12 fails
  MUT6 (FG4.3): sentAt looked up by wrong syncId → R17 fails
  MUT7 (FG4.4/A-C1): signalId attr lookup instead of sk → R9 fails (item fixture has no signalId attr)
  MUT8 (FG4.4/A-W1): session sentAt ↔ deactivateAt swapped → TF1 fails
  MUT9 (FG4.4/A-W1): lastDataAt ↔ lastDataCarTimeMs swapped → TF1 fails
  MUT10 (FG4.4/A-W1): signal carTimeMs ↔ receivedAt swapped → TF3 fails
  MUT11 (FG4.4/A-W1): agent heldSince ↔ lastCheckinAt swapped → TF2 fails
  MUT12 (FG4.4/A-W2): comparison uses receivedAt instead of carTimeMs → M2c fails
  MUT13 (FG4.4/A-S): >= instead of > → M2b fails
  MUT14 (FG4.4/A-C2): LKS wins overwrites name → M7 fails
  MUT15 (FG4.4/A-C2): merge runs after sig_by_name → M8 fails
  MUT16 (FG4.4/B-W6): unit absent → R19 fails
  MUT17 (FG4.4/B-W7): signalCount absent → R18 fails

Run (from repo root with AWS creds unset)::
    export AWS_ACCESS_KEY_ID=x AWS_SECRET_ACCESS_KEY=x AWS_DEFAULT_REGION=us-west-2
    unset AWS_PROFILE AWS_SESSION_TOKEN
    python3 -m pytest modules/cms_ui/source/handlers/main_api/test_last_known_state.py -v
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

# ---------------------------------------------------------------------------
# sys.path: allow imports from this directory and from services/_shared
# ---------------------------------------------------------------------------
_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parents[4]  # connected-mobility-guidance-on-aws/

for _d in (str(_HERE), str(_REPO_ROOT)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

# ---------------------------------------------------------------------------
# Env vars — must be set BEFORE importing index
# ---------------------------------------------------------------------------
os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')
os.environ.setdefault('VEHICLES_TABLE_NAME', 'test-vehicles')
os.environ.setdefault('FLEETS_TABLE_NAME', 'test-fleets')
os.environ.setdefault('DASHBOARD_METRICS_CACHE_TABLE', 'test-cache')
os.environ.setdefault('MODEL_MANIFEST_TABLE_NAME', 'test-model-manifest')
os.environ.setdefault('VEHICLE_CERTIFICATES_TABLE_NAME', 'test-vehicle-certs')
os.environ.setdefault('TRIPS_TABLE_NAME', 'test-trips')
os.environ.setdefault('SAFETY_EVENTS_TABLE_NAME', 'test-safety-events')
os.environ.setdefault('MAINTENANCE_ALERTS_TABLE_NAME', 'test-maintenance')
os.environ.setdefault('TELEMETRY_TABLE_NAME', 'test-telemetry')
os.environ.setdefault('DRIVERS_TABLE_NAME', 'test-drivers')
os.environ.setdefault('DEPLOYMENT_STAGE', 'test')
os.environ.setdefault('CAMPAIGNS_TABLE_NAME', 'test-campaigns')
os.environ.setdefault('LIVE_PLAN_TABLE_NAME', 'test-live-plan')
os.environ.setdefault('LKS_VEHICLE_STATE_TABLE_NAME', 'test-lks-vehicle-state')
os.environ.setdefault('SERVICE_HISTORY_TABLE_NAME', 'test-service-history')
os.environ.setdefault('FLEET_ENROLLMENT_TABLE_NAME', 'test-fleet-enrollment')
os.environ.setdefault('COMMANDS_TABLE', 'test-storage-commands')

# ---------------------------------------------------------------------------
# Stub heavy imports BEFORE importing index
# ---------------------------------------------------------------------------
_boto3_stub = MagicMock()
_boto3_stub.resource = MagicMock(return_value=MagicMock())
_boto3_stub.client = MagicMock(return_value=MagicMock())

# boto3.dynamodb.conditions: provide a real Key class so last_known_state.py's
# "from boto3.dynamodb.conditions import Key" works even with the stub.
# The _make_lks_table mock table doesn't use the Key object — it just records
# the call — so a minimal stand-in is fine.
class _Key:
    def __init__(self, name):
        self._name = name
        self._prefix = None
        self._eq_val = None  # A-W1: records the value passed to .eq() for VIN assertions
    def eq(self, val):
        self._eq_val = val   # record the value so tests can verify the VIN was used
        return self
    def begins_with(self, prefix):
        self._prefix = prefix
        return self
    def __and__(self, other):
        # Preserve the prefix from the other operand (the SK condition) and the
        # eq_val from self (the PK condition).
        result = _Key(self._name)
        result._prefix = getattr(other, '_prefix', None) or self._prefix
        result._eq_val = self._eq_val  # A-W1: preserve PK value through & operator
        return result

_conditions_stub = MagicMock()
_conditions_stub.Key = _Key

_dynamodb_stub = MagicMock()
_dynamodb_stub.conditions = _conditions_stub

_boto3_stub.dynamodb = _dynamodb_stub

# Register as a real module so "import boto3.dynamodb.conditions" works
sys.modules['boto3'] = _boto3_stub
sys.modules['boto3.dynamodb'] = _dynamodb_stub
sys.modules['boto3.dynamodb.conditions'] = _conditions_stub

_cache_stub = MagicMock()
_cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', _cache_stub)

sys.modules.setdefault('event_catalog_helper', MagicMock())

import index          # noqa: E402
import last_known_state  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_VID = 'VEH-LKS-T41'
_VIN = '1FMJK1JT0NEA12345'
_FLEET_ID = 'FLEET-FWE'
_OTHER_FLEET = 'FLEET-OTHER'
_TABLE = 'test-lks-vehicle-state'

_NOW_MS = 1_000_000_000_000  # fixed epoch ms

# Distinct epoch-ms offsets for each time field — prevents mutants that swap
# adjacent fields from surviving undetected (A-W1).
_CHECKIN_AT_MS  = _NOW_MS - 5_000      # SYNC.lastCheckinAt
_HELD_SINCE_MS  = _NOW_MS - 60_000     # SYNC.heldSince
_CMD_AT_MS      = _NOW_MS - 30_000     # SESSION.lastCommandAt  → sessions[].sentAt
_WATCH_UNTIL_MS = _NOW_MS + 300_000    # SESSION.watchUntil     → sessions[].deactivateAt
_LAST_DATA_MS   = _NOW_MS - 2_000      # SESSION.lastDataAt     → sessions[].lastDataAt
_LAST_DATA_CAR  = _NOW_MS - 7_500      # SESSION.lastDataCarTimeMs
_SIG_CAR_MS     = _NOW_MS - 1_000      # SIGNAL.carTimeMs
_SIG_RCV_MS     = _SIG_CAR_MS + 500    # SIGNAL.receivedAt  (> carTimeMs, distinct)


# ---------------------------------------------------------------------------
# DynamoDB item builders
# ---------------------------------------------------------------------------

def _sync_item(sent: dict | None = None) -> dict:
    """SYNC item in the exact shape LksSyncStore.writeSync writes it."""
    item: dict = {
        'vin': _VIN, 'sk': 'SYNC',
        'lastCheckinAt': Decimal(str(_CHECKIN_AT_MS)),
        'heldSince': Decimal(str(_HELD_SINCE_MS)),
    }
    if sent is not None:
        item['sent'] = sent
    return item


def _template_item(name: str = 'vehicle-status') -> dict:
    return {
        'vin': _VIN, 'sk': f'TEMPLATE#{name}',
        'syncStatus': 'HEALTHY',
        'syncId': f'lks:{name}@abc123def456',
        'carSyncId': f'lks:{name}@abc123def456',
        'carSyncSince': Decimal(str(_NOW_MS - 10_000)),
        'strategy': {'periodic': {'periodMs': 5000}},
    }


def _session_item(name: str = 'vehicle-status') -> dict:
    return {
        'vin': _VIN, 'sk': f'SESSION#{name}',
        'lastCommandId': 'CMD-001',
        'lastOperation': 'activate',
        'lastCommandAt': Decimal(str(_CMD_AT_MS)),
        'watchUntil': Decimal(str(_WATCH_UNTIL_MS)),
        'lastDataAt': Decimal(str(_LAST_DATA_MS)),
        'lastDataCarTimeMs': Decimal(str(_LAST_DATA_CAR)),
    }


def _signal_item(signal_id: int = 66, car_time: int | None = None,
                 value=72.5, name: str = 'Vehicle.Speed',
                 received_at: int | None = None) -> dict:
    """SIGNAL# item in the exact shape lks_ingest/handler.py writes it.

    The ingest writer does NOT set a 'signalId' attribute — the ID is only in
    the sort key (``SIGNAL#<n>``).  Tests must not add 'signalId' here either,
    so that the sk-parsing fix is exercised by every test that calls this.

    received_at defaults to car_time+500 (ingest sets it to the Lambda receive time,
    which is always after the car timestamp).  Pass explicitly when a test needs
    receivedAt on a different side of the Redis arrival time than carTimeMs.
    """
    ct = car_time if car_time is not None else _SIG_CAR_MS
    rcv = received_at if received_at is not None else ct + 500
    return {
        'vin': _VIN, 'sk': f'SIGNAL#{signal_id}',
        # NO 'signalId' attribute — the ingest writer does not set it.
        'name': name,
        'value': Decimal(str(value)),
        'valueType': 'double_value',
        'carTimeMs': Decimal(str(ct)),
        'receivedAt': Decimal(str(rcv)),
        'template': 'vehicle-status',
    }


# ---------------------------------------------------------------------------
# Fake DynamoDB table helpers
# ---------------------------------------------------------------------------

def _make_lks_table(items: list[dict] | None = None) -> MagicMock:
    """Return a mock DynamoDB Table that implements query() with the given items."""
    tbl = MagicMock()
    all_items = items or []

    def _query(**kwargs):
        kce = kwargs.get('KeyConditionExpression')
        # Determine prefix from the _Key object if present
        prefix = None
        if isinstance(kce, _Key) and hasattr(kce, '_prefix'):
            prefix = kce._prefix
        # Also check for a chained & expression (both sides are _Key)
        result = []
        for item in all_items:
            if prefix is not None:
                if item.get('sk', '').startswith(prefix):
                    result.append(item)
            else:
                result.append(item)
        return {'Items': result}

    tbl.query.side_effect = _query
    return tbl


def _make_vehicles_table(vin: str | None = _VIN, fleet_id: str = _FLEET_ID) -> MagicMock:
    tbl = MagicMock()
    if vin:
        tbl.get_item.return_value = {
            'Item': {'vehicleId': _VID, 'vin': vin, 'fleetId': fleet_id}
        }
    else:
        tbl.get_item.return_value = {'Item': {'vehicleId': _VID, 'fleetId': fleet_id}}
    return tbl


def _make_live_plan_table(mode: str | None = 'fwe', state: str = 'live') -> MagicMock:
    tbl = MagicMock()
    tbl.get_item.return_value = {
        'Item': {'planDate': 'roster', 'sk': _VID, 'state': state, 'mode': mode}
    }
    return tbl


def _make_commands_table(command_id: str | None = None,
                         status: str | None = None,
                         reason_code: int | None = None) -> MagicMock:
    """Return a mock commands table.  When command_id is set, GetItem for it
    returns a row with the given status/reasonCode.  For any other key, returns
    an empty item.
    """
    tbl = MagicMock()

    def _get_item(Key=None, **kwargs):
        kid = (Key or {}).get('commandId')
        if kid and kid == command_id:
            item: dict = {}
            if status is not None:
                item['status'] = status
            if reason_code is not None:
                from decimal import Decimal
                item['reasonCode'] = Decimal(str(reason_code))
            return {'Item': item} if item else {}
        return {}

    tbl.get_item.side_effect = _get_item
    return tbl


# ===========================================================================
# Tests: last_known_state.get_lks_route_data
# ===========================================================================

class TestGetLksRouteData(unittest.TestCase):
    """R1-R20: route data builder."""

    def _call(self, vin=_VIN, items=None, mode='fwe', state='live',
              lp_raises=False, commands_table=None,
              signal_catalog=None) -> dict:
        vt = _make_vehicles_table(vin=vin)
        lp_tbl = _make_live_plan_table(mode=mode, state=state)
        if lp_raises:
            lp_tbl.get_item.side_effect = RuntimeError('DDB error')
        lks_items = items if items is not None else []
        lt = _make_lks_table(lks_items)
        if commands_table is None:
            commands_table = _make_commands_table()
        return last_known_state.get_lks_route_data(
            _VID, vt, lt, lp_tbl, commands_table,
            signal_catalog=signal_catalog,
        )

    def test_r3_no_vin_returns_empty_shape(self):
        """R3: vehicle item with no VIN → empty lists, not 404."""
        resp = self._call(vin=None)
        self.assertEqual(resp['vehicleId'], _VID)
        self.assertIsNone(resp['vin'])
        self.assertEqual(resp['templates'], [])
        self.assertEqual(resp['sessions'], [])
        self.assertEqual(resp['signals'], [])

    def test_r4_no_lks_items_returns_empty_shape(self):
        """R4: vehicle has VIN but no LKS items → empty lists."""
        resp = self._call(vin=_VIN, items=[])
        self.assertEqual(resp['vin'], _VIN)
        self.assertEqual(resp['templates'], [])
        self.assertEqual(resp['sessions'], [])
        self.assertEqual(resp['signals'], [])
        self.assertIsNone(resp['agent']['lastCheckinAt'])

    def test_r5_populated_shape(self):
        """R5: items present → all lists populated; signalId parsed from sk."""
        items = [_sync_item(), _template_item(), _session_item(), _signal_item()]
        resp = self._call(vin=_VIN, items=items)
        self.assertEqual(len(resp['templates']), 1)
        self.assertEqual(resp['templates'][0]['name'], 'vehicle-status')
        self.assertEqual(resp['templates'][0]['syncStatus'], 'HEALTHY')
        self.assertEqual(len(resp['sessions']), 1)
        self.assertEqual(resp['sessions'][0]['template'], 'vehicle-status')
        self.assertEqual(resp['sessions'][0]['operation'], 'activate')
        self.assertEqual(len(resp['signals']), 1)
        # signalId must come from sk="SIGNAL#66", not from an absent signalId attr
        self.assertEqual(resp['signals'][0]['signalId'], 66)
        self.assertAlmostEqual(resp['signals'][0]['value'], 72.5)
        self.assertIsNotNone(resp['agent']['lastCheckinAt'])
        self.assertIsNotNone(resp['agent']['heldSince'])

    def test_r6_onboard_agent_true_when_fwe_live(self):
        """R6: liveTier mode='fwe' and state='live' → onboardAgent=True."""
        resp = self._call(mode='fwe', state='live')
        self.assertTrue(resp['onboardAgent'])

    def test_r7_onboard_agent_false_when_mode_none(self):
        """R7: liveTier mode=None → onboardAgent=False."""
        resp = self._call(mode=None)
        self.assertFalse(resp['onboardAgent'])

    def test_r7b_onboard_agent_true_when_fwe_not_live(self):
        """R6b/FG4.1: mode='fwe' + state='provisioning' → onboardAgent=True (state ignored)."""
        resp = self._call(mode='fwe', state='provisioning')
        self.assertTrue(resp['onboardAgent'])

    def test_r8_onboard_agent_false_on_lp_error(self):
        """R8: live-plan GetItem raises → onboardAgent=False, no exception propagated."""
        resp = self._call(lp_raises=True)
        self.assertFalse(resp['onboardAgent'])

    def test_r9_signal_items_in_signals_list(self):
        """R9: SIGNAL# items appear in signals with correct fields; ID from sk."""
        items = [_signal_item(66)]
        resp = self._call(vin=_VIN, items=items)
        self.assertEqual(len(resp['signals']), 1)
        sig = resp['signals'][0]
        # signalId must come from sk="SIGNAL#66"; the fixture has no signalId attr
        self.assertEqual(sig['signalId'], 66)
        self.assertEqual(sig['valueType'], 'double_value')
        self.assertEqual(sig['template'], 'vehicle-status')

    def test_r10_template_items_in_templates_list(self):
        """R10: TEMPLATE# items appear in templates with correct fields."""
        items = [_template_item('vehicle-location')]
        resp = self._call(vin=_VIN, items=items)
        self.assertEqual(len(resp['templates']), 1)
        self.assertEqual(resp['templates'][0]['name'], 'vehicle-location')

    def test_r11_session_items_in_sessions_list(self):
        """R11: SESSION# items appear in sessions with correct fields."""
        items = [_session_item('vehicle-status')]
        resp = self._call(vin=_VIN, items=items)
        self.assertEqual(len(resp['sessions']), 1)
        self.assertEqual(resp['sessions'][0]['lastCommandId'], 'CMD-001')

    def test_r12_command_status_and_reason_code_from_commands_table(self):
        """R12/FG4.1: commandStatus and reasonCode filled from the commands table row."""
        items = [_session_item('vehicle-status')]  # lastCommandId='CMD-001'
        cmds_tbl = _make_commands_table(
            command_id='CMD-001',
            status='FAILED',
            reason_code=3,
        )
        resp = self._call(vin=_VIN, items=items, commands_table=cmds_tbl)
        self.assertEqual(len(resp['sessions']), 1)
        s = resp['sessions'][0]
        self.assertEqual(s['commandStatus'], 'FAILED')
        self.assertEqual(s['reasonCode'], 3)

    def test_r13_command_status_null_when_row_missing(self):
        """R13/FG4.1: commands row absent → commandStatus and reasonCode both null."""
        items = [_session_item('vehicle-status')]  # lastCommandId='CMD-001'
        # commands table returns empty item for any key
        cmds_tbl = _make_commands_table()  # no matching row
        resp = self._call(vin=_VIN, items=items, commands_table=cmds_tbl)
        s = resp['sessions'][0]
        self.assertIsNone(s['commandStatus'])
        self.assertIsNone(s['reasonCode'])

    def test_r14_command_status_null_when_commands_table_none(self):
        """R14/FG4.1: commands_table=None → commandStatus and reasonCode both null."""
        items = [_session_item('vehicle-status')]
        # Pass commands_table=None directly (bypasses the _call default)
        vt = _make_vehicles_table(vin=_VIN)
        lp_tbl = _make_live_plan_table()
        lt = _make_lks_table(items)
        resp = last_known_state.get_lks_route_data(_VID, vt, lt, lp_tbl, None)
        s = resp['sessions'][0]
        self.assertIsNone(s['commandStatus'])
        self.assertIsNone(s['reasonCode'])

    def test_r15_undecodable_signals_is_sorted_list(self):
        """R15/FG4.1: undecodableSignals stored as DDB List → returned as sorted list of ints."""
        from decimal import Decimal
        tpl = dict(_template_item())
        # Simulate what boto3 returns for a DynamoDB List of Numbers
        tpl['undecodableSignals'] = [Decimal('243'), Decimal('66')]
        resp = self._call(vin=_VIN, items=[tpl])
        uds = resp['templates'][0]['undecodableSignals']
        self.assertIsInstance(uds, list)
        self.assertEqual(uds, [66, 243])  # sorted

    def test_r16_undecodable_signals_empty_list_when_absent(self):
        """R16/FG4.1: undecodableSignals absent from DDB item → returned as []."""
        tpl = dict(_template_item())
        tpl.pop('undecodableSignals', None)
        resp = self._call(vin=_VIN, items=[tpl])
        uds = resp['templates'][0]['undecodableSignals']
        self.assertIsInstance(uds, list)
        self.assertEqual(uds, [])

    def test_r17_template_sent_at_from_sync_sent_map(self):
        """R17/FG4.3: template sentAt populated from SYNC item's sent[syncId].sentAt.

        Two entries in sent so the wrong-ID mutant picks the wrong value.
        """
        sync_id = 'lks:vehicle-status@abc123def456'
        other_id = 'lks:vehicle-location@xxxxyyyyzzzz'
        sent_at_ms = _NOW_MS - 20_000
        other_at_ms = _NOW_MS - 99_000  # distinct value

        sync = _sync_item(sent={
            other_id: {'sentAt': Decimal(str(other_at_ms))},  # first; mutant picks this
            sync_id:  {'sentAt': Decimal(str(sent_at_ms))},   # correct target is second
        })

        tpl = _template_item()  # syncId = 'lks:vehicle-status@abc123def456'

        resp = self._call(vin=_VIN, items=[sync, tpl])
        self.assertEqual(len(resp['templates']), 1)
        self.assertEqual(resp['templates'][0]['sentAt'], sent_at_ms)

    def test_r17b_template_sent_at_null_when_absent(self):
        """R17b/FG4.3: sentAt is None when SYNC item has no sent entry for the template's syncId."""
        items = [_sync_item(), _template_item()]  # _sync_item() has no 'sent' map
        resp = self._call(vin=_VIN, items=items)
        self.assertIsNone(resp['templates'][0]['sentAt'])

    def test_r18_signal_count_from_sync_sent_signal_ids(self):
        """R18/B-W7: signalCount = len(sent[syncId].signalIds) on the template."""
        sync_id = 'lks:vehicle-status@abc123def456'
        # sent entry has 5 signal IDs
        sync = _sync_item(sent={
            sync_id: {
                'sentAt': Decimal(str(_NOW_MS - 20_000)),
                'signalIds': [Decimal('66'), Decimal('243'), Decimal('301'),
                              Decimal('302'), Decimal('303')],
            }
        })
        tpl = _template_item()  # syncId = 'lks:vehicle-status@abc123def456'
        resp = self._call(vin=_VIN, items=[sync, tpl])
        self.assertEqual(resp['templates'][0]['signalCount'], 5)

    def test_r18b_signal_count_null_when_no_sent_entry(self):
        """R18b/B-W7: signalCount is None when SYNC has no sent entry for the template."""
        items = [_sync_item(), _template_item()]  # sync has no 'sent' map
        resp = self._call(vin=_VIN, items=items)
        self.assertIsNone(resp['templates'][0]['signalCount'])

    def test_r18c_signal_count_null_when_sent_entry_has_no_signal_ids(self):
        """R18c/B-W7: signalCount is None when the sent entry has no signalIds field."""
        sync_id = 'lks:vehicle-status@abc123def456'
        sync = _sync_item(sent={sync_id: {'sentAt': Decimal(str(_NOW_MS - 10_000))}})
        tpl = _template_item()
        resp = self._call(vin=_VIN, items=[sync, tpl])
        self.assertIsNone(resp['templates'][0]['signalCount'])

    def test_r19_unit_from_signal_catalog(self):
        """R19/B-W6: signals[].unit populated from signal_catalog keyed by string signal ID."""
        items = [_signal_item(66)]
        # catalog key is string "66"
        catalog = {'66': {'name': 'speed', 'unit': 'km/h', 'vssPath': '', 'dataType': 'float'}}
        resp = self._call(vin=_VIN, items=items, signal_catalog=catalog)
        self.assertEqual(resp['signals'][0]['unit'], 'km/h')

    def test_r19b_unit_null_when_catalog_has_no_entry(self):
        """R19b/B-W6: signals[].unit is null when signal is not in catalog."""
        items = [_signal_item(66)]
        # Catalog has a different ID; signal 66 not present
        catalog = {'243': {'name': 'odometer', 'unit': 'km', 'vssPath': '', 'dataType': 'float'}}
        resp = self._call(vin=_VIN, items=items, signal_catalog=catalog)
        self.assertIsNone(resp['signals'][0]['unit'])

    def test_r19c_unit_null_when_no_catalog(self):
        """R19c/B-W6: signals[].unit is null when no catalog is provided."""
        items = [_signal_item(66)]
        resp = self._call(vin=_VIN, items=items)  # no signal_catalog
        self.assertIsNone(resp['signals'][0]['unit'])

    def test_r20_held_since_zero_maps_to_null(self):
        """R20: heldSince == 0 in the DDB item → agent.heldSince = null in response."""
        sync = dict(_sync_item())
        sync['heldSince'] = Decimal('0')
        resp = self._call(vin=_VIN, items=[sync])
        self.assertIsNone(resp['agent']['heldSince'])

    def test_r20b_held_since_negative_maps_to_null(self):
        """R20b: heldSince < 0 → agent.heldSince = null."""
        sync = dict(_sync_item())
        sync['heldSince'] = Decimal('-1')
        resp = self._call(vin=_VIN, items=[sync])
        self.assertIsNone(resp['agent']['heldSince'])

    def test_r20c_held_since_positive_preserved(self):
        """R20c: heldSince > 0 → preserved as-is."""
        resp = self._call(vin=_VIN, items=[_sync_item()])
        self.assertEqual(resp['agent']['heldSince'], _HELD_SINCE_MS)


# ===========================================================================
# Tests: time-field source pinning (A-W1)
# ===========================================================================

class TestTimeFieldSources(unittest.TestCase):
    """TF1-TF5: each time field in the response equals its specific source DDB attribute."""

    def _call(self, items) -> dict:
        vt = _make_vehicles_table(vin=_VIN)
        lp_tbl = _make_live_plan_table()
        lt = _make_lks_table(items)
        return last_known_state.get_lks_route_data(
            _VID, vt, lt, lp_tbl, _make_commands_table()
        )

    def test_tf1_session_times_from_correct_source_fields(self):
        """TF1/A-W1: each session time field equals its specific source DDB attribute.

        Distinct values for each field (see _CMD_AT_MS etc.) prevent mutants
        that swap adjacent fields from surviving.  Catches M8 (sentAt↔deactivateAt)
        and M9 (lastDataAt↔lastDataCarTimeMs).
        """
        resp = self._call([_session_item('vehicle-status')])
        s = resp['sessions'][0]
        self.assertEqual(s['sentAt'],           _CMD_AT_MS,   "sentAt must come from lastCommandAt")
        self.assertEqual(s['deactivateAt'],      _WATCH_UNTIL_MS, "deactivateAt must come from watchUntil")
        self.assertEqual(s['lastDataAt'],        _LAST_DATA_MS,   "lastDataAt must come from lastDataAt")
        self.assertEqual(s['lastDataCarTimeMs'], _LAST_DATA_CAR,  "lastDataCarTimeMs must come from lastDataCarTimeMs")

    def test_tf2_agent_times_from_correct_source_fields(self):
        """TF2/A-W1: heldSince and lastCheckinAt come from their own source attrs.

        Catches M11 (heldSince↔lastCheckinAt).
        """
        resp = self._call([_sync_item()])
        agent = resp['agent']
        self.assertEqual(agent['lastCheckinAt'], _CHECKIN_AT_MS, "lastCheckinAt must come from lastCheckinAt attr")
        self.assertEqual(agent['heldSince'],     _HELD_SINCE_MS, "heldSince must come from heldSince attr")

    def test_tf3_signal_times_from_correct_source_fields(self):
        """TF3/A-W1: carTimeMs and receivedAt come from their own source attrs.

        Catches M10 (carTimeMs↔receivedAt).
        """
        resp = self._call([_signal_item(66)])
        sig = resp['signals'][0]
        self.assertEqual(sig['carTimeMs'],  _SIG_CAR_MS,         "carTimeMs must come from carTimeMs attr")
        self.assertEqual(sig['receivedAt'], _SIG_CAR_MS + 500,   "receivedAt must come from receivedAt attr")
        # Verify they differ (the fixture guarantees this, but explicit is better)
        self.assertNotEqual(sig['carTimeMs'], sig['receivedAt'])

    def test_tf4_signal_query_uses_vin_not_vehicle_id(self):
        """TF4/A-W1: query_lks_signal_items queries the table by VIN (not by vehicle_id).

        Mutant M1 from the review changes the query to use vehicle_id; this test
        catches that by asserting the recorded PK value equals _VIN.
        """
        mock_table = _make_lks_table([])
        last_known_state.query_lks_signal_items(_VIN, mock_table)
        kce = mock_table.query.call_args[1]['KeyConditionExpression']
        self.assertEqual(kce._eq_val, _VIN)

    def test_tf5_route_query_uses_vin_not_vehicle_id(self):
        """TF5/A-W1: get_lks_route_data queries the LKS table by VIN, not vehicle_id.

        Mutant M2 from the review changes _query_lks_all_items to pass vehicle_id;
        this test catches that because _VID != _VIN.
        """
        lt = _make_lks_table([_signal_item(66)])
        vt = _make_vehicles_table(vin=_VIN)
        lp_tbl = _make_live_plan_table()
        last_known_state.get_lks_route_data(_VID, vt, lt, lp_tbl)
        # _query_lks_all_items calls table.query; check the PK value
        kce = lt.query.call_args[1]['KeyConditionExpression']
        self.assertEqual(kce._eq_val, _VIN,
                         f"Query must use vin={_VIN!r}, not vehicle_id={_VID!r}")


# ===========================================================================
# Tests: fleet authorization (via index.py route)
# ===========================================================================

class _RouteSetup(unittest.TestCase):
    """Shared setUp for route-level auth tests."""

    def setUp(self):
        self.mock_dynamodb = MagicMock()
        self.mock_vehicles_table = MagicMock()
        self.mock_lks_table = MagicMock()
        self.mock_live_plan_table = MagicMock()
        self.mock_generic_table = MagicMock()

        self.mock_vehicles_table.get_item.return_value = {
            'Item': {'vehicleId': _VID, 'vin': _VIN, 'fleetId': _FLEET_ID}
        }
        self.mock_lks_table.query.return_value = {'Items': []}
        self.mock_live_plan_table.get_item.return_value = {
            'Item': {'planDate': 'roster', 'sk': _VID, 'state': 'live', 'mode': 'fwe'}
        }
        self.mock_generic_table.get_item.return_value = {}
        self.mock_generic_table.scan.return_value = {'Items': []}
        self.mock_generic_table.query.return_value = {'Items': [], 'Count': 0}

        def _table_factory(name):
            if not name:
                return self.mock_generic_table
            n = str(name).lower()
            if 'vehicles' in n and 'certificate' not in n:
                return self.mock_vehicles_table
            if 'lks-vehicle' in n or 'lks_vehicle' in n:
                return self.mock_lks_table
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
            'LIVE_PLAN_TABLE_NAME': 'test-live-plan',
            'LKS_VEHICLE_STATE_TABLE_NAME': _TABLE,
            'SERVICE_HISTORY_TABLE_NAME': 'test-service-history',
            'FLEET_ENROLLMENT_TABLE_NAME': 'test-fleet-enrollment',
        })
        self._env_patch.start()

    def tearDown(self):
        self._ddb_patch.stop()
        self._boto3_client_patch.stop()
        self._env_patch.stop()

    @staticmethod
    def _event(vehicle_id: str = _VID, groups: str = 'platform-admin') -> dict:
        return {
            'httpMethod': 'GET',
            'path': f'/api/v1/vehicles/{vehicle_id}/last-known-state',
            'body': None,
            'requestContext': {
                'authorizer': {
                    'claims': {
                        'cognito:groups': groups,
                        'custom:fleetIds': _FLEET_ID,
                    }
                }
            },
            'queryStringParameters': None,
            'pathParameters': None,
            'headers': {},
        }


class TestRouteAuthorization(_RouteSetup):
    """R1 (viewer reads), R2 (other-fleet 403)."""

    def test_r1_fleet_viewer_can_read(self):
        """R1: fleet-viewer (has_unscoped_access=True) gets 200."""
        resp = index.handler(self._event(groups='fleet-viewer'), {})
        self.assertEqual(resp['statusCode'], 200)
        body = json.loads(resp['body'])
        self.assertEqual(body['vehicleId'], _VID)

    def test_r1_platform_admin_can_read(self):
        """R1b: platform-admin gets 200."""
        resp = index.handler(self._event(groups='platform-admin'), {})
        self.assertEqual(resp['statusCode'], 200)

    def test_r2_scoped_operator_own_fleet_can_read(self):
        """R2a: fleet-operator for the car's fleet gets 200."""
        resp = index.handler(
            self._event(groups='fleet-operator'),
            {}
        )
        self.assertEqual(resp['statusCode'], 200)

    def test_r2_scoped_operator_other_fleet_gets_403(self):
        """R2: fleet-operator for a DIFFERENT fleet gets 403."""
        event = self._event(groups='fleet-operator')
        # Override claims so the operator belongs to a different fleet
        event['requestContext']['authorizer']['claims']['custom:fleetIds'] = _OTHER_FLEET
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 403)
        body = json.loads(resp['body'])
        self.assertIn('error', body)

    def test_r2_scoped_no_fleet_id_on_vehicle_gets_403(self):
        """R2b: scoped caller + vehicle has no fleetId → 403."""
        self.mock_vehicles_table.get_item.return_value = {
            'Item': {'vehicleId': _VID, 'vin': _VIN}  # no fleetId
        }
        event = self._event(groups='fleet-operator')
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 403)


# ===========================================================================
# Tests: _build_live_vehicle_state LKS signal merge
# ===========================================================================

class TestLksSignalMerge(unittest.TestCase):
    """M1-M9: signal merge in _build_live_vehicle_state."""

    def _build_state(self, redis_signals: dict, redis_timestamps: dict,
                     lks_items: list[dict], vin: str = _VIN,
                     lks_table_name: str = _TABLE,
                     catalog: dict | None = None) -> dict:
        """Call _build_live_vehicle_state with controlled Redis and LKS state."""
        rc = MagicMock()
        rc.hgetall.side_effect = lambda key: (
            redis_signals if ':signals' in key
            else redis_timestamps if ':timestamps' in key
            else {'lastConnectedAt': str(_NOW_MS), 'lastSeenAt': str(_NOW_MS),
                  'connectionStatus': 'connected'}
            if ':meta' in key else {}
        )

        mock_lks_table = _make_lks_table(lks_items)
        mock_dynamodb = MagicMock()
        mock_dynamodb.Table.return_value = mock_lks_table

        with patch.dict(os.environ, {'LKS_VEHICLE_STATE_TABLE_NAME': lks_table_name}):
            with patch.object(index, 'dynamodb', mock_dynamodb):
                # Stub signal catalog — use provided catalog or empty dict.
                with patch.object(index, '_get_signal_catalog', return_value=catalog or {}):
                    return index._build_live_vehicle_state('VEH-X', rc, vin=vin)

    def test_m1_newer_lks_wins_over_older_redis(self):
        """M1: LKS carTimeMs > Redis timestamp → LKS value replaces Redis value."""
        redis_arrival = _NOW_MS - 10_000   # Redis arrived 10s ago
        lks_car_time = _NOW_MS - 5_000     # LKS measured 5s ago (newer)

        result = self._build_state(
            redis_signals={'66': '55.0'},
            redis_timestamps={'66': str(redis_arrival)},
            lks_items=[_signal_item(66, car_time=lks_car_time, value=72.5)],
        )
        sigs = {s['signalId']: s for s in result.get('liveSignals', [])}
        self.assertIn(66, sigs)
        # LKS wins
        self.assertAlmostEqual(float(sigs[66]['value']), 72.5, places=1)
        self.assertEqual(sigs[66]['source'], 'last-known-state')
        self.assertEqual(sigs[66]['vehicleTimeMs'], lks_car_time)

    def test_m2_newer_redis_wins_over_older_lks(self):
        """M2: Redis arrival_time >= LKS carTimeMs → Redis value kept."""
        redis_arrival = _NOW_MS - 1_000    # Redis arrived 1s ago
        lks_car_time = _NOW_MS - 10_000    # LKS is older (10s ago)

        result = self._build_state(
            redis_signals={'66': '55.0'},
            redis_timestamps={'66': str(redis_arrival)},
            lks_items=[_signal_item(66, car_time=lks_car_time, value=72.5)],
        )
        sigs = {s['signalId']: s for s in result.get('liveSignals', [])}
        self.assertIn(66, sigs)
        # Redis wins
        self.assertAlmostEqual(float(sigs[66]['value']), 55.0, places=1)
        self.assertEqual(sigs[66]['source'], 'campaign')

    def test_m2b_tie_redis_wins(self):
        """M2b/A-S: LKS carTimeMs == Redis timestamp → Redis wins (> not >=).

        Pins the tie-break direction.  MUT13 changes > to >= and this test fails.
        """
        tie_ms = _NOW_MS - 5_000
        result = self._build_state(
            redis_signals={'66': '55.0'},
            redis_timestamps={'66': str(tie_ms)},
            lks_items=[_signal_item(66, car_time=tie_ms, value=72.5)],
        )
        sigs = {s['signalId']: s for s in result.get('liveSignals', [])}
        self.assertIn(66, sigs)
        self.assertAlmostEqual(float(sigs[66]['value']), 55.0, places=1)
        self.assertEqual(sigs[66]['source'], 'campaign')

    def test_m2c_lks_car_older_but_received_newer_redis_wins(self):
        """M2c/A-W2: LKS carTimeMs < Redis timestamp but LKS receivedAt > Redis → Redis wins.

        Comparison must use carTimeMs, not receivedAt.  Values chosen so that
        carTimeMs < redis_ts < receivedAt, making the two timestamps land on
        opposite sides of the Redis arrival.  MUT12 changes comparison to use
        receivedAt; that mutant makes LKS win instead of Redis.
        """
        redis_arrival = _NOW_MS - 10_000   # Redis arrived 10s ago
        lks_car_time  = _NOW_MS - 20_000   # LKS measured 20s ago (older)
        lks_rcv_time  = _NOW_MS - 1_000    # LKS received only 1s ago (newer than Redis)
        # Relationship: lks_car_time < redis_arrival < lks_rcv_time
        # Correct code: compares car_time (-20s) > redis_ts (-10s) → False → Redis wins
        # Mutant code:  compares rcv_time  (-1s)  > redis_ts (-10s) → True  → LKS wins (wrong)
        result = self._build_state(
            redis_signals={'66': '55.0'},
            redis_timestamps={'66': str(redis_arrival)},
            lks_items=[_signal_item(66, car_time=lks_car_time, value=72.5,
                                    received_at=lks_rcv_time)],
        )
        sigs = {s['signalId']: s for s in result.get('liveSignals', [])}
        self.assertIn(66, sigs)
        # Redis wins because LKS carTimeMs is older than the Redis arrival time
        self.assertAlmostEqual(float(sigs[66]['value']), 55.0, places=1)
        self.assertEqual(sigs[66]['source'], 'campaign')

    def test_m3_lks_only_signal_added(self):
        """M3: LKS signal not in Redis → added to live_signals."""
        result = self._build_state(
            redis_signals={},
            redis_timestamps={},
            lks_items=[_signal_item(243, car_time=_NOW_MS - 500, value=12345.0,
                                    name='Vehicle.TraveledDistance')],
        )
        sigs = {s['signalId']: s for s in result.get('liveSignals', [])}
        self.assertIn(243, sigs)
        self.assertEqual(sigs[243]['source'], 'last-known-state')

    def test_m4_redis_only_signal_kept_with_campaign_source(self):
        """M4: Redis signal absent from LKS → kept with source="campaign"."""
        result = self._build_state(
            redis_signals={'66': '55.0'},
            redis_timestamps={'66': str(_NOW_MS - 100)},
            lks_items=[],  # no LKS items
        )
        sigs = {s['signalId']: s for s in result.get('liveSignals', [])}
        self.assertIn(66, sigs)
        self.assertEqual(sigs[66]['source'], 'campaign')

    def test_m5_vehicle_time_ms_on_lks_absent_on_redis(self):
        """M5: vehicleTimeMs is set for LKS values, absent for Redis-only values."""
        result = self._build_state(
            redis_signals={'66': '55.0', '243': '12000.0'},
            redis_timestamps={'66': str(_NOW_MS - 10_000), '243': str(_NOW_MS - 100)},
            lks_items=[_signal_item(66, car_time=_NOW_MS - 5_000)],  # only signal 66
        )
        sigs = {s['signalId']: s for s in result.get('liveSignals', [])}
        # Signal 66: LKS wins → vehicleTimeMs present
        self.assertIn('vehicleTimeMs', sigs[66])
        # Signal 243: Redis only → no vehicleTimeMs
        self.assertNotIn('vehicleTimeMs', sigs.get(243, {}))

    def test_m6_no_lks_table_env_redis_unchanged(self):
        """M6: LKS_VEHICLE_STATE_TABLE_NAME absent → Redis signals unmerged, no crash."""
        result = self._build_state(
            redis_signals={'66': '55.0'},
            redis_timestamps={'66': str(_NOW_MS - 100)},
            lks_items=[_signal_item(66, car_time=_NOW_MS - 5_000)],
            lks_table_name='',  # empty → not configured
        )
        sigs = {s['signalId']: s for s in result.get('liveSignals', [])}
        self.assertIn(66, sigs)
        # source not set when no merge ran
        self.assertNotIn('source', sigs[66])

    def test_m7_lks_wins_catalog_name_preserved(self):
        """M7/A-C2: when LKS wins, the catalog name is NOT overwritten by the FQN.

        Redis entry has name='speed' (from catalog).  LKS item has name='Vehicle.Speed'.
        After an LKS win, the entry must still have name='speed' so name-keyed readers
        (latestTelemetry, fuelLevel, odometer, etc.) keep working.

        MUT14 changes the merge to do a full .update() which overwrites the name.
        """
        # catalog: ID "66" → name "speed"
        catalog = {'66': {'name': 'speed', 'vssPath': 'Vehicle.Speed', 'unit': 'km/h', 'dataType': 'float'}}
        redis_arrival = _NOW_MS - 10_000
        lks_car_time  = _NOW_MS - 5_000  # LKS is newer → LKS wins

        result = self._build_state(
            redis_signals={'66': '55.0'},
            redis_timestamps={'66': str(redis_arrival)},
            lks_items=[_signal_item(66, car_time=lks_car_time, value=72.5,
                                    name='Vehicle.Speed')],
            catalog=catalog,
        )
        sigs = {s['signalId']: s for s in result.get('liveSignals', [])}
        self.assertIn(66, sigs)
        self.assertAlmostEqual(float(sigs[66]['value']), 72.5, places=1)
        # name must come from the catalog, not the FQN from the LKS item
        self.assertEqual(sigs[66]['name'], 'speed',
                         "LKS win must preserve catalog name 'speed', not overwrite with FQN")

    def test_m8_lks_wins_derived_field_uses_merged_value(self):
        """M8/A-C2: merge runs before sig_by_name so derived fields (speed) use merged value.

        Redis has speed=55.0 (older).  LKS has Vehicle.Speed=72.5 (newer).
        Catalog maps ID 66 → name 'speed'.  After the merge, result['speed'] must be 72.5.

        MUT15 moves the merge after sig_by_name; with that mutant, result['speed'] stays 55.0.
        """
        catalog = {'66': {'name': 'speed', 'vssPath': 'Vehicle.Speed', 'unit': 'km/h', 'dataType': 'float'}}
        redis_arrival = _NOW_MS - 10_000
        lks_car_time  = _NOW_MS - 5_000  # LKS is newer → LKS wins

        result = self._build_state(
            redis_signals={'66': '55.0'},
            redis_timestamps={'66': str(redis_arrival)},
            lks_items=[_signal_item(66, car_time=lks_car_time, value=72.5,
                                    name='Vehicle.Speed')],
            catalog=catalog,
        )
        # result['speed'] is extracted by sig_by_name; must reflect the merged value
        self.assertIn('speed', result, "speed must be extracted from live signals")
        self.assertAlmostEqual(result['speed'], 72.5, places=1,
                               msg="speed must use the merged LKS value, not the older Redis value")

    def test_m9_lks_only_extra_uses_catalog_name(self):
        """M9/A-C2: LKS-only extra signal uses catalog name, falls back to FQN.

        When LKS has a signal absent from Redis, the entry is built from scratch.
        The catalog maps the ID to 'odometer'; the LKS item has 'Vehicle.TraveledDistance'.
        The extra must use 'odometer' (catalog), not 'Vehicle.TraveledDistance' (FQN).
        """
        catalog = {'243': {'name': 'odometer', 'vssPath': 'Vehicle.TraveledDistance',
                            'unit': 'km', 'dataType': 'float'}}
        result = self._build_state(
            redis_signals={},
            redis_timestamps={},
            lks_items=[_signal_item(243, car_time=_NOW_MS - 500, value=120000.0,
                                    name='Vehicle.TraveledDistance')],
            catalog=catalog,
        )
        sigs = {s['signalId']: s for s in result.get('liveSignals', [])}
        self.assertIn(243, sigs)
        self.assertEqual(sigs[243]['name'], 'odometer',
                         "extra signal must use catalog name, not FQN")
        self.assertEqual(sigs[243]['source'], 'last-known-state')

    def test_no_redis_meta_still_returns_empty(self):
        """When Redis has no meta, still returns {} (spec D9 invariant)."""
        rc = MagicMock()
        rc.hgetall.side_effect = lambda key: (
            {'66': '55.0'} if ':signals' in key
            else {'66': str(_NOW_MS - 100)} if ':timestamps' in key
            else {}  # no meta
        )
        with patch.dict(os.environ, {'LKS_VEHICLE_STATE_TABLE_NAME': _TABLE}):
            with patch.object(index, '_get_signal_catalog', return_value={}):
                result = index._build_live_vehicle_state('VEH-X', rc, vin=_VIN)
        # spec: no Redis meta → still {}
        self.assertEqual(result, {})

    def test_m1c_merge_query_partition_key_is_vin(self):
        """M1c: the D9 merge queries the LKS table by VIN, not vehicle_id.

        _build_live_vehicle_state is called with vehicle_id='VEH-X' (≠ _VIN).
        The LKS query must use vin (_VIN) as the partition-key value.
        M1c changes ``query_lks_signal_items(vin, ...)`` to
        ``query_lks_signal_items(vehicle_id, ...)``; the recorded ``_eq_val``
        becomes 'VEH-X' and this assertion catches it.

        The existing TF4 pins the query inside query_lks_signal_items (the helper
        itself, M1b).  This test pins the value passed at the D9 merge call site
        inside _build_live_vehicle_state so that M1c — which corrupts the
        argument rather than the helper — is also caught.
        """
        rc = MagicMock()
        rc.hgetall.side_effect = lambda key: (
            {} if ':signals' in key
            else {} if ':timestamps' in key
            else {
                'lastConnectedAt': str(_NOW_MS),
                'lastSeenAt': str(_NOW_MS),
                'connectionStatus': 'connected',
            } if ':meta' in key else {}
        )

        # Build mock table externally so we can inspect query call_args after
        # _build_live_vehicle_state returns.
        mock_lks_table = _make_lks_table([_signal_item(66, car_time=_NOW_MS - 5_000)])
        mock_dynamodb = MagicMock()
        mock_dynamodb.Table.return_value = mock_lks_table

        with patch.dict(os.environ, {'LKS_VEHICLE_STATE_TABLE_NAME': _TABLE}):
            with patch.object(index, 'dynamodb', mock_dynamodb):
                with patch.object(index, '_get_signal_catalog', return_value={}):
                    index._build_live_vehicle_state('VEH-X', rc, vin=_VIN)

        # The merge calls query_lks_signal_items(vin, lks_tbl); verify the
        # partition-key value recorded by _Key.eq() is _VIN, not 'VEH-X'.
        self.assertTrue(
            mock_lks_table.query.called,
            "LKS table must be queried when vin is set and table is configured",
        )
        kce = mock_lks_table.query.call_args[1]['KeyConditionExpression']
        self.assertEqual(
            kce._eq_val, _VIN,
            f"M1c: LKS query must use vin={_VIN!r}, not vehicle_id='VEH-X'",
        )


# ===========================================================================
# Parity test: mirrored constants match _shared/lks_items.py
# ===========================================================================

class TestConstantParity(unittest.TestCase):
    """P1: mirrored constants in last_known_state.py match services/_shared/lks_items.py."""

    def _shared_lks_items(self):
        """Import services/_shared/lks_items.py from the repo root."""
        shared_path = str(_REPO_ROOT / 'services' / '_shared')
        if shared_path not in sys.path:
            sys.path.insert(0, shared_path)
        import importlib
        try:
            return importlib.import_module('lks_items')
        except ModuleNotFoundError:
            self.skipTest(
                'services/_shared/lks_items.py not importable '
                '(run from the repo root or set PYTHONPATH)'
            )

    def test_p1_mirrored_constants_match(self):
        """P1: every mirrored _-prefixed constant in last_known_state equals lks_items."""
        lks = self._shared_lks_items()
        # Map: last_known_state._CONSTANT → lks_items.CONSTANT
        pairs = [
            (last_known_state._STATE_PK,              lks.STATE_PK),
            (last_known_state._STATE_SK,              lks.STATE_SK),
            (last_known_state._SYNC_SK,               lks.SYNC_SK),
            (last_known_state._STATUS_SK_PREFIX,      lks.STATUS_SK_PREFIX),
            (last_known_state._SESSION_SK_PREFIX,     lks.SESSION_SK_PREFIX),
            (last_known_state._SIGNAL_SK_PREFIX,      lks.SIGNAL_SK_PREFIX),
            (last_known_state._F_LAST_CHECKIN_AT,     lks.F_LAST_CHECKIN_AT),
            (last_known_state._F_HELD_SINCE,          lks.F_HELD_SINCE),
            (last_known_state._F_SENT,                lks.F_SENT),
            (last_known_state._SENT_AT,               lks.SENT_AT),
            (last_known_state._SENT_SIGNAL_IDS,       lks.SENT_SIGNAL_IDS),  # B-W7
            (last_known_state._F_SYNC_ID,             lks.F_SYNC_ID),
            (last_known_state._F_SYNC_STATUS,         lks.F_SYNC_STATUS),
            (last_known_state._F_CAR_SYNC_ID,         lks.F_CAR_SYNC_ID),
            (last_known_state._F_CAR_SYNC_SINCE,      lks.F_CAR_SYNC_SINCE),
            (last_known_state._F_SYNC_REASON,         lks.F_SYNC_REASON),
            (last_known_state._F_UNDECODABLE_SIGNALS, lks.F_UNDECODABLE_SIGNALS),
            (last_known_state._F_STRATEGY,            lks.F_STRATEGY),
            (last_known_state._F_LAST_COMMAND_ID,     lks.F_LAST_COMMAND_ID),
            (last_known_state._F_LAST_OPERATION,      lks.F_LAST_OPERATION),
            (last_known_state._F_LAST_SENT_COMMAND_AT, lks.F_LAST_SENT_COMMAND_AT),
            (last_known_state._F_WATCH_UNTIL,         lks.F_WATCH_UNTIL),
            (last_known_state._F_LAST_DATA_AT,        lks.F_LAST_DATA_AT),
            (last_known_state._F_LAST_DATA_CAR_TIME,  lks.F_LAST_DATA_CAR_TIME),
            (last_known_state._F_SIGNAL_ID,           lks.F_SIGNAL_ID),
            (last_known_state._F_SIGNAL_NAME,         lks.F_SIGNAL_NAME),
            (last_known_state._F_VALUE,               lks.F_VALUE),
            (last_known_state._F_VALUE_TYPE,          lks.F_VALUE_TYPE),
            (last_known_state._F_CAR_TIME,            lks.F_CAR_TIME),
            (last_known_state._F_RECEIVED_AT,         lks.F_RECEIVED_AT),
            (last_known_state._F_TEMPLATE,            lks.F_TEMPLATE),
            # VSS 6.1 units marker (review g3d4b cycle 2 W1)
            (last_known_state._F_VSS_UNITS,           lks.F_VSS_UNITS),
            (last_known_state._VSS_UNITS_MARKER,      lks.VSS_UNITS_MARKER),
            # state-templates table constants (C5)
            (last_known_state.TEMPLATES_PK,           lks.TEMPLATES_PK),
            (last_known_state.TEMPLATES_SK,           lks.TEMPLATES_SK),
            (last_known_state.TEMPLATE_PK_PREFIX,     lks.TEMPLATE_PK_PREFIX),
            (last_known_state.DEF_SK,                 lks.DEF_SK),
            (last_known_state.ASSIGN_SK_PREFIX,       lks.ASSIGN_SK_PREFIX),
            (last_known_state.F_BUILT_IN,             lks.F_BUILT_IN),
            (last_known_state.F_AUTO_DEPLOY,          lks.F_AUTO_DEPLOY),
        ]
        for local, shared in pairs:
            self.assertEqual(
                local, shared,
                f'constant mismatch: {local!r} != {shared!r}',
            )


# ===========================================================================
# Tests: W1 — derived fields with LKS zero / bool values (FG4.7)
# ===========================================================================

class TestLksW1DerivedFields(unittest.TestCase):
    """W1: derived fields (speed, ignitionOn) work correctly when LKS wins with 0 or bool."""

    def _build_state(self, redis_signals: dict, redis_timestamps: dict,
                     lks_items: list[dict], catalog: dict | None = None) -> dict:
        rc = MagicMock()
        rc.hgetall.side_effect = lambda key: (
            redis_signals if ':signals' in key
            else redis_timestamps if ':timestamps' in key
            else {'lastConnectedAt': str(_NOW_MS), 'lastSeenAt': str(_NOW_MS),
                  'connectionStatus': 'connected'}
            if ':meta' in key else {}
        )
        mock_lks_table = _make_lks_table(lks_items)
        mock_dynamodb = MagicMock()
        mock_dynamodb.Table.return_value = mock_lks_table
        with patch.dict(os.environ, {'LKS_VEHICLE_STATE_TABLE_NAME': _TABLE}):
            with patch.object(index, 'dynamodb', mock_dynamodb):
                with patch.object(index, '_get_signal_catalog', return_value=catalog or {}):
                    return index._build_live_vehicle_state('VEH-X', rc, vin=_VIN)

    def test_lks_zero_wins_speed_zero(self):
        """W1: LKS value 0 newer than Redis → result['speed'] == 0.0.

        Before the fix, `str(0)` was not stored; `if sig_by_name.get('speed')` was
        falsy for integer 0, so the field was silently omitted.  After the fix
        the value is stored as the Redis string '0', which is truthy, and
        float('0') == 0.0.
        """
        redis_arrival = _NOW_MS - 10_000
        lks_car_time  = _NOW_MS - 5_000
        catalog = {'66': {'name': 'speed', 'unit': 'km/h', 'vssPath': '', 'dataType': 'float'}}
        # _signal_item with value=0 produces Decimal('0') which converts to int 0
        result = self._build_state(
            redis_signals={'66': '55.0'},
            redis_timestamps={'66': str(redis_arrival)},
            lks_items=[_signal_item(66, car_time=lks_car_time, value=0)],
            catalog=catalog,
        )
        self.assertIn('speed', result,
                      "W1: speed must be present even when LKS wins with value 0")
        self.assertAlmostEqual(result['speed'], 0.0, places=1,
                               msg="W1: LKS 0 → speed must be 0.0, not omitted")

    def test_lks_bool_true_wins_ignition_on(self):
        """W1: LKS bool True newer than Redis 'false' → result['ignitionOn'] is True.

        Before the fix, `True == 'true'` is False, so ignitionOn was always False
        for a winning LKS true.  After the fix True is stored as 'true' and
        'true' == 'true' is True.
        """
        redis_arrival = _NOW_MS - 10_000
        lks_car_time  = _NOW_MS - 5_000
        catalog = {'60': {'name': 'ignitionOn', 'unit': '', 'vssPath': '', 'dataType': 'bool'}}
        # Construct item manually: DynamoDB BOOL comes back as Python bool True
        lks_bool_item = {
            'vin': _VIN, 'sk': 'SIGNAL#60',
            'name': 'Vehicle.IgnitionOn',
            'value': True,                               # Python bool (DynamoDB BOOL)
            'valueType': 'bool_value',
            'carTimeMs': Decimal(str(lks_car_time)),
            'receivedAt': Decimal(str(lks_car_time + 500)),
            'template': 'vehicle-status',
        }
        result = self._build_state(
            redis_signals={'60': 'false'},
            redis_timestamps={'60': str(redis_arrival)},
            lks_items=[lks_bool_item],
            catalog=catalog,
        )
        self.assertIn('ignitionOn', result,
                      "W1: ignitionOn must be in result when LKS bool True wins")
        self.assertIs(result['ignitionOn'], True,
                      "W1: LKS True → ignitionOn must be True (not False)")

    def test_lks_bool_false_wins_ignition_off(self):
        """F8: LKS bool False newer than Redis 'true' → result['ignitionOn'] is False.

        Mirror of test_lks_bool_true_wins_ignition_on.  Catches mutant F8 which
        replaces ``"true" if _lks_val else "false"`` with ``"true"`` unconditionally:
        with F8 the False LKS value becomes "true" and ignitionOn ends up True.
        Before FG4.7, this was the case that left ignitionOn unset (the bool was
        not converted to a string, so 'false' in sig_by_name and the ignitionOn
        check never fired).
        """
        redis_arrival = _NOW_MS - 10_000
        lks_car_time  = _NOW_MS - 5_000   # newer → LKS wins
        catalog = {'60': {'name': 'ignitionOn', 'unit': '', 'vssPath': '', 'dataType': 'bool'}}
        lks_bool_item = {
            'vin': _VIN, 'sk': 'SIGNAL#60',
            'name': 'Vehicle.IgnitionOn',
            'value': False,                              # Python bool False (DynamoDB BOOL)
            'valueType': 'bool_value',
            'carTimeMs': Decimal(str(lks_car_time)),
            'receivedAt': Decimal(str(lks_car_time + 500)),
            'template': 'vehicle-status',
        }
        result = self._build_state(
            redis_signals={'60': 'true'},
            redis_timestamps={'60': str(redis_arrival)},
            lks_items=[lks_bool_item],
            catalog=catalog,
        )
        self.assertIn('ignitionOn', result,
                      "F8: ignitionOn must be present when LKS False wins over Redis 'true'")
        self.assertIs(result['ignitionOn'], False,
                      "F8: LKS False → ignitionOn must be False, not True")


# ===========================================================================
# Tests: N5, N6 — LKS win sets timestamp and ageMs correctly (FG4.7)
# ===========================================================================

class TestLksWinTimestampAndAge(unittest.TestCase):
    """N5+N6: on an LKS win, timestamp equals receivedAt and ageMs equals now-receivedAt."""

    def _build_state_at_now(self, redis_signals, redis_timestamps, lks_items,
                            catalog=None) -> dict:
        """Call _build_live_vehicle_state with time.time() pinned to _NOW_MS."""
        rc = MagicMock()
        rc.hgetall.side_effect = lambda key: (
            redis_signals if ':signals' in key
            else redis_timestamps if ':timestamps' in key
            else {'lastConnectedAt': str(_NOW_MS), 'lastSeenAt': str(_NOW_MS),
                  'connectionStatus': 'connected'}
            if ':meta' in key else {}
        )
        mock_lks_table = _make_lks_table(lks_items)
        mock_dynamodb = MagicMock()
        mock_dynamodb.Table.return_value = mock_lks_table
        with patch('time.time', return_value=_NOW_MS / 1000):
            with patch.dict(os.environ, {'LKS_VEHICLE_STATE_TABLE_NAME': _TABLE}):
                with patch.object(index, 'dynamodb', mock_dynamodb):
                    with patch.object(index, '_get_signal_catalog',
                                      return_value=catalog or {}):
                        return index._build_live_vehicle_state('VEH-X', rc, vin=_VIN)

    def test_lks_win_timestamp_equals_received_at(self):
        """N5: on LKS win, signal timestamp equals LKS receivedAt, not Redis arrival time.

        MUT (N5): removing `_redis_entry['timestamp'] = _lks_rcv_ms` leaves the Redis
        arrival time in place.  With two distinct values (redis_arrival vs lks_rcv_ms)
        the assertion catches the mutant.
        """
        redis_arrival = _NOW_MS - 10_000
        lks_car_time  = _NOW_MS - 5_000
        lks_rcv_ms    = lks_car_time + 500   # _signal_item default

        result = self._build_state_at_now(
            redis_signals={'66': '55.0'},
            redis_timestamps={'66': str(redis_arrival)},
            lks_items=[_signal_item(66, car_time=lks_car_time, value=72.5)],
        )
        sigs = {s['signalId']: s for s in result.get('liveSignals', [])}
        self.assertIn(66, sigs)
        self.assertEqual(sigs[66]['timestamp'], lks_rcv_ms,
                         "N5: timestamp must equal LKS receivedAt, not Redis arrival time")

    def test_lks_win_ageMs_from_received_at(self):
        """N6: on LKS win, ageMs is recomputed as now-receivedAt.

        MUT (N6): removing `_redis_entry['ageMs'] = now_ms - _lks_rcv_ms` keeps the
        stale Redis ageMs.  The lks_rcv_ms is 5500 ms more recent than redis_arrival,
        so the corrected ageMs is 5500 ms smaller.  With time.time() pinned the
        expected value is exact.
        """
        redis_arrival = _NOW_MS - 10_000
        lks_car_time  = _NOW_MS - 5_000
        lks_rcv_ms    = lks_car_time + 500   # _NOW_MS - 4_500

        result = self._build_state_at_now(
            redis_signals={'66': '55.0'},
            redis_timestamps={'66': str(redis_arrival)},
            lks_items=[_signal_item(66, car_time=lks_car_time, value=72.5)],
        )
        sigs = {s['signalId']: s for s in result.get('liveSignals', [])}
        self.assertIn(66, sigs)
        self.assertEqual(sigs[66]['ageMs'], _NOW_MS - lks_rcv_ms,
                         "N6: ageMs must equal now-receivedAt, not reused from Redis")


# ===========================================================================
# Tests: N9, N16 — LKS-only extra carries unit and ageMs (FG4.7)
# ===========================================================================

class TestLksExtraUnitAndAge(unittest.TestCase):
    """N9+N16: LKS-only extra signal has catalog unit and correct ageMs."""

    def _build_state_at_now(self, redis_signals, redis_timestamps, lks_items,
                            catalog=None) -> dict:
        rc = MagicMock()
        rc.hgetall.side_effect = lambda key: (
            redis_signals if ':signals' in key
            else redis_timestamps if ':timestamps' in key
            else {'lastConnectedAt': str(_NOW_MS), 'lastSeenAt': str(_NOW_MS),
                  'connectionStatus': 'connected'}
            if ':meta' in key else {}
        )
        mock_lks_table = _make_lks_table(lks_items)
        mock_dynamodb = MagicMock()
        mock_dynamodb.Table.return_value = mock_lks_table
        with patch('time.time', return_value=_NOW_MS / 1000):
            with patch.dict(os.environ, {'LKS_VEHICLE_STATE_TABLE_NAME': _TABLE}):
                with patch.object(index, 'dynamodb', mock_dynamodb):
                    with patch.object(index, '_get_signal_catalog',
                                      return_value=catalog or {}):
                        return index._build_live_vehicle_state('VEH-X', rc, vin=_VIN)

    def test_lks_only_extra_has_unit_from_catalog(self):
        """N9: LKS-only extra signal carries the catalog unit.

        MUT (N9): removing `'unit': _cat_entry.get('unit', '')` from the extra dict
        leaves unit absent or null.  The catalog has 'unit': 'km'; the assertion
        catches the mutant.
        """
        catalog = {'243': {'name': 'odometer', 'vssPath': 'Vehicle.TraveledDistance',
                            'unit': 'km', 'dataType': 'float'}}
        result = self._build_state_at_now(
            redis_signals={},
            redis_timestamps={},
            lks_items=[_signal_item(243, car_time=_NOW_MS - 500, value=120000.0,
                                    name='Vehicle.TraveledDistance')],
            catalog=catalog,
        )
        sigs = {s['signalId']: s for s in result.get('liveSignals', [])}
        self.assertIn(243, sigs)
        self.assertEqual(sigs[243]['unit'], 'km',
                         "N9: extra signal must carry unit from catalog")

    def test_lks_only_extra_has_ageMs(self):
        """N16: LKS-only extra signal carries a correct ageMs.

        MUT (N16): removing `'ageMs': now_ms - _lks_rcv_ms` leaves ageMs absent.
        With time.time() pinned to _NOW_MS and lks_rcv_ms = _NOW_MS - 500 the
        expected ageMs is 500 ms.
        """
        lks_car_time = _NOW_MS - 1_000
        lks_rcv_ms   = lks_car_time + 500   # _NOW_MS - 500
        catalog = {'243': {'name': 'odometer', 'vssPath': 'Vehicle.TraveledDistance',
                            'unit': 'km', 'dataType': 'float'}}
        result = self._build_state_at_now(
            redis_signals={},
            redis_timestamps={},
            lks_items=[_signal_item(243, car_time=lks_car_time, value=120000.0,
                                    name='Vehicle.TraveledDistance')],
            catalog=catalog,
        )
        sigs = {s['signalId']: s for s in result.get('liveSignals', [])}
        self.assertIn(243, sigs)
        self.assertIn('ageMs', sigs[243],
                      "N16: extra signal must have ageMs field")
        self.assertEqual(sigs[243]['ageMs'], _NOW_MS - lks_rcv_ms,
                         "N16: extra ageMs must equal now-receivedAt")


# ===========================================================================
# Tests: N12 — route handler passes signal_catalog (FG4.7)
# ===========================================================================

class TestRouteSignalUnit(_RouteSetup):
    """N12: index.handler passes signal_catalog to get_lks_route_data; unit is non-null."""

    def test_lks_route_unit_non_null_via_handler(self):
        """N12: route passes signal_catalog; unit reaches the LKS route response.

        MUT (N12): changing `signal_catalog=_get_signal_catalog(...)` to
        `signal_catalog=None` makes every signal's unit null.  _get_signal_catalog
        is patched to return a catalog with 'km/h' for signal 66; the assertion
        catches the mutant.
        """
        # Set up the LKS table to return a SIGNAL# item for signal 66
        self.mock_lks_table.query.return_value = {
            'Items': [_signal_item(66)]
        }
        catalog = {'66': {'name': 'speed', 'unit': 'km/h', 'vssPath': '', 'dataType': 'float'}}

        with patch.object(index, '_get_signal_catalog', return_value=catalog):
            resp = index.handler(self._event(groups='platform-admin'), {})

        self.assertEqual(resp['statusCode'], 200)
        body = json.loads(resp['body'])
        self.assertIn('signals', body)
        sig66 = next((s for s in body['signals'] if s.get('signalId') == 66), None)
        self.assertIsNotNone(sig66, "signal 66 must appear in LKS route response")
        self.assertEqual(sig66['unit'], 'km/h',
                         "N12: unit must come from catalog; signal_catalog=None would make it null")


# ===========================================================================
# Tests: location lastUpdated from LKS vehicleTimeMs (FG4.7 location suggestion)
# ===========================================================================

class TestLocationLastUpdatedLks(unittest.TestCase):
    """Location suggestion: when LKS wins lat/lng, lastUpdated uses vehicleTimeMs."""

    def test_location_last_updated_uses_lks_vehicleTimeMs(self):
        """When LKS wins lat/lng, currentLocation.lastUpdated uses LKS vehicleTimeMs.

        Before the fix, lastUpdated came from meta.lastConnectedAt, which is older
        than the winning LKS measurement (LKS only wins when carTimeMs > redis_arrival
        > meta.lastConnectedAt in the typical flow).  After the fix it uses
        vehicleTimeMs (the car GPS timestamp) so the page's 'Updated:' label matches
        the reading it describes.
        """
        meta_conn_ms  = _NOW_MS - 60_000   # older meta time
        lks_car_ms    = _NOW_MS - 5_000    # LKS car time (the winning time)
        redis_arrival = _NOW_MS - 10_000   # LKS wins: lks_car_ms > redis_arrival

        catalog = {
            '77': {'name': 'lat', 'unit': '', 'vssPath': '', 'dataType': 'float'},
            '78': {'name': 'lng', 'unit': '', 'vssPath': '', 'dataType': 'float'},
        }

        rc = MagicMock()
        rc.hgetall.side_effect = lambda key: (
            {'77': '37.0', '78': '-122.0'} if ':signals' in key
            else {'77': str(redis_arrival), '78': str(redis_arrival)}
            if ':timestamps' in key
            else {'lastConnectedAt': str(meta_conn_ms), 'lastSeenAt': str(meta_conn_ms),
                  'connectionStatus': 'connected'}
            if ':meta' in key else {}
        )

        lks_items = [
            {
                'vin': _VIN, 'sk': 'SIGNAL#77',
                'name': 'Vehicle.Latitude',
                'value': Decimal('37.5'),
                'valueType': 'double_value',
                'carTimeMs': Decimal(str(lks_car_ms)),
                'receivedAt': Decimal(str(lks_car_ms + 500)),
                'template': 'vehicle-status',
            },
            {
                'vin': _VIN, 'sk': 'SIGNAL#78',
                'name': 'Vehicle.Longitude',
                'value': Decimal('-122.5'),
                'valueType': 'double_value',
                'carTimeMs': Decimal(str(lks_car_ms)),
                'receivedAt': Decimal(str(lks_car_ms + 500)),
                'template': 'vehicle-status',
            },
        ]

        mock_lks_table = _make_lks_table(lks_items)
        mock_dynamodb = MagicMock()
        mock_dynamodb.Table.return_value = mock_lks_table

        with patch.dict(os.environ, {'LKS_VEHICLE_STATE_TABLE_NAME': _TABLE}):
            with patch.object(index, 'dynamodb', mock_dynamodb):
                with patch.object(index, '_get_signal_catalog', return_value=catalog):
                    result = index._build_live_vehicle_state('VEH-X', rc, vin=_VIN)

        self.assertIn('currentLocation', result)
        self.assertEqual(
            result['currentLocation']['lastUpdated'], lks_car_ms,
            "lastUpdated must use LKS vehicleTimeMs when LKS wins lat/lng, "
            "not meta.lastConnectedAt"
        )
        self.assertNotEqual(
            result['currentLocation']['lastUpdated'], meta_conn_ms,
            "lastUpdated must not equal meta.lastConnectedAt when LKS wins"
        )


if __name__ == '__main__':
    unittest.main()


# ===========================================================================
# Tests: D9 — detail route passes VIN to _build_live_vehicle_state (M1d)
# ===========================================================================

_D9_VID = 'VEH-LKS-D9'                 # vehicle_id used in detail-route tests
_D9_REDIS_ARRIVAL  = _NOW_MS - 10_000   # Redis arrived 10 s ago
_D9_LKS_CAR_TIME   = _NOW_MS - 5_000    # LKS measured 5 s ago (newer → LKS wins)


class TestDetailRouteLksVinPassthrough(unittest.TestCase):
    """M1d: GET /api/v1/vehicles/{id} passes vin (not None) to _build_live_vehicle_state.

    The vehicle detail route at index.py:8655 submits
    ``_build_live_vehicle_state(vehicle_id, rc, vehicle.get('vin'))`` to the
    thread pool.  M1d changes that call to pass ``None`` instead of
    ``vehicle.get('vin')``, disabling the D9 LKS merge entirely.  With None,
    the ``if vin:`` guard at ~:1388 is False, all signals keep
    ``source="campaign"``, and the winning LKS value is lost.

    The test verifies the winning path: a vehicles row with vin=_VIN, a Redis
    signal (66) with an older arrival time, and an LKS item (66) with a newer
    carTimeMs.  After a correct call the signal has source="last-known-state".
    After M1d it has source="campaign".
    """

    def setUp(self):
        self.mock_dynamodb = MagicMock()

        # Vehicles table: row with vin=_VIN (key difference vs M1d)
        self.mock_vehicles_table = MagicMock()
        self.mock_vehicles_table.get_item.return_value = {
            'Item': {
                'vehicleId': _D9_VID,
                'vin': _VIN,          # the VIN the merge uses as PK
                'fleetId': _FLEET_ID,
                'status': 'active',
                'connectionStatus': 'connected',
                'enrollmentStatus': 'ENROLLED',
                'dataSource': 'vehicle-telemetry',
            }
        }
        self.mock_vehicles_table.query.return_value = {'Items': [], 'Count': 0}

        # LKS table: signal 66 with carTimeMs newer than Redis arrival
        self.mock_lks_table = _make_lks_table([
            _signal_item(66, car_time=_D9_LKS_CAR_TIME, value=72.5),
        ])

        # Generic stub for every other table
        self.mock_generic_table = MagicMock()
        self.mock_generic_table.get_item.return_value = {}
        self.mock_generic_table.scan.return_value = {'Items': []}
        self.mock_generic_table.query.return_value = {'Items': [], 'Count': 0}

        def _table_factory(name):
            if not name:
                return self.mock_generic_table
            n = str(name).lower()
            if 'vehicles' in n and 'certificate' not in n and 'link' not in n:
                return self.mock_vehicles_table
            if 'lks-vehicle' in n or 'lks_vehicle' in n:
                return self.mock_lks_table
            return self.mock_generic_table

        self.mock_dynamodb.Table.side_effect = _table_factory

        # Redis mock: signal 66 with an older arrival timestamp
        self.mock_redis = MagicMock()
        self.mock_redis.hgetall.side_effect = lambda key: (
            {'66': '55.0'} if ':signals' in key
            else {'66': str(_D9_REDIS_ARRIVAL)} if ':timestamps' in key
            else {
                'lastConnectedAt': str(_NOW_MS - 60_000),
                'lastSeenAt':      str(_NOW_MS - 60_000),
                'connectionStatus': 'connected',
            } if ':meta' in key else {}
        )

        self._ddb_patch    = patch.object(index, 'dynamodb', self.mock_dynamodb)
        self._redis_patch  = patch.object(index, '_get_redis', return_value=self.mock_redis)
        self._catalog_patch = patch.object(index, '_get_signal_catalog', return_value={})
        self._client_patch = patch.object(index.boto3, 'client', return_value=MagicMock())

        for p in (self._ddb_patch, self._redis_patch,
                  self._catalog_patch, self._client_patch):
            p.start()

        self._env_patch = patch.dict(os.environ, {
            'LKS_VEHICLE_STATE_TABLE_NAME': _TABLE,
            'LIVE_PLAN_TABLE_NAME':         'test-live-plan',
            'SERVICE_HISTORY_TABLE_NAME':   'test-service-history',
            'FLEET_ENROLLMENT_TABLE_NAME':  'test-fleet-enrollment',
        })
        self._env_patch.start()

    def tearDown(self):
        for p in (self._ddb_patch, self._redis_patch,
                  self._catalog_patch, self._client_patch, self._env_patch):
            p.stop()

    @staticmethod
    def _event(vehicle_id: str = _D9_VID) -> dict:
        return {
            'httpMethod': 'GET',
            'path': f'/api/v1/vehicles/{vehicle_id}',
            'body': None,
            'requestContext': {
                'authorizer': {
                    'claims': {
                        'cognito:groups': 'platform-admin',
                        'custom:fleetIds': _FLEET_ID,
                    }
                }
            },
            'queryStringParameters': None,
            'pathParameters': {'vehicleId': vehicle_id},
            'headers': {},
        }

    def test_m1d_detail_route_winning_lks_signal_has_source_lks(self):
        """M1d: vehicle detail GET /api/v1/vehicles/{id} passes vin to merge.

        vehicles row has vin=_VIN.  Redis signal 66 arrived at -10 s.
        LKS signal 66 has carTimeMs at -5 s (newer) → LKS wins.
        Assert liveSignals[66].source == 'last-known-state'.

        M1d passes None instead of vehicle.get('vin'), so vin=None reaches
        _build_live_vehicle_state.  The ``if vin:`` guard short-circuits the
        merge, all signals keep source="campaign", and this assertion fails.
        """
        resp = index.handler(self._event(_D9_VID), {})
        self.assertEqual(resp['statusCode'], 200)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        self.assertIn('liveSignals', vehicle,
                      "vehicle detail response must include liveSignals from merge")
        sigs = {s['signalId']: s for s in vehicle['liveSignals']}
        self.assertIn(66, sigs,
                      "signal 66 from LKS must appear in liveSignals")
        self.assertEqual(
            sigs[66]['source'], 'last-known-state',
            "M1d: winning LKS signal must carry source='last-known-state'; "
            "passing None as vin disables the merge and leaves source='campaign'",
        )


if __name__ == '__main__':
    unittest.main()


# ===========================================================================
# C5: template filtering (T1-T9) and onboardAgent SYNC gate (T9)
# ===========================================================================

_VID2 = "VEH-C5-01"
_VIN2 = "1FMJK1JT0NEA99999"
_T_BUILTIN = "vehicle-status"
_T_NONBUILTIN = "custom-tpl"
_T_DELETED = "deleted-tpl"


def _make_templates_table(def_items: dict | None = None,
                          assign_items: dict | None = None,
                          raise_for: set | None = None) -> MagicMock:
    """Return a mock state-templates DynamoDB Table.

    def_items:   {name: item_or_None}  — None means DEF absent
    assign_items:{name: item_or_None}  — None means ASSIGN absent
    raise_for:   set of names for which GetItem raises (simulate read error)
    """
    def_items = def_items or {}
    assign_items = assign_items or {}
    raise_for = raise_for or set()
    tbl = MagicMock()
    calls: list[dict] = []

    def _get_item(Key=None, **kwargs):
        calls.append(dict(Key or {}))
        pk_val = (Key or {}).get("pk", "")
        sk_val = (Key or {}).get("sk", "")
        # Extract name from pk (TEMPLATE#<name>)
        import last_known_state as _lks
        name = pk_val[len(_lks.TEMPLATE_PK_PREFIX):] if pk_val.startswith(_lks.TEMPLATE_PK_PREFIX) else pk_val
        if name in raise_for:
            raise RuntimeError(f"simulated DDB error for {name}")
        if sk_val == "DEF":
            item = def_items.get(name)
            return {"Item": item} if item is not None else {}
        if sk_val.startswith("ASSIGN#"):
            # Answer only the exact sort key the row was written under (ASSIGN#<vehicleId>), so a
            # lookup by VIN or by any other id misses (review g1 cycle 1 W1).
            item = assign_items.get(name)
            return {"Item": item} if item is not None and item.get("sk") == sk_val else {}
        return {}

    tbl.get_item.side_effect = _get_item
    tbl._calls = calls
    return tbl


def _def_item(name: str, built_in: bool = False, auto_deploy: bool | None = None) -> dict:
    """A DEF row; built-ins are auto-deployed unless auto_deploy says otherwise (as the seed writes them)."""
    ad = built_in if auto_deploy is None else auto_deploy
    return {"pk": f"TEMPLATE#{name}", "sk": "DEF", "builtIn": built_in, "autoDeploy": ad, "name": name}


def _assign_item(name: str, vehicle_id: str = _VID2) -> dict:
    return {"pk": f"TEMPLATE#{name}", "sk": f"ASSIGN#{vehicle_id}", "vehicleId": vehicle_id}


class TestTemplateFiltering(unittest.TestCase):
    """T1-T6: template and session filtering in get_lks_route_data."""

    def _call(self, lks_items, def_items=None, assign_items=None, raise_for=None,
              vehicle_id=_VID2, vin=_VIN2) -> dict:
        vt = _make_vehicles_table(vin=vin)
        lp_tbl = _make_live_plan_table(mode="fwe")
        lt = _make_lks_table(lks_items)
        tpl_tbl = _make_templates_table(def_items=def_items,
                                        assign_items=assign_items,
                                        raise_for=raise_for)
        return last_known_state.get_lks_route_data(
            vehicle_id, vt, lt, lp_tbl, _make_commands_table(),
            templates_table=tpl_tbl,
        )

    def _lks_items_for(self, name: str, with_signal: bool = True) -> list:
        """Return TEMPLATE# + SESSION# + optionally SIGNAL# rows for one template name."""
        items = [
            {"vin": _VIN2, "sk": f"TEMPLATE#{name}", "syncStatus": "NOT_SENT", "syncId": f"id-{name}"},
            {"vin": _VIN2, "sk": f"SESSION#{name}", "lastCommandId": None, "lastOperation": "activate",
             "lastCommandAt": None, "watchUntil": None, "lastDataAt": None, "lastDataCarTimeMs": None},
        ]
        if with_signal:
            items.append({
                "vin": _VIN2, "sk": "SIGNAL#1",
                "name": "Vehicle.Speed", "value": Decimal("72.5"),
                "valueType": "double_value",
                "carTimeMs": Decimal(str(_NOW_MS - 1000)),
                "receivedAt": Decimal(str(_NOW_MS - 500)),
                "template": name,
            })
        return items

    def test_t1_missing_def_hides_template_and_session_keeps_signal(self):
        """T1: template/session for name with no DEF are absent; SIGNAL# rows still listed."""
        items = self._lks_items_for(_T_DELETED)
        # def_items empty → no DEF row
        resp = self._call(items, def_items={})
        # template and session filtered out
        names = [t["name"] for t in resp["templates"]]
        self.assertNotIn(_T_DELETED, names, "T1: deleted template must be filtered out")
        sess_tpls = [s["template"] for s in resp["sessions"]]
        self.assertNotIn(_T_DELETED, sess_tpls, "T1: session for deleted template must be filtered out")
        # signals still present
        self.assertEqual(len(resp["signals"]), 1, "T1: SIGNAL# rows must remain even when template filtered")

    def test_t2_non_builtin_absent_without_assign_present_with_assign(self):
        """T2: non-built-in with DEF but no ASSIGN → absent; with ASSIGN → listed.
        ASSIGN key uses vehicleId not VIN (vehicleId ≠ VIN in fixtures).
        """
        items = self._lks_items_for(_T_NONBUILTIN, with_signal=False)

        # Without ASSIGN row → absent
        resp_no = self._call(items,
                             def_items={_T_NONBUILTIN: _def_item(_T_NONBUILTIN, built_in=False)},
                             assign_items={})
        names = [t["name"] for t in resp_no["templates"]]
        self.assertNotIn(_T_NONBUILTIN, names, "T2: non-builtin without ASSIGN must be absent")

        # With ASSIGN row for vehicleId → listed
        resp_yes = self._call(items,
                              def_items={_T_NONBUILTIN: _def_item(_T_NONBUILTIN, built_in=False)},
                              assign_items={_T_NONBUILTIN: _assign_item(_T_NONBUILTIN, _VID2)})
        names2 = [t["name"] for t in resp_yes["templates"]]
        self.assertIn(_T_NONBUILTIN, names2, "T2: non-builtin with ASSIGN must be listed")

        # Confirm ASSIGN sk used vehicleId not VIN: vehicleId=_VID2, VIN=_VIN2 (different)
        self.assertNotEqual(_VID2, _VIN2, "fixture: vehicleId must differ from VIN for T2 to be meaningful")

    def test_t2b_assign_read_uses_the_vehicle_id(self):
        """T2b (review g1 W1): the ASSIGN GetItem key is ASSIGN#<vehicleId>; nothing is read by VIN."""
        items = self._lks_items_for(_T_NONBUILTIN, with_signal=False)
        tpl_tbl = _make_templates_table(
            def_items={_T_NONBUILTIN: _def_item(_T_NONBUILTIN, built_in=False)},
            assign_items={_T_NONBUILTIN: _assign_item(_T_NONBUILTIN, _VID2)})
        resp = last_known_state.get_lks_route_data(
            _VID2, _make_vehicles_table(vin=_VIN2), _make_lks_table(items),
            _make_live_plan_table(mode="fwe"), _make_commands_table(), templates_table=tpl_tbl)
        self.assertEqual([t["name"] for t in resp["templates"]], [_T_NONBUILTIN])
        assign_keys = [c["sk"] for c in tpl_tbl._calls if c["sk"].startswith("ASSIGN#")]
        self.assertEqual(assign_keys, [f"ASSIGN#{_VID2}"])

    def test_t3b_builtin_without_auto_deploy_needs_an_assign(self):
        """T3b (review g1 S3): builtIn without autoDeploy is not on every car (Flink's scanBuiltIns rule)."""
        items = self._lks_items_for(_T_BUILTIN, with_signal=False)
        resp = self._call(items, def_items={_T_BUILTIN: _def_item(_T_BUILTIN, built_in=True, auto_deploy=False)})
        self.assertEqual(resp["templates"], [])
        resp = self._call(items, def_items={_T_BUILTIN: _def_item(_T_BUILTIN, built_in=True, auto_deploy=False)},
                          assign_items={_T_BUILTIN: _assign_item(_T_BUILTIN, _VID2)})
        self.assertEqual([t["name"] for t in resp["templates"]], [_T_BUILTIN])

    def test_t3_builtin_def_listed_without_assign_read(self):
        """T3: built-in DEF → listed; no ASSIGN GetItem made."""
        items = self._lks_items_for(_T_BUILTIN, with_signal=False)
        tpl_tbl = _make_templates_table(
            def_items={_T_BUILTIN: _def_item(_T_BUILTIN, built_in=True)},
            assign_items={},
        )
        vt = _make_vehicles_table(vin=_VIN2)
        lp_tbl = _make_live_plan_table(mode="fwe")
        lt = _make_lks_table(items)
        resp = last_known_state.get_lks_route_data(
            _VID2, vt, lt, lp_tbl, _make_commands_table(), templates_table=tpl_tbl
        )
        names = [t["name"] for t in resp["templates"]]
        self.assertIn(_T_BUILTIN, names, "T3: built-in must be listed")
        # Exactly one DEF read, zero ASSIGN reads
        sk_values = [c.get("sk", "") for c in tpl_tbl._calls]
        assign_reads = [sk for sk in sk_values if sk.startswith("ASSIGN#")]
        self.assertEqual(len(assign_reads), 0, f"T3: built-in must not trigger ASSIGN read; got {assign_reads}")

    def test_t4_no_templates_table_every_row_listed(self):
        """T4: templates_table=None → every row listed (today's behaviour)."""
        items = (self._lks_items_for(_T_DELETED, with_signal=False)
                 + self._lks_items_for(_T_BUILTIN, with_signal=False))
        vt = _make_vehicles_table(vin=_VIN2)
        lp_tbl = _make_live_plan_table(mode="fwe")
        lt = _make_lks_table(items)
        resp = last_known_state.get_lks_route_data(
            _VID2, vt, lt, lp_tbl, _make_commands_table(), templates_table=None
        )
        names = [t["name"] for t in resp["templates"]]
        self.assertIn(_T_DELETED, names, "T4: without templates_table, all rows must be listed")
        self.assertIn(_T_BUILTIN, names, "T4: without templates_table, all rows must be listed")

    def test_t5_getitem_error_keeps_rows_other_names_still_filtered(self):
        """T5: GetItem raising for one name → that name's rows kept; others still filtered."""
        items = (self._lks_items_for(_T_DELETED, with_signal=False)
                 + self._lks_items_for(_T_BUILTIN, with_signal=False))
        # _T_DELETED raises; _T_BUILTIN has no DEF → would normally be filtered
        resp = self._call(items,
                          def_items={},  # no DEF for _T_BUILTIN → filtered
                          raise_for={_T_DELETED})  # error → kept
        names = [t["name"] for t in resp["templates"]]
        self.assertIn(_T_DELETED, names, "T5: error name must be kept")
        self.assertNotIn(_T_BUILTIN, names, "T5: other names still filtered normally")

    def test_t6_exactly_one_def_read_per_distinct_name(self):
        """T6: at most one DEF read per distinct name, even with both TEMPLATE# and SESSION# rows."""
        items = self._lks_items_for(_T_BUILTIN, with_signal=False)
        tpl_tbl = _make_templates_table(
            def_items={_T_BUILTIN: _def_item(_T_BUILTIN, built_in=True)},
        )
        vt = _make_vehicles_table(vin=_VIN2)
        lp_tbl = _make_live_plan_table(mode="fwe")
        lt = _make_lks_table(items)
        last_known_state.get_lks_route_data(
            _VID2, vt, lt, lp_tbl, _make_commands_table(), templates_table=tpl_tbl
        )
        def_reads = [c for c in tpl_tbl._calls if c.get("sk") == "DEF"
                     and c.get("pk", "").endswith(_T_BUILTIN)]
        self.assertEqual(len(def_reads), 1, f"T6: must be exactly one DEF read per name; got {def_reads}")

    def test_t10_session_without_status_row_is_filtered_by_its_own_name(self):
        """T10: a SESSION# whose template has no TEMPLATE# row is still filtered (deleted → hidden,
        built-in → kept), and with no TEMPLATE# rows at all the sessions are still filtered."""
        sessions = [
            {"vin": _VIN2, "sk": f"SESSION#{name}", "lastCommandId": None, "lastOperation": "fetch_snapshot",
             "lastCommandAt": None, "watchUntil": None, "lastDataAt": None, "lastDataCarTimeMs": None}
            for name in (_T_DELETED, _T_BUILTIN)
        ]
        resp = self._call(sessions, def_items={_T_BUILTIN: _def_item(_T_BUILTIN, built_in=True)})
        self.assertEqual([s["template"] for s in resp["sessions"]], [_T_BUILTIN])
        self.assertEqual(resp["templates"], [])
        # Control: a built-in TEMPLATE# row alongside a deleted template's session.
        items = [{"vin": _VIN2, "sk": f"TEMPLATE#{_T_BUILTIN}", "syncStatus": "HEALTHY", "syncId": "x"}]
        items.append(sessions[0])
        resp = self._call(items, def_items={_T_BUILTIN: _def_item(_T_BUILTIN, built_in=True)})
        self.assertEqual([t["name"] for t in resp["templates"]], [_T_BUILTIN])
        self.assertEqual(resp["sessions"], [])


class TestTemplateFilteringRoute(_RouteSetup):
    """T7: through index.handler — deleted template absent; 403 checks still hold."""

    def setUp(self):
        super().setUp()
        # templates table: "deleted-tpl" has no DEF → will be filtered out;
        # "vehicle-status" has built-in DEF → kept.
        self._tpl_mock = _make_templates_table(
            def_items={_T_BUILTIN: _def_item(_T_BUILTIN, built_in=True)},
        )

        def _table_factory(name):
            if not name:
                return self.mock_generic_table
            n = str(name).lower()
            if 'vehicles' in n and 'certificate' not in n:
                return self.mock_vehicles_table
            if 'lks-vehicle' in n or 'lks_vehicle' in n:
                return self.mock_lks_table
            if 'live-plan' in n or 'live_plan' in n:
                return self.mock_live_plan_table
            if 'state-templates' in n:
                return self._tpl_mock
            return self.mock_generic_table

        self.mock_dynamodb.Table.side_effect = _table_factory

        # LKS table has two templates: vehicle-status (built-in) and deleted-tpl (no DEF)
        self.mock_lks_table.query.return_value = {"Items": [
            {"vin": _VIN, "sk": "TEMPLATE#vehicle-status", "syncStatus": "HEALTHY", "syncId": "s1"},
            {"vin": _VIN, "sk": "SESSION#vehicle-status", "lastCommandId": None, "lastOperation": "activate",
             "lastCommandAt": None, "watchUntil": None, "lastDataAt": None, "lastDataCarTimeMs": None},
            {"vin": _VIN, "sk": "TEMPLATE#deleted-tpl", "syncStatus": "NOT_SENT", "syncId": "s2"},
            {"vin": _VIN, "sk": "SESSION#deleted-tpl", "lastCommandId": None, "lastOperation": "activate",
             "lastCommandAt": None, "watchUntil": None, "lastDataAt": None, "lastDataCarTimeMs": None},
        ]}

    def test_t7_deleted_template_absent_in_route_response(self):
        """T7: route handler with STATE_TEMPLATES_TABLE_NAME set filters deleted template."""
        with patch.dict(os.environ, {"STATE_TEMPLATES_TABLE_NAME": "test-state-templates"}):
            resp = index.handler(self._event(groups="platform-admin"), {})
        self.assertEqual(resp["statusCode"], 200)
        body = json.loads(resp["body"])
        names = [t["name"] for t in body.get("templates", [])]
        self.assertIn("vehicle-status", names, "T7: built-in must still appear")
        self.assertNotIn("deleted-tpl", names, "T7: deleted template must be absent")

    def test_t7_fleet_check_still_holds(self):
        """T7: 403 for a different-fleet operator still fires even when templates table is set."""
        event = self._event(groups="fleet-operator")
        event["requestContext"]["authorizer"]["claims"]["custom:fleetIds"] = _OTHER_FLEET
        with patch.dict(os.environ, {"STATE_TEMPLATES_TABLE_NAME": "test-state-templates"}):
            resp = index.handler(event, {})
        self.assertEqual(resp["statusCode"], 403)


class TestOnboardAgentSyncGate(unittest.TestCase):
    """T9: onboardAgent=True when SYNC has lastCheckinAt (FWE agent checked in)."""

    def _call(self, lks_items, mode=None, lp_raises=False) -> dict:
        vt = _make_vehicles_table(vin=_VIN)
        lp_tbl = _make_live_plan_table(mode=mode)
        if lp_raises:
            lp_tbl.get_item.side_effect = RuntimeError("DDB error")
        lt = _make_lks_table(lks_items)
        return last_known_state.get_lks_route_data(
            _VID, vt, lt, lp_tbl, _make_commands_table(),
        )

    def test_t9_no_roster_sync_with_checkin_onboard_true(self):
        """T9: no roster row + SYNC with lastCheckinAt → onboardAgent=True."""
        sync = {"vin": _VIN, "sk": "SYNC", "lastCheckinAt": Decimal(str(_NOW_MS - 1000))}
        resp = self._call([sync], mode=None)
        self.assertTrue(resp["onboardAgent"], "T9: SYNC lastCheckinAt must set onboardAgent=True")

    def test_t9_no_roster_no_sync_onboard_false(self):
        """T9: no roster + no SYNC → onboardAgent=False."""
        resp = self._call([], mode=None)
        self.assertFalse(resp["onboardAgent"], "T9: no SYNC and no roster → onboardAgent=False")

    def test_t9_roster_fwe_no_sync_onboard_true(self):
        """T9: roster mode=fwe and no SYNC → onboardAgent=True (roster path still works)."""
        resp = self._call([], mode="fwe")
        self.assertTrue(resp["onboardAgent"], "T9: roster fwe must still work without SYNC")

    def test_t9_roster_error_sync_checkin_onboard_true(self):
        """T9: roster read error + SYNC with lastCheckinAt → onboardAgent=True."""
        sync = {"vin": _VIN, "sk": "SYNC", "lastCheckinAt": Decimal(str(_NOW_MS - 1000))}
        resp = self._call([sync], mode=None, lp_raises=True)
        self.assertTrue(resp["onboardAgent"], "T9: SYNC evidence after roster error must set onboard=True")

    def test_t9_sync_without_checkin_onboard_false(self):
        """T9: SYNC item exists but no lastCheckinAt field → onboardAgent=False."""
        sync = {"vin": _VIN, "sk": "SYNC"}  # no lastCheckinAt
        resp = self._call([sync], mode=None)
        self.assertFalse(resp["onboardAgent"], "T9: SYNC without lastCheckinAt must not set onboardAgent=True")

    def test_t9_no_vin_onboard_false(self):
        """T9: car with no VIN → onboardAgent=False (no LKS query)."""
        vt = _make_vehicles_table(vin=None)
        lp_tbl = _make_live_plan_table(mode=None)
        lt = _make_lks_table([])
        resp = last_known_state.get_lks_route_data(_VID, vt, lt, lp_tbl, _make_commands_table())
        self.assertFalse(resp["onboardAgent"], "T9: no VIN → onboardAgent=False")

    def test_t9_explicit_roster_mode_wins_over_sync(self):
        """T9b (review g1 S2): roster mode mqtt_direct + SYNC with a check-in → onboardAgent False."""
        sync = {"vin": _VIN, "sk": "SYNC", "lastCheckinAt": Decimal(str(_NOW_MS - 5000))}
        self.assertFalse(self._call([sync], mode="mqtt_direct")["onboardAgent"])

    def test_t9_mutant_sync_evidence_removed(self):
        """T9 mutant: if SYNC check is removed, no-roster+SYNC would return False. Caught."""
        # This test asserts the POSITIVE case — it passes when the fix is in place.
        # The mutant (removing the SYNC check) makes this test fail.
        sync = {"vin": _VIN, "sk": "SYNC", "lastCheckinAt": Decimal(str(_NOW_MS - 5000))}
        resp = self._call([sync], mode=None)
        self.assertTrue(resp["onboardAgent"],
                        "mutant: SYNC evidence removed → this test would fail (onboardAgent=False)")
