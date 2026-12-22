# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Integration tests for snapshot reading on GET /api/v1/vehicles/{id}.

Spec: cms/.kiro/specs/2026-10-22-vehicle-data-consistency/
Brief: /tmp/2026-10-22-vehicle-data-consistency-g5-51/brief.md § "Stage A" step 3

Cases
-----
SD1   route reads snapshot via GetItem with key {'vehicleId': vehicleId}
      on env var VEHICLE_SNAPSHOT_TABLE_NAME
SD2   history-only car → response carries snapshot values + snapshotStatus='ok'
SD3   live (Redis) newer than snapshot → live wins for odometer and charge
SD4   failed GetItem (exception) → snapshotStatus='error', values null, 200
SD5   VEHICLE_SNAPSHOT_TABLE_NAME unset → snapshotStatus='error', values null, 200
SD6   liveTier carries mode field (null when not on roster, value when on roster)
SD7   onboardLastMsgAt + onboardLastMsgSource present for onboard car
SD8   feedLastMsgAt present for cloud-telemetry car; onboardLastMsgAt null
SD9   no '0' fallback: missing odometer → null, not 0

Run from repo root::
    python3 -m pytest modules/cms_ui/source/handlers/main_api/test_vehicle_detail_snapshot.py -v
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
from decimal import Decimal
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
    'VEHICLES_TABLE_NAME':              'sds-vehicles',
    'FLEETS_TABLE_NAME':                'sds-fleets',
    'TRIPS_TABLE_NAME':                 'sds-trips',
    'SAFETY_EVENTS_TABLE_NAME':         'sds-safety-events',
    'MAINTENANCE_ALERTS_TABLE_NAME':    'sds-maintenance',
    'TELEMETRY_TABLE_NAME':             'sds-telemetry',
    'DRIVERS_TABLE_NAME':               'sds-drivers',
    'VEHICLE_CERTIFICATES_TABLE_NAME':  'sds-certs',
    'LIVE_PLAN_TABLE_NAME':             'sds-live-plan',
    'CAMPAIGNS_TABLE_NAME':             'sds-campaigns',
    'DASHBOARD_METRICS_CACHE_TABLE':    'sds-cache',
    'MODEL_MANIFEST_TABLE_NAME':        'sds-model-manifest',
    'SERVICE_HISTORY_TABLE_NAME':       'sds-service-history',
    'VEHICLE_SNAPSHOT_TABLE_NAME':      'sds-vehicle-snapshot',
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
# Constants
# ---------------------------------------------------------------------------

_VID = 'VEH-SDS-001'
_VIN = '1MERIDIAN0000001'

# A timestamp 1 s after end of 2025-10-21 → live beats snapshot asOf 2025-10-21
_EOD_2025_10_21_MS = 1761177599999  # approx end of 2025-10-21 UTC
_LIVE_TS_MS = _EOD_2025_10_21_MS + 1000  # 1 s after

_SNAPSHOT_ITEM = {
    'vehicleId': _VID,
    'schemaVersion': Decimal('1'),
    'runDate': '2025-10-21',
    'dataThrough': '2025-10-21',
    'computedAt': '2025-10-22T00:05:00Z',
    'odometer': {'value': Decimal('24500'), 'asOf': '2025-10-21', 'basis': 'history'},
    'batteryAge': {'value': Decimal('365'), 'asOf': '2025-10-21', 'basis': 'history'},
    'batteryHealth': {'value': Decimal('91'), 'asOf': '2025-10-21', 'basis': 'history'},
    'batteryCharge': {'value': Decimal('72'), 'asOf': '2025-10-21', 'basis': 'history'},
    'tires': {
        'asOf': '2025-10-21',
        'basis': 'history',
        'positions': {},
    },
    'service': {
        'open': Decimal('1'),
        'openAsOf': '2025-10-21',
        'completed': Decimal('0'),
        'completedAsOf': None,
        'basis': 'history',
    },
    'faults': {
        'open': Decimal('0'),
        'history': Decimal('0'),
        'asOf': '2025-10-21',
        'basis': 'history',
    },
}


def _make_event(vehicle_id: str = _VID) -> dict:
    return {
        'httpMethod': 'GET',
        'path': f'/api/v1/vehicles/{vehicle_id}',
        'body': None,
        'requestContext': {
            'authorizer': {'claims': {'cognito:groups': 'platform-admin'}},
        },
        'queryStringParameters': None,
        'pathParameters': {'vehicleId': vehicle_id},
        'headers': {},
    }


def _vehicle_row(data_source: str = 'vehicle-telemetry') -> dict:
    return {
        'vehicleId': _VID,
        'vin': _VIN,
        'fleetId': 'FLEET-SDS',
        'dataSource': data_source,
        'fuelType': 'electric',  # W3: default to electric so fuelLevel=batteryCharge tests work
        'status': 'active',
        'connectionStatus': 'disconnected',
        'enrollmentStatus': 'ENROLLED',
    }


def _fleet_row() -> dict:
    return {
        'fleetId': 'FLEET-SDS',
        'name': 'SDS Fleet',
        'default_vehicle_model_id': None,
    }


class _SnapshotSetupMixin:
    """setUp/tearDown shared across snapshot test cases."""

    def setUp(self):
        self.mock_dynamodb = MagicMock()

        # vehicle table
        self.mock_vehicles = MagicMock()
        self.mock_vehicles.get_item.return_value = {'Item': _vehicle_row()}
        self.mock_vehicles.query.return_value = {'Items': [], 'Count': 0}

        # fleet table
        self.mock_fleets = MagicMock()
        self.mock_fleets.get_item.return_value = {'Item': _fleet_row()}

        # snapshot table — default returns a full item
        self.mock_snapshot = MagicMock()
        self.mock_snapshot.get_item.return_value = {'Item': dict(_SNAPSHOT_ITEM)}

        # live-plan table (not on roster by default)
        self.mock_live_plan = MagicMock()
        self.mock_live_plan.get_item.return_value = {}

        # generic (trips, safety, maintenance, …)
        self.mock_generic = MagicMock()
        self.mock_generic.get_item.return_value = {}
        self.mock_generic.scan.return_value = {'Items': []}
        self.mock_generic.query.return_value = {'Items': [], 'Count': 0}

        def _table(name: str):
            if not name:
                return self.mock_generic
            n = name.lower()
            if 'vehicles' in n and 'cert' not in n:
                return self.mock_vehicles
            if 'fleet' in n and 'enrollment' not in n:
                return self.mock_fleets
            if 'snapshot' in n:
                return self.mock_snapshot
            if 'live-plan' in n or 'live_plan' in n:
                return self.mock_live_plan
            return self.mock_generic

        self.mock_dynamodb.Table.side_effect = _table

        self._ddb_patch = patch.object(index, 'dynamodb', self.mock_dynamodb)
        self._ddb_patch.start()
        self._redis_patch = patch.object(index, '_get_redis', return_value=None)
        self._redis_patch.start()
        self._client_patch = patch.object(index.boto3, 'client', return_value=MagicMock())
        self._client_patch.start()
        self._env_patch = patch.dict(os.environ, {
            'VEHICLE_SNAPSHOT_TABLE_NAME': 'sds-vehicle-snapshot',
            'LIVE_PLAN_TABLE_NAME': 'sds-live-plan',
            'SERVICE_HISTORY_TABLE_NAME': 'sds-service-history',
            'MAINTENANCE_ALERTS_TABLE_NAME': 'sds-maintenance',
        })
        self._env_patch.start()

    def tearDown(self):
        self._ddb_patch.stop()
        self._redis_patch.stop()
        self._client_patch.stop()
        self._env_patch.stop()

    def _call(self, vehicle_id: str = _VID) -> dict:
        resp = index.handler(_make_event(vehicle_id), {})
        self.assertEqual(resp['statusCode'], 200, resp.get('body', '')[:300])
        return json.loads(resp['body'])


class TestSnapshotGetItem(unittest.TestCase, _SnapshotSetupMixin):
    """SD1: route reads snapshot with correct key."""

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)

    def tearDown(self):
        _SnapshotSetupMixin.tearDown(self)

    def test_sd1_get_item_called_with_vehicle_id_key(self):
        """SD1: snapshot table GetItem called once with key {'vehicleId': vid}."""
        self._call()
        self.mock_snapshot.get_item.assert_called_once()
        call_kwargs = self.mock_snapshot.get_item.call_args
        kw = call_kwargs.kwargs if call_kwargs.kwargs else (call_kwargs[1] if call_kwargs[1] else {})
        key = kw.get('Key') or {}
        self.assertEqual(key.get('vehicleId'), _VID,
                         f"Expected 'vehicleId'={_VID!r}, got {key!r}")


class TestHistoryOnlyCar(unittest.TestCase, _SnapshotSetupMixin):
    """SD2: history-only car (no Redis) gets snapshot values."""

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)

    def tearDown(self):
        _SnapshotSetupMixin.tearDown(self)

    def test_sd2_snapshot_values_present(self):
        """SD2: response vehicle has 'values' and 'snapshotStatus'='ok'."""
        body = self._call()
        v = body['vehicle']
        self.assertIn('snapshotStatus', v)
        self.assertEqual(v['snapshotStatus'], 'ok')
        self.assertIn('values', v)

    def test_sd2_odometer_from_snapshot(self):
        """SD2: top-level odometer = snapshot odometer value."""
        body = self._call()
        v = body['vehicle']
        # 24500 Decimal → 24500 int after conversion
        self.assertEqual(v.get('odometer'), 24500)

    def test_sd2_snapshot_metadata_present(self):
        """SD2: response carries snapshot metadata block."""
        body = self._call()
        snap = body['vehicle'].get('snapshot')
        self.assertIsNotNone(snap)
        self.assertEqual(snap.get('runDate'), '2025-10-21')

    def test_sd2_values_odometer_basis_history(self):
        """SD2: values.odometer.basis = 'history' for history-only car."""
        body = self._call()
        odo = body['vehicle']['values']['odometer']
        self.assertEqual(odo['basis'], 'history')
        self.assertEqual(odo['value'], 24500)


class TestLiveNewerThanSnapshot(unittest.TestCase, _SnapshotSetupMixin):
    """SD3: live (Redis) newer than snapshot → live wins."""

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)

        # Build a live state that _build_live_vehicle_state would return
        # by patching the function directly
        _live_ts = str(_LIVE_TS_MS)
        self._live_state = {
            'odometer': 25100.0,
            'fuelLevel': 65.0,
            'lastUpdated': _live_ts,
            'metaLastSeenAt': _live_ts,   # F13 S2: the message time
            'telemetrySource': 'fleetwise',
            'connectionStatus': 'connected',
            'enrollmentStatus': 'ACTIVE',
            'liveSignals': [],
        }
        self._build_live_patch = patch.object(
            index, '_build_live_vehicle_state',
            return_value=self._live_state,
        )
        self._build_live_patch.start()

    def tearDown(self):
        self._build_live_patch.stop()
        _SnapshotSetupMixin.tearDown(self)

    def test_sd3_odometer_from_live(self):
        """SD3: top-level odometer from live when live is newer."""
        body = self._call()
        v = body['vehicle']
        self.assertAlmostEqual(v.get('odometer'), 25100.0)

    def test_sd3_values_odometer_basis_live(self):
        """SD3: values.odometer.basis = 'live' when live wins."""
        body = self._call()
        odo = body['vehicle']['values']['odometer']
        self.assertEqual(odo['basis'], 'live')
        self.assertAlmostEqual(odo['value'], 25100.0)

    def test_sd3_battery_charge_from_live(self):
        """SD3: top-level fuelLevel from live (battery charge)."""
        body = self._call()
        self.assertAlmostEqual(body['vehicle'].get('fuelLevel'), 65.0)

    def test_sd3_snapshot_status_still_ok(self):
        body = self._call()
        self.assertEqual(body['vehicle']['snapshotStatus'], 'ok')


class TestFailedGetItem(unittest.TestCase, _SnapshotSetupMixin):
    """SD4: snapshot GetItem raises → snapshotStatus='error', values null, 200."""

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        self.mock_snapshot.get_item.side_effect = Exception('Table not accessible')

    def tearDown(self):
        _SnapshotSetupMixin.tearDown(self)

    def test_sd4_status_200_on_snapshot_error(self):
        """SD4: route returns 200 even when snapshot GetItem raises."""
        resp = index.handler(_make_event(), {})
        self.assertEqual(resp['statusCode'], 200)

    def test_sd4_snapshot_status_error(self):
        body = json.loads(index.handler(_make_event(), {})['body'])
        self.assertEqual(body['vehicle']['snapshotStatus'], 'error')

    def test_sd4_odometer_null_on_snapshot_error(self):
        """SD4: top-level odometer is null when snapshot read fails."""
        body = json.loads(index.handler(_make_event(), {})['body'])
        self.assertIsNone(body['vehicle'].get('odometer'))

    def test_sd4_values_all_null_on_snapshot_error(self):
        """SD4: all values sub-fields are null on snapshot error."""
        body = json.loads(index.handler(_make_event(), {})['body'])
        vals = body['vehicle']['values']
        for field in ('odometer', 'batteryCharge', 'batteryHealth', 'batteryAge'):
            self.assertIsNone(vals[field]['value'], f"{field} must be null on error")


class TestSnapshotEnvVarUnset(unittest.TestCase, _SnapshotSetupMixin):
    """SD5: VEHICLE_SNAPSHOT_TABLE_NAME unset → snapshotStatus='error', 200."""

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        # Override env patch to remove the key
        self._env_patch.stop()
        self._env_patch2 = patch.dict(os.environ, {
            'VEHICLE_SNAPSHOT_TABLE_NAME': '',
            'LIVE_PLAN_TABLE_NAME': 'sds-live-plan',
            'SERVICE_HISTORY_TABLE_NAME': 'sds-service-history',
        })
        self._env_patch2.start()

    def tearDown(self):
        self._env_patch2.stop()
        _SnapshotSetupMixin.tearDown(self)

    def test_sd5_status_200_when_env_unset(self):
        resp = index.handler(_make_event(), {})
        self.assertEqual(resp['statusCode'], 200)

    def test_sd5_snapshot_status_error(self):
        body = json.loads(index.handler(_make_event(), {})['body'])
        self.assertEqual(body['vehicle']['snapshotStatus'], 'error')

    def test_sd5_snapshot_table_not_queried(self):
        """SD5: snapshot table GetItem not called when env var is empty."""
        index.handler(_make_event(), {})
        self.mock_snapshot.get_item.assert_not_called()


class TestLiveTierMode(unittest.TestCase, _SnapshotSetupMixin):
    """SD6: liveTier carries 'mode' field."""

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)

    def tearDown(self):
        _SnapshotSetupMixin.tearDown(self)

    def test_sd6_mode_null_when_not_on_roster(self):
        """SD6: not on roster → liveTier.mode is null."""
        self.mock_live_plan.get_item.return_value = {}
        body = self._call()
        lt = body['vehicle']['liveTier']
        self.assertIsNone(lt['mode'])
        self.assertFalse(lt['onRoster'])

    def test_sd6_mode_null_when_on_roster_without_mode(self):
        """SD6: on roster but item has no 'mode' → liveTier.mode is null."""
        self.mock_live_plan.get_item.return_value = {
            'Item': {'planDate': 'roster', 'sk': _VID, 'state': 'live'}
        }
        body = self._call()
        lt = body['vehicle']['liveTier']
        self.assertTrue(lt['onRoster'])
        self.assertIsNone(lt['mode'])

    def test_sd6_mode_value_when_on_roster_with_mode(self):
        """SD6: on roster with mode='fwe' → liveTier.mode='fwe' (real mode value)."""
        self.mock_live_plan.get_item.return_value = {
            'Item': {'planDate': 'roster', 'sk': _VID, 'state': 'live', 'mode': 'fwe'}
        }
        body = self._call()
        lt = body['vehicle']['liveTier']
        self.assertTrue(lt['onRoster'])
        self.assertEqual(lt['mode'], 'fwe')

    def test_sd6_live_tier_error_still_none(self):
        """SD6: live-tier GetItem raises → liveTier=None (as before)."""
        self.mock_live_plan.get_item.side_effect = Exception('oops')
        body = self._call()
        self.assertIsNone(body['vehicle']['liveTier'])


class TestOnboardLastMsg(unittest.TestCase, _SnapshotSetupMixin):
    """SD7: onboardLastMsgAt + onboardLastMsgSource for onboard cars."""

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        _ts = str(_LIVE_TS_MS)
        self._live_state = {
            'lastUpdated':    _ts,  # kept for compatibility with other callers
            'metaLastSeenAt': _ts,  # S1: renamed from lastSeenAt; onboardLastMsgAt reads this
            'telemetrySource': 'fleetwise',
            'liveSignals': [],
            'connectionStatus': 'connected',
            'enrollmentStatus': 'ACTIVE',
        }
        self._build_live_patch = patch.object(
            index, '_build_live_vehicle_state',
            return_value=self._live_state,
        )
        self._build_live_patch.start()

    def tearDown(self):
        self._build_live_patch.stop()
        _SnapshotSetupMixin.tearDown(self)

    def test_sd7_onboard_last_msg_at_from_redis(self):
        """SD7: onboardLastMsgAt populated from Redis lastUpdated for onboard car."""
        body = self._call()
        v = body['vehicle']
        self.assertIn('onboardLastMsgAt', v)
        self.assertEqual(v['onboardLastMsgAt'], _LIVE_TS_MS)

    def test_sd7_onboard_last_msg_source_from_redis(self):
        """SD7: onboardLastMsgSource populated from live_state.telemetrySource."""
        body = self._call()
        v = body['vehicle']
        self.assertIn('onboardLastMsgSource', v)
        self.assertEqual(v['onboardLastMsgSource'], 'fleetwise')  # S10: 'fleetwise' is real

    def test_sd7_feed_last_msg_at_null_for_onboard(self):
        """SD7: feedLastMsgAt is null for onboard (vehicle-telemetry) car."""
        body = self._call()
        v = body['vehicle']
        self.assertIn('feedLastMsgAt', v)
        self.assertIsNone(v['feedLastMsgAt'])

    def test_sd7_onboard_msg_fields_null_when_no_redis_no_telemetry(self):
        """SD7: fields are null when no Redis data and no telemetry row."""
        # Override to empty live state
        with patch.object(index, '_build_live_vehicle_state', return_value={}):
            body = self._call()
        v = body['vehicle']
        # onboardLastMsgAt is null when no timestamps available
        self.assertIsNone(v.get('onboardLastMsgAt'))


class TestOnboardLastMsgCheckinVsMessage(unittest.TestCase, _SnapshotSetupMixin):
    """W1/S1 (P-W2a): FWE check-in newer than last message; real builder over fake Redis.

    meta.lastConnectedAt = NOW (check-in), meta.lastSeenAt = THREE_DAYS ago.
    Signals hash present (7-day TTL).  The builder must stamp latest_telemetry
    with the message time (metaLastSeenAt), never the check-in (lastConnectedAt).
    """

    _NOW = int(time.time() * 1000)
    _THREE_DAYS = _NOW - 3 * 86400 * 1000
    _ROW_HEARTBEAT = '2026-10-20T08:00:00.000Z'

    class _FakeRC:
        def __init__(self, h):
            self._h = h
        def hgetall(self, k):
            return dict(self._h.get(k, {}))

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        self._redis_patch.stop()     # drop the mixin's _get_redis=None patch
        h = {
            'signal_catalog:reverse': {'1': 'odometer|Vehicle.TraveledDistance|mi|double'},
            f'vehicle:{_VID}:signals':    {'1': '41000'},
            f'vehicle:{_VID}:timestamps': {'1': str(self._THREE_DAYS)},
            f'vehicle:{_VID}:meta': {
                'connectionStatus': 'connected',
                'lastConnectedAt':  str(self._NOW),
                'lastSeenAt':       str(self._THREE_DAYS),
                'source':           'fleetwise',
            },
        }
        self._rc_patch = patch.object(index, '_get_redis',
                                      return_value=self._FakeRC(h))
        self._rc_patch.start()
        index._signal_catalog = None
        # Cycle 3 stage 2 S2: the row's own heartbeat, which the overlay must keep.
        self.mock_vehicles.get_item.return_value = {
            'Item': {**_vehicle_row(), 'lastSeenAt': self._ROW_HEARTBEAT}}

    def tearDown(self):
        index._signal_catalog = None
        self._rc_patch.stop()
        _SnapshotSetupMixin.tearDown(self)

    def test_s1_row_last_seen_at_survives_the_overlay(self):
        """F13 S1 (F13-S1o): the builder's meta time rides as metaLastSeenAt, so the
        response's vehicle.lastSeenAt is still the row's heartbeat."""
        v = self._call()['vehicle']
        self.assertEqual(v.get('lastSeenAt'), self._ROW_HEARTBEAT, v.get('lastSeenAt'))

    def test_w1_onboard_last_msg_at_is_last_seen_not_check_in(self):
        """W1: onboardLastMsgAt must equal lastSeenAt (message time), not lastConnectedAt."""
        v = self._call()['vehicle']
        self.assertEqual(
            v.get('onboardLastMsgAt'), self._THREE_DAYS,
            f"Expected {self._THREE_DAYS} (lastSeenAt); got {v.get('onboardLastMsgAt')!r}. "
            "W1: builder must not use lastConnectedAt (check-in) as message time.",
        )

    def test_s1_onboard_source_comes_from_meta(self):
        """S1: onboardLastMsgSource is meta.source ('fleetwise'), not None->'mqtt_direct'."""
        v = self._call()['vehicle']
        self.assertEqual(
            v.get('onboardLastMsgSource'), 'fleetwise',
            f"Expected 'fleetwise'; got {v.get('onboardLastMsgSource')!r}. "
            "S1: source must come from meta.source (telemetrySource key).",
        )


class TestUntimedSignalUsesMessageTime(unittest.TestCase, _SnapshotSetupMixin):
    """F13 S2 (probe P-W1a): a Redis signal with no timestamps-hash entry is timed
    by meta lastSeenAt (the last message), never by lastConnectedAt (the check-in).

    Snapshot odometer 42000 as of yesterday; live odometer 41000 with no own
    timestamp; check-in now, last message 3 days ago. The live value is older
    than the snapshot, so the snapshot wins. Timed by the check-in, the live
    value would win and the odometer would go backwards. Real builder, fake Redis.
    """

    _NOW = int(time.time() * 1000)
    _THREE_DAYS = _NOW - 3 * 86400 * 1000

    class _FakeRC:
        def __init__(self, h):
            self._h = h
        def hgetall(self, k):
            return dict(self._h.get(k, {}))

    def setUp(self):
        from datetime import datetime, timedelta, timezone
        _SnapshotSetupMixin.setUp(self)
        self._redis_patch.stop()
        yday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime('%Y-%m-%d')
        item = dict(_SNAPSHOT_ITEM)
        item.update(runDate=yday, dataThrough=yday,
                    odometer={'value': Decimal('42000'), 'asOf': yday, 'basis': 'history'})
        self.mock_snapshot.get_item.return_value = {'Item': item}
        self._yday = yday
        h = {
            'signal_catalog:reverse': {'1': 'odometer|Vehicle.TraveledDistance|mi|double'},
            f'vehicle:{_VID}:signals':    {'1': '41000'},
            f'vehicle:{_VID}:timestamps': {},
            f'vehicle:{_VID}:meta': {
                'connectionStatus': 'connected',
                'lastConnectedAt':  str(self._NOW),
                'lastSeenAt':       str(self._THREE_DAYS),
                'source':           'fleetwise',
            },
        }
        self._rc_patch = patch.object(index, '_get_redis', return_value=self._FakeRC(h))
        self._rc_patch.start()
        index._signal_catalog = None

    def tearDown(self):
        index._signal_catalog = None
        self._rc_patch.stop()
        _SnapshotSetupMixin.tearDown(self)

    def test_untimed_live_odometer_older_than_snapshot_loses(self):
        odo = self._call()['vehicle']['values']['odometer']
        self.assertEqual(
            (odo.get('value'), odo.get('basis'), odo.get('asOf')), (42000, 'history', self._yday),
            f"untimed live 41000 must be timed by lastSeenAt (3 days ago) and lose to the "
            f"snapshot; got {odo!r}")


class TestOnboardLastMsgSignalFallback(unittest.TestCase, _SnapshotSetupMixin):
    """1b (P-W2a shape, no metaLastSeenAt): when meta has no lastSeenAt the
    Redis-built row's timestamp falls back to the newest per-signal timestamp,
    and its source comes from meta.source (not None→'mqtt_direct').

    meta: source=fleetwise, lastConnectedAt=NOW, NO lastSeenAt key.
    signals: one entry timestamped THREE_DAYS ago.
    Expected: onboardLastMsgAt = THREE_DAYS (signal timestamp), source='fleetwise'.
    """

    _NOW = int(time.time() * 1000)
    _THREE_DAYS = _NOW - 3 * 86400 * 1000

    class _FakeRC:
        def __init__(self, h):
            self._h = h
        def hgetall(self, k):
            return dict(self._h.get(k, {}))

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        self._redis_patch.stop()   # drop the mixin's _get_redis=None patch
        h = {
            'signal_catalog:reverse': {'1': 'odometer|Vehicle.TraveledDistance|mi|double'},
            f'vehicle:{_VID}:signals':    {'1': '41000'},
            f'vehicle:{_VID}:timestamps': {'1': str(self._THREE_DAYS)},
            f'vehicle:{_VID}:meta': {
                'connectionStatus': 'connected',
                'lastConnectedAt':  str(self._NOW),
                # NO lastSeenAt key — the P-W2a scenario (check-in only, no message stamp)
                'source':           'fleetwise',
            },
        }
        self._rc_patch = patch.object(index, '_get_redis',
                                      return_value=self._FakeRC(h))
        self._rc_patch.start()
        index._signal_catalog = None

    def tearDown(self):
        index._signal_catalog = None
        self._rc_patch.stop()
        _SnapshotSetupMixin.tearDown(self)

    def test_1b_no_last_seen_at_falls_back_to_signal_timestamp(self):
        """1b: no metaLastSeenAt → onboardLastMsgAt = newest per-signal timestamp."""
        v = self._call()['vehicle']
        self.assertEqual(
            v.get('onboardLastMsgAt'), self._THREE_DAYS,
            f"Expected {self._THREE_DAYS} (max signal ts); got {v.get('onboardLastMsgAt')!r}. "
            "1b: missing metaLastSeenAt must fall back to the newest signal timestamp.",
        )

    def test_1b_no_last_seen_at_source_from_meta(self):
        """1b: no metaLastSeenAt → source from meta.source ('fleetwise'), not None→'mqtt_direct'."""
        v = self._call()['vehicle']
        self.assertEqual(
            v.get('onboardLastMsgSource'), 'fleetwise',
            f"Expected 'fleetwise'; got {v.get('onboardLastMsgSource')!r}. "
            "1b: source must come from meta.source even when metaLastSeenAt is absent.",
        )


class TestFeedLastMsg(unittest.TestCase, _SnapshotSetupMixin):
    """SD8: feedLastMsgAt for cloud-telemetry car."""

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        # Cloud-telemetry car
        self.mock_vehicles.get_item.return_value = {
            'Item': _vehicle_row('cloud-telemetry')
        }

    def tearDown(self):
        _SnapshotSetupMixin.tearDown(self)

    def test_sd8_feed_last_msg_at_null_when_no_telemetry(self):
        """SD8: feedLastMsgAt null when no DDB telemetry row."""
        body = self._call()
        v = body['vehicle']
        self.assertIn('feedLastMsgAt', v)
        # No telemetry row → null
        self.assertIsNone(v['feedLastMsgAt'])

    def test_sd8_onboard_last_msg_null_for_cloud_car(self):
        """SD8: onboardLastMsgAt and Source are null for cloud-telemetry car."""
        body = self._call()
        v = body['vehicle']
        self.assertIsNone(v.get('onboardLastMsgAt'))
        self.assertIsNone(v.get('onboardLastMsgSource'))


class TestNoZeroFallback(unittest.TestCase, _SnapshotSetupMixin):
    """SD9: missing value → null, not 0."""

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        snap_no_odo = {
            k: v for k, v in _SNAPSHOT_ITEM.items() if k != 'odometer'
        }
        snap_no_odo['odometer'] = {'value': None, 'asOf': None, 'basis': 'history'}
        self.mock_snapshot.get_item.return_value = {'Item': snap_no_odo}

    def tearDown(self):
        _SnapshotSetupMixin.tearDown(self)

    def test_sd9_null_odometer_not_zero(self):
        """SD9: snapshot odometer null → top-level odometer null (not 0)."""
        body = self._call()
        v = body['vehicle']
        self.assertIsNone(v.get('odometer'),
                          f"Expected null odometer, got {v.get('odometer')!r}")

    def test_sd9_values_odometer_null(self):
        """SD9: values.odometer.value is null, not 0."""
        body = self._call()
        odo = body['vehicle']['values']['odometer']
        self.assertIsNone(odo['value'])


if __name__ == '__main__':
    unittest.main()


# ── Stage B0 route tests (B0.4 and B0.5 — each should FAIL before the B0 fixes) ──

class TestOnboardSourceNormalization(unittest.TestCase, _SnapshotSetupMixin):
    """B0.4: onboardLastMsgSource normalised to the 1.3 interface.

    fleetwise stays; simulator/live-tier/mqtt/mqtt_direct/no-tag → mqtt_direct.
    """

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)

    def tearDown(self):
        _SnapshotSetupMixin.tearDown(self)

    def _make_live(self, source):
        return {
            'lastUpdated':    str(_LIVE_TS_MS),
            'metaLastSeenAt': str(_LIVE_TS_MS),  # S1: renamed from lastSeenAt
            'telemetrySource': source,
            'liveSignals': [],
            'connectionStatus': 'connected',
            'enrollmentStatus': 'ACTIVE',
        }

    def _source(self, raw_source):
        with patch.object(index, '_build_live_vehicle_state',
                          return_value=self._make_live(raw_source)):
            body = self._call()
        return body['vehicle']['onboardLastMsgSource']

    def test_fleetwise_stays(self):
        """B0.4: 'fleetwise' source passes through unchanged."""
        self.assertEqual(self._source('fleetwise'), 'fleetwise')

    def test_simulator_normalised_to_mqtt_direct(self):
        """B0.4: 'simulator' → 'mqtt_direct'."""
        self.assertEqual(self._source('simulator'), 'mqtt_direct')

    def test_live_tier_normalised_to_mqtt_direct(self):
        """B0.4: 'live-tier' → 'mqtt_direct'."""
        self.assertEqual(self._source('live-tier'), 'mqtt_direct')

    def test_mqtt_normalised_to_mqtt_direct(self):
        """B0.4: 'mqtt' → 'mqtt_direct'."""
        self.assertEqual(self._source('mqtt'), 'mqtt_direct')

    def test_mqtt_direct_passes_through(self):
        """B0.4: 'mqtt_direct' stays 'mqtt_direct'."""
        self.assertEqual(self._source('mqtt_direct'), 'mqtt_direct')

    def test_none_source_on_onboard_car_is_mqtt_direct(self):
        """B0.4: MQTT cars with no source tag → 'mqtt_direct', not None."""
        # Raw MQTT direct car has no 'source' attribute in the DDB row → telemetrySource is None or 'unknown'
        with patch.object(index, '_build_live_vehicle_state',
                          return_value={'lastUpdated': str(_LIVE_TS_MS),
                                        'metaLastSeenAt':  str(_LIVE_TS_MS),  # S1
                                        'telemetrySource': None,
                                        'liveSignals': []}):
            body = self._call()
        self.assertEqual(body['vehicle']['onboardLastMsgSource'], 'mqtt_direct')


class TestServiceOpenCombined(unittest.TestCase, _SnapshotSetupMixin):
    """B0.5: values.service.open = snapshot service.open + OPEN CMS alert count."""

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)

        # Dedicated maintenance mock that returns exactly 2 OPEN + 1 RESOLVED.
        # We need this table separate from mock_generic to avoid contaminating
        # service-history queries that also go through mock_generic.
        self.mock_maintenance = MagicMock()
        _maint_open = [
            {'alertId': 'ALT-1', 'vehicleId': _VID, 'status': 'OPEN'},
            {'alertId': 'ALT-2', 'vehicleId': _VID, 'status': 'OPEN'},
            {'alertId': 'ALT-3', 'vehicleId': _VID, 'status': 'RESOLVED'},
        ]

        def _maint_query(**kwargs):
            if kwargs.get('Select') == 'COUNT':
                # count_vehicles passes filters={'status': 'OPEN'} → ':f0': 'OPEN' in
                # ExpressionAttributeValues. Return filtered count (C3 fix compatibility).
                # W5: now called for both vehicleId AND vin; return 0 for vin
                # (these mock alerts are keyed by vehicleId, not VIN).
                attr_vals = kwargs.get('ExpressionAttributeValues') or {}
                keyed_to_vid = any(str(v) == _VID for v in attr_vals.values())
                if not keyed_to_vid:
                    return {'Count': 0}  # VIN-keyed query: no matching alerts in this mock
                is_open_filter = 'OPEN' in (str(v) for v in attr_vals.values())
                count = (
                    sum(1 for a in _maint_open if a.get('status') == 'OPEN')
                    if is_open_filter else len(_maint_open)
                )
                return {'Count': count}
            return {'Items': list(_maint_open), 'Count': len(_maint_open)}

        self.mock_maintenance.query.side_effect = _maint_query

        # Override the table router to send the maintenance table to our mock.
        _orig_side_effect = self.mock_dynamodb.Table.side_effect

        def _new_table(name):
            if name and 'maintenance' in name.lower() and 'latest' not in name.lower():
                return self.mock_maintenance
            return _orig_side_effect(name)

        self.mock_dynamodb.Table.side_effect = _new_table

    def tearDown(self):
        _SnapshotSetupMixin.tearDown(self)

    def test_service_open_combines_snapshot_and_open_alerts(self):
        """B0.5: values.service.open = snapshot(1) + OPEN alerts(2) = 3."""
        body = self._call()
        svc = body['vehicle']['values']['service']
        self.assertIsNotNone(svc, "values.service must not be null when snapshot has service data")
        # snapshot service.open=1, two OPEN alerts → combined=3
        self.assertEqual(svc['open'], 3)

    def test_snapshot_service_null_open_stays_null(self):
        """B0.5: snapshot service.open=null → combined result is also null."""
        snap_null_svc = dict(_SNAPSHOT_ITEM)
        snap_null_svc['service'] = {
            'open': None, 'openAsOf': None, 'completed': None,
            'completedAsOf': None, 'basis': 'history',
        }
        self.mock_snapshot.get_item.return_value = {'Item': snap_null_svc}
        body = self._call()
        svc = body['vehicle']['values']['service']
        self.assertIsNone(svc['open'], "null snapshot service.open must stay null")

    def test_no_open_alerts_service_open_equals_snapshot(self):
        """B0.5: no OPEN alerts → values.service.open = snapshot value unchanged."""
        _resolved_items = [{'alertId': 'ALT-3', 'vehicleId': _VID, 'status': 'RESOLVED'}]

        def _no_open(**kwargs):
            if kwargs.get('Select') == 'COUNT':
                return {'Count': 0}  # no OPEN alerts for any vehicleId or VIN
            return {'Items': list(_resolved_items), 'Count': len(_resolved_items)}

        self.mock_maintenance.query.side_effect = _no_open
        body = self._call()
        svc = body['vehicle']['values']['service']
        self.assertEqual(svc['open'], 1)   # snapshot only

    def _snapshot_with_open_items(self):
        snap = dict(_SNAPSHOT_ITEM)
        snap['service'] = dict(_SNAPSHOT_ITEM['service'])
        snap['service']['openItems'] = [{
            'source': 'maintenance_plan', 'task': 'OIL_CHANGE', 'status': 'overdue',
            'dueDate': '2026-10-01', 'dueMiles': Decimal('35000'), 'lastDone': '2026-04-15',
        }]
        snap['service']['openItemsTotal'] = Decimal('1')
        self.mock_snapshot.get_item.return_value = {'Item': snap}

    def test_fg24_w4_count_failure_nulls_open_items_too(self):
        """FG24 W4: the OPEN-alert count raising nulls open, openItems and openItemsTotal together."""
        self._snapshot_with_open_items()

        def _count_fails(**kwargs):
            if kwargs.get('Select') == 'COUNT':
                raise RuntimeError('throttled')
            return {'Items': [], 'Count': 0}

        self.mock_maintenance.query.side_effect = _count_fails
        body = self._call()
        svc = body['vehicle']['values']['service']
        self.assertIsNone(svc['open'])
        self.assertIsNone(svc['openItems'])
        self.assertIsNone(svc['openItemsTotal'])

    def test_fg24_w4_control_count_success_keeps_open_items(self):
        """FG24 W4 positive control: a successful count keeps the snapshot's list and total."""
        self._snapshot_with_open_items()
        body = self._call()
        svc = body['vehicle']['values']['service']
        self.assertEqual(svc['open'], 3)
        self.assertEqual(len(svc['openItems']), 1)
        self.assertEqual(svc['openItems'][0]['task'], 'OIL_CHANGE')
        self.assertEqual(svc['openItemsTotal'], 1)

    def test_s9_null_vin_does_not_null_service_open(self):
        """S9: vehicle.vin=None (DDB NULL) must not TypeError-null service.open.

        sorted({vehicle_id, None}) raises TypeError; `vehicle.get('vin') or ''`
        safely gives '' which is stripped by the set-difference.
        """
        null_vin_row = dict(_vehicle_row())
        null_vin_row['vin'] = None    # DDB NULL attribute → Python None
        self.mock_vehicles.get_item.return_value = {'Item': null_vin_row}
        body = self._call()
        svc = body['vehicle']['values']['service']
        self.assertIsNotNone(svc['open'],
                             "service.open must not be null when vin is None (S9)")


# ── W2: ISO onboardLastMsgAt timestamp parsing (fail before fix) ─────────────

class TestOnboardMsgAtIsoTimestamp(unittest.TestCase, _SnapshotSetupMixin):
    """W2: onboardLastMsgAt must parse ISO-8601 from live_state['metaLastSeenAt'].

    The current code uses ``int(float(ts_raw))`` which returns 0 for an ISO
    stamp like '2026-10-24T00:40:20.810Z'; ``parse_timestamp_ms`` handles both.
    After the W1/S1 fix, the field reads live_state['metaLastSeenAt'] directly
    (not lastUpdated which may carry the CampaignSync check-in time).
    """

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        _iso_ts = '2026-10-24T00:40:20.810Z'
        self._live_state = {
            'lastUpdated': '0',          # lastConnectedAt — not used after W1/W2 fix
            'metaLastSeenAt': _iso_ts,   # S1: renamed from lastSeenAt; ISO string
            'telemetrySource': 'fleetwise',
            'liveSignals': [],
            'connectionStatus': 'connected',
            'enrollmentStatus': 'ACTIVE',
        }
        self._build_live_patch = patch.object(
            index, '_build_live_vehicle_state',
            return_value=self._live_state,
        )
        self._build_live_patch.start()

    def tearDown(self):
        self._build_live_patch.stop()
        _SnapshotSetupMixin.tearDown(self)

    def test_iso_lastUpdated_parsed_not_zero(self):
        """W2: ISO '2026-10-24T00:40:20.810Z' in metaLastSeenAt must produce a non-zero epoch-ms."""
        body = self._call()
        v = body['vehicle']
        at = v.get('onboardLastMsgAt')
        self.assertIsNotNone(at, "onboardLastMsgAt is None; ISO timestamp not parsed")
        self.assertGreater(at, 0, f"onboardLastMsgAt={at!r} — ISO not parsed, got 0 or None")
        # Approx 2026-10-24 in epoch ms (should be around 1.76e12)
        self.assertGreater(at, 1_700_000_000_000,
                           f"Parsed ts {at} seems too small for 2026")


# ── W3: no source tag without a message (fail before fix) ───────────────────

class TestNoSourceWithoutMessage(unittest.TestCase, _SnapshotSetupMixin):
    """W3: onboardLastMsgSource must be null when there is no message timestamp.

    A car that never sent a message has no Redis meta and no telemetry row.
    Both times are 0.  The ``>=`` branch currently normalises None → 'mqtt_direct'
    while onboardLastMsgAt is null.  The fix: only set source when there is an
    actual timestamp.
    """

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        # No Redis (empty live state) and no telemetry row
        self._build_live_patch = patch.object(
            index, '_build_live_vehicle_state',
            return_value={},
        )
        self._build_live_patch.start()

    def tearDown(self):
        self._build_live_patch.stop()
        _SnapshotSetupMixin.tearDown(self)

    def test_source_null_when_no_message(self):
        """W3: no Redis, no telemetry row → onboardLastMsgSource must be null."""
        body = self._call()
        v = body['vehicle']
        self.assertIsNone(v.get('onboardLastMsgAt'), "at must be null")
        self.assertIsNone(
            v.get('onboardLastMsgSource'),
            f"onboardLastMsgSource must be null when no message, "
            f"got {v.get('onboardLastMsgSource')!r}"
        )


# ── S3: no `or 0` in service.open combining (behavioral regression guard) ────

class TestServiceOpenZeroPlus(unittest.TestCase, _SnapshotSetupMixin):
    """S3: service.open=0 (falsy) plus alerts must give alert count, not 0.

    The ``or 0`` in ``(_snap_svc['open'] or 0) + alert_cnt`` is dead code
    (the not-None check is above it) and forbidden by the brief's rules.
    After removal, a zero open count plus alerts must still give the alert cnt.
    """

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        # Snapshot with service.open = 0 (falsy integer)
        snap_zero_open = dict(_SNAPSHOT_ITEM)
        snap_zero_open['service'] = {
            'open': Decimal('0'),
            'openAsOf': '2025-10-21',
            'completed': Decimal('0'),
            'completedAsOf': None,
            'basis': 'history',
        }
        self.mock_snapshot.get_item.return_value = {'Item': snap_zero_open}

        # Maintenance mock with exactly 2 OPEN alerts keyed by vehicleId
        self.mock_maintenance = MagicMock()
        def _two_open(**kwargs):
            if kwargs.get('Select') == 'COUNT':
                # W5: count_vehicles called for both vehicleId and vin;
                # return 0 for VIN (alerts are keyed by vehicleId only here)
                attr_vals = kwargs.get('ExpressionAttributeValues') or {}
                keyed_to_vid = any(str(v) == _VID for v in attr_vals.values())
                return {'Count': 2 if keyed_to_vid else 0}
            return {'Items': [
                {'alertId': 'ALT-1', 'vehicleId': _VID, 'status': 'OPEN'},
                {'alertId': 'ALT-2', 'vehicleId': _VID, 'status': 'OPEN'},
            ], 'Count': 2}
        self.mock_maintenance.query.side_effect = _two_open
        _orig = self.mock_dynamodb.Table.side_effect
        def _table_with_maint(name):
            if 'maintenance' in (name or '').lower():
                return self.mock_maintenance
            return _orig(name)
        self.mock_dynamodb.Table.side_effect = _table_with_maint

    def tearDown(self):
        _SnapshotSetupMixin.tearDown(self)

    def test_zero_snapshot_open_plus_alerts(self):
        """S3: snapshot.service.open=0 (falsy) + 2 OPEN alerts = 2."""
        body = self._call()
        svc = body['vehicle']['values']['service']
        self.assertEqual(svc['open'], 2,
                         "0 + 2 alerts must give 2, not 0 (or 0 must not zero-out the sum)")


# ── C3: service.open uses count_vehicles (fail before fix) ───────────────────

class TestServiceOpenCountVehicles(unittest.TestCase, _SnapshotSetupMixin):
    """C3: service.open raises → null; count_vehicles not the fetch_maintenance items.

    The old code used sum(items with OPEN from fetch_maintenance), limited to 50.
    The new code uses maintenance_alerts_read.count_vehicles with Select=COUNT.
    C3: when count_vehicles raises, service.open must be null (not snapshot value).
    """

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        # Make the maintenance table raise on query (simulates DDB failure)
        self.mock_maintenance_fail = MagicMock()
        self.mock_maintenance_fail.query.side_effect = Exception("DDB unavailable")
        _orig = self.mock_dynamodb.Table.side_effect

        def _table_with_failing_maint(name):
            if name and 'maintenance' in name.lower() and 'latest' not in name.lower():
                return self.mock_maintenance_fail
            return _orig(name)

        self.mock_dynamodb.Table.side_effect = _table_with_failing_maint

    def tearDown(self):
        _SnapshotSetupMixin.tearDown(self)

    def test_service_open_null_when_count_raises(self):
        """C3: failed count_vehicles → values.service.open must be null.

        The old code: fetch_maintenance raises → returns [] → count=0 →
        service.open stays as snapshot value (1). That's wrong.
        The new code: count_vehicles raises → service.open = null.
        """
        body = self._call()
        svc = body['vehicle']['values']['service']
        self.assertIsNone(
            svc.get('open'),
            f"service.open must be null when count_vehicles fails; "
            f"got {svc.get('open')!r} (expected null per spec C3)"
        )


# ── W5: R5 feedLastMsgAt with data (fail before fix — was SURVIVED today) ─────

class TestFeedLastMsgAtWithTelemetry(unittest.TestCase, _SnapshotSetupMixin):
    """W5/R5: feedLastMsgAt must be populated when a cloud car has a telemetry row.

    The mutant (S2-19) sets feedLastMsgAt to None always.  This test has a
    cloud car with a DDB telemetry row carrying a timestamp.
    """

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        import sys as _sys
        from unittest.mock import MagicMock as _MM
        # The telemetry fallback uses `from boto3.dynamodb.conditions import Key`.
        # Add stub sub-modules so the import succeeds in the test environment.
        _dyn_cond = _MM()
        _dyn_cond.Key = lambda attr: _MM()
        _dyn_mod = _MM()
        _dyn_mod.conditions = _dyn_cond
        self._boto3_dynamo_patch = patch.dict(_sys.modules, {
            'boto3.dynamodb': _dyn_mod,
            'boto3.dynamodb.conditions': _dyn_cond,
        })
        self._boto3_dynamo_patch.start()

        # Cloud-telemetry car
        self.mock_vehicles.get_item.return_value = {
            'Item': _vehicle_row('cloud-telemetry')
        }
        # Telemetry row with a known timestamp
        _tel_ts = 1792802420810   # 2026-10-24T00:40:20.810Z approx
        self._tel_ts = _tel_ts
        self.mock_telemetry = MagicMock()
        self.mock_telemetry.query.return_value = {
            'Items': [{'vehicleId': _VID, 'timestamp': str(_tel_ts),
                       'source': 'fleetwise'}],
            'Count': 1,
        }
        _orig = self.mock_dynamodb.Table.side_effect

        def _table_with_tel(name):
            if 'telemetry' in (name or '').lower():
                return self.mock_telemetry
            return _orig(name)

        self.mock_dynamodb.Table.side_effect = _table_with_tel

    def tearDown(self):
        self._boto3_dynamo_patch.stop()
        _SnapshotSetupMixin.tearDown(self)

    def test_feed_last_msg_at_from_telemetry_row(self):
        """R5: cloud car with DDB telemetry row → feedLastMsgAt is that row's timestamp."""
        body = self._call()
        v = body['vehicle']
        feed_at = v.get('feedLastMsgAt')
        self.assertIsNotNone(feed_at,
                             "feedLastMsgAt must be populated when cloud car has a telemetry row "
                             "(mutant S2-19 sets it to None always)")
        self.assertEqual(feed_at, self._tel_ts,
                         f"feedLastMsgAt must equal the telemetry row timestamp {self._tel_ts}")


# ── W5: R6 asOf end-of-day rule (intra-day live reading loses to snapshot) ────

class TestAsOfEndOfDayRule(unittest.TestCase, _SnapshotSetupMixin):
    """W5/R6: live reading at 12:00Z on the asOf day must lose to the snapshot.

    The mutant (S2-20) uses start-of-day instead of end-of-day, so a live
    reading at 12:00Z (before end of asOf day) would beat the snapshot.
    With the correct end-of-day rule it should lose.
    """

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        # Snapshot asOf = '2025-10-21'; live reading at 12:00Z on 2025-10-21.
        # This is BEFORE end of 2025-10-21 (23:59:59.999Z) → live must LOSE.
        # Use HARDCODED epoch ms — do NOT derive from _asof_to_end_epoch_ms
        # (which is the mutated function under test): if the mutant changes
        # end-of-day to start-of-day, deriving _noon_ms from it would make
        # _noon_ms 12 h BEFORE start-of-day (i.e. the previous day's noon),
        # which also loses to start-of-day, so the test would PASS with
        # the mutant and the mutant would SURVIVE.
        #
        # 2025-10-21T12:00:00Z = 1761048000000 epoch ms (hardcoded).
        # Verified: end_of_day = 1761091199999 > noon = 1761048000000 → snapshot wins ✓
        # Mutant (start-of-day = 1761004800000): noon > start_of_day → live wins ✗ → caught ✓
        _noon_ms = 1761048000000  # 2025-10-21T12:00:00Z
        self._noon_ms = _noon_ms

        _live_state = {
            'lastUpdated': str(_noon_ms),
            'odometer': 30000.0,  # live odometer (intra-day)
            'liveSignals': [
                {'name': 'odometer', 'value': '30000.0', 'dataType': 'float',
                 'timestamp': _noon_ms},
            ],
            'connectionStatus': 'connected',
            'enrollmentStatus': 'ACTIVE',
        }
        self._live_patch = patch.object(
            index, '_build_live_vehicle_state', return_value=_live_state
        )
        self._live_patch.start()

    def tearDown(self):
        self._live_patch.stop()
        _SnapshotSetupMixin.tearDown(self)

    def test_intraday_live_loses_to_snapshot(self):
        """R6: live at 12:00Z on asOf day must lose to snapshot (end-of-day rule).

        With start-of-day mutant: 12:00Z > start-of-day → live wins (wrong).
        With end-of-day rule: 12:00Z < end-of-day → snapshot wins (correct).
        """
        body = self._call()
        v = body['vehicle']
        odo = v['values']['odometer']
        self.assertEqual(odo['basis'], 'history',
                         "intra-day live reading must lose to snapshot (end-of-day rule); "
                         f"got basis={odo['basis']!r}, value={odo['value']!r}")
        self.assertEqual(odo['value'], 24500,
                         "snapshot odometer (24500) must win over intra-day live (30000)")


# ── S6: _camelize must not overwrite precedence fuelLevel (fail before fix) ───

class TestCamelizePrecedenceOverride(unittest.TestCase, _SnapshotSetupMixin):
    """S6: a DDB row with snake-case fuel_level must not overwrite precedence fuelLevel.

    _camelize maps fuel_level → fuelLevel last-key-wins.  If the vehicle dict has
    both fuel_level (from DDB row) and fuelLevel (from build_values precedence),
    the current _camelize implementation is a last-key-wins dict comprehension, so
    the snake key would overwrite the camel key if it appears later in iteration
    order.

    Fix: set precedence fields AFTER _camelize, or pop snake keys before.
    S6: staging has 0 rows with snake fuel_level, but the guard must hold.
    """

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        # Snapshot with a known batteryCharge → precedence fuelLevel = 72
        # Vehicle row also has camelCase 'fuelLevel' = '43.8' FIRST (before snake
        # 'fuel_level'), so that after _camelize the snake key wins in iteration order,
        # and the post-camelize override is what makes the test pin the right value.
        # (S1 fix: without fuelLevel first in the row, 'fuelLevel' from code
        # overwrite appends last and wins via _camelize, hiding the N17 mutant.)
        _vehicle_with_snake = _vehicle_row()
        _vehicle_with_snake['fuelLevel'] = '43.8'  # camelCase FIRST in iteration order
        _vehicle_with_snake['fuel_level'] = '43.8'  # snake SECOND (→ fuelLevel after camelize)
        self.mock_vehicles.get_item.return_value = {'Item': _vehicle_with_snake}

    def tearDown(self):
        _SnapshotSetupMixin.tearDown(self)

    def test_precedence_fuelLevel_not_overwritten_by_snake_fuel_level(self):
        """S6: snapshot.batteryCharge (→ precedence fuelLevel=72) beats snake fuel_level=43.8."""
        body = self._call()
        v = body['vehicle']
        # Snapshot batteryCharge = 72 (Decimal('72') → 72) → fuelLevel should be 72
        # Not 43.8 from the DDB row's fuel_level snake key
        self.assertEqual(
            v.get('fuelLevel'), 72,
            f"precedence fuelLevel (72 from snapshot) was overwritten by snake "
            f"fuel_level (43.8 from row); got {v.get('fuelLevel')!r}. "
            "S6: set precedence fields after _camelize"
        )


# ── W2/A3: onboardLastMsgAt uses lastSeenAt, never lastConnectedAt ────────────

class TestOnboardLastMsgAtUsesLastSeenAt(unittest.TestCase, _SnapshotSetupMixin):
    """W2/A3: fresh lastConnectedAt + old lastSeenAt → onboardLastMsgAt = old time.

    The CampaignSync check-in writes lastConnectedAt (not a telemetry message).
    The Flink processor writes lastSeenAt on each processed message.
    onboardLastMsgAt must reflect the per-message time (lastSeenAt),
    never the check-in time (lastConnectedAt).

    Mutant A3: read lastConnectedAt again → gives wrong (fresh) time → caught.
    """

    # Use 2026-epoch ms to avoid collisions with existing test constants
    _FRESH_CHECKIN_TS = 1_792_800_000_000   # 2026-10-24 (check-in time)
    _OLD_MSG_TS       = 1_792_454_400_000   # 2026-10-20 (last per-message stamp)

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        self._live_state = {
            'lastUpdated':    str(self._FRESH_CHECKIN_TS),  # from lastConnectedAt (bug)
            'metaLastSeenAt': str(self._OLD_MSG_TS),         # S1: per-message time (renamed)
            'telemetrySource': 'simulator',
            'liveSignals': [],
            'connectionStatus': 'connected',
            'enrollmentStatus': 'ACTIVE',
        }
        self._live_patch = patch.object(
            index, '_build_live_vehicle_state',
            return_value=self._live_state,
        )
        self._live_patch.start()

    def tearDown(self):
        self._live_patch.stop()
        _SnapshotSetupMixin.tearDown(self)

    def test_onboard_msg_at_uses_last_seen_at_not_last_connected_at(self):
        """A3: onboardLastMsgAt must be OLD_MSG_TS (lastSeenAt), not FRESH_CHECKIN_TS.

        Before the fix: code reads live_state['lastUpdated'] (= lastConnectedAt check-in
        time = fresh) → onboardLastMsgAt is the fresh check-in, misleading.
        After the fix: code reads live_state['lastSeenAt'] (per-message time = old).
        """
        body = self._call()
        v = body['vehicle']
        at = v.get('onboardLastMsgAt')
        self.assertIsNotNone(at)
        self.assertNotEqual(
            at, self._FRESH_CHECKIN_TS,
            f"onboardLastMsgAt is the check-in time ({self._FRESH_CHECKIN_TS}); "
            "must not use lastConnectedAt for onboardLastMsgAt. A3 mutant."
        )
        self.assertEqual(
            at, self._OLD_MSG_TS,
            f"onboardLastMsgAt should be lastSeenAt ({self._OLD_MSG_TS}), "
            f"got {at!r}"
        )


# ── N16: 'unknown' source normalised to 'mqtt_direct' ─────────────────────────

class TestUnknownSourceNormalized(unittest.TestCase, _SnapshotSetupMixin):
    """N16: source='unknown' must normalise to 'mqtt_direct'.

    N16 mutant: drops 'unknown' from the normalisation tuple → unknown passes
    through as 'unknown' (wrong).
    """

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        _NOW_MS_VAL = int(1e12)
        self._live_state = {
            'lastUpdated':    str(_NOW_MS_VAL),
            'metaLastSeenAt': str(_NOW_MS_VAL),  # S1: renamed from lastSeenAt
            'telemetrySource': 'unknown',  # N16 target
            'liveSignals': [],
            'connectionStatus': 'connected',
            'enrollmentStatus': 'ACTIVE',
        }
        self._live_patch = patch.object(
            index, '_build_live_vehicle_state',
            return_value=self._live_state,
        )
        self._live_patch.start()

    def tearDown(self):
        self._live_patch.stop()
        _SnapshotSetupMixin.tearDown(self)

    def test_unknown_normalised_to_mqtt_direct(self):
        """N16: source='unknown' must become 'mqtt_direct' in onboardLastMsgSource."""
        body = self._call()
        v = body['vehicle']
        self.assertEqual(
            v.get('onboardLastMsgSource'), 'mqtt_direct',
            f"source='unknown' must normalise to 'mqtt_direct'; "
            f"got {v.get('onboardLastMsgSource')!r}. N16 mutant."
        )


# ── W5/A6: service.open counts VIN-keyed alerts ────────────────────────────────

class TestServiceOpenVinKeyedAlert(unittest.TestCase, _SnapshotSetupMixin):
    """W5/A6: service.open must include OPEN alerts keyed by VIN, not just vehicleId.

    The maintenance alerts table accepts both vehicleId and VIN as the partition key
    depending on the writer.  count_vehicles must query both.
    Mutant A6: count only vehicleId-keyed alerts → VIN-keyed one not counted.
    """

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        # The vehicle row has a known VIN that differs from vehicleId
        _vehicle = _vehicle_row()
        _vehicle['vin'] = 'MRDN0000000000015'  # staging VIN for MRDN0000000000015
        self.mock_vehicles.get_item.return_value = {'Item': _vehicle}

        # patch.object: count_vehicles called with sorted({vehicleId, vin} - {''})
        # For the A6 mutant: only [vehicle_id] is passed → vin-keyed alert missed
        from unittest.mock import MagicMock as _MM
        self._count_mock = _MM(return_value=1)  # 1 VIN-keyed OPEN alert
        self._count_patch = patch(
            'index.maintenance_alerts_read.count_vehicles',
            self._count_mock,
        )
        self._count_patch.start()

    def tearDown(self):
        self._count_patch.stop()
        _SnapshotSetupMixin.tearDown(self)

    def test_vin_keyed_alert_counted_in_service_open(self):
        """A6: VIN-keyed alert contributes to service.open (count includes VIN)."""
        body = self._call()
        v = body['vehicle']
        svc = (v.get('values') or {}).get('service') or {}
        # snapshot service.open=1 + 1 alert = 2
        self.assertEqual(
            svc.get('open'), 2,
            f"service.open should be snapshot(1) + 1 VIN-keyed alert = 2; "
            f"got {svc.get('open')!r}"
        )

    def test_count_vehicles_called_with_vin_and_vehicle_id(self):
        """A6: count_vehicles receives sorted({vehicleId, vin} - {''})."""
        self._call()
        call_args = self._count_mock.call_args
        ids_arg = call_args[0][1]  # second positional arg
        self.assertIn(
            'MRDN0000000000015', ids_arg,
            f"count_vehicles must receive the VIN; got ids_arg={ids_arg!r}. "
            "A6 mutant: only vehicleId passed."
        )



class TestVss61LiveOdometerAndSpeedUnits(unittest.TestCase, _SnapshotSetupMixin):
    """VSS 6.1 (3D.4 U6, spec D11): the vehicle response's odometer stays miles.

    After the switch the live 243 sample (Vehicle.TraveledDistance) arrives in metres
    and 66 (Vehicle.Speed) in km/h. Before the switch the same car sent 25100 mi and
    the response read odometer 25100 (SD3 above). After it the car sends 25100 mi as
    metres, and the response must still read 25100. ``speed`` is pass-through: it is
    km/h after the switch, documented in index.py, and no CMS screen reads it.
    Real builder, fake Redis.

    Mutant: index.py copies the 243 sample without converting → odometer 40394534.4
    → caught by both odometer tests.
    """

    _NOW = int(time.time() * 1000)
    _ODO_MI = 25100.0
    _SPEED_KMH = 96.56064  # 60 mph

    class _FakeRC:
        def __init__(self, h):
            self._h = h
        def hgetall(self, k):
            return dict(self._h.get(k, {}))

    def setUp(self):
        from vehicle_values import METRES_PER_MILE
        _SnapshotSetupMixin.setUp(self)
        self._redis_patch.stop()
        h = {
            'signal_catalog:reverse': {
                '243': 'odometer|Vehicle.TraveledDistance|m|double',
                '66': 'speed|Vehicle.Speed|km/h|double',
            },
            f'vehicle:{_VID}:signals': {
                '243': str(self._ODO_MI * METRES_PER_MILE),
                '66': str(self._SPEED_KMH),
            },
            f'vehicle:{_VID}:timestamps': {'243': str(self._NOW), '66': str(self._NOW)},
            f'vehicle:{_VID}:meta': {
                'connectionStatus': 'connected',
                'lastConnectedAt': str(self._NOW),
                'lastSeenAt': str(self._NOW),
                'source': 'fleetwise',
            },
        }
        self._rc_patch = patch.object(index, '_get_redis', return_value=self._FakeRC(h))
        self._rc_patch.start()
        index._signal_catalog = None

    def tearDown(self):
        index._signal_catalog = None
        self._rc_patch.stop()
        _SnapshotSetupMixin.tearDown(self)

    def test_live_state_odometer_is_miles(self):
        state = index._build_live_vehicle_state(_VID, index._get_redis())
        self.assertAlmostEqual(state.get('odometer'), self._ODO_MI, places=6)

    def test_response_odometer_same_as_before_the_switch(self):
        v = self._call()['vehicle']
        self.assertAlmostEqual(v.get('odometer'), self._ODO_MI, places=6, msg=v.get('odometer'))
        odo = v['values']['odometer']
        self.assertAlmostEqual(odo['value'], self._ODO_MI, places=6, msg=odo)
        self.assertEqual(odo['basis'], 'live', odo)

    def test_response_speed_is_pass_through_kmh(self):
        v = self._call()['vehicle']
        self.assertAlmostEqual(v.get('speed'), self._SPEED_KMH, places=6, msg=v.get('speed'))
