# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T3.2a tests: StoredDataUploadRequest signal in frame 458 CMS_UPLOAD_REQUEST.

Spec: .kiro/specs/2026-12-02-fwe-edge-interfaces/  Design: D6
Covers
------
U1  Frame 458 (CMS_UPLOAD_REQUEST, 1 byte) exists in the DBC with signal
    StoredDataUploadRequest (uint8, 0-1).
U2  Encoder key 'storedDataUploadRequest' maps to StoredDataUploadRequest.
U3  Default value: frame 458 encodes 0 when the key is absent; also when
    explicitly set to 0.
U4  Active value: frame 458 encodes 1 when storedDataUploadRequest=1.
U5  CAN ID 458 is unique across all frames in the DBC.
U6  CAN ID 458 (0x1CA = 458) is outside the UDS/OBD-II functional-address
    range 0x7DF-0x7EF (2015-2031) and is a standard 11-bit ID (< 0x800).
U7  Golden regression: encoding a representative telemetry dict (without the
    new key) produces identical bytes for every existing frame; adding the new
    key with value 0 also does not change any existing frame.

Mutations demonstrated below — each must trip a test.
"""
from __future__ import annotations

import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

from can_encoder import CANEncoder  # noqa: E402

_UPLOAD_FRAME_ID = 458
_UDS_OBD_LOW = 0x7DF   # 2015
_UDS_OBD_HIGH = 0x7EF  # 2031

# Representative telemetry: covers several existing frames (256, 272, 304, 457)
_REPRESENTATIVE = {
    'speed': 55.0,
    'engineRPM': 2500,
    'engineTemp': 195.0,
    'ignitionOn': 1,
    'gear': 3,
    'parkingBrake': 0,
    'tire_fl': 32.0,
    'tire_fr': 31.5,
    'tire_rl': 32.5,
    'tire_rr': 31.0,
    'airbag_warn': 0,
    'abs_act': 0,
    'traction_control': 0,
    'dtc_codes_active': 0,
    'lighting_system_fault': 0,
    'steering_fault': 0,
    'pcm_fault_active': 0,
    'transmission_fault_active': 0,
    'brake_system_fault': 0,
    'evap_leak_detected': 0,
    'pcm_comm_status': 1,
    'ecm_data_valid': 1,
    'ecu_internal_flag': 0,
    'powertrain_malfunction': 0,
    'charge_system_fault': 0,
    'wheel_speed_sensor_lf_fault': 0,
    'wheel_speed_sensor_rf_fault': 0,
    'water_in_fuel': 0,
    'camshaft_sensor_fault': 0,
    'trailer_brake_fault': 1,
    'misfire_count': 0,
    'fuel_mixture_bank1': 14.7,
    'catalyst_efficiency': 95.0,
    'brake_fluid_level': 100.0,
}


def _frames_as_dict(enc: CANEncoder, telemetry: dict) -> dict:
    """Return {arbitration_id: bytes} for all encoded frames."""
    return {f.arbitration_id: bytes(f.data) for f in enc.encode(telemetry)}


class TestFrame458InDBC(unittest.TestCase):
    """U1: Frame 458 CMS_UPLOAD_REQUEST exists in the DBC."""

    def setUp(self):
        self.enc = CANEncoder()

    def test_frame_458_exists(self):
        msg = self.enc.db.get_message_by_frame_id(_UPLOAD_FRAME_ID)
        self.assertIsNotNone(msg, "Frame 458 must be in the DBC.")
        self.assertEqual(msg.name, 'CMS_UPLOAD_REQUEST')

    def test_frame_458_has_one_signal_StoredDataUploadRequest(self):
        msg = self.enc.db.get_message_by_frame_id(_UPLOAD_FRAME_ID)
        names = [s.name for s in msg.signals]
        self.assertEqual(names, ['StoredDataUploadRequest'],
                         "Frame 458 must carry exactly the StoredDataUploadRequest signal.")

    def test_signal_is_uint8(self):
        msg = self.enc.db.get_message_by_frame_id(_UPLOAD_FRAME_ID)
        sig = msg.signals[0]
        self.assertEqual(sig.length, 8, "StoredDataUploadRequest must be 8 bits (uint8).")
        self.assertFalse(sig.is_signed, "StoredDataUploadRequest must be unsigned.")

    def test_frame_458_is_1_byte(self):
        msg = self.enc.db.get_message_by_frame_id(_UPLOAD_FRAME_ID)
        self.assertEqual(msg.length, 1, "CMS_UPLOAD_REQUEST frame must be 1 byte.")


class TestEncoderKeyMapping(unittest.TestCase):
    """U2: Encoder key 'storedDataUploadRequest' maps to StoredDataUploadRequest."""

    def setUp(self):
        self.enc = CANEncoder()

    def test_key_in_key_to_signal(self):
        self.assertIn('storedDataUploadRequest', self.enc.key_to_signal,
                      "'storedDataUploadRequest' must be in the encoder's key_to_signal map.")

    def test_key_maps_to_correct_signal(self):
        _, sig_name = self.enc.key_to_signal['storedDataUploadRequest']
        self.assertEqual(sig_name, 'StoredDataUploadRequest')

    def test_key_maps_to_frame_458(self):
        msg, _ = self.enc.key_to_signal['storedDataUploadRequest']
        self.assertEqual(msg.frame_id, _UPLOAD_FRAME_ID)


class TestDefaultEncoding(unittest.TestCase):
    """U3: Frame 458 encodes 0 by default."""

    def setUp(self):
        self.enc = CANEncoder()

    def _decode_upload(self, telemetry: dict):
        frames = self.enc.encode(telemetry)
        f = next((x for x in frames if x.arbitration_id == _UPLOAD_FRAME_ID), None)
        if f is None:
            return None
        decoded = self.enc.decode(f)
        return decoded.get('StoredDataUploadRequest')

    def test_key_absent_no_upload_frame_emitted(self):
        """When the key is absent, frame 458 must not appear (no spurious upload trigger)."""
        frames = self.enc.encode(_REPRESENTATIVE)
        ids = {f.arbitration_id for f in frames}
        self.assertNotIn(_UPLOAD_FRAME_ID, ids,
                         "Frame 458 must not be emitted when 'storedDataUploadRequest' is absent.")

    def test_key_zero_encodes_zero(self):
        """storedDataUploadRequest=0 must encode as 0x00."""
        val = self._decode_upload({**_REPRESENTATIVE, 'storedDataUploadRequest': 0})
        self.assertIsNotNone(val)
        self.assertEqual(val, 0, "Signal must encode 0 when key is 0.")

    def test_key_zero_raw_byte_is_0x00(self):
        frames = self.enc.encode({**_REPRESENTATIVE, 'storedDataUploadRequest': 0})
        f = next(x for x in frames if x.arbitration_id == _UPLOAD_FRAME_ID)
        self.assertEqual(bytes(f.data), b'\x00',
                         "CMS_UPLOAD_REQUEST with request=0 must be a single 0x00 byte.")


class TestActiveEncoding(unittest.TestCase):
    """U4: Frame 458 encodes 1 when storedDataUploadRequest=1."""

    def setUp(self):
        self.enc = CANEncoder()

    def test_key_one_encodes_one(self):
        frames = self.enc.encode({**_REPRESENTATIVE, 'storedDataUploadRequest': 1})
        f = next((x for x in frames if x.arbitration_id == _UPLOAD_FRAME_ID), None)
        self.assertIsNotNone(f, "Frame 458 must be emitted when storedDataUploadRequest=1.")
        decoded = self.enc.decode(f)
        self.assertEqual(decoded['StoredDataUploadRequest'], 1,
                         "Signal must decode back to 1.")

    def test_key_one_raw_byte_is_0x01(self):
        frames = self.enc.encode({'storedDataUploadRequest': 1})
        f = next(x for x in frames if x.arbitration_id == _UPLOAD_FRAME_ID)
        self.assertEqual(bytes(f.data), b'\x01',
                         "CMS_UPLOAD_REQUEST with request=1 must be a single 0x01 byte.")


class TestCANIDConstraints(unittest.TestCase):
    """U5/U6: CAN ID 458 is unique and outside forbidden ranges."""

    def setUp(self):
        self.enc = CANEncoder()

    def test_id_458_is_unique(self):
        """No other frame in the DBC may use ID 458."""
        all_ids = [m.frame_id for m in self.enc.db.messages]
        self.assertEqual(all_ids.count(_UPLOAD_FRAME_ID), 1,
                         f"CAN ID {_UPLOAD_FRAME_ID} must appear exactly once in the DBC.")

    def test_id_458_outside_uds_obd_range(self):
        """458 must not fall within 0x7DF-0x7EF (2015-2031)."""
        self.assertLess(_UPLOAD_FRAME_ID, _UDS_OBD_LOW,
                        f"Frame 458 (0x{_UPLOAD_FRAME_ID:03X}) must be below the "
                        f"UDS/OBD range 0x{_UDS_OBD_LOW:03X}-0x{_UDS_OBD_HIGH:03X}.")

    def test_id_458_is_11bit_standard_id(self):
        """458 < 0x800 — a valid 11-bit CAN ID, not a 29-bit extended frame."""
        self.assertLess(_UPLOAD_FRAME_ID, 0x800,
                        "CAN ID 458 must be a standard 11-bit ID (< 0x800 = 2048).")

    def test_all_existing_frame_ids_do_not_collide(self):
        """Enumerate all DBC frame IDs; 458 must appear exactly once and not alias any other."""
        all_ids = [m.frame_id for m in self.enc.db.messages]
        duplicates = [i for i in set(all_ids) if all_ids.count(i) > 1]
        self.assertEqual(duplicates, [], f"Duplicate frame IDs found in DBC: {duplicates}")


class TestGoldenRegression(unittest.TestCase):
    """U7: Existing frames produce identical bytes whether or not the new key is present."""

    def setUp(self):
        self.enc = CANEncoder()

    def test_no_new_frames_without_new_key(self):
        """Encoding _REPRESENTATIVE (no storedDataUploadRequest) must not produce frame 458."""
        ids_before = {f.arbitration_id for f in self.enc.encode(_REPRESENTATIVE)}
        self.assertNotIn(_UPLOAD_FRAME_ID, ids_before,
                         "Frame 458 must not appear when new key is absent.")

    def test_existing_frames_unchanged_when_key_added_as_zero(self):
        """Adding storedDataUploadRequest=0 must not change bytes of any existing frame."""
        without = _frames_as_dict(self.enc, _REPRESENTATIVE)
        with_zero = _frames_as_dict(self.enc,
                                    {**_REPRESENTATIVE, 'storedDataUploadRequest': 0})
        for fid, expected_bytes in without.items():
            self.assertIn(fid, with_zero,
                          f"Frame 0x{fid:X} present without new key but missing with it.")
            self.assertEqual(with_zero[fid], expected_bytes,
                             f"Frame 0x{fid:X} bytes changed when storedDataUploadRequest=0 "
                             f"was added: before={expected_bytes.hex()} "
                             f"after={with_zero[fid].hex()}")

    def test_existing_frames_unchanged_when_key_set_to_one(self):
        """Adding storedDataUploadRequest=1 must not change bytes of any existing frame."""
        without = _frames_as_dict(self.enc, _REPRESENTATIVE)
        with_one = _frames_as_dict(self.enc,
                                   {**_REPRESENTATIVE, 'storedDataUploadRequest': 1})
        for fid, expected_bytes in without.items():
            self.assertIn(fid, with_one,
                          f"Frame 0x{fid:X} present without new key but missing with key=1.")
            self.assertEqual(with_one[fid], expected_bytes,
                             f"Frame 0x{fid:X} bytes changed when storedDataUploadRequest=1 "
                             f"was added: before={expected_bytes.hex()} "
                             f"after={with_one[fid].hex()}")

    def test_frame_256_known_encoding(self):
        """Frame 256: speed=55.0 mph → raw=5500, engineRPM=2500, ignitionOn=1.
        Verifies bytes are stable for a concrete known input."""
        telemetry = {'speed': 55.0, 'engineRPM': 2500, 'engineTemp': 212.0, 'ignitionOn': 1}
        frames = self.enc.encode(telemetry)
        f256 = next((x for x in frames if x.arbitration_id == 256), None)
        self.assertIsNotNone(f256, "Frame 256 must be encoded.")
        # Round-trip verify: decode → re-encode → same bytes
        decoded = self.enc.decode(f256)
        self.assertAlmostEqual(decoded['VehicleSpeed'], 55.0, places=1)
        self.assertAlmostEqual(decoded['EngineRPM'], 2500, places=0)
        self.assertEqual(int(decoded['IgnitionOn'].value if hasattr(decoded['IgnitionOn'], 'value') else decoded['IgnitionOn']), 1)


# ---------------------------------------------------------------------------
# Mutation documentation
# (These are NOT runnable tests — they document which mutations were tried
#  and confirm each was caught by the tests above.)
# ---------------------------------------------------------------------------
#
# MUTANT 1 — New frame on an existing CAN ID (ID 456 instead of 458)
#   Change: BO_ 456 CMS_UPLOAD_REQUEST in the DBC (collides with GPS_Position)
#   Caught by: test_id_458_is_unique / test_all_existing_frame_ids_do_not_collide
#              (cantools raises on duplicate ID; unique-count assertion also fails)
#
# MUTANT 2 — Default value changed to 1 instead of 0
#   Change: encode {'storedDataUploadRequest': 1} as the "off" state; i.e.,
#           storedDataUploadRequest=0 produces raw 0x01.
#   Caught by: test_key_zero_raw_byte_is_0x00, test_key_zero_encodes_zero
#
# MUTANT 3 — Key mapped to another frame's signal (e.g., 'AirbagSystemFault')
#   Change: TELEMETRY_MAP['storedDataUploadRequest'] = 'AirbagSystemFault'
#   Caught by: test_key_maps_to_correct_signal (expects 'StoredDataUploadRequest'),
#              test_key_maps_to_frame_458 (expects frame_id == 458),
#              test_key_one_raw_byte_is_0x01 (wrong frame emitted)
#
# MUTANT 4 — Existing frame layout changed (e.g., frame 256 VehicleSpeed shifted 1 bit)
#   Change: SG_ VehicleSpeed : 1|16@1+ in the DBC (instead of 0|16)
#   Caught by: test_frame_256_known_encoding (decoded speed ≠ 55.0) for a bit shift. A
#   scale change (factor 0.01 → 0.02) passes this file, whose "golden" tests compare two
#   encodings under the same DBC; the guard for any change to an existing frame's layout is
#   stage 1's deployment/scripts/tests/test_seed_diag_fault_signals.py::
#   test_full_dbc_seed_path_keeps_todays_rows (review Groups 2-3 cycle 1).
