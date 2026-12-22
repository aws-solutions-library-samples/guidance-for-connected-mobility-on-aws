# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for vehicle_values.build_values.

Spec: cms/.kiro/specs/2026-10-22-vehicle-data-consistency/
Brief: /tmp/2026-10-22-vehicle-data-consistency-g5-51/brief.md § "Stage A"

Cases
-----
VV1   snapshot only (no live data)
VV2   live newer than snapshot (odometer, batteryCharge)
VV3   live older than snapshot → snapshot wins
VV4   feed (cloud-telemetry car) newer than snapshot
VV5   no snapshot item → vehicle-row values with basis='record'
VV6   snapshot item with null value + row value present → stays null
VV7   snapshot read error → all null, snapshotStatus='error'
VV8   real 0 and real 100 readings pass through

Run from repo root::
    python3 -m pytest modules/cms_ui/source/handlers/main_api/test_vehicle_values.py -v
"""
from __future__ import annotations

import os
import sys
import unittest
from decimal import Decimal

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from vehicle_values import build_values, _asof_to_end_epoch_ms, _dec, _live_ts_ms, _epoch_ms_to_iso
from vehicle_values import METRES_PER_MILE as _M_PER_MI  # live 243 samples are metres (VSS 6.1)

# ---------------------------------------------------------------------------
# Shared constants
# ---------------------------------------------------------------------------

_NOW_MS = 1_761_091_200_000  # 2025-10-22T00:00:00Z epoch ms (arbitrary fixed now)

# Epoch ms for 2025-10-21T23:59:59.999Z  (end of 2025-10-21)
_EOD_2025_10_21 = _asof_to_end_epoch_ms('2025-10-21')

# Epoch ms for 2025-10-22T06:00:00Z  (after end of 2025-10-21)
_LIVE_TS_NEWER = _EOD_2025_10_21 + 1_000  # 1 second after end-of-day

# Epoch ms for 2025-10-20T12:00:00Z  (before end of 2025-10-21)
_LIVE_TS_OLDER = _EOD_2025_10_21 - 86_400_000  # 24 h before end-of-day

_VEHICLE_ROW = {
    'vehicleId': 'VEH-T-001',
    'dataSource': 'vehicle-telemetry',
    'fuelType': 'electric',  # W3: existing tests exercise electric-car fuelLevel=batteryCharge
    'odometer': 25000.0,
    'fuelLevel': 45.0,
    'batterySoh': 88.0,
}

_CLOUD_VEHICLE_ROW = {
    **_VEHICLE_ROW,
    'dataSource': 'cloud-telemetry',
}

_SNAPSHOT_ITEM = {
    'vehicleId': 'VEH-T-001',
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
        'positions': {
            'FL': {
                'treadDepthMm': Decimal('6'),
                'pressurePsi': Decimal('33'),
                'wearCategory': 'good',
                'needsReplacement': False,
                'asOf': '2025-10-21',
            }
        },
    },
    'service': {
        'open': Decimal('1'),
        'openAsOf': '2025-10-21',
        'completed': Decimal('3'),
        'completedAsOf': '2025-10-20',
        'basis': 'history',
    },
    'faults': {
        'open': Decimal('0'),
        'history': Decimal('2'),
        'asOf': '2025-10-21',
        'basis': 'history',
    },
}


def _live(odometer=None, fuel_level=None, ts_ms=0):
    """Build a live_state dict like _build_live_vehicle_state returns."""
    state = {}
    if odometer is not None:
        state['odometer'] = odometer
    if fuel_level is not None:
        state['fuelLevel'] = fuel_level
    state['lastUpdated'] = str(ts_ms) if ts_ms else '0'
    # The builder emits the message time as metaLastSeenAt (F13 S1/S2); here the
    # last message and the check-in coincide.
    state['metaLastSeenAt'] = state['lastUpdated']
    state['telemetrySource'] = 'fleetwise'
    return state


def _telemetry(odometer=None, fuel_level=None, ts_ms=0):
    """Build a latest_telemetry dict."""
    t = {'timestamp': ts_ms}
    if odometer is not None:
        t['odometer'] = odometer
    if fuel_level is not None:
        t['fuelLevel'] = fuel_level
    return t


class TestDecConverter(unittest.TestCase):
    """_dec helper: Decimal → int/float, None → None."""

    def test_decimal_integer_returns_int(self):
        self.assertEqual(_dec(Decimal('100')), 100)
        self.assertIsInstance(_dec(Decimal('100')), int)

    def test_decimal_float_returns_float(self):
        self.assertAlmostEqual(_dec(Decimal('72.5')), 72.5)
        self.assertIsInstance(_dec(Decimal('72.5')), float)

    def test_zero_passes_through(self):
        self.assertEqual(_dec(Decimal('0')), 0)

    def test_hundred_passes_through(self):
        self.assertEqual(_dec(Decimal('100')), 100)

    def test_none_returns_none(self):
        self.assertIsNone(_dec(None))

    def test_int_passthrough(self):
        self.assertEqual(_dec(42), 42)

    def test_float_passthrough(self):
        self.assertAlmostEqual(_dec(3.14), 3.14)


class TestSnapshotOnly(unittest.TestCase):
    """VV1: snapshot only, no live data."""

    def setUp(self):
        self.result = build_values(
            snapshot_item=_SNAPSHOT_ITEM,
            snapshot_status='ok',
            live_state={},
            latest_telemetry=None,
            vehicle_row=_VEHICLE_ROW,
            now_ms=_NOW_MS,
        )

    def test_top_level_odometer_from_snapshot(self):
        self.assertEqual(self.result['odometer'], 24500)

    def test_top_level_fuel_level_from_snapshot(self):
        self.assertEqual(self.result['fuelLevel'], 72)

    def test_top_level_battery_soh_from_snapshot(self):
        self.assertEqual(self.result['batterySoh'], 91)

    def test_snapshot_status_ok(self):
        self.assertEqual(self.result['snapshotStatus'], 'ok')

    def test_snapshot_meta_present(self):
        snap = self.result['snapshot']
        self.assertIsNotNone(snap)
        self.assertEqual(snap['runDate'], '2025-10-21')
        self.assertEqual(snap['dataThrough'], '2025-10-21')

    def test_values_odometer_basis_history(self):
        odo = self.result['values']['odometer']
        self.assertEqual(odo['value'], 24500)
        self.assertEqual(odo['basis'], 'history')
        self.assertEqual(odo['asOf'], '2025-10-21')

    def test_values_battery_charge_from_snapshot(self):
        chrg = self.result['values']['batteryCharge']
        self.assertEqual(chrg['value'], 72)
        self.assertEqual(chrg['basis'], 'history')

    def test_values_tires_decimal_converted(self):
        tires = self.result['values']['tires']
        self.assertIsNotNone(tires)
        fl = tires['positions']['FL']
        self.assertEqual(fl['treadDepthMm'], 6)
        self.assertIsInstance(fl['treadDepthMm'], int)
        self.assertEqual(fl['pressurePsi'], 33)

    def test_values_service_decimal_converted(self):
        svc = self.result['values']['service']
        self.assertIsNotNone(svc)
        self.assertEqual(svc['open'], 1)
        self.assertIsInstance(svc['open'], int)
        self.assertEqual(svc['completed'], 3)

    def test_values_faults_decimal_converted(self):
        faults = self.result['values']['faults']
        self.assertIsNotNone(faults)
        self.assertEqual(faults['open'], 0)
        self.assertIsInstance(faults['open'], int)


class TestLiveNewerThanSnapshot(unittest.TestCase):
    """VV2: live reading newer than snapshot → live wins."""

    def setUp(self):
        self.result = build_values(
            snapshot_item=_SNAPSHOT_ITEM,
            snapshot_status='ok',
            live_state=_live(odometer=25100.0, fuel_level=65.0, ts_ms=_LIVE_TS_NEWER),
            latest_telemetry=None,
            vehicle_row=_VEHICLE_ROW,
            now_ms=_NOW_MS,
        )

    def test_odometer_from_live(self):
        odo = self.result['values']['odometer']
        self.assertAlmostEqual(odo['value'], 25100.0)
        self.assertEqual(odo['basis'], 'live')
        self.assertIsNotNone(odo['asOf'])

    def test_top_level_odometer_from_live(self):
        self.assertAlmostEqual(self.result['odometer'], 25100.0)

    def test_battery_charge_from_live(self):
        chrg = self.result['values']['batteryCharge']
        self.assertAlmostEqual(chrg['value'], 65.0)
        self.assertEqual(chrg['basis'], 'live')

    def test_top_level_fuel_level_from_live(self):
        self.assertAlmostEqual(self.result['fuelLevel'], 65.0)

    def test_battery_health_still_from_snapshot(self):
        health = self.result['values']['batteryHealth']
        # No live battery health signal → snapshot wins
        self.assertEqual(health['value'], 91)
        self.assertEqual(health['basis'], 'history')

    def test_snapshot_status_still_ok(self):
        self.assertEqual(self.result['snapshotStatus'], 'ok')

    def test_live_asof_is_iso_string(self):
        odo = self.result['values']['odometer']
        # asOf should be a valid ISO string
        self.assertTrue(odo['asOf'].endswith('Z'), odo['asOf'])


class TestLiveOlderThanSnapshot(unittest.TestCase):
    """VV3: live reading older than snapshot → snapshot wins."""

    def setUp(self):
        # ts_ms is older than end of 2025-10-21
        self.result = build_values(
            snapshot_item=_SNAPSHOT_ITEM,
            snapshot_status='ok',
            live_state=_live(odometer=23000.0, fuel_level=55.0, ts_ms=_LIVE_TS_OLDER),
            latest_telemetry=None,
            vehicle_row=_VEHICLE_ROW,
            now_ms=_NOW_MS,
        )

    def test_odometer_from_snapshot_not_live(self):
        odo = self.result['values']['odometer']
        self.assertEqual(odo['value'], 24500)
        self.assertEqual(odo['basis'], 'history')

    def test_top_level_odometer_from_snapshot(self):
        self.assertEqual(self.result['odometer'], 24500)

    def test_battery_charge_from_snapshot_not_live(self):
        chrg = self.result['values']['batteryCharge']
        self.assertEqual(chrg['value'], 72)
        self.assertEqual(chrg['basis'], 'history')


class TestFeedNewerThanSnapshot(unittest.TestCase):
    """VV4: cloud-telemetry car with newer reading → feed wins."""

    def setUp(self):
        self.result = build_values(
            snapshot_item=_SNAPSHOT_ITEM,
            snapshot_status='ok',
            # Cloud car: live_state is empty (no Redis)
            live_state={},
            # Feed comes through latest_telemetry
            latest_telemetry=_telemetry(odometer=26000.0 * _M_PER_MI, fuel_level=80.0, ts_ms=_LIVE_TS_NEWER),
            vehicle_row=_CLOUD_VEHICLE_ROW,
            now_ms=_NOW_MS,
        )

    def test_odometer_from_feed(self):
        odo = self.result['values']['odometer']
        self.assertAlmostEqual(odo['value'], 26000.0)
        self.assertEqual(odo['basis'], 'feed')

    def test_battery_charge_from_feed(self):
        chrg = self.result['values']['batteryCharge']
        self.assertAlmostEqual(chrg['value'], 80.0)
        self.assertEqual(chrg['basis'], 'feed')

    def test_top_level_odometer_feed(self):
        self.assertAlmostEqual(self.result['odometer'], 26000.0)


class TestNoSnapshotItem(unittest.TestCase):
    """VV5: no snapshot item → vehicle-row values with basis='record'."""

    def setUp(self):
        self.result = build_values(
            snapshot_item=None,
            snapshot_status='none',
            live_state={},
            latest_telemetry=None,
            vehicle_row=_VEHICLE_ROW,
            now_ms=_NOW_MS,
        )

    def test_odometer_from_row(self):
        odo = self.result['values']['odometer']
        self.assertEqual(odo['value'], 25000.0)
        self.assertEqual(odo['basis'], 'record')
        self.assertIsNone(odo['asOf'])

    def test_top_level_odometer_from_row(self):
        self.assertEqual(self.result['odometer'], 25000.0)

    def test_battery_soh_from_row(self):
        health = self.result['values']['batteryHealth']
        self.assertEqual(health['value'], 88.0)
        self.assertEqual(health['basis'], 'record')

    def test_top_level_battery_soh_from_row(self):
        self.assertEqual(self.result['batterySoh'], 88.0)

    def test_snapshot_status_none(self):
        self.assertEqual(self.result['snapshotStatus'], 'none')

    def test_snapshot_meta_is_none(self):
        self.assertIsNone(self.result['snapshot'])

    def test_tires_is_none(self):
        self.assertIsNone(self.result['values']['tires'])

    def test_live_beats_row_when_no_snapshot(self):
        """When live data exists and no snapshot, live wins over row."""
        result = build_values(
            snapshot_item=None,
            snapshot_status='none',
            live_state=_live(odometer=26000.0, ts_ms=_LIVE_TS_NEWER),
            latest_telemetry=None,
            vehicle_row=_VEHICLE_ROW,
            now_ms=_NOW_MS,
        )
        odo = result['values']['odometer']
        self.assertAlmostEqual(odo['value'], 26000.0)
        self.assertEqual(odo['basis'], 'live')


class TestSnapshotNullValueWithRowPresent(unittest.TestCase):
    """VV6: snapshot item with null value + row value → stays null."""

    def setUp(self):
        snap = {
            **_SNAPSHOT_ITEM,
            'odometer': {'value': None, 'asOf': None, 'basis': 'history'},
            'batteryCharge': {'value': None, 'asOf': None, 'basis': 'history'},
        }
        self.result = build_values(
            snapshot_item=snap,
            snapshot_status='ok',
            live_state={},
            latest_telemetry=None,
            # Row has values, but they must NOT override a snapshot null
            vehicle_row=_VEHICLE_ROW,
            now_ms=_NOW_MS,
        )

    def test_odometer_stays_null(self):
        odo = self.result['values']['odometer']
        self.assertIsNone(odo['value'])

    def test_top_level_odometer_null(self):
        self.assertIsNone(self.result['odometer'])

    def test_battery_charge_stays_null(self):
        chrg = self.result['values']['batteryCharge']
        self.assertIsNone(chrg['value'])

    def test_top_level_fuel_level_null(self):
        self.assertIsNone(self.result['fuelLevel'])


class TestReadError(unittest.TestCase):
    """VV7: snapshot read error → all null, snapshotStatus='error'."""

    def setUp(self):
        self.result = build_values(
            snapshot_item=None,
            snapshot_status='error',
            live_state=_live(odometer=25000.0, fuel_level=60.0, ts_ms=_LIVE_TS_NEWER),
            latest_telemetry=None,
            vehicle_row=_VEHICLE_ROW,
            now_ms=_NOW_MS,
        )

    def test_top_level_odometer_null(self):
        self.assertIsNone(self.result['odometer'])

    def test_top_level_fuel_level_null(self):
        self.assertIsNone(self.result['fuelLevel'])

    def test_top_level_battery_soh_null(self):
        self.assertIsNone(self.result['batterySoh'])

    def test_snapshot_status_error(self):
        self.assertEqual(self.result['snapshotStatus'], 'error')

    def test_all_values_null(self):
        vals = self.result['values']
        for field in ('odometer', 'batteryCharge', 'batteryHealth', 'batteryAge'):
            self.assertIsNone(vals[field]['value'], field)

    def test_row_values_not_used_on_error(self):
        """Even with live data and row data, error → null, not row or live."""
        # Row has odometer=25000, live has 25100 — both must be ignored
        self.assertIsNone(self.result['odometer'])

    def test_snapshot_meta_null_on_error(self):
        self.assertIsNone(self.result['snapshot'])

    def test_values_tires_null_on_error(self):
        self.assertIsNone(self.result['values']['tires'])


class TestZeroAndHundredPassthrough(unittest.TestCase):
    """VV8: real 0 and 100 readings pass through unchanged."""

    def test_live_zero_odometer_passes_through(self):
        """A live odometer of 0.0 (brand new car) must not be dropped."""
        result = build_values(
            snapshot_item=_SNAPSHOT_ITEM,
            snapshot_status='ok',
            live_state=_live(odometer=0.0, fuel_level=100.0, ts_ms=_LIVE_TS_NEWER),
            latest_telemetry=None,
            vehicle_row=_VEHICLE_ROW,
            now_ms=_NOW_MS,
        )
        # 0.0 odometer is a valid live reading — it wins if newer
        odo = result['values']['odometer']
        # 0.0 with a valid timestamp that is newer: still wins
        self.assertEqual(odo['value'], 0.0)
        self.assertEqual(odo['basis'], 'live')

    def test_live_hundred_fuel_passes_through(self):
        """A 100% battery charge must not be treated as missing."""
        result = build_values(
            snapshot_item=_SNAPSHOT_ITEM,
            snapshot_status='ok',
            live_state=_live(fuel_level=100.0, ts_ms=_LIVE_TS_NEWER),
            latest_telemetry=None,
            vehicle_row=_VEHICLE_ROW,
            now_ms=_NOW_MS,
        )
        chrg = result['values']['batteryCharge']
        self.assertEqual(chrg['value'], 100.0)
        self.assertEqual(chrg['basis'], 'live')

    def test_snapshot_zero_charge_passes_through(self):
        """Snapshot batteryCharge of 0 must not be dropped."""
        snap = {
            **_SNAPSHOT_ITEM,
            'batteryCharge': {'value': Decimal('0'), 'asOf': '2025-10-21', 'basis': 'history'},
        }
        result = build_values(
            snapshot_item=snap,
            snapshot_status='ok',
            live_state={},
            latest_telemetry=None,
            vehicle_row=_VEHICLE_ROW,
            now_ms=_NOW_MS,
        )
        chrg = result['values']['batteryCharge']
        self.assertEqual(chrg['value'], 0)
        self.assertEqual(chrg['basis'], 'history')

    def test_row_zero_odometer_passthrough(self):
        """Row odometer of 0 passes through when no snapshot."""
        row = {**_VEHICLE_ROW, 'odometer': 0}
        result = build_values(
            snapshot_item=None,
            snapshot_status='none',
            live_state={},
            latest_telemetry=None,
            vehicle_row=row,
            now_ms=_NOW_MS,
        )
        self.assertEqual(result['odometer'], 0)

    def test_decimal_zero_converts_to_int_zero(self):
        self.assertEqual(_dec(Decimal('0')), 0)
        self.assertIsInstance(_dec(Decimal('0')), int)

    def test_decimal_hundred_converts_to_int(self):
        self.assertEqual(_dec(Decimal('100')), 100)
        self.assertIsInstance(_dec(Decimal('100')), int)


class TestNoLiveDataFallback(unittest.TestCase):
    """Additional edge cases."""

    def test_latest_telemetry_used_when_live_state_empty(self):
        """latest_telemetry provides fallback when Redis is empty."""
        result = build_values(
            snapshot_item=_SNAPSHOT_ITEM,
            snapshot_status='ok',
            live_state={},  # no Redis
            latest_telemetry=_telemetry(odometer=25200.0 * _M_PER_MI, ts_ms=_LIVE_TS_NEWER),
            vehicle_row=_VEHICLE_ROW,
            now_ms=_NOW_MS,
        )
        odo = result['values']['odometer']
        self.assertAlmostEqual(odo['value'], 25200.0)
        self.assertEqual(odo['basis'], 'live')  # vehicle-telemetry car

    def test_no_0_fallback_for_missing_value(self):
        """Missing odometer must be None, not 0."""
        snap = {
            **_SNAPSHOT_ITEM,
            'odometer': {'value': None, 'asOf': None, 'basis': 'history'},
        }
        result = build_values(
            snapshot_item=snap,
            snapshot_status='ok',
            live_state={},
            latest_telemetry=None,
            vehicle_row=_VEHICLE_ROW,  # row has odometer=25000
            now_ms=_NOW_MS,
        )
        # Snapshot item exists (even with null value) → row NOT used → null
        self.assertIsNone(result['odometer'])
        self.assertIsNone(result['values']['odometer']['value'])


if __name__ == '__main__':
    unittest.main()


# ── Stage B0 tests (each should FAIL before the B0 fixes) ────────────────────

_KM_TO_MI = 0.621371  # odometer_km → miles conversion factor


class TestChargeSignalPriority(unittest.TestCase):
    """B0.1: soc/battSOC/socCurrent/ev_soc beats fuelLevel.

    Live/telemetry: soc canonical (spec § D4). If soc (or battSOC/socCurrent/
    ev_soc) is present, it wins over fuelLevel.  Real MQTT car has both:
    fuelLevel='43.8' and soc='46.97'.
    """

    def test_soc_in_live_signals_beats_fuelLevel(self):
        """B0.1: soc in liveSignals takes priority over fuelLevel in live_state."""
        live = {
            'fuelLevel': 43.8,          # old fuelLevel path (wrong)
            'lastUpdated': str(_LIVE_TS_NEWER),
            'metaLastSeenAt': str(_LIVE_TS_NEWER),  # F13: the meta time is the message time
            'liveSignals': [
                {'name': 'soc', 'value': '46.97', 'dataType': 'float',
                 'timestamp': _LIVE_TS_NEWER},
                {'name': 'fuelLevel', 'value': '43.8', 'dataType': 'float',
                 'timestamp': _LIVE_TS_NEWER},
            ],
        }
        result = build_values(_SNAPSHOT_ITEM, 'ok', live, None, _VEHICLE_ROW, _NOW_MS)
        self.assertAlmostEqual(result['values']['batteryCharge']['value'], 46.97)

    def test_soc_in_flat_telemetry_beats_fuelLevel(self):
        """B0.1: soc key in latest_telemetry beats fuelLevel key."""
        tel = {'soc': 46.97, 'fuelLevel': 43.8, 'timestamp': _LIVE_TS_NEWER}
        result = build_values(_SNAPSHOT_ITEM, 'ok', {}, tel, _VEHICLE_ROW, _NOW_MS)
        self.assertAlmostEqual(result['values']['batteryCharge']['value'], 46.97)

    def test_battSOC_beats_fuelLevel(self):
        """B0.1: battSOC also takes priority over fuelLevel."""
        tel = {'battSOC': 55.0, 'fuelLevel': 43.8, 'timestamp': _LIVE_TS_NEWER}
        result = build_values(_SNAPSHOT_ITEM, 'ok', {}, tel, _VEHICLE_ROW, _NOW_MS)
        self.assertAlmostEqual(result['values']['batteryCharge']['value'], 55.0)

    def test_fuelLevel_used_when_soc_absent(self):
        """B0.1: when soc-family absent, fuelLevel remains the fallback."""
        live = {
            'fuelLevel': 43.8,
            'lastUpdated': str(_LIVE_TS_NEWER),
            'metaLastSeenAt': str(_LIVE_TS_NEWER),  # F13: the meta time is the message time
            'liveSignals': [
                {'name': 'fuelLevel', 'value': '43.8', 'dataType': 'float',
                 'timestamp': _LIVE_TS_NEWER},
            ],
        }
        result = build_values(_SNAPSHOT_ITEM, 'ok', live, None, _VEHICLE_ROW, _NOW_MS)
        self.assertAlmostEqual(result['values']['batteryCharge']['value'], 43.8)


class TestFeedSignalsNestedMap(unittest.TestCase):
    """B0.2: cloud car reads odometer_km × 0.621371 and battery_soc from signals dict.

    Cloud car MRDN0000001000031 has dataSourceRoute='cs-meridian' and a nested
    signals map: {'odometer_km': ..., 'battery_soc': ...}.  The flat fields
    are absent on this car's DDB row.
    """

    def test_odometer_km_converted_to_miles(self):
        """B0.2: signals.odometer_km × 0.621371 → miles odometer."""
        tel = {
            'timestamp': _LIVE_TS_NEWER,
            'dataSourceRoute': 'cs-meridian',
            'signals': {'odometer_km': 80000.0, 'battery_soc': 75.0},
        }
        result = build_values(_SNAPSHOT_ITEM, 'ok', {}, tel, _CLOUD_VEHICLE_ROW, _NOW_MS)
        self.assertAlmostEqual(result['values']['odometer']['value'],
                               80000.0 * _KM_TO_MI, places=0)

    def test_battery_soc_from_signals_map(self):
        """B0.2: signals.battery_soc used as charge for cloud car."""
        tel = {
            'timestamp': _LIVE_TS_NEWER,
            'dataSourceRoute': 'cs-meridian',
            'signals': {'odometer_km': 80000.0, 'battery_soc': 75.0},
        }
        result = build_values(_SNAPSHOT_ITEM, 'ok', {}, tel, _CLOUD_VEHICLE_ROW, _NOW_MS)
        self.assertAlmostEqual(result['values']['batteryCharge']['value'], 75.0)

    def test_flat_odometer_priority_over_signals_odometer_km(self):
        """B0.2: flat odometer (metres since VSS 6.1, shown as miles) wins when present;
        signals.odometer_km is fallback."""
        tel = {
            'timestamp': _LIVE_TS_NEWER,
            'odometer': 30000.0 * _M_PER_MI,  # flat field, metres (VSS 6.1 243)
            'signals': {'odometer_km': 80000.0},
        }
        result = build_values(_SNAPSHOT_ITEM, 'ok', {}, tel, _CLOUD_VEHICLE_ROW, _NOW_MS)
        self.assertAlmostEqual(result['values']['odometer']['value'], 30000.0)


class TestPerSignalTimestamp(unittest.TestCase):
    """B0.3: per-signal timestamp and ISO meta time parsing."""

    def test_iso_meta_timestamp_newer_than_snapshot_lets_live_win(self):
        """B0.3: ISO lastUpdated correctly parses so live beats snapshot when newer.

        Current bug: int(float('2025-10-22T06:00:00Z')) raises → parsed as 0 →
        live always loses even when newer.
        """
        iso_ts = '2025-10-22T06:00:00.000Z'   # after end of 2025-10-21
        live = {
            'odometer': 25100.0,
            'fuelLevel': 65.0,
            'lastUpdated': iso_ts,
            'metaLastSeenAt': iso_ts,   # F13 S2: the message time
            'liveSignals': [],
        }
        result = build_values(_SNAPSHOT_ITEM, 'ok', live, None, _VEHICLE_ROW, _NOW_MS)
        # ISO timestamp is after snapshot asOf end → live should win
        self.assertAlmostEqual(result['values']['odometer']['value'], 25100.0)
        self.assertEqual(result['values']['odometer']['basis'], 'live')

    def test_stale_signal_timestamp_loses_to_snapshot(self):
        """B0.3: per-signal timestamp older than snapshot asOf → snapshot wins.

        Meta (lastUpdated) is fresh but the odometer signal's own timestamp is
        before end of 2025-10-21.  The live value's time is its OWN signal's
        timestamp, not the meta time.
        """
        live = {
            'odometer': 25100.0,
            'lastUpdated': str(_LIVE_TS_NEWER),   # fresh meta
            'metaLastSeenAt': str(_LIVE_TS_NEWER),  # F13: the meta time is the message time
            'liveSignals': [
                {'name': 'odometer', 'value': '25100.0', 'dataType': 'float',
                 'timestamp': _LIVE_TS_OLDER},    # stale per-signal timestamp
            ],
        }
        result = build_values(_SNAPSHOT_ITEM, 'ok', live, None, _VEHICLE_ROW, _NOW_MS)
        # Signal's own timestamp is stale → snapshot wins
        self.assertEqual(result['values']['odometer']['value'], 24500)
        self.assertEqual(result['values']['odometer']['basis'], 'history')


# ── C5: tire bool needsReplacement fix tests (fail before fix) ────────────────

class TestTireBoolNeedsReplacement(unittest.TestCase):
    """C5: needsReplacement boolean is not a number; _dec must not convert it.

    The pinned snapshot item carries needsReplacement: False on FL.
    Python bool is a subclass of int, so isinstance(False, (Decimal, int, float))
    is True; without the fix _dec(False) → None (bools excluded from conversion).
    With the fix, booleans pass through unchanged.
    """

    _TIRES_WITH_BOOL = {
        'asOf': '2025-10-21',
        'basis': 'history',
        'positions': {
            'FL': {
                'treadDepthMm': Decimal('6'),
                'pressurePsi': Decimal('33'),
                'wearCategory': 'good',
                'needsReplacement': False,
                'asOf': '2025-10-21',
            },
            'FR': {
                'treadDepthMm': Decimal('5'),
                'pressurePsi': Decimal('32'),
                'wearCategory': 'fair',
                'needsReplacement': True,
                'asOf': '2025-10-21',
            },
        },
    }

    def _result(self):
        snap = dict(_SNAPSHOT_ITEM)
        snap['tires'] = self._TIRES_WITH_BOOL
        return build_values(snap, 'ok', {}, None, _VEHICLE_ROW, _NOW_MS)

    def test_needs_replacement_false_passes_through(self):
        """C5: needsReplacement=False stays False, not None."""
        result = self._result()
        fl = result['values']['tires']['positions']['FL']
        self.assertIs(fl['needsReplacement'], False,
                      f"needsReplacement=False became {fl['needsReplacement']!r} — "
                      "bool is an int; exclude bool from _dec")

    def test_needs_replacement_true_passes_through(self):
        """C5: needsReplacement=True stays True, not None and not 1."""
        result = self._result()
        fr = result['values']['tires']['positions']['FR']
        self.assertIs(fr['needsReplacement'], True,
                      f"needsReplacement=True became {fr['needsReplacement']!r}")

    def test_decimal_numerics_still_converted(self):
        """C5 regression: Decimal tread/pressure still converted to int/float."""
        result = self._result()
        fl = result['values']['tires']['positions']['FL']
        self.assertIsInstance(fl['treadDepthMm'], (int, float))
        self.assertIsInstance(fl['pressurePsi'], (int, float))


# ── W1: charge per-signal timestamp tests (fail before fix) ─────────────────

class TestPerSignalChargePriority(unittest.TestCase):
    """W1: charge timestamp must come from the same priority-first signal as the value.

    If soc (high priority) has a stale timestamp but fuelLevel (low priority, first
    in liveSignals array) has a fresh timestamp, the timestamp must come from soc,
    not fuelLevel.  Otherwise a stale soc value gets a fresh timestamp and beats a
    snapshot that postdates the signal.
    """

    def test_stale_charge_signal_loses_to_snapshot(self):
        """W1 / S2-09: soc with stale ts uses soc's ts, not fuelLevel's fresh ts.

        liveSignals: fuelLevel (fresh) appears first, soc (stale) appears second.
        _live_charge picks soc by priority → value 46.97.
        _signal_ts_ms (after fix) returns soc's stale timestamp, not fuelLevel's.
        Stale soc ts < snapshot asOf end → snapshot wins.
        """
        live = {
            'lastUpdated': str(_LIVE_TS_NEWER),
            'metaLastSeenAt': str(_LIVE_TS_NEWER),  # F13: the meta time is the message time
            'liveSignals': [
                {'name': 'fuelLevel', 'value': '43.8', 'dataType': 'float',
                 'timestamp': _LIVE_TS_NEWER},   # fresh — but lower priority
                {'name': 'soc', 'value': '46.97', 'dataType': 'float',
                 'timestamp': _LIVE_TS_OLDER},   # stale — higher priority
            ],
        }
        result = build_values(_SNAPSHOT_ITEM, 'ok', live, None, _VEHICLE_ROW, _NOW_MS)
        # soc wins for value (priority) but its ts is stale → snapshot (72) wins
        self.assertEqual(result['values']['batteryCharge']['value'],
                         Decimal('72') if isinstance(
                             _SNAPSHOT_ITEM['batteryCharge']['value'], Decimal
                         ) else 72,
                         "stale soc signal should lose to snapshot; "
                         "charge_ts must come from soc's ts, not fuelLevel's")
        self.assertEqual(result['values']['batteryCharge']['basis'], 'history')

    def test_fresh_soc_still_beats_snapshot(self):
        """W1 regression: a fresh soc signal still beats the snapshot."""
        live = {
            'lastUpdated': str(_LIVE_TS_NEWER),
            'metaLastSeenAt': str(_LIVE_TS_NEWER),  # F13: the meta time is the message time
            'liveSignals': [
                {'name': 'soc', 'value': '55.0', 'dataType': 'float',
                 'timestamp': _LIVE_TS_NEWER},   # fresh soc
            ],
        }
        result = build_values(_SNAPSHOT_ITEM, 'ok', live, None, _VEHICLE_ROW, _NOW_MS)
        self.assertAlmostEqual(result['values']['batteryCharge']['value'], 55.0)
        self.assertEqual(result['values']['batteryCharge']['basis'], 'live')


if __name__ == '__main__':
    unittest.main()


# ── W1/A4: row value timed by row's own timestamp (probe Q1 shape) ──────────

class TestRowValueTimedByRowTimestamp(unittest.TestCase):
    """W1/A4: when the value comes from the telemetry row, use the row's
    timestamp, NOT the meta time.

    Probe Q1 shape: row from 2026-10-20 (odometer 41000), meta 2026-10-24,
    snapshot asOf 2026-10-21.
    With the bug (meta time used): meta 2026-10-24 > snapshot end 2026-10-21
    → live wins (value 41000 shown instead of 24500).
    With the fix (row ts used): row 2026-10-20 < snapshot end 2026-10-21
    → snapshot wins (value 24500 shown correctly).

    Mutant A4: time the row value by meta time → snapshot loses (wrong).
    """

    # Timestamps (epoch ms) — all 2026, computed from UTC midnight:
    # 2026-10-21 end-of-day: 1792627199999
    # 2026-10-20 midnight:   1792454400000 (BEFORE snap end → snapshot wins ✓)
    # 2026-10-24 midnight:   1792800000000 (AFTER snap end → live wins with bug ✗)
    _SNAP_ASOF = '2026-10-21'
    _SNAP_END_MS = 1792627199999   # end of 2026-10-21 UTC (verified)
    _ROW_TS_MS = 1792454400000     # 2026-10-20T00:00:00Z — BEFORE snap end
    _META_TS_MS = 1792800000000    # 2026-10-24T00:00:00Z — AFTER snap end (bug)

    _SNAP_ODO = Decimal('24500')
    _ROW_ODO = 41000.0             # value from telemetry row

    _SNAPSHOT_ITEM = {
        'odometer': {'value': _SNAP_ODO, 'asOf': _SNAP_ASOF, 'basis': 'history'},
        'batteryCharge': {'value': None, 'asOf': None, 'basis': 'history'},
        'batteryHealth': {'value': None, 'asOf': None, 'basis': 'history'},
        'batteryAge': {'value': None, 'asOf': None, 'basis': 'history'},
    }

    def _call(self, row_ts_ms, meta_ts_ms):
        """Build values with odometer from latest_telemetry and given timestamps."""
        live_state = {
            'lastUpdated': str(meta_ts_ms),
            'metaLastSeenAt': str(meta_ts_ms),  # F13: the meta time is the message time
            'liveSignals': [],   # no signals — value must come from row
        }
        latest_telemetry = {
            'odometer': str(self._ROW_ODO * _M_PER_MI),  # the row stores 243 in metres
            'timestamp': str(row_ts_ms),
        }
        vehicle_row = {'dataSource': 'vehicle-telemetry'}
        # Drift guard (cycle 3 stage 2 W1): the fixture's meta time must be the
        # one the code reads, or "timed by meta" and "timed by row" coincide.
        self.assertEqual(_live_ts_ms(live_state, None), meta_ts_ms)
        return build_values(
            self._SNAPSHOT_ITEM, 'ok',
            live_state, latest_telemetry, vehicle_row,
            meta_ts_ms + 10000,  # now_ms doesn't matter here
        )

    def test_row_ts_before_snapshot_end_snapshot_wins(self):
        """A4: row timestamp 2026-10-20 < snapshot end 2026-10-21 → snapshot wins.

        With the bug (meta time as ts): meta 2026-10-24 > snap end → live wins.
        With the fix (row ts as ts): row 2026-10-20 < snap end → snapshot wins.
        """
        result = self._call(self._ROW_TS_MS, self._META_TS_MS)
        odo = result['values']['odometer']
        self.assertEqual(
            odo['basis'], 'history',
            f"row ts ({self._ROW_TS_MS}) < snapshot end ({self._SNAP_END_MS}): "
            f"snapshot must win; got basis={odo['basis']!r}, value={odo['value']!r}. "
            "W1 fix: use row's own timestamp, not meta time."
        )
        from decimal import Decimal
        expected = int(self._SNAP_ODO) if self._SNAP_ODO % 1 == 0 else float(self._SNAP_ODO)
        self.assertEqual(odo['value'], expected,
                         f"snapshot odometer (24500) must win over row odometer ({self._ROW_ODO})")

    def test_row_ts_after_snapshot_end_live_wins(self):
        """A4 regression: a row timestamp AFTER snapshot end still wins."""
        after_snap_ts = self._SNAP_END_MS + 2000  # after snapshot end
        result = self._call(after_snap_ts, self._META_TS_MS)
        odo = result['values']['odometer']
        self.assertAlmostEqual(
            odo['value'], self._ROW_ODO,
            msg=f"row ts ({after_snap_ts}) > snapshot end: live/row must win"
        )
        self.assertEqual(odo['basis'], 'live',
                         "live basis expected when row ts beats snapshot end")


# ── W3/A5: non-electric fuelLevel ────────────────────────────────────────────

class TestNonElectricFuelLevel(unittest.TestCase):
    """W3/A5: snapshot batteryCharge fills fuelLevel only for electric cars.

    Non-electric cars keep live → record precedence for fuelLevel.
    Mutant A5: drop the electric check → hybrid/ICE gets snapshot charge as fuelLevel.
    """

    _SNAP_CHARGE_VAL = Decimal('64')
    _ROW_FUELEVEL_VAL = '55.0'   # ICE/hybrid row has a fuel level

    _SNAPSHOT_ITEM_WITH_CHARGE = {
        'batteryCharge': {
            'value': _SNAP_CHARGE_VAL, 'asOf': '2026-10-21', 'basis': 'history',
        },
        'odometer': {'value': None, 'asOf': None, 'basis': 'history'},
        'batteryHealth': {'value': None, 'asOf': None, 'basis': 'history'},
        'batteryAge': {'value': None, 'asOf': None, 'basis': 'history'},
    }

    _NOW_MS = 1761300000000  # arbitrary

    def _build(self, powertrain, fuel_type=None, live_state=None):
        vehicle_row = {'dataSource': 'vehicle-telemetry', 'fuelLevel': self._ROW_FUELEVEL_VAL}
        if fuel_type:
            vehicle_row['fuelType'] = fuel_type
        if powertrain:
            vehicle_row['startingFacts'] = {'powertrain': powertrain}
        return build_values(
            self._SNAPSHOT_ITEM_WITH_CHARGE, 'ok',
            live_state or {}, None, vehicle_row, self._NOW_MS,
        )

    def test_electric_gets_snapshot_charge_as_fuel_level(self):
        """Electric car: fuelLevel = snapshot batteryCharge (64)."""
        result = self._build(powertrain='electric')
        self.assertEqual(result['fuelLevel'], 64,
                         "electric car: fuelLevel should be snapshot batteryCharge (64)")

    def test_hybrid_keeps_row_fuel_level_not_snapshot_charge(self):
        """A5: hybrid car: fuelLevel from row (55), not snapshot charge (64).

        Mutant A5 drops the electric check, so hybrid would get 64 → caught.
        """
        result = self._build(powertrain='hybrid')
        self.assertNotEqual(
            result['fuelLevel'], 64,
            "hybrid car: fuelLevel must NOT be snapshot batteryCharge (64); "
            "use row fuelLevel (55) instead. A5 mutant: drop electric check."
        )
        self.assertAlmostEqual(
            float(result['fuelLevel'] or 0), 55.0,
            msg="hybrid car: fuelLevel should be row value (55.0)"
        )

    def test_gasoline_keeps_row_fuel_level(self):
        """A5 variant: gasoline car fuelLevel from row, not snapshot charge."""
        result = self._build(powertrain=None, fuel_type='gasoline')
        self.assertNotEqual(result['fuelLevel'], 64,
                            "gasoline: fuelLevel must not be snapshot charge (64)")

    def test_electric_by_fuel_type_when_no_starting_facts(self):
        """W3: fuelType='electric' (no startingFacts) → uses snapshot charge."""
        result = self._build(powertrain=None, fuel_type='electric')
        self.assertEqual(result['fuelLevel'], 64,
                         "fuelType=electric with no startingFacts: fuelLevel = snapshot charge")

    def test_battery_charge_stays_snapshot_for_all_cars(self):
        """W3: values.batteryCharge always carries the snapshot charge."""
        for powertrain in ('electric', 'hybrid', None):
            with self.subTest(powertrain=powertrain):
                result = self._build(powertrain=powertrain)
                bc = result['values']['batteryCharge']
                self.assertEqual(
                    bc['value'], 64,
                    f"values.batteryCharge must always be snapshot charge (64), "
                    f"regardless of powertrain={powertrain!r}"
                )



# ── W2/S3 (lane B, Fix Group 13): non-electric fuelLevel on error; row timing ─

class TestNonElectricFuelLevelError(unittest.TestCase):
    """W2: snapshot error branch must keep live → record fuelLevel for non-electric cars."""

    _ROW_FL = '55.0'
    _NOW_MS = 1_761_300_000_000

    def _row(self, powertrain='hybrid'):
        return {'dataSource': 'vehicle-telemetry', 'fuelLevel': self._ROW_FL,
                'startingFacts': {'powertrain': powertrain}}

    def test_hybrid_error_keeps_row_fuel_level(self):
        """W2: hybrid + snapshot error → fuelLevel = row value (55), not None."""
        result = build_values(None, 'error', {}, None, self._row(), self._NOW_MS)
        self.assertAlmostEqual(
            float(result['fuelLevel'] or 'nan'), 55.0,
            msg="hybrid on snapshot error: fuelLevel must be row (55.0), not None. "
                "W2 fix: error branch keeps live→record fuelLevel for non-electric."
        )

    def test_hybrid_error_live_beats_record(self):
        """W2: live fuelLevel signal beats row value even on snapshot error."""
        live = {
            'lastUpdated': str(self._NOW_MS),
            'metaLastSeenAt': str(self._NOW_MS),  # F13: the meta time is the message time
            'liveSignals': [
                {'name': 'fuelLevel', 'value': '72.5', 'dataType': 'float',
                 'timestamp': str(self._NOW_MS)},
            ],
        }
        result = build_values(None, 'error', live, None, self._row(), self._NOW_MS)
        self.assertAlmostEqual(
            float(result['fuelLevel'] or 'nan'), 72.5,
            msg="hybrid on snapshot error: live fuelLevel (72.5) must beat row (55). "
                "W2 fix: error branch uses live→record, not hardcoded None."
        )

    def test_electric_error_keeps_none(self):
        """W2 regression: electric car fuelLevel stays None on error (snapshot is source)."""
        row = {'dataSource': 'vehicle-telemetry', 'fuelLevel': self._ROW_FL,
               'startingFacts': {'powertrain': 'electric'}}
        result = build_values(None, 'error', {}, None, row, self._NOW_MS)
        self.assertIsNone(result['fuelLevel'],
                          "electric on snapshot error: fuelLevel must stay None")

    def test_hybrid_live_soc_and_fuel_snapshot_ok_uses_fuel(self):
        """W2 / C3-W3c: hybrid with live soc+fuelLevel: fuelLevel wins, not soc."""
        snap = {
            'batteryCharge': {'value': Decimal('64'), 'asOf': '2026-10-21', 'basis': 'history'},
            'odometer': {'value': None, 'asOf': None, 'basis': 'history'},
            'batteryHealth': {'value': None, 'asOf': None, 'basis': 'history'},
            'batteryAge': {'value': None, 'asOf': None, 'basis': 'history'},
        }
        live = {
            'lastUpdated': str(self._NOW_MS),
            'metaLastSeenAt': str(self._NOW_MS),  # F13: the meta time is the message time
            'liveSignals': [
                {'name': 'soc', 'value': '33.0', 'dataType': 'float',
                 'timestamp': str(self._NOW_MS)},
                {'name': 'fuelLevel', 'value': '72.5', 'dataType': 'float',
                 'timestamp': str(self._NOW_MS)},
            ],
        }
        result = build_values(snap, 'ok', live, None, self._row(), self._NOW_MS)
        self.assertAlmostEqual(
            float(result['fuelLevel'] or 'nan'), 72.5,
            msg="hybrid snapshot-ok: fuelLevel signal (72.5) must be used, not soc (33). "
                "C3-W3c: drop electric check → soc chain used → 33 instead of 72.5."
        )

    def test_hybrid_live_soc_and_fuel_no_snapshot_uses_fuel(self):
        """W2 / C3-W3c: same shape, no-snapshot path."""
        live = {
            'lastUpdated': str(self._NOW_MS),
            'metaLastSeenAt': str(self._NOW_MS),  # F13: the meta time is the message time
            'liveSignals': [
                {'name': 'soc', 'value': '33.0', 'dataType': 'float',
                 'timestamp': str(self._NOW_MS)},
                {'name': 'fuelLevel', 'value': '72.5', 'dataType': 'float',
                 'timestamp': str(self._NOW_MS)},
            ],
        }
        result = build_values(None, 'none', live, None, self._row(), self._NOW_MS)
        self.assertAlmostEqual(
            float(result['fuelLevel'] or 'nan'), 72.5,
            msg="hybrid no-snapshot: fuelLevel signal (72.5) must be used, not soc (33)."
        )
        # Cycle 3 stage 2 W3 (C3-W3f): batteryCharge keeps the charge signal, never fuel.
        self.assertEqual(result['values']['batteryCharge']['value'], 33.0)


class TestUnparseableSocFallsThrough(unittest.TestCase):
    """Cycle 3 stage 2 S3 (probe Q2, C3-W1q): an unparseable `soc` doesn't stop the
    walk; the next charge signal (`battSOC`) is used with ITS OWN timestamp."""

    def test_unparseable_soc_uses_battsoc_with_its_own_time(self):
        live = {
            'lastUpdated': str(_LIVE_TS_NEWER),
            'metaLastSeenAt': str(_LIVE_TS_NEWER),
            'liveSignals': [
                {'name': 'soc', 'value': 'n/a', 'dataType': 'string',
                 'timestamp': str(_LIVE_TS_NEWER + 5_000)},
                {'name': 'battSOC', 'value': '12', 'dataType': 'float',
                 'timestamp': str(_LIVE_TS_NEWER)},
            ],
        }
        result = build_values(_SNAPSHOT_ITEM, 'ok', live, None, _VEHICLE_ROW, _NOW_MS)
        bc = result['values']['batteryCharge']
        self.assertEqual((bc['value'], bc['basis'], bc['asOf']),
                         (12.0, 'live', _epoch_ms_to_iso(_LIVE_TS_NEWER)), bc)


class TestChargeAndOdometerKmRowTiming(unittest.TestCase):
    """S3: charge-from-row and nested odometer_km must use row timestamp, not meta.

    Probe-Q1 shape for soc=12: row ts before snapshot end → snapshot wins.
    Mutant C3-W1c: row_ts replaced by meta_ts_ms → meta > snap end → row value wins (wrong).
    """

    # Reuse the same epoch values as TestRowValueTimedByRowTimestamp
    _SNAP_ASOF = '2026-10-21'
    _SNAP_END_MS = 1792627199999    # end of 2026-10-21 UTC
    _ROW_TS_MS = 1792454400000      # 2026-10-20T00:00:00Z  — BEFORE snap end
    _META_TS_MS = 1792800000000     # 2026-10-24T00:00:00Z  — AFTER snap end

    def _snap(self, odo=None, charge=None):
        return {
            'odometer': {'value': Decimal(str(odo)), 'asOf': self._SNAP_ASOF,
                         'basis': 'history'} if odo is not None else {
                'value': None, 'asOf': None, 'basis': 'history'},
            'batteryCharge': {'value': Decimal(str(charge)), 'asOf': self._SNAP_ASOF,
                              'basis': 'history'} if charge is not None else {
                'value': None, 'asOf': None, 'basis': 'history'},
            'batteryHealth': {'value': None, 'asOf': None, 'basis': 'history'},
            'batteryAge': {'value': None, 'asOf': None, 'basis': 'history'},
        }

    def test_soc_row_ts_before_snap_end_snapshot_wins(self):
        """S3 / C3-W1c: soc from latest_telemetry row uses row_ts, not meta.

        Row ts (2026-10-20) < snapshot end (2026-10-21) → snapshot charge (72) wins.
        With C3-W1c (meta ts): meta (2026-10-24) > snap end → soc=12 wins (wrong).
        """
        live = {'lastUpdated': str(self._META_TS_MS),
                'metaLastSeenAt': str(self._META_TS_MS), 'liveSignals': []}
        latest_tel = {'soc': '12', 'timestamp': str(self._ROW_TS_MS)}
        self.assertEqual(_live_ts_ms(live, None), self._META_TS_MS)   # drift guard
        result = build_values(
            self._snap(charge=72), 'ok', live, latest_tel,
            {'dataSource': 'vehicle-telemetry'}, self._META_TS_MS + 10000,
        )
        bc = result['values']['batteryCharge']
        self.assertEqual(
            bc['basis'], 'history',
            f"row ts ({self._ROW_TS_MS}) < snap end ({self._SNAP_END_MS}): "
            "snapshot batteryCharge must win. C3-W1c: meta ts used → soc=12 wins instead."
        )
        self.assertEqual(int(bc['value']), 72,
                         "snapshot batteryCharge (72) must win over row soc (12)")

    def test_odometer_km_row_ts_before_snap_end_snapshot_wins(self):
        """S3: odometer from latest_telemetry.signals.odometer_km uses row_ts.

        Same probe-Q1 shape: row ts < snap end → snapshot odometer wins.
        """
        live = {'lastUpdated': str(self._META_TS_MS),
                'metaLastSeenAt': str(self._META_TS_MS), 'liveSignals': []}
        latest_tel = {
            'timestamp': str(self._ROW_TS_MS),
            'signals': {'odometer_km': '100'},   # ~62.1 mi
        }
        self.assertEqual(_live_ts_ms(live, None), self._META_TS_MS)   # drift guard
        result = build_values(
            self._snap(odo=24500), 'ok', live, latest_tel,
            {'dataSource': 'vehicle-telemetry'}, self._META_TS_MS + 10000,
        )
        odo = result['values']['odometer']
        self.assertEqual(
            odo['basis'], 'history',
            f"row ts < snap end: snapshot odometer must win over odometer_km row value."
        )
        self.assertEqual(int(odo['value']), 24500,
                         "snapshot odometer (24500) must win over odometer_km row (62 mi)")


# ── Fix Group 24: _convert_service must pass through new fields ───────────────

from vehicle_values import _convert_service


class TestConvertServiceFG24(unittest.TestCase):
    """FG24: _convert_service must pass through openItems, openItemsTotal, recent.

    Before FG24, _convert_service only passed open/openAsOf/completed/completedAsOf/basis.
    The allowlist check below also verifies that forbidden ADP fields never reach the API.
    """

    _OPEN_ITEM = {
        "source": "maintenance_plan",
        "task": "OIL_CHANGE",
        "status": "overdue",
        "dueDate": "2026-10-01",
        "dueMiles": 24000,
        "lastDone": "2026-04-01",
    }
    _RECENT_ITEM = {
        "source": "service_record",
        "date": "2026-09-10",
        "type": "OIL_CHANGE",
        "outcome": "PASS",
        "parts": ["oil_filter"],
        "codes": None,
        "id": "SVC-001",
    }
    _RAW_SERVICE = {
        "open": 1,
        "openAsOf": "2026-10-25",
        "openItems": [_OPEN_ITEM],
        "openItemsTotal": 1,
        "completed": 3,
        "completedAsOf": "2026-09-10",
        "recent": [_RECENT_ITEM],
        "basis": "history",
    }

    def test_convert_service_passes_through_openItems(self):
        """_convert_service must pass through openItems from the snapshot.

        Mutation: omit openItems from _convert_service → None on the API.
        """
        result = _convert_service(self._RAW_SERVICE)
        self.assertIn("openItems", result,
                      "_convert_service must include openItems in its output")
        self.assertEqual(result["openItems"], [self._OPEN_ITEM])

    def test_convert_service_passes_through_openItemsTotal(self):
        """_convert_service must pass through openItemsTotal."""
        result = _convert_service(self._RAW_SERVICE)
        self.assertIn("openItemsTotal", result,
                      "_convert_service must include openItemsTotal in its output")
        self.assertEqual(result["openItemsTotal"], 1)

    def test_convert_service_passes_through_recent(self):
        """_convert_service must pass through recent from the snapshot."""
        result = _convert_service(self._RAW_SERVICE)
        self.assertIn("recent", result,
                      "_convert_service must include recent in its output")
        self.assertEqual(result["recent"], [self._RECENT_ITEM])

    def test_convert_service_key_set_allowlist(self):
        """_convert_service key set exactly matches the contract — no forbidden fields.

        The allowlist excludes ADP fields like total_cost_usd and customer_id.
        Mutation: add total_cost_usd to _convert_service output → key set test fails.
        Positive control: the raw input has a forbidden field; it must NOT appear in output.
        """
        _EXPECTED_KEYS = frozenset({
            "open", "openAsOf", "openItems", "openItemsTotal",
            "completed", "completedAsOf", "recent", "basis",
        })
        raw_with_forbidden = {
            **self._RAW_SERVICE,
            "total_cost_usd": 999.99,     # must NOT pass through
            "customer_id": "CUST-001",    # must NOT pass through
        }
        result = _convert_service(raw_with_forbidden)
        self.assertEqual(set(result.keys()), _EXPECTED_KEYS,
                         f"_convert_service key set mismatch. "
                         f"Got {set(result.keys())!r}. "
                         f"total_cost_usd and customer_id must be excluded.")

    def test_convert_service_null_openItems_passes_through(self):
        """_convert_service passes through null openItems (null = read failed or open null)."""
        raw = {**self._RAW_SERVICE, "openItems": None, "openItemsTotal": None}
        result = _convert_service(raw)
        self.assertIsNone(result["openItems"])
        self.assertIsNone(result["openItemsTotal"])

    def test_convert_service_null_recent_passes_through(self):
        """_convert_service passes through null recent (null = completed null)."""
        raw = {**self._RAW_SERVICE, "recent": None}
        result = _convert_service(raw)
        self.assertIsNone(result["recent"])


# ── Fix Group 24 cycle 2: W5 item-level allowlist, S9 openItemsTotal dec ──────

class TestConvertServiceItemAllowlistFG24(unittest.TestCase):
    """W5: _convert_service must rebuild each list item from contract keys only.

    A stored item that carries a forbidden key (e.g. total_cost_usd) must not
    reach the API.

    Mutation: pass items through verbatim → forbidden keys survive.
    """

    _OPEN_ITEM_WITH_FORBIDDEN = {
        "source": "maintenance_plan",
        "task": "OIL_CHANGE",
        "status": "overdue",
        "dueDate": "2026-10-01",
        "dueMiles": 24000,
        "lastDone": "2026-04-01",
        # forbidden
        "total_cost_usd": 149.99,
        "customer_id": "CUST-001",
    }
    _RECENT_ITEM_WITH_FORBIDDEN = {
        "source": "service_record",
        "date": "2026-09-10",
        "type": "OIL_CHANGE",
        "outcome": "PASS",
        "parts": ["oil_filter"],
        "codes": None,
        "id": "SVC-001",
        # forbidden
        "total_cost_usd": 99.00,
        "technician_id": "TECH-42",
    }

    def test_openItems_item_forbidden_keys_stripped(self):
        """openItems item with total_cost_usd must have it stripped.

        Mutation: pass list through verbatim → total_cost_usd in API response.
        """
        raw = {
            "open": 1,
            "openAsOf": "2026-10-25",
            "openItems": [self._OPEN_ITEM_WITH_FORBIDDEN],
            "openItemsTotal": 1,
            "completed": 1,
            "completedAsOf": "2026-09-10",
            "recent": [],
            "basis": "history",
        }
        result = _convert_service(raw)
        items = result.get("openItems") or []
        self.assertEqual(len(items), 1)
        self.assertNotIn(
            "total_cost_usd", items[0],
            "total_cost_usd must be stripped from openItems item"
        )
        self.assertNotIn(
            "customer_id", items[0],
            "customer_id must be stripped from openItems item"
        )

    def test_openItems_item_contract_keys_preserved(self):
        """openItems item's contract keys must all be present after stripping.

        Mutation: strip all keys → item is empty.
        """
        raw = {
            "open": 1,
            "openAsOf": "2026-10-25",
            "openItems": [self._OPEN_ITEM_WITH_FORBIDDEN],
            "openItemsTotal": 1,
            "completed": 1,
            "completedAsOf": "2026-09-10",
            "recent": [],
            "basis": "history",
        }
        result = _convert_service(raw)
        items = result.get("openItems") or []
        self.assertEqual(len(items), 1)
        expected_keys = {"source", "task", "status", "dueDate", "dueMiles", "lastDone"}
        self.assertEqual(
            set(items[0].keys()), expected_keys,
            f"openItems item must have exactly contract keys; got {set(items[0].keys())!r}"
        )

    def test_recent_item_forbidden_keys_stripped(self):
        """recent item with total_cost_usd and technician_id must have them stripped.

        Mutation: pass through verbatim → cost and technician PII in API response.
        """
        raw = {
            "open": 0,
            "openAsOf": None,
            "openItems": [],
            "openItemsTotal": 0,
            "completed": 1,
            "completedAsOf": "2026-09-10",
            "recent": [self._RECENT_ITEM_WITH_FORBIDDEN],
            "basis": "history",
        }
        result = _convert_service(raw)
        items = result.get("recent") or []
        self.assertEqual(len(items), 1)
        self.assertNotIn(
            "total_cost_usd", items[0],
            "total_cost_usd must be stripped from recent item"
        )
        self.assertNotIn(
            "technician_id", items[0],
            "technician_id must be stripped from recent item"
        )

    def test_recent_item_contract_keys_preserved(self):
        """recent item's contract keys must all be present after stripping.

        Mutation: strip all keys → item is empty.
        """
        raw = {
            "open": 0,
            "openAsOf": None,
            "openItems": [],
            "openItemsTotal": 0,
            "completed": 1,
            "completedAsOf": "2026-09-10",
            "recent": [self._RECENT_ITEM_WITH_FORBIDDEN],
            "basis": "history",
        }
        result = _convert_service(raw)
        items = result.get("recent") or []
        self.assertEqual(len(items), 1)
        expected_keys = {"source", "date", "type", "outcome", "parts", "codes", "id"}
        self.assertEqual(
            set(items[0].keys()), expected_keys,
            f"recent item must have exactly contract keys; got {set(items[0].keys())!r}"
        )


class TestConvertServiceOpenItemsTotalDecFG24(unittest.TestCase):
    """S9: openItemsTotal must be passed through _dec (consistent with open/completed).

    Mutation: omit _dec for openItemsTotal → Decimal values from DynamoDB survive
    as Decimal objects, causing JSON serialisation errors at response time.
    """

    def test_openItemsTotal_decimal_is_converted(self):
        """openItemsTotal as Decimal → int via _dec."""
        from decimal import Decimal
        raw = {
            "open": Decimal("3"),
            "openAsOf": "2026-10-25",
            "openItems": [],
            "openItemsTotal": Decimal("3"),   # must pass through _dec
            "completed": Decimal("10"),
            "completedAsOf": "2026-09-10",
            "recent": [],
            "basis": "history",
        }
        result = _convert_service(raw)
        self.assertIsInstance(
            result["openItemsTotal"], int,
            f"openItemsTotal must be int after _dec; got type={type(result['openItemsTotal'])}"
        )
        self.assertEqual(result["openItemsTotal"], 3)


# ── W4: note in decisions.md recorded; no additional test needed in vehicle_values.py
# (W4 is exercised in index.py and is already noted in the spec decisions.md)


# ── F25.1 red tests: FWE alias resolution, newest-timestamp wins ──────────────
# Fixtures: /tmp/p76c/fixtures/  (copied to tests/)
# FWE car MRDAZ01S0RC01ACSX has both MQTT and FleetWise signal names;
# FWE timestamps are newer. MQTT-only car is unchanged.
#
# Run alone:
#   cd modules/cms_ui/source/handlers/main_api
#   python -m pytest test_vehicle_values.py -k "TestF25" -v
#
# These tests FAIL before the fix:
#   _live_charge_ts returns 73.6 (soc, stale) not 52.0 (powertrainEVStateOfCharge, fresh)
#   _live_odometer_ts returns 50013.1 (odometer, stale) not 37324.0 (powertrainOdometer, fresh)
#   build_latest_telemetry: tire_pressure_fl stays 32.0 not 32.1
#   build_latest_telemetry: tire_tread_fl stays 10.0 not 6.6
#   build_latest_telemetry: allDoorsLocked stays stale value
#
# VSS 6.1 (3D.2c): the FleetWise names in the docstrings below are the captures'
# pre-rename names. The captures are renamed at load time (_rename_capture), so a
# "fresh FleetWise name wins" assertion now checks that the merged ID carries the
# newest reading under the emitted name.

import json as _json
import os as _os

_TESTS_DIR = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), 'tests')
# VSS 6.1 (3D.2c, D-10): the two live_signals_*.json captures are pre-rename and
# stay byte-identical. The reverse map now returns each signal ID's emitted name,
# and the retired IDs were merged into the kept ones, so at load time each
# retired name is renamed to its emitted field and, where two signals now share
# one name, the newest reading is kept (equal timestamps: the first in the list).
# Map: the retired json_field -> emitted field rows for the names in the captures.
_RETIRED_TO_EMITTED = {
    'bodyTrunkLocked': 'trunk_lock',
    'trunk_locked': 'trunk_lock',
    'cruise_control': 'cruise_active',
    'volt': 'ev_hv_voltage',
    'soc': 'ev_soc',
    'powertrainEVStateOfCharge': 'ev_soc',
    'hvacCabinTemp': 'cabin_temp',
    'hvacTargetTemp': 'target_temp',
    'tiresFLPressure': 'tire_pressure_fl',
    'tiresFRPressure': 'tire_pressure_fr',
    'tiresRLPressure': 'tire_pressure_rl',
    'tiresRRPressure': 'tire_pressure_rr',
    'tiresFLTreadDepth': 'tire_tread_fl',
    'tiresFRTreadDepth': 'tire_tread_fr',
    'tiresRLTreadDepth': 'tire_tread_rl',
    'tiresRRTreadDepth': 'tire_tread_rr',
    'powertrainOdometer': 'odometer',
    'powertrainEngineCoolantTemp': 'coolant_temp',
}


def _kept_catalog_rows() -> dict:
    """Emitted json_field -> its kept catalog row in signal_catalog_seed.json (the row whose
    json_field is the ID's emit_json_field). Production liveSignals take dataType from
    signal_catalog:reverse for the kept ID (index.py _get_signal_catalog), which
    SignalCatalogLoader fills from these rows, so a renamed capture signal takes the
    kept row's data_type and signal_id, not the retired ID's (review g3d2c W3)."""
    seed_path = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)),
                              '..', '..', '..', '..', '..',
                              'deployment', 'scripts', 'signal_catalog_seed.json')
    with open(seed_path) as fh:
        data = _json.load(fh)
    rows = data if isinstance(data, list) else data.get('signals', data.get('items', []))
    return {r['json_field']: r for r in rows
            if r.get('json_field') and r.get('json_field') == r.get('emit_json_field')}


_KEPT_ROWS = _kept_catalog_rows()


def _rename_capture(fixture: dict) -> dict:
    """A pre-rename liveSignals capture as the reverse map returns it now: a retired name
    becomes its emitted field, with the kept catalog row's dataType and signalId, and the
    243 odometer sample is in metres (VSS 6.1, 3D.4 U6)."""
    out: list = []
    index: dict = {}
    for sig in fixture['liveSignals']:
        emitted = _RETIRED_TO_EMITTED.get(sig['name'])
        if emitted is not None:
            kept = _KEPT_ROWS[emitted]
            sig = dict(sig, name=emitted, dataType=kept['data_type'], signalId=int(kept['signal_id']))
        if sig['name'] in ('odometer', 'odo'):
            # The capture predates VSS 6.1 (miles); after the switch 243 arrives in metres.
            sig = dict(sig, value=str(float(sig['value']) * _M_PER_MI))
        i = index.get(sig['name'])
        if i is None:
            index[sig['name']] = len(out)
            out.append(sig)
        elif int(sig.get('timestamp') or 0) > int(out[i].get('timestamp') or 0):
            out[i] = sig
    return dict(fixture, liveSignals=out)


with open(_os.path.join(_TESTS_DIR, 'live_signals_fwe_MRDAZ01S0RC01ACSX.json')) as _fh:
    _FWE_FIXTURE = _rename_capture(_json.load(_fh))
with open(_os.path.join(_TESTS_DIR, 'live_signals_mqtt_MRDAZ01S0RC0170H0.json')) as _fh:
    _MQTT_FIXTURE = _rename_capture(_json.load(_fh))


def _make_live_state(fixture: dict) -> dict:
    """Build live_state from a fixture (liveSignals + metaLastSeenAt)."""
    return {
        'liveSignals': fixture['liveSignals'],
        'metaLastSeenAt': fixture['metaLastSeenAt'],
        'telemetrySource': fixture['telemetrySource'],
    }


class TestF25LiveChargeFWEAlias(unittest.TestCase):
    """F25.1: _live_charge_ts picks powertrainEVStateOfCharge when it is newer.

    FWE fixture: soc ts=1793228255124 (stale), powertrainEVStateOfCharge ts=1793314944165 (fresh).
    Expected: charge=52.0 from powertrainEVStateOfCharge with ts=1793314944165.
    Fails before: the function iterates _CHARGE_SIGNAL_NAMES in order and returns soc (73.6).
    """

    def setUp(self):
        from vehicle_values import _live_charge_ts, _parse_ts_ms
        self._fn = _live_charge_ts
        self._meta_ts = _parse_ts_ms(_FWE_FIXTURE['metaLastSeenAt'])
        self._live_state = _make_live_state(_FWE_FIXTURE)

    def test_fwe_charge_is_powertrain_ev_state_of_charge(self):
        val, ts = self._fn(self._live_state, None, self._meta_ts)
        self.assertAlmostEqual(val, 52.0, places=1,
                               msg=f"Expected 52.0 (powertrainEVStateOfCharge), got {val}")

    def test_fwe_charge_ts_is_newer(self):
        _, ts = self._fn(self._live_state, None, self._meta_ts)
        # 1793314944165 is the FWE signal's own timestamp
        self.assertEqual(ts, 1793314944165,
                         msg=f"Expected FWE ts 1793314944165, got {ts}")

    def test_mqtt_car_charge_unchanged(self):
        """MQTT-only car: soc is the only candidate, unchanged."""
        from vehicle_values import _live_charge_ts, _parse_ts_ms
        mqtt_meta = _parse_ts_ms(_MQTT_FIXTURE['metaLastSeenAt'])
        val, ts = _live_charge_ts(_make_live_state(_MQTT_FIXTURE), None, mqtt_meta)
        # MQTT car has soc=45.86...  at ts=1793369260705
        self.assertAlmostEqual(val, 45.86, places=1,
                               msg=f"MQTT car charge should be ~45.86 (soc), got {val}")
        self.assertEqual(ts, 1793369260705)

    def test_tie_keeps_list_order(self):
        """When both names have equal timestamps, the earlier name in the list wins:
        the emitted ev_soc is first, then the MQTT producer's soc."""
        from vehicle_values import _live_charge_ts
        same_ts = 1_793_000_000_000
        live = {
            'liveSignals': [
                {'name': 'soc', 'value': '60.0', 'dataType': 'float', 'timestamp': same_ts},
                {'name': 'ev_soc', 'value': '61.0', 'dataType': 'FLOAT64', 'timestamp': same_ts},
            ],
            'metaLastSeenAt': str(same_ts),
        }
        val, ts = _live_charge_ts(live, None, same_ts)
        self.assertAlmostEqual(val, 61.0, places=1,
                               msg=f"Tie: ev_soc (first in list) should win, got {val}")

    def test_retired_fleetwise_soc_name_not_read_from_live_signals(self):
        """VSS 6.1 D-2: liveSignals names come from the reverse map, which no longer
        returns powertrainEVStateOfCharge; a stray signal under that name is ignored."""
        from vehicle_values import _live_charge_ts
        live = {
            'liveSignals': [
                {'name': 'powertrainEVStateOfCharge', 'value': '61.0', 'dataType': 'FLOAT64',
                 'timestamp': 1_793_000_000_000},
                {'name': 'fuelLevel', 'value': '40.0', 'dataType': 'float',
                 'timestamp': 1_793_000_000_000},
            ],
        }
        val, _ = _live_charge_ts(live, None, 0)
        self.assertAlmostEqual(val, 40.0, places=1)

    def test_stored_fleetwise_row_falls_back_to_retired_soc_name(self):
        """VSS 6.1 D-4: a stored pre-rename FleetWise telemetry row (latest_telemetry
        from DynamoDB) still reads powertrainEVStateOfCharge, after ev_soc."""
        from vehicle_values import _live_charge_ts
        row = {'powertrainEVStateOfCharge': '52.0', 'timestamp': '1793314944165'}
        val, ts = _live_charge_ts({}, row, 0)
        self.assertAlmostEqual(val, 52.0, places=1)
        self.assertEqual(ts, 1793314944165)
        row_both = {'ev_soc': '55.0', 'powertrainEVStateOfCharge': '52.0',
                    'timestamp': '1793314944165'}
        val, _ = _live_charge_ts({}, row_both, 0)
        self.assertAlmostEqual(val, 55.0, places=1, msg="emitted ev_soc must come first")


class TestF25LiveOdometerFWEAlias(unittest.TestCase):
    """F25.1: _live_odometer_ts picks powertrainOdometer when it is newer.

    FWE fixture: odometer ts=1793228255124 (stale), powertrainOdometer ts=1793314944165 (fresh).
    Expected: odo=37324.0 from powertrainOdometer with ts=1793314944165.
    Fails before: function returns odometer (50013.1) because it's first in _ODOMETER_SIGNAL_NAMES.
    """

    def setUp(self):
        from vehicle_values import _live_odometer_ts, _parse_ts_ms
        self._fn = _live_odometer_ts
        self._meta_ts = _parse_ts_ms(_FWE_FIXTURE['metaLastSeenAt'])
        self._live_state = _make_live_state(_FWE_FIXTURE)

    def test_fwe_odometer_is_powertrain_odometer(self):
        val, ts = self._fn(self._live_state, None, self._meta_ts)
        self.assertAlmostEqual(val, 37324.0, places=0,
                               msg=f"Expected 37324.0 (powertrainOdometer), got {val}")

    def test_fwe_odometer_ts_is_newer(self):
        _, ts = self._fn(self._live_state, None, self._meta_ts)
        self.assertEqual(ts, 1793314944165,
                         msg=f"Expected FWE ts 1793314944165, got {ts}")

    def test_mqtt_car_odometer_unchanged(self):
        """MQTT-only car: odometer is the only candidate."""
        from vehicle_values import _live_odometer_ts, _parse_ts_ms
        mqtt_meta = _parse_ts_ms(_MQTT_FIXTURE['metaLastSeenAt'])
        val, ts = _live_odometer_ts(_make_live_state(_MQTT_FIXTURE), None, mqtt_meta)
        self.assertAlmostEqual(val, 50010.5, places=1,
                               msg=f"MQTT car odometer should be 50010.5, got {val}")
        self.assertEqual(ts, 1793369260705)


class TestF25BuildLatestTelemetry(unittest.TestCase):
    """F25.1: build_latest_telemetry resolves alias groups by newest timestamp.

    Fails before: function does not exist (ImportError).
    """

    def setUp(self):
        from vehicle_values import build_latest_telemetry
        self._fn = build_latest_telemetry
        self._fwe_lt = self._fn(_make_live_state(_FWE_FIXTURE))
        self._mqtt_lt = self._fn(_make_live_state(_MQTT_FIXTURE))

    def test_fwe_tire_pressure_fl_from_newest(self):
        """tiresFLPressure (32.1, ts=1793314944165) wins over tire_pressure_fl (32.0, ts=1793228255124)."""
        val = self._fwe_lt.get('tire_pressure_fl')
        self.assertAlmostEqual(val, 32.1, places=1,
                               msg=f"Expected 32.1 (tiresFLPressure, newer), got {val}")

    def test_fwe_tire_pressure_fr_from_newest(self):
        """tiresFRPressure (32.0, fresh) wins over tire_pressure_fr (32.1, stale)."""
        val = self._fwe_lt.get('tire_pressure_fr')
        self.assertAlmostEqual(val, 32.0, places=1,
                               msg=f"Expected 32.0 (tiresFRPressure, newer), got {val}")

    def test_fwe_tire_tread_fl_from_newest(self):
        """tiresFLTreadDepth (6.6, ts=1793314944165) wins over tire_tread_fl (10.0, ts=1793228255124)."""
        val = self._fwe_lt.get('tire_tread_fl')
        self.assertAlmostEqual(float(str(val)), 6.6, places=1,
                               msg=f"Expected ~6.6 (tiresFLTreadDepth, newer), got {val}")

    def test_fwe_tire_tread_rl_from_newest(self):
        """tiresRLTreadDepth (8.1, fresh) wins over tire_tread_rl (10.0, stale)."""
        val = self._fwe_lt.get('tire_tread_rl')
        self.assertAlmostEqual(float(str(val)), 8.1, places=1,
                               msg=f"Expected ~8.1 (tiresRLTreadDepth, newer), got {val}")

    def test_fwe_all_doors_locked_derived_from_four_newer_locks(self):
        """doorLFLocked..doorRRLocked all ts=1793316145190 > allDoorsLocked ts=1793228255124
        → allDoorsLocked derived from AND of four locks (all 1.0 → 1.0)."""
        val = self._fwe_lt.get('allDoorsLocked')
        self.assertEqual(float(str(val)), 1.0,
                         msg=f"Expected allDoorsLocked=1.0 (derived from 4 newer locks), got {val}")

    def test_mqtt_tire_pressure_fl_unchanged(self):
        """MQTT-only car has no tiresFLPressure alias; tire_pressure_fl stays 32.0."""
        val = self._mqtt_lt.get('tire_pressure_fl')
        self.assertAlmostEqual(val, 32.0, places=1,
                               msg=f"MQTT car tire_pressure_fl should be 32.0, got {val}")

    def test_mqtt_no_tread_from_fwe(self):
        """MQTT-only car has tire_tread_fl=10.0; no FWE alias to override it."""
        val = self._mqtt_lt.get('tire_tread_fl')
        self.assertAlmostEqual(float(str(val)), 10.0, places=1,
                               msg=f"MQTT car tire_tread_fl should be 10.0, got {val}")

    def test_mqtt_all_doors_locked_not_overridden_on_tie(self):
        """MQTT car: allDoorsLocked and door locks all have same ts → no override."""
        # The MQTT fixture has allDoorsLocked at ts=1793369260705, same as door locks.
        # Ties: allDoorsLocked (canonical) keeps its original value, not derived.
        val = self._mqtt_lt.get('allDoorsLocked')
        # Original allDoorsLocked value from MQTT fixture is '1' (truthy, value=1)
        self.assertIsNotNone(val)  # key still present
        # The original value 1 (or 1.0) should be preserved
        self.assertEqual(float(str(val)), 1.0)

    def test_returns_none_when_no_live_signals(self):
        """No liveSignals → returns None (no telemetry)."""
        from vehicle_values import build_latest_telemetry
        self.assertIsNone(build_latest_telemetry({}))
        self.assertIsNone(build_latest_telemetry({'liveSignals': []}))

    def test_timestamp_is_set(self):
        """latestTelemetry has a 'timestamp' key."""
        self.assertIn('timestamp', self._fwe_lt)
        self.assertGreater(self._fwe_lt['timestamp'], 0)


    def test_three_door_locks_do_not_derive_all_doors(self):
        """M3 guard: all FOUR door locks must be present; three is not enough.

        Mutant: require only 3 → allDoorsLocked would be overridden when
        doorRRLocked is absent. After fix: allDoorsLocked stays None/original.
        """
        from vehicle_values import build_latest_telemetry
        live = {
            'liveSignals': [
                {'name': 'doorLFLocked', 'value': '1.0', 'dataType': 'float', 'timestamp': 1_793_400_000_000},
                {'name': 'doorRFLocked', 'value': '1.0', 'dataType': 'float', 'timestamp': 1_793_400_000_000},
                {'name': 'doorLRLocked', 'value': '1.0', 'dataType': 'float', 'timestamp': 1_793_400_000_000},
                # doorRRLocked deliberately absent
            ],
            'metaLastSeenAt': str(1_793_400_000_000),
            'telemetrySource': 'fleetwise',
        }
        lt = build_latest_telemetry(live)
        self.assertIsNotNone(lt)
        # With 3 door locks and no allDoorsLocked, the key should be absent
        self.assertNotIn('allDoorsLocked', lt,
                         "allDoorsLocked must NOT be derived when only 3 of 4 door locks present")


# ===========================================================================
# W1: All 12 alias pairs covered; MQTT dict pinned; alias-only case
# ===========================================================================

class TestF25AllAliasPairsCovered(unittest.TestCase):
    """W1: every API key is asserted on the FWE capture (renamed at load time,
    VSS 6.1 D-10), so a dropped or swapped key or pair is caught.

    FWE capture values (each kept ID carries the newest of its pre-rename names):
      tire_pressure_fl  = 32.1  (pre-rename tiresFLPressure,  ts=1793314944165)
      tire_pressure_fr  = 32.0  (pre-rename tiresFRPressure,  ts=1793314944165)
      tire_pressure_rl  = 32.0  (pre-rename tiresRLPressure,  ts=1793314944165)
      tire_pressure_rr  = 32.1  (pre-rename tiresRRPressure,  ts=1793314944165)
      tire_tread_fl     = 6.600…  (pre-rename tiresFLTreadDepth)
      tire_tread_fr     = 6.800…  (pre-rename tiresFRTreadDepth)
      tire_tread_rl     = 8.1   (pre-rename tiresRLTreadDepth)
      tire_tread_rr     = 8.0   (pre-rename tiresRRTreadDepth)
      soc               = 52.0  (from ev_soc; pre-rename powertrainEVStateOfCharge)
      odometer          = 37324.0 (pre-rename powertrainOdometer)
      coolant_temp      = 189.3 (pre-rename powertrainEngineCoolantTemp)
      trunk_locked      = 1.0   (from trunk_lock '1.0', boolean; returned as a number, U7)
    """

    # Mutant table (3D.2c):
    #   soc pair dropped                       → CAUGHT (test_fwe_soc_from_newest, test_emitted_names_fill_api_keys)
    #   trunk_locked pair dropped              → CAUGHT (test_fwe_trunk_locked_from_newest, test_emitted_names_fill_api_keys)
    #   U7 trunk_locked returned as the string → CAUGHT (test_fwe_trunk_locked_from_newest,
    #                                            test_mqtt_emitted_trunk_lock_fills_trunk_locked)
    #   pair back on tiresFLPressure etc.      → CAUGHT (test_retired_names_do_not_fill_api_keys)
    #   tie keeps the API key's own value      → CAUGHT (test_tie_emitted_value_wins_over_api_key)
    #   strictly-newer API key ignored         → CAUGHT (test_newer_api_key_reading_beats_emitted)
    #   N7  emitted keys popped after filling  → CAUGHT (test_fwe_alias_keys_preserved)
    #   N10 signals with value 'null' dropped  → CAUGHT (test_mqtt_null_value_signal_preserved)
    #   N11 non-alias key dropped              → CAUGHT (test_fwe_non_alias_key_preserved)

    def setUp(self):
        from vehicle_values import build_latest_telemetry
        self._fwe_lt = build_latest_telemetry(_make_live_state(_FWE_FIXTURE))

    # ── pressure (4 positions) ────────────────────────────────────────────
    def test_fwe_tire_pressure_rl_from_newest(self):
        """tiresRLPressure (32.0, fresh) wins over tire_pressure_rl (31.9, stale)."""
        val = self._fwe_lt.get('tire_pressure_rl')
        self.assertAlmostEqual(val, 32.0, places=1,
                               msg=f"Expected 32.0 (tiresRLPressure, newer), got {val}")

    def test_fwe_tire_pressure_rr_from_newest(self):
        """tiresRRPressure (32.1, fresh) wins over tire_pressure_rr (32.1, stale) — same value,
        but the alias is newer and must have been resolved (P04/W04 would give different signal)."""
        val = self._fwe_lt.get('tire_pressure_rr')
        # Both MQTT (32.1) and FWE (32.1) are equal; the key must exist.
        self.assertAlmostEqual(val, 32.1, places=1,
                               msg=f"Expected 32.1 (tiresRRPressure, newer), got {val}")

    # ── tread (4 positions) ───────────────────────────────────────────────
    def test_fwe_tire_tread_fr_from_newest(self):
        """tiresFRTreadDepth (6.8, fresh) wins over tire_tread_fr (10.0, stale)."""
        val = self._fwe_lt.get('tire_tread_fr')
        self.assertAlmostEqual(float(str(val)), 6.8, places=1,
                               msg=f"Expected ~6.8 (tiresFRTreadDepth, newer), got {val}")

    def test_fwe_tire_tread_rr_from_newest(self):
        """tiresRRTreadDepth (8.0, fresh) wins over tire_tread_rr (10.0, stale).
        Catches X2 (tire_tread_rr ← tiresRLTreadDepth=8.1 instead of tiresRRTreadDepth=8.0)."""
        val = self._fwe_lt.get('tire_tread_rr')
        self.assertAlmostEqual(float(str(val)), 8.0, places=1,
                               msg=f"Expected 8.0 (tiresRRTreadDepth, newer; not 8.1=tiresRL), got {val}")

    # ── powertrain + body (4 pairs) ───────────────────────────────────────
    def test_fwe_soc_from_newest(self):
        """powertrainEVStateOfCharge (52.0, fresh) wins over soc (73.6, stale)."""
        val = self._fwe_lt.get('soc')
        self.assertAlmostEqual(val, 52.0, places=1,
                               msg=f"Expected 52.0 (powertrainEVStateOfCharge, newer), got {val}")

    def test_fwe_odometer_alias_pair(self):
        """powertrainOdometer (37324.0, fresh) wins over odometer (50013.1, stale).
        latestTelemetry is pass-through, so the value is the 243 sample in metres."""
        val = self._fwe_lt.get('odometer') / _M_PER_MI
        self.assertAlmostEqual(val, 37324.0, places=0,
                               msg=f"Expected 37324.0 (powertrainOdometer, newer), got {val}")

    def test_fwe_coolant_temp_from_newest(self):
        """powertrainEngineCoolantTemp (189.3, fresh) wins over coolant_temp (181.7, stale)."""
        val = self._fwe_lt.get('coolant_temp')
        self.assertAlmostEqual(val, 189.3, places=1,
                               msg=f"Expected 189.3 (powertrainEngineCoolantTemp, newer), got {val}")

    def test_fwe_trunk_locked_from_newest(self):
        """trunk_lock ('1.0', boolean, ts=1793314944165) wins over trunk_locked (0, ts=1793228255124),
        and comes out as the number 1.0, not the string (U7)."""
        val = self._fwe_lt.get('trunk_locked')
        self.assertEqual(self._fwe_lt.get('trunk_lock'), '1.0')   # the emitted key is left as it is
        self.assertIsInstance(val, float, f"trunk_locked must be a number, got {val!r}")
        self.assertEqual(val, 1.0)

    # ── emitted names fill the API keys; retired names are not read ──────
    def test_emitted_names_fill_api_keys(self):
        """VSS 6.1 D-1: FleetWise liveSignals under the emitted names fill soc,
        trunk_locked, tire pressure and tread (S8: the emitted-only branch)."""
        from vehicle_values import build_latest_telemetry
        ts = 1_000_000_000
        live = {
            'liveSignals': [
                {'name': 'ev_soc', 'value': '52.0', 'dataType': 'FLOAT64', 'timestamp': ts},
                {'name': 'trunk_lock', 'value': '1', 'dataType': 'FLOAT64', 'timestamp': ts},
                {'name': 'tire_pressure_fl', 'value': '35.5', 'dataType': 'FLOAT64', 'timestamp': ts},
                {'name': 'tire_tread_rr', 'value': '7.5', 'dataType': 'FLOAT64', 'timestamp': ts},
            ],
            'metaLastSeenAt': str(ts),
            'telemetrySource': 'fleetwise',
        }
        lt = build_latest_telemetry(live)
        self.assertAlmostEqual(lt.get('soc'), 52.0, places=1)
        self.assertAlmostEqual(lt.get('trunk_locked'), 1.0, places=1)
        self.assertAlmostEqual(lt.get('tire_pressure_fl'), 35.5, places=1)
        self.assertAlmostEqual(lt.get('tire_tread_rr'), 7.5, places=1)

    def test_retired_names_do_not_fill_api_keys(self):
        """VSS 6.1 D-2: the reverse map no longer returns the retired FleetWise
        names, so a signal under one must not fill an API key (catches a reader
        put back on tiresFLPressure / powertrainEVStateOfCharge / bodyTrunkLocked)."""
        from vehicle_values import build_latest_telemetry
        ts = 1_000_000_000
        live = {
            'liveSignals': [
                {'name': 'tiresFLPressure', 'value': '35.5', 'dataType': 'FLOAT64', 'timestamp': ts},
                {'name': 'tiresRRTreadDepth', 'value': '7.5', 'dataType': 'FLOAT64', 'timestamp': ts},
                {'name': 'powertrainEVStateOfCharge', 'value': '52.0', 'dataType': 'FLOAT64', 'timestamp': ts},
                {'name': 'bodyTrunkLocked', 'value': '1', 'dataType': 'FLOAT64', 'timestamp': ts},
                {'name': 'powertrainOdometer', 'value': '100.0', 'dataType': 'FLOAT64', 'timestamp': ts},
                {'name': 'powertrainEngineCoolantTemp', 'value': '190.0', 'dataType': 'FLOAT64', 'timestamp': ts},
            ],
            'metaLastSeenAt': str(ts),
            'telemetrySource': 'fleetwise',
        }
        lt = build_latest_telemetry(live)
        for key in ('tire_pressure_fl', 'tire_tread_rr', 'soc', 'trunk_locked',
                    'odometer', 'coolant_temp'):
            self.assertNotIn(key, lt, f"retired name must not fill {key!r}")

    # ── emitted name wins on an equal-timestamp tie (T3 catch) ───────────
    def test_mqtt_emitted_trunk_lock_fills_trunk_locked(self):
        """MQTT capture (renamed at load time): trunk_lock fills trunk_locked with
        the same state, as a number (U7: trunk_lock '1' -> 1.0); trunk_lock stays '1'."""
        from vehicle_values import build_latest_telemetry
        mqtt_lt = build_latest_telemetry(_make_live_state(_MQTT_FIXTURE))
        self.assertEqual(mqtt_lt.get('trunk_lock'), '1')
        val = mqtt_lt.get('trunk_locked')
        self.assertIsInstance(val, float, f"trunk_locked must be a number, got {val!r}")
        self.assertEqual(val, 1.0)

    def test_trunk_locked_is_a_number_on_both_paths_and_none_when_unknown(self):
        """U7: '1.0' / '1' / '0' / 1 come out as 1.0 / 1.0 / 0.0 / 1.0; garbage as None. Other boolean
        fields (doorLFLocked here) keep their value."""
        from vehicle_values import build_latest_telemetry
        ts = 1_000_000_000
        for raw, dt, want in (('1.0', 'boolean', 1.0), ('1', 'boolean', 1.0), ('0', 'boolean', 0.0),
                              ('0.0', 'boolean', 0.0), (1, 'FLOAT64', 1.0), ('garbage', 'boolean', None)):
            with self.subTest(raw=raw):
                lt = build_latest_telemetry({'liveSignals': [
                    {'name': 'trunk_lock', 'value': raw, 'dataType': dt, 'timestamp': ts},
                    {'name': 'doorLFLocked', 'value': '1', 'dataType': 'boolean', 'timestamp': ts},
                ], 'metaLastSeenAt': str(ts)})
                self.assertEqual(lt['trunk_locked'], want)
                if want is not None:
                    self.assertIsInstance(lt['trunk_locked'], float)
                self.assertEqual(lt['trunk_lock'], raw)
                self.assertEqual(lt['doorLFLocked'], '1')

    # ── API key strictly newer than the emitted name ─────────────────────
    def test_newer_api_key_reading_beats_emitted(self):
        """A reading under the API key itself (soc) that is strictly newer than
        the emitted ev_soc keeps its value (newest reading wins)."""
        from vehicle_values import build_latest_telemetry
        stale_ts = 1_793_228_255_124
        fresh_ts = 1_793_314_944_165
        live = {
            'liveSignals': [
                {'name': 'ev_soc', 'value': '52.0', 'dataType': 'FLOAT64', 'timestamp': stale_ts},
                {'name': 'soc', 'value': '73.6', 'dataType': 'float', 'timestamp': fresh_ts},
            ],
            'metaLastSeenAt': str(fresh_ts),
            'telemetrySource': 'simulator',
        }
        lt = build_latest_telemetry(live)
        self.assertAlmostEqual(lt.get('soc'), 73.6, places=1)
        self.assertAlmostEqual(lt.get('ev_soc'), 52.0, places=1)

    # ── T3 catch with different API-key vs emitted values ────────────────
    def test_tie_emitted_value_wins_over_api_key(self):
        """T3 catch (value-based): on a tie, the emitted trunk_lock fills trunk_locked
        (D-1: filled from the emitted field first)."""
        from vehicle_values import build_latest_telemetry
        same_ts = 1_700_000_000
        live = {
            'liveSignals': [
                {'name': 'trunk_locked', 'value': '0', 'dataType': 'boolean',
                 'timestamp': same_ts},                 # API key: unlocked
                {'name': 'trunk_lock', 'value': '1', 'dataType': 'FLOAT64',
                 'timestamp': same_ts},                 # emitted: locked
            ],
            'metaLastSeenAt': str(same_ts),
            'telemetrySource': 'simulator',
        }
        lt = build_latest_telemetry(live)
        trunk = lt.get('trunk_locked')
        self.assertIsNotNone(trunk, "trunk_locked must be present")
        self.assertTrue(
            bool(float(str(trunk))),
            f"T3: on tie, emitted trunk_lock '1' must fill trunk_locked; got {trunk!r}",
        )

    # ── N7: emitted keys preserved after filling the API keys ─────────────
    def test_fwe_alias_keys_preserved(self):
        """N7 catch: after filling the API keys, the emitted keys must still be present
        (the frontend reads trunk_lock and tire_tread_* directly)."""
        from vehicle_values import build_latest_telemetry
        lt = build_latest_telemetry(_make_live_state(_FWE_FIXTURE))
        for key in ('ev_soc', 'trunk_lock',
                    'tire_pressure_fl', 'tire_pressure_fr', 'tire_pressure_rl', 'tire_pressure_rr',
                    'tire_tread_fl', 'tire_tread_fr', 'tire_tread_rl', 'tire_tread_rr'):
            self.assertIn(key, lt, f"N7: emitted key '{key}' must remain in latestTelemetry")

    # ── N10: signal with 'null' value is kept ────────────────────────────
    def test_mqtt_null_value_signal_preserved(self):
        """N10 catch: a signal whose value is 'null' must be kept in the output dict.

        In the MQTT fixture fuel_rate has value='null' and dataType='float'. float('null')
        raises ValueError, so val falls back to the string 'null'. N10 drops these → absent.
        """
        from vehicle_values import build_latest_telemetry
        mqtt_lt = build_latest_telemetry(_make_live_state(_MQTT_FIXTURE))
        self.assertIn('fuel_rate', mqtt_lt,
                      "N10: signal with value='null' must be present in output; N10 drops it")
        self.assertEqual(mqtt_lt['fuel_rate'], 'null',
                         f"N10: fuel_rate must be the string 'null', got {mqtt_lt.get('fuel_rate')!r}")

    # ── N11: non-alias key preserved ──────────────────────────────────────
    def test_fwe_non_alias_key_preserved(self):
        """N11 catch: non-alias keys like oilPressure must survive in the output.

        N11 mutant drops non-alias signals like oilPressure from the output.
        """
        from vehicle_values import build_latest_telemetry
        lt = build_latest_telemetry(_make_live_state(_FWE_FIXTURE))
        self.assertIn('oilPressure', lt,
                      "N11: non-alias key 'oilPressure' must be present after build_latest_telemetry")
        self.assertAlmostEqual(lt['oilPressure'], 42.3, places=1,
                               msg=f"N11: oilPressure must be 42.3 from FWE fixture; got {lt.get('oilPressure')!r}")


# ===========================================================================
# W2 (new): _coerce_bool_num unit tests — real FleetWise data shapes
# ===========================================================================

class TestCoerceBoolNum(unittest.TestCase):
    """Unit tests for _coerce_bool_num using the actual data shapes FleetWise sends.

    In the real fixtures all door-lock signals have dataType='boolean'.
    build_latest_telemetry does NOT convert boolean-typed values to float, so
    _coerce_bool_num receives the raw JSON string ('1.0' from FWE, '1' from MQTT).

    Mutant result table:
      N1  string-branch isfinite removed             → CAUGHT (test_nan_string_returns_none)
      N3  unrecognised input returns False            → CAUGHT (test_null_string_returns_none,
                                                                test_empty_string_returns_none)
      N6  numeric string '1.0' returns None           → CAUGHT (test_10_string_returns_true)
      N8  '1' returns None                            → CAUGHT (test_1_string_returns_true)
    """

    def test_10_string_returns_true(self):
        """'1.0' (FWE boolean-typed door: locked) → True (not None)."""
        from vehicle_values import _coerce_bool_num
        self.assertIs(_coerce_bool_num('1.0'), True,
                      "N6: '1.0' must parse as True; returning None disables derivation on real FWE doors")

    def test_00_string_returns_false(self):
        """'0.0' (FWE boolean-typed door: unlocked) → False (not None)."""
        from vehicle_values import _coerce_bool_num
        self.assertIs(_coerce_bool_num('0.0'), False,
                      "'0.0' must parse as False so an unlocked door writes 0.0 to allDoorsLocked")

    def test_1_string_returns_true(self):
        """'1' (MQTT boolean-typed door: locked) → True (not None)."""
        from vehicle_values import _coerce_bool_num
        self.assertIs(_coerce_bool_num('1'), True,
                      "N8: '1' must parse as True; returning None disables derivation on real MQTT doors")

    def test_0_string_returns_false(self):
        """'0' (MQTT boolean-typed door: unlocked) → False."""
        from vehicle_values import _coerce_bool_num
        self.assertIs(_coerce_bool_num('0'), False)

    def test_nan_string_returns_none(self):
        """'nan' (non-finite) → None, not True."""
        from vehicle_values import _coerce_bool_num
        self.assertIsNone(_coerce_bool_num('nan'),
                          "N1: 'nan' must return None (not True); True would falsely contribute Locked")

    def test_null_string_returns_none(self):
        """'null' (gateway null value) → None, not False."""
        from vehicle_values import _coerce_bool_num
        self.assertIsNone(_coerce_bool_num('null'),
                          "N3: 'null' must return None (not False); False would give 0.0 instead of absent key")

    def test_empty_string_returns_none(self):
        """'' (empty) → None."""
        from vehicle_values import _coerce_bool_num
        self.assertIsNone(_coerce_bool_num(''),
                          "N3: empty string must return None")

    # ── W1 additions: number-branch isfinite — N2 catch ──────────────────
    def test_nan_number_returns_none(self):
        """float('nan') (non-finite number) → None, not True.

        N2 mutant removes the isfinite check in the number branch; Python's
        bool(float('nan')) is True (NaN is truthy), so N2 would return True for any
        float-typed door with a NaN reading.  Effect: a FLOAT64-typed door reporting
        NaN counts as Locked, giving a wrong allDoorsLocked composite.
        FleetWise already types bodyTrunkLocked as FLOAT64; a door signal in that
        dtype is a live path even though the real fixtures use 'boolean' today.
        """
        from vehicle_values import _coerce_bool_num
        self.assertIsNone(_coerce_bool_num(float('nan')),
                          "N2: float('nan') must return None; "
                          "True would falsely count a NaN-typed door as Locked")

    def test_inf_number_returns_none(self):
        """float('inf') (non-finite number) → None, not True.

        N2 mutant removes isfinite; bool(float('inf')) is True, so N2 would treat
        +Inf as Locked.
        """
        from vehicle_values import _coerce_bool_num
        self.assertIsNone(_coerce_bool_num(float('inf')),
                          "N2: float('inf') must return None (not True)")


# ===========================================================================
# W2: allDoorsLocked derivation variants
# ===========================================================================

class TestF25AllDoorsLockedDerivation(unittest.TestCase):
    """W2: correctness properties for the allDoorsLocked derivation rule.

    Mutant result table for this class:
      D1 min→max (older door triggers derivation) → CAUGHT (test_stale_door_skips_derivation)
      D2 derivation removed                       → CAUGHT (test_newer_unlocked_door_gives_unlocked)
      D3 any() for all()                          → CAUGHT (test_newer_unlocked_door_gives_unlocked)
      D4 always 1.0                               → CAUGHT (test_newer_unlocked_door_gives_unlocked)
      N4 unknown-door guard removed               → CAUGHT (test_newer_unknown_door_removes_stale_composite,
                                                             class TestF25AllDoorsLockedStaleness)
      N5 guard all→any                            → CAUGHT (test_newer_unknown_door_removes_stale_composite)
      T4 derived on a tie                         → CAUGHT (test_tie_keeps_original_all_doors)
      R11 all-unknown writes 0.0                  → CAUGHT (test_all_four_doors_unknown_removes_key)
      R6  known-unlocked wins on tie              → CAUGHT (test_tie_with_unlocked_door_keeps_original_composite)
    """

    # ── (a) one newer door '0.0' with stale allDoorsLocked '1' → 0.0 ─────
    def test_newer_unlocked_door_gives_unlocked(self):
        """D2/D3/D4 catch: if any newer door is unlocked, allDoorsLocked must become 0.0.

        Uses real FleetWise dataType='boolean' with string values ('1.0'/'0.0') to
        exercise the string branch of _coerce_bool_num (W2).
        """
        from vehicle_values import build_latest_telemetry
        stale_ts = 1_000_000_000
        fresh_ts = 2_000_000_000
        live = {
            'liveSignals': [
                {'name': 'allDoorsLocked', 'value': '1', 'dataType': 'boolean',
                 'timestamp': stale_ts},
                {'name': 'doorLFLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': fresh_ts},
                {'name': 'doorRFLocked', 'value': '0.0', 'dataType': 'boolean',
                 'timestamp': fresh_ts},          # ← unlocked
                {'name': 'doorLRLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': fresh_ts},
                {'name': 'doorRRLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': fresh_ts},
            ],
            'metaLastSeenAt': str(fresh_ts),
            'telemetrySource': 'fleetwise',
        }
        lt = build_latest_telemetry(live)
        self.assertAlmostEqual(lt.get('allDoorsLocked'), 0.0, places=1,
                               msg="One unlocked newer door → allDoorsLocked must be 0.0")

    # ── (b) one door older than allDoorsLocked → no derivation ───────────
    def test_stale_door_skips_derivation(self):
        """D1 catch (min→max): when any door is older than allDoorsLocked, no derivation.

        The original allDoorsLocked differs from the four doors' AND, so only the
        correct min-check rule produces the expected result.
        """
        from vehicle_values import build_latest_telemetry
        mid_ts = 1_500_000_000
        fresh_ts = 2_000_000_000
        live = {
            'liveSignals': [
                {'name': 'allDoorsLocked', 'value': '0',  'dataType': 'boolean',
                 'timestamp': mid_ts},             # ← original: unlocked
                {'name': 'doorLFLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': fresh_ts},
                {'name': 'doorRFLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': fresh_ts},
                {'name': 'doorLRLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': fresh_ts},
                {'name': 'doorRRLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': 900_000_000},        # ← older than allDoorsLocked
            ],
            'metaLastSeenAt': str(fresh_ts),
            'telemetrySource': 'fleetwise',
        }
        lt = build_latest_telemetry(live)
        # min(door ts) = 900_000_000 < allDoorsLocked ts 1_500_000_000
        # → no derivation; allDoorsLocked stays as original '0'
        # D1 mutant (max instead of min): max(door ts) = 2_000_000_000 > 1_500_000_000
        # → derivation runs → allDoorsLocked becomes 1.0 → fails this test ✓
        raw = lt.get('allDoorsLocked')
        self.assertNotAlmostEqual(float(str(raw)), 1.0, places=1,
                                  msg=f"D1: stale door must prevent derivation; got {raw!r}")

    # ── (c) tie keeps original (even when original differs from AND) ──────
    def test_tie_keeps_original_all_doors(self):
        """T4 catch: when door_ts_min == allDoorsLocked ts (a tie), no derivation.

        Original allDoorsLocked is 0 (unlocked); all four doors are locked at the
        same timestamp. The tie rule keeps 0 (original), not 1.0 (what AND would give).
        """
        from vehicle_values import build_latest_telemetry
        same_ts = 1_700_000_000
        live = {
            'liveSignals': [
                {'name': 'allDoorsLocked', 'value': '0', 'dataType': 'boolean',
                 'timestamp': same_ts},
                {'name': 'doorLFLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': same_ts},
                {'name': 'doorRFLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': same_ts},
                {'name': 'doorLRLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': same_ts},
                {'name': 'doorRRLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': same_ts},
            ],
            'metaLastSeenAt': str(same_ts),
            'telemetrySource': 'fleetwise',
        }
        lt = build_latest_telemetry(live)
        # Equal timestamps → no derivation → allDoorsLocked stays '0'
        # T4 mutant (>= instead of >): derivation runs → 1.0 → fails ✓
        raw = lt.get('allDoorsLocked')
        self.assertNotAlmostEqual(float(str(raw)), 1.0, places=1,
                                  msg=f"T4: tie must NOT trigger derivation; got {raw!r}")

    # ── (d) allDoorsLocked absent + four newer doors → key derived ────────
    def test_all_doors_absent_derives_from_four_locks(self):
        """When allDoorsLocked is absent and all four door locks are newer, it is derived.

        This is the primary FleetWise use case where the campaign collects only
        the four individual door locks, not the composite signal.
        D2 mutant (derivation removed): allDoorsLocked stays absent → fails ✓
        """
        from vehicle_values import build_latest_telemetry
        ts = 1_800_000_000
        live = {
            'liveSignals': [
                {'name': 'doorLFLocked', 'value': '1.0', 'dataType': 'float', 'timestamp': ts},
                {'name': 'doorRFLocked', 'value': '1.0', 'dataType': 'float', 'timestamp': ts},
                {'name': 'doorLRLocked', 'value': '1.0', 'dataType': 'float', 'timestamp': ts},
                {'name': 'doorRRLocked', 'value': '1.0', 'dataType': 'float', 'timestamp': ts},
            ],
            'metaLastSeenAt': str(ts),
            'telemetrySource': 'fleetwise',
        }
        lt = build_latest_telemetry(live)
        self.assertIn('allDoorsLocked', lt,
                      "D2: allDoorsLocked must be derived when all four door locks are present "
                      "and allDoorsLocked is absent")
        self.assertAlmostEqual(lt['allDoorsLocked'], 1.0, places=1,
                               msg="D3/D4: all locked → allDoorsLocked must be 1.0")

    # ── (e) S2/R11: all four doors unknown → key must be absent ──────────
    def test_all_four_doors_unknown_removes_key(self):
        """S2/R11 catch: when all four doors are unknown ('null'), allDoorsLocked must be absent.

        R11 mutant writes 0.0 when all doors are unknown instead of removing the key.
        Correct behaviour: no known-False door → cannot assert unlocked → pop the stale composite.
        The page's fallback shows '—' when the key is absent, which is correct for all-unknown.
        """
        from vehicle_values import build_latest_telemetry
        ts = 2_000_000_000
        live = {
            'liveSignals': [
                {'name': 'allDoorsLocked', 'value': '1', 'dataType': 'boolean',
                 'timestamp': 1_000_000_000},          # ← stale composite
                {'name': 'doorLFLocked', 'value': 'null', 'dataType': 'boolean',
                 'timestamp': ts},
                {'name': 'doorRFLocked', 'value': 'null', 'dataType': 'boolean',
                 'timestamp': ts},
                {'name': 'doorLRLocked', 'value': 'null', 'dataType': 'boolean',
                 'timestamp': ts},
                {'name': 'doorRRLocked', 'value': 'null', 'dataType': 'boolean',
                 'timestamp': ts},
            ],
            'metaLastSeenAt': str(ts),
            'telemetrySource': 'fleetwise',
        }
        lt = build_latest_telemetry(live)
        # R11 mutant: all unknown → 0.0 (page shows Unlocked) ← wrong
        # Correct: no known door → pop key → page shows '—'
        self.assertIsNone(lt.get('allDoorsLocked'),
                          f"S2/R11: all four unknown doors must remove allDoorsLocked; "
                          f"R11 would write 0.0; got {lt.get('allDoorsLocked')!r}")

    # ── (f) S3/R6: tie with a known-unlocked door keeps original composite ─
    def test_tie_with_unlocked_door_keeps_original_composite(self):
        """S3/R6 catch: on a tie (equal timestamps), a known-unlocked door must NOT override the composite.

        R6 mutant: known-unlocked door wins on tie → derivation writes 0.0.
        Correct behaviour: tie → no derivation → original '1' (locked) is kept.
        Original allDoorsLocked='1', RR='0.0' (unlocked), all same timestamp.
        """
        from vehicle_values import build_latest_telemetry
        same_ts = 1_700_000_000
        live = {
            'liveSignals': [
                {'name': 'allDoorsLocked', 'value': '1', 'dataType': 'boolean',
                 'timestamp': same_ts},               # ← original: locked
                {'name': 'doorLFLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': same_ts},
                {'name': 'doorRFLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': same_ts},
                {'name': 'doorLRLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': same_ts},
                {'name': 'doorRRLocked', 'value': '0.0', 'dataType': 'boolean',
                 'timestamp': same_ts},               # ← unlocked, but tied
            ],
            'metaLastSeenAt': str(same_ts),
            'telemetrySource': 'fleetwise',
        }
        lt = build_latest_telemetry(live)
        raw = lt.get('allDoorsLocked')
        # Correct (tie → no derivation): stays '1' (original boolean-dtype string)
        # R6 mutant (unlocked wins on tie): derivation runs → 0.0 → fails this test ✓
        self.assertIsNotNone(raw,
                             "S3/R6: tie must keep original '1' (not remove the key)")
        self.assertNotAlmostEqual(float(str(raw)), 0.0, places=1,
                                  msg=f"S3/R6: tie must keep original '1', not 0.0 from unlocked door; "
                                      f"got {raw!r}")


# ===========================================================================
# W3: NaN/Inf in door-lock value → no false derivation
# ===========================================================================

class TestF25AllDoorsLockedUnknownValue(unittest.TestCase):
    """W3: a door-lock value that parses to a non-finite float ('nan', 'inf')
    must block allDoorsLocked derivation. With the W1 fix the stale composite is
    also removed (key popped) when the unknown door is newer.

    The old _coerce_bool_num returned True for 'nan' (via bool(float('nan')) = True in
    Python, because NaN is truthy). This gave allDoorsLocked=1.0 (Locked) even though
    one door reported an unknown state. The frontend's coerceBool returns undefined for
    NaN, correctly showing '—'; the backend must match.

    Mutant result table:
      old code (returns True for 'nan')  → CAUGHT (test_nan_door_blocks_derivation)
      N4 unknown-door guard removed      → CAUGHT (test_nan_door_blocks_derivation:
                                                    N4 gives 0.0 ≠ None → fails assertIsNone)
      N5 guard all→any                   → CAUGHT (same: N5 also gives 0.0)
    """

    def test_nan_door_blocks_derivation(self):
        """A NaN door-lock value ('nan' boolean string) removes the stale composite.

        The stale allDoorsLocked='1' (Locked) must be removed (key popped) when RR
        reports 'nan', because we cannot assert all-locked with one unknown door.
        N4 (guard removed): all([True,True,True,None])=False → 0.0 ≠ None → CAUGHT.
        N5 (any for all): any([None is not None])=True? no — re-check: any(b is not None
            for b in [T,T,T,None]) = True → derivation runs → 0.0 ≠ None → CAUGHT.
        """
        from vehicle_values import build_latest_telemetry
        ts_fresh = 2_000_000_000
        ts_stale = 1_000_000_000
        live = {
            'liveSignals': [
                {'name': 'allDoorsLocked', 'value': '1', 'dataType': 'boolean',
                 'timestamp': ts_stale},                          # ← stale Locked
                {'name': 'doorLFLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': ts_fresh},
                {'name': 'doorRFLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': ts_fresh},
                {'name': 'doorLRLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': ts_fresh},
                {'name': 'doorRRLocked', 'value': 'nan', 'dataType': 'boolean',
                 'timestamp': ts_fresh},                          # ← RR unknown
            ],
            'metaLastSeenAt': str(ts_fresh),
            'telemetrySource': 'fleetwise',
        }
        lt = build_latest_telemetry(live)
        # W1 fix: stale composite popped when newer doors include an unknown door
        # (no known-False door → can't assert locked; can't assert unlocked either)
        # Old code (before W1 fix): stale '1' remained → page showed All doors Locked ← WRONG
        self.assertIsNone(lt.get('allDoorsLocked'),
                          f"W3/W1: NaN door must remove stale composite; got {lt.get('allDoorsLocked')!r}")

    def test_inf_door_blocks_derivation(self):
        """An Inf door-lock value ('inf' boolean string) removes the stale composite."""
        from vehicle_values import build_latest_telemetry
        ts_fresh = 2_000_000_000
        ts_stale = 1_000_000_000
        live = {
            'liveSignals': [
                {'name': 'allDoorsLocked', 'value': '1', 'dataType': 'boolean',
                 'timestamp': ts_stale},
                {'name': 'doorLFLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': ts_fresh},
                {'name': 'doorRFLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': ts_fresh},
                {'name': 'doorLRLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': ts_fresh},
                {'name': 'doorRRLocked', 'value': 'inf', 'dataType': 'boolean',
                 'timestamp': ts_fresh},
            ],
            'metaLastSeenAt': str(ts_fresh),
            'telemetrySource': 'fleetwise',
        }
        lt = build_latest_telemetry(live)
        self.assertIsNone(lt.get('allDoorsLocked'),
                          f"W3/W1: Inf door must remove stale composite; got {lt.get('allDoorsLocked')!r}")


# ===========================================================================
# W1 staleness: timestamp-first rule — three W1 table rows
# ===========================================================================

class TestF25AllDoorsLockedStaleness(unittest.TestCase):
    """W1: when newer doors include an unknown signal, the stale composite must be
    removed or corrected — it must NOT survive unchanged.

    Review cycle-2 W1 shows three rows that were wrong on the real FleetWise fixture
    (stale allDoorsLocked='1', doors newer with one unknown door):

      Row 1: RR 'nan'        → key absent (not 1.0 from stale composite)
      Row 2: RR 'null'/''    → key absent
      Row 3: RF '0.0' (known-unlocked), RR 'null' (unknown) → 0.0 (known-unlocked wins)

    Mutant result table:
      N4 unknown-door guard removed  → CAUGHT (rows 1-2: N4 gives 0.0 ≠ None)
      N5 guard all→any               → CAUGHT (rows 1-2: N5 gives 0.0 ≠ None)
      N1 isfinite removed (str path) → CAUGHT (row 1: 'nan' returns True → all known →
                                               1.0 ≠ None; and row 3 if RR'null'→False
                                               might give different result)
      N3 null→False                  → CAUGHT (row 2: 'null' gives False → 0.0 ≠ None;
                                               row 3 gives 0.0 which matches, but row 2 catches)
    """

    # helper
    @staticmethod
    def _live(rr_val: str, rf_val: str = '1.0') -> dict:
        """Build a live_state with stale allDoorsLocked='1' and newer doors."""
        stale_ts = 1_793_228_255_124   # matches FWE fixture allDoorsLocked ts
        fresh_ts = 1_793_316_145_190   # matches FWE fixture door lock ts
        return {
            'liveSignals': [
                {'name': 'allDoorsLocked', 'value': '1', 'dataType': 'boolean',
                 'timestamp': stale_ts},
                {'name': 'doorLFLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': fresh_ts},
                {'name': 'doorRFLocked', 'value': rf_val, 'dataType': 'boolean',
                 'timestamp': fresh_ts},
                {'name': 'doorLRLocked', 'value': '1.0', 'dataType': 'boolean',
                 'timestamp': fresh_ts},
                {'name': 'doorRRLocked', 'value': rr_val, 'dataType': 'boolean',
                 'timestamp': fresh_ts},
            ],
            'metaLastSeenAt': str(fresh_ts),
            'telemetrySource': 'fleetwise',
        }

    def test_newer_nan_door_removes_stale_locked_composite(self):
        """Row 1: RR='nan' (unknown), stale allDoorsLocked='1' → key absent.

        W1 regression: old code left the stale '1' in place; page showed All Locked
        while RR showed "—". Fixed by running timestamp check before unknown-door guard.
        """
        from vehicle_values import build_latest_telemetry
        lt = build_latest_telemetry(self._live('nan'))
        self.assertIsNone(lt.get('allDoorsLocked'),
                          f"Row 1: RR='nan', stale '1' must be removed; got {lt.get('allDoorsLocked')!r}")

    def test_newer_null_door_removes_stale_locked_composite(self):
        """Row 2: RR='null' (gateway null), stale allDoorsLocked='1' → key absent."""
        from vehicle_values import build_latest_telemetry
        lt = build_latest_telemetry(self._live('null'))
        self.assertIsNone(lt.get('allDoorsLocked'),
                          f"Row 2: RR='null', stale '1' must be removed; got {lt.get('allDoorsLocked')!r}")

    def test_newer_empty_door_removes_stale_locked_composite(self):
        """Row 2 (variant): RR='' (empty), stale allDoorsLocked='1' → key absent."""
        from vehicle_values import build_latest_telemetry
        lt = build_latest_telemetry(self._live(''))
        self.assertIsNone(lt.get('allDoorsLocked'),
                          f"Row 2: RR='', stale '1' must be removed; got {lt.get('allDoorsLocked')!r}")

    def test_known_unlocked_plus_unknown_writes_unlocked(self):
        """Row 3: RF='0.0' (known-unlocked) AND RR='null' (unknown) → 0.0.

        At least one known door is unlocked, so the composite must be 0.0 even
        though RR is unknown. The 'any known-False' branch handles this.
        """
        from vehicle_values import build_latest_telemetry
        lt = build_latest_telemetry(self._live('null', rf_val='0.0'))
        val = lt.get('allDoorsLocked')
        self.assertIsNotNone(val, f"Row 3: known-unlocked RF should write 0.0, not absent; got {val!r}")
        self.assertAlmostEqual(float(str(val)), 0.0, places=1,
                               msg=f"Row 3: RF='0.0' (unlocked), RR='null' → must be 0.0; got {val!r}")


# ===========================================================================
# W4: Odometer tie-break, latestTelemetry tie, and timestamp-stamp tests
# ===========================================================================

class TestF25OdometerTieBreak(unittest.TestCase):
    """W4: odometer tie-break (T2) — earlier name in _ODOMETER_SIGNAL_NAMES wins.

    Mutant result table:
      T2 tie-break flipped (later name wins) → CAUGHT (test_odometer_tie_earlier_name_wins)
    """

    def test_odometer_tie_earlier_name_wins(self):
        """T2 catch: when odometer and odo share a timestamp, 'odometer'
        (earlier in the list) wins."""
        from vehicle_values import _live_odometer_ts
        same_ts = 1_700_000_000
        live = {
            'liveSignals': [
                {'name': 'odometer', 'value': str(100.0 * _M_PER_MI), 'dataType': 'float',
                 'timestamp': same_ts},
                {'name': 'odo', 'value': str(200.0 * _M_PER_MI), 'dataType': 'FLOAT64',
                 'timestamp': same_ts},
            ],
            'metaLastSeenAt': str(same_ts),
        }
        val, ts = _live_odometer_ts(live, None, same_ts)
        # 'odometer' is first in _ODOMETER_SIGNAL_NAMES; equal ts → it wins.
        # T2 mutant flips i < best_order to i > best_order → 200.0 wins → test fails ✓
        self.assertAlmostEqual(val, 100.0, places=1,
                               msg=f"T2: tie should keep 'odometer' (first in list), got {val}")
        self.assertEqual(ts, same_ts)


class TestF25LatestTelemetryTie(unittest.TestCase):
    """W4: on a tie the emitted name fills the API key (T3 catch, type-based).

    Mutant result table:
      T3 strict-greater flipped (API key kept on tie) → CAUGHT (test_tie_emitted_value_fills_api_key)
    """

    def test_tie_emitted_value_fills_api_key(self):
        """On equal timestamps trunk_locked takes the emitted trunk_lock value
        (1 → 1.0), not its own (0). U7 makes both a float, so the check is on the value."""
        from vehicle_values import build_latest_telemetry
        same_ts = 1_793_369_260_705
        live = {
            'liveSignals': [
                {'name': 'trunk_locked', 'value': 0, 'dataType': 'boolean',
                 'timestamp': same_ts},
                {'name': 'trunk_lock', 'value': 1, 'dataType': 'FLOAT64',
                 'timestamp': same_ts},
            ],
            'metaLastSeenAt': str(same_ts),
            'telemetrySource': 'simulator',
        }
        lt = build_latest_telemetry(live)
        trunk = lt.get('trunk_locked')
        self.assertIsInstance(trunk, float, f"got type {type(trunk).__name__!r} = {trunk!r}")
        self.assertEqual(trunk, 1.0, "tie must take the emitted value")


class TestF25TimestampStamp(unittest.TestCase):
    """W4: build_latest_telemetry stamps 'timestamp' from metaLastSeenAt (S1) or
    the newest signal (S2).

    Mutant result table:
      S1 stamp ignores metaLastSeenAt       → CAUGHT (test_stamp_uses_meta_when_present)
      S2 fallback uses oldest signal        → CAUGHT (test_stamp_uses_newest_signal_no_meta)
    """

    def test_stamp_uses_meta_when_present(self):
        """S1 catch: when metaLastSeenAt is set, timestamp == meta ts (not per-signal ts)."""
        from vehicle_values import build_latest_telemetry
        meta_ts = 9_000_000_000
        sig_ts = 100_000
        live = {
            'liveSignals': [
                {'name': 'tire_pressure_fl', 'value': '32.0', 'dataType': 'float',
                 'timestamp': sig_ts},
            ],
            'metaLastSeenAt': str(meta_ts),
            'telemetrySource': 'simulator',
        }
        lt = build_latest_telemetry(live)
        # S1 mutant ignores metaLastSeenAt → timestamp = 100_000 ≠ 9_000_000_000 → fails ✓
        self.assertEqual(lt.get('timestamp'), meta_ts,
                         f"S1: timestamp must be metaLastSeenAt={meta_ts}, got {lt.get('timestamp')!r}")

    def test_stamp_uses_newest_signal_no_meta(self):
        """S2 catch: without metaLastSeenAt, timestamp = max per-signal ts (not min)."""
        from vehicle_values import build_latest_telemetry
        live = {
            'liveSignals': [
                {'name': 'tire_pressure_fl', 'value': '32.0', 'dataType': 'float',
                 'timestamp': 100},
                {'name': 'tire_pressure_fr', 'value': '32.0', 'dataType': 'float',
                 'timestamp': 999},   # ← newest
            ],
            # No metaLastSeenAt
            'telemetrySource': 'simulator',
        }
        lt = build_latest_telemetry(live)
        # S2 mutant uses min(sig_ts) = 100 → fails ✓
        self.assertEqual(lt.get('timestamp'), 999,
                         f"S2: timestamp without meta must be max signal ts=999, got {lt.get('timestamp')!r}")

    def test_stamp_meta_preferred_over_signal_ts(self):
        """S1/S2 boundary: meta present and older than the newest signal — meta still wins.

        This verifies the W1/1b rule: metaLastSeenAt is the per-message time, which
        records when the message was written (may be slightly older than the newest
        signal timestamp in it).
        """
        from vehicle_values import build_latest_telemetry
        meta_ts = 500
        live = {
            'liveSignals': [
                {'name': 'tire_pressure_fl', 'value': '32.0', 'dataType': 'float',
                 'timestamp': 999},   # newer than meta
            ],
            'metaLastSeenAt': str(meta_ts),
        }
        lt = build_latest_telemetry(live)
        # meta is present → use it, even though a signal ts is newer
        self.assertEqual(lt.get('timestamp'), meta_ts,
                         f"meta present must win over signal ts; got {lt.get('timestamp')!r}")


# ===========================================================================
# W2 (new): whole-output dict pin for both real fixtures
# ===========================================================================

class TestBuildLatestTelemetryFixturePin(unittest.TestCase):
    """W2: full latestTelemetry output for both real fixtures pinned to checked-in JSON.

    VSS 6.1 (3D.2c): the pins were regenerated from the captures renamed at load
    time, each renamed signal taking the kept catalog row's dataType and signalId
    (review g3d2c W3), as production liveSignals do. Only retired keys left and
    emitted keys arrived. Against the pre-rename pins (1277ba1e8) the API keys:
    soc unchanged on both; trunk_locked is filled from trunk_lock (ID 150, data_type
    boolean, '1.0' on FWE, '1' on MQTT) and returned as the number 1.0 on both (U7,
    user 2026-12-11; was MQTT '1' and FWE 1.0 before 3D.2c). trunk_lock stays a string.

    Comparing the entire dict catches any key being dropped or overwritten
    that per-key spot-checks miss.

    Mutant result table:
      N7c  trunk_lock popped                           → CAUGHT (both)
      N7d  ev_soc popped                               → CAUGHT (both)
      N13  chargeDoorOpen dropped                      → CAUGHT (both)
      N14  lat / lng dropped                           → CAUGHT (both)
      N15  remoteStartActive dropped                   → CAUGHT (both)
      N16  integer signals (seat_heat_driver) dropped  → CAUGHT (both)
      N17  integer signals not converted (str '0' instead of float 0.0)
                                                       → CAUGHT (both)
      W3   _rename_capture keeps the capture's dataType → CAUGHT (both: trunk_lock/trunk_locked)
    """

    @classmethod
    def setUpClass(cls):
        import json, os
        _TESTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tests')
        with open(os.path.join(_TESTS_DIR,
                               'expected_latest_telemetry_fwe_MRDAZ01S0RC01ACSX.json')) as _fh:
            cls._fwe_expected = json.load(_fh)
        with open(os.path.join(_TESTS_DIR,
                               'expected_latest_telemetry_mqtt_MRDAZ01S0RC0170H0.json')) as _fh:
            cls._mqtt_expected = json.load(_fh)
        # latestTelemetry passes the 243 sample through, so it is metres after VSS 6.1
        # (the pins were captured in miles; _rename_capture converts the input the same way).
        for exp in (cls._fwe_expected, cls._mqtt_expected):
            if isinstance(exp.get('odometer'), float):
                exp['odometer'] = exp['odometer'] * _M_PER_MI

    def _assert_dicts_match(self, actual, expected, label):
        """Compare two dicts key-by-key; use float tolerance for numeric values."""
        import math
        missing_keys = set(expected) - set(actual)
        extra_keys = set(actual) - set(expected)
        self.assertFalse(
            missing_keys,
            f"{label}: keys present in expected but absent in actual: {sorted(missing_keys)}"
        )
        self.assertFalse(
            extra_keys,
            f"{label}: unexpected extra keys in actual: {sorted(extra_keys)}"
        )
        for k in expected:
            exp_v = expected[k]
            act_v = actual[k]
            if isinstance(exp_v, float) and isinstance(act_v, float):
                self.assertAlmostEqual(
                    act_v, exp_v, places=6,
                    msg=f"{label}: key '{k}': expected {exp_v!r}, got {act_v!r}"
                )
            else:
                self.assertEqual(
                    act_v, exp_v,
                    f"{label}: key '{k}': expected {exp_v!r} "
                    f"(type {type(exp_v).__name__}), got {act_v!r} "
                    f"(type {type(act_v).__name__})"
                )

    def test_fwe_full_output_matches_pin(self):
        """FWE fixture: build_latest_telemetry output matches 96-key expected JSON pin."""
        from vehicle_values import build_latest_telemetry
        actual = build_latest_telemetry(_make_live_state(_FWE_FIXTURE))
        self.assertIsNotNone(actual, "FWE: build_latest_telemetry must not return None")
        self._assert_dicts_match(actual, self._fwe_expected, 'FWE')

    def test_mqtt_full_output_matches_pin(self):
        """MQTT fixture: build_latest_telemetry output matches 78-key expected JSON pin."""
        from vehicle_values import build_latest_telemetry
        actual = build_latest_telemetry(_make_live_state(_MQTT_FIXTURE))
        self.assertIsNotNone(actual, "MQTT: build_latest_telemetry must not return None")
        self._assert_dicts_match(actual, self._mqtt_expected, 'MQTT')


class TestVss61OdometerMetres(unittest.TestCase):
    """VSS 6.1 (3D.4 U6, D11): a live 243 sample is metres; values.odometer stays miles.

    Before the switch a car at 25100 mi sent 25100 and values.odometer read 25100.
    After it the car sends 25100 mi in metres, and values.odometer must still read 25100,
    from a live sample (liveSignals) and from the telemetry DynamoDB row alike.

    Mutants: ``live_odometer_miles`` returns its input unchanged → caught (both value
    tests); the factor drifts from conversions-6.1.json → caught (factor test).
    """

    _ODO_MI = 25100.0

    def test_factor_is_conversions_243(self):
        import json
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(here, '..', '..', '..', '..', '..', 'deployment', 'config', 'vss',
                            'conversions-6.1.json')
        with open(path) as fh:
            row = json.load(fh)['243']
        self.assertEqual((row['from_unit'], row['to_unit']), ('miles', 'm'), row)
        self.assertEqual(row['offset'], 0.0)
        self.assertEqual(_M_PER_MI, row['factor'])

    def test_live_sample_in_metres_reads_same_miles(self):
        live = {
            'liveSignals': [{'name': 'odometer', 'value': str(self._ODO_MI * _M_PER_MI),
                             'dataType': 'double', 'timestamp': _LIVE_TS_NEWER}],
            'metaLastSeenAt': str(_LIVE_TS_NEWER),
        }
        result = build_values(_SNAPSHOT_ITEM, 'ok', live, None, _VEHICLE_ROW, _NOW_MS)
        self.assertAlmostEqual(result['values']['odometer']['value'], self._ODO_MI, places=6)
        self.assertAlmostEqual(result['odometer'], self._ODO_MI, places=6)

    def test_telemetry_row_in_metres_reads_same_miles(self):
        tel = _telemetry(odometer=self._ODO_MI * _M_PER_MI, ts_ms=_LIVE_TS_NEWER)
        result = build_values(_SNAPSHOT_ITEM, 'ok', {}, tel, _VEHICLE_ROW, _NOW_MS)
        self.assertAlmostEqual(result['values']['odometer']['value'], self._ODO_MI, places=6)

    def test_flat_live_state_already_miles_not_converted_twice(self):
        # index.py _build_live_vehicle_state converts before it copies odometer here.
        live = {'odometer': self._ODO_MI, 'metaLastSeenAt': str(_LIVE_TS_NEWER)}
        result = build_values(_SNAPSHOT_ITEM, 'ok', live, None, _VEHICLE_ROW, _NOW_MS)
        self.assertAlmostEqual(result['values']['odometer']['value'], self._ODO_MI, places=6)

    def test_vehicle_row_odometer_unchanged(self):
        # No snapshot item, no live value: the row (miles) passes through.
        result = build_values(None, 'none', {}, None, {**_VEHICLE_ROW, 'odometer': self._ODO_MI},
                              _NOW_MS)
        self.assertAlmostEqual(result['odometer'], self._ODO_MI, places=6)
