# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Critical events stage 2 (fix group B2): frame 460 WheelVibration carries 1401, the input of tire_blowout's and
wheel_vibration_severe's car forms.

WV1  cantools decodes WheelVibration as one unsigned 16-bit signal, 0.01 g per bit, range 0-20 g: 0x0064 -> 1.0 g,
     0x07D0 -> 20.0 g (mutant: frame 460 removed from the DBC -> fails).
WV2  Frame 460 is 2 bytes, cycles every 100 ms, its one signal maps to Vehicle.CMS.Chassis.WheelVibration; no other
     DBC message shares ID 460, and frame 459 CrashStatus is untouched.
WV3  The CAN encoder maps the simulator's ``wheel_vibration`` field (the catalog json_field of 1401) to frame 460
     (mutant: the encoder mapping removed -> fails).
"""
from __future__ import annotations

import os
import sys
import unittest

import cantools

_SIM = os.path.dirname(os.path.dirname(__file__))
_DBC = os.path.join(_SIM, "can", "cms-fleet.dbc")
if _SIM not in sys.path:
    sys.path.insert(0, _SIM)


class TestDbcWheelVibration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = cantools.database.load_file(_DBC)
        cls.msg = cls.db.get_message_by_frame_id(460)

    def test_wv1_decodes_g_at_0_01(self):
        sig = self.msg.get_signal_by_name("WheelVibration")
        self.assertEqual((sig.start, sig.length, sig.is_signed, sig.scale, sig.offset), (0, 16, False, 0.01, 0))
        self.assertEqual((sig.minimum, sig.maximum, sig.unit), (0, 20, "g"))
        self.assertAlmostEqual(self.msg.decode(b"\x64\x00")["WheelVibration"], 1.0)
        self.assertAlmostEqual(self.msg.decode(b"\xd0\x07")["WheelVibration"], 20.0)
        self.assertEqual(self.msg.encode({"WheelVibration": 1.0}), b"\x64\x00")

    def test_wv2_frame_460_layout(self):
        self.assertEqual((self.msg.name, self.msg.length, self.msg.cycle_time), ("WheelVibration", 2, 100))
        self.assertEqual([s.name for s in self.msg.signals], ["WheelVibration"])
        self.assertEqual([m.name for m in self.db.messages if m.frame_id == 460], ["WheelVibration"])
        sig = self.msg.signals[0]
        self.assertEqual(sig.dbc.attributes["SignalLongName"].value, "Vehicle.CMS.Chassis.WheelVibration")
        self.assertEqual([s.name for s in self.db.get_message_by_frame_id(459).signals], ["CrashDetected"])

    def test_wv3_encoder_maps_wheel_vibration_to_frame_460(self):
        from can_encoder import CANEncoder  # noqa: PLC0415

        enc = CANEncoder(_DBC)
        frames = {f.arbitration_id: f for f in enc.encode({"wheel_vibration": 2.5})}
        self.assertIn(460, frames)
        self.assertAlmostEqual(enc.db.decode_message(460, frames[460].data)["WheelVibration"], 2.5)


if __name__ == "__main__":
    unittest.main()
