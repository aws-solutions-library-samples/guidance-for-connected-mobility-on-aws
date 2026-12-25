# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Critical events stage 2 D10 (T6.1): frame 459 CrashStatus carries the crash input 1407.

CS1  cantools decodes CrashStatus 0x01 -> CrashDetected 1 and 0x00 -> 0; the signal is one unsigned bit at bit 0
     (mutant T6.1 M3: signal length 2 bits -> fails).
CS2  Frame 459 is 1 byte, cycles every 100 ms, and its one signal maps to Vehicle.CMS.Safety.CrashDetected. It is a
     new frame: no other DBC message shares its ID, and the airbag warning frame is untouched.
"""
from __future__ import annotations

import os
import unittest

import cantools

_DBC = os.path.join(os.path.dirname(os.path.dirname(__file__)), "can", "cms-fleet.dbc")


class TestDbcCrashStatus(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = cantools.database.load_file(_DBC)
        cls.msg = cls.db.get_message_by_name("CrashStatus")

    def test_cs1_decodes_one_bit(self):
        self.assertEqual(self.msg.decode(b"\x01"), {"CrashDetected": 1})
        self.assertEqual(self.msg.decode(b"\x00"), {"CrashDetected": 0})
        sig = self.msg.get_signal_by_name("CrashDetected")
        self.assertEqual((sig.start, sig.length, sig.is_signed, sig.scale, sig.offset), (0, 1, False, 1, 0))
        self.assertEqual((sig.minimum, sig.maximum), (0, 1))
        self.assertEqual(self.msg.encode({"CrashDetected": 1}), b"\x01")

    def test_cs2_frame_459_layout(self):
        self.assertEqual((self.msg.frame_id, self.msg.length, self.msg.cycle_time), (459, 1, 100))
        self.assertEqual([s.name for s in self.msg.signals], ["CrashDetected"])
        self.assertEqual([m.name for m in self.db.messages if m.frame_id == 459], ["CrashStatus"])
        sig = self.msg.signals[0]
        self.assertEqual(sig.dbc.attributes["SignalLongName"].value, "Vehicle.CMS.Safety.CrashDetected")
        self.assertIn("AirbagWarning", {s.name for s in self.db.get_message_by_frame_id(320).signals})


if __name__ == "__main__":
    unittest.main()
