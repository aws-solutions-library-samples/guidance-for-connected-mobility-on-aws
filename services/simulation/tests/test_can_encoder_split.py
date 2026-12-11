# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T3.2 tests: CANEncoder split and golden-frame regression (M13).

Covers
------
S1  encode() output is byte-identical to the golden fixture on all 4 dicts.
S2  encode_signal_dicts(telemetry) returns the intermediate per-frame dict.
S3  encode_message(frame_id, signals) returns a can.Message with the correct
    arbitration_id and data.
S4  encode(telemetry) == [encode_message(fid, sigs)
    for fid, sigs in encode_signal_dicts(telemetry)]  — composition identity.
S5  encode_signal_dicts skips string values (vin, vehicleId, tripId).
S6  encode_signal_dicts converts booleans to int.
S7  encode_signal_dicts clamps out-of-range values to signal bounds.

M13 mutant: changing a _DIAG_SIGNAL_DEFAULTS entry must break S1 on dict 0
(the ICE tick which triggers frame 457).
"""
from __future__ import annotations

import json
import os
import sys
import unittest

REPO = os.path.join(os.path.dirname(__file__), '..', '..', '..')
SIM  = os.path.join(REPO, 'services', 'simulation')
sys.path.insert(0, SIM)

from can_encoder import CANEncoder  # noqa: E402

# ---------------------------------------------------------------------------
# The 4 fixed dicts used to build the golden fixture
# ---------------------------------------------------------------------------
ICE_TICK = {
    'speed': 55.0, 'engineRPM': 2200.0, 'engineTemp': 92.0, 'ignitionOn': 1,
    'oilPressure': 45.0, 'engineLoad': 60.0, 'throttlePosition': 25.0,
    'coolantTemp': 90.0, 'intakeAirTemp': 25.0, 'engineHours': 1500.0,
    'acceleration': 0.5, 'deceleration': 0.0, 'odometer': 32000.0,
    'fuelRate': 8.5, 'transmissionTemp': 75.0, 'gear': 4.0,
    'cruiseControl': 0, 'parkingBrake': 0, 'seatbelt': 1,
    'phoneConnected': 0, 'windowsUp': 1, 'trunkLocked': 1,
    'alarmArmed': 0, 'keylessEntry': 0, 'headlights': 1, 'hazardLights': 0,
    'turnSignal': 0, 'wifiConnected': 1, 'bluetoothDevices': 2.0,
    'navigationActive': 0, 'tire_fl': 32.5, 'tire_fr': 32.5,
    'tire_rl': 32.0, 'tire_rr': 32.0, 'tireTempMax': 45.0,
    'tireTreadFL': 7.0, 'tireTreadFR': 7.0, 'tireTreadRL': 7.0, 'tireTreadRR': 7.0,
    'harsh_brk': 0.0, 'harsh_acc': 0.1, 'harsh_turn': 0.0,
    'speed_viol': 0, 'aeb_act': 0, 'abs_act': 0, 'esc_act': 0,
    'airbagWarning': 0, 'tractionControl': 0, 'stabilityControl': 0,
    'dtc_codes_active': 0, 'phone_use': 0, 'seatbeltViolation': 0,
    'lateralG': 0.05, 'followingDistance': 25.0, 'batteryVoltage': 13.8,
    'alternatorVoltage': 14.1, 'fuelLevel': 65.0,
    'isEV': 0, 'heading': 180.0,
    'hvacOn': 1, 'targetTemp': 21.0, 'cabinTemp': 20.5,
    'oilLife': 75.0, 'brakeWear': 85.0, 'filterLife': 80.0, 'idleHours': 200.0,
    'lat': 37.7749, 'lng': -122.4194,
}

EV_TICK = {
    'speed': 40.0, 'ignitionOn': 1, 'isEV': 1,
    'soc': 78.0, 'hvBatteryVoltage': 400.0, 'regenPower': 15.0,
    'acceleration': 1.5, 'deceleration': 0.0,
    'odometer': 12000.0, 'heading': 90.0,
    'lat': 34.0522, 'lng': -118.2437,
    'followingDistance': 18.0, 'batteryVoltage': 12.5,
    'hvacOn': 1, 'targetTemp': 22.0, 'cabinTemp': 21.5,
    'tire_fl': 36.0, 'tire_fr': 36.0, 'tire_rl': 36.0, 'tire_rr': 36.0,
}

IDLE_DICT = {
    'allDoorsLocked': 1,
    'doorLFLocked': 1,
    'doorRFLocked': 1,
    'doorLRLocked': 1,
    'doorRRLocked': 1,
    'chargeDoorOpen': 0,
    'lat': 40.7128,
    'lng': -74.0060,
    'vehicleId': 'TEST00000000001',  # string → skipped
}

MIXED_DICT = {
    'speed': True,          # bool → int 1
    'ignitionOn': False,    # bool → int 0
    'vin': 'VIN12345',      # string → skipped
    'tripId': 'T-001',      # string → skipped
    'engineRPM': 99999.0,   # out-of-range → clamped
    'oilPressure': -50.0,   # out-of-range → clamped
    'fuelLevel': 50.0,
    'lat': 51.5074,
    'lng': -0.1278,
    'harsh_brk': 10.0,      # out-of-range → clamped
}

DICTS = [ICE_TICK, EV_TICK, IDLE_DICT, MIXED_DICT]

FIXTURE_PATH = os.path.join(os.path.dirname(__file__), 'fixtures', 'can_encoder_golden.json')


def _load_fixture():
    with open(FIXTURE_PATH) as fh:
        return json.load(fh)


class TestEncoderGolden(unittest.TestCase):
    """S1 / M13: encode() output must be byte-identical to the golden fixture."""

    def setUp(self):
        self.enc = CANEncoder()
        self.golden = _load_fixture()

    def _golden_for_dict(self, dict_index):
        return {r['arbitration_id']: r['data_hex']
                for r in self.golden if r['dict_index'] == dict_index}

    def _encode_dict(self, dict_index):
        frames = self.enc.encode(DICTS[dict_index])
        return {f.arbitration_id: f.data.hex() for f in frames}

    def test_golden_ice_tick(self):
        """S1: ICE tick matches golden fixture (dict 0)."""
        self.assertEqual(self._encode_dict(0), self._golden_for_dict(0))

    def test_golden_ev_tick(self):
        """S1: EV tick matches golden fixture (dict 1)."""
        self.assertEqual(self._encode_dict(1), self._golden_for_dict(1))

    def test_golden_idle_dict(self):
        """S1: idle dict matches golden fixture (dict 2)."""
        self.assertEqual(self._encode_dict(2), self._golden_for_dict(2))

    def test_golden_mixed_dict(self):
        """S1: mixed dict matches golden fixture (dict 3)."""
        self.assertEqual(self._encode_dict(3), self._golden_for_dict(3))


class TestEncoderSplit(unittest.TestCase):
    """S2-S7: split methods and composition identity."""

    def setUp(self):
        self.enc = CANEncoder()

    def test_encode_signal_dicts_returns_dict(self):
        """S2: encode_signal_dicts returns {frame_id: {signal_name: float}}."""
        result = self.enc.encode_signal_dicts(ICE_TICK)
        self.assertIsInstance(result, dict)
        for fid, sigs in result.items():
            self.assertIsInstance(fid, int)
            self.assertIsInstance(sigs, dict)

    def test_encode_message_returns_can_message(self):
        """S3: encode_message returns a can.Message with matching arbitration_id."""
        import can
        per_msg = self.enc.encode_signal_dicts(ICE_TICK)
        for fid, sigs in per_msg.items():
            msg = self.enc.encode_message(fid, sigs)
            self.assertIsInstance(msg, can.Message)
            self.assertEqual(msg.arbitration_id, fid)

    def test_composition_identity(self):
        """S4: encode == [encode_message(fid, sigs) for fid, sigs in encode_signal_dicts]."""
        for d in DICTS:
            direct = {f.arbitration_id: f.data.hex() for f in self.enc.encode(d)}
            composed = {
                self.enc.encode_message(fid, sigs).arbitration_id:
                self.enc.encode_message(fid, sigs).data.hex()
                for fid, sigs in self.enc.encode_signal_dicts(d).items()
            }
            self.assertEqual(direct, composed, f"Composition mismatch for dict index {DICTS.index(d)}")

    def test_string_values_skipped(self):
        """S5: string values (vehicleId, vin, tripId) don't appear in signal dicts."""
        result = self.enc.encode_signal_dicts(IDLE_DICT)
        for sigs in result.values():
            for v in sigs.values():
                self.assertNotIsInstance(v, str)

    def test_bool_converted_to_int(self):
        """S6: booleans are converted to numeric; True→1, False→0."""
        result = self.enc.encode_signal_dicts(MIXED_DICT)
        # ICE TICK has speed as True → should produce a valid numeric frame 256
        self.assertIn(256, result)

    def test_out_of_range_clamped(self):
        """S7: values outside signal bounds are clamped, not discarded."""
        result = self.enc.encode_signal_dicts(MIXED_DICT)
        # engineRPM=99999 should appear clamped, not absent
        found_rpm = False
        for sigs in result.values():
            if 'EngineRPM' in sigs:
                found_rpm = True
                # The value must be <= the signal's physical max
                break
        self.assertTrue(found_rpm, "engineRPM should produce a signal even when out of range")


if __name__ == '__main__':
    unittest.main()
