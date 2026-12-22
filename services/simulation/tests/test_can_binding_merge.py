# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""CanBinding frames before and after the D10 merges (spec 2026-12-07-vss-6-1-signal-alignment T3.9, 3D.2b).

``signal_fqn.json`` dropped the 68 DBC signals of the merged (retired) IDs instead of moving them onto the canonical's
path. ``CanBinding`` keeps the last DBC signal it scans for a path, so moving them would have repointed 9 canonical
paths at the retired signal (``Vehicle.ADAS.ESC.IsEngaged`` -> ``StabilityControl``, ...). This test pins the choice:
a scenario record over every path the binding knows encodes to the same CAN frames, byte for byte, with the
pre-merge file (``fixtures/pre-rename/signal_fqn_ad64173d7.json``, a copy of ``signal_fqn.json`` at ``ad64173d7``),
except the three paths whose decoding DBC signal changed on purpose.

BM1  Every path in the new binding was in the old one (the merges add no path).
BM2  A record over every path gives byte-identical frames, except ``CHANGED``.
BM3  The ``CHANGED`` paths resolve to the DBC signal the decoder seed decodes.
BM4  No retired old path resolves any more.
BM5  T3.11's one new path (``ADDED``, 1406's time gap) resolves to its new DBC signal on frame 321, in seconds 0-10.
BM7  Critical events stage 2 D10 (T6.1) adds crash 1407's path (``ADDED_CRASH``): frame 459 CrashDetected, 0-1.
BM8  Fix group B2 adds wheel vibration 1401's path (``ADDED_VIBRATION``): frame 460 WheelVibration, 0-20 g.

T3.11 also removed ``Odometer2``/``EngineCoolantTemperature`` (frames 424/425) from the DBC, so the pre-merge binding
no longer resolves the two ``decoder_from`` paths; BM3 checks them against the pre-merge file's names instead.
"""
from __future__ import annotations

import json
import os
import sys
import unittest

import cantools

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_SIM))
sys.path.insert(0, _SIM)

from scenarios.can_binding import CanBinding  # noqa: E402

_DBC = os.path.join(_SIM, "can", "cms-fleet.dbc")
_BEFORE = os.path.join(_HERE, "fixtures", "pre-rename", "signal_fqn_ad64173d7.json")
_RENAMES = os.path.join(_REPO, "deployment", "config", "vss", "renames-6.1.json")

# Paths whose DBC signal changed on purpose:
# - 175 merged with 174: 175's own signal (HVACCabinTemperature) decodes, 174's HVACAmbientAirTemperature drops;
# - cleanup-6.1.json decoder_from: 243 decodes Odometer (frame 258), 257 decodes CoolantTemp (frame 257).
CHANGED = {
    "Vehicle.Cabin.HVAC.AmbientAirTemperature": "HVACCabinTemperature",
    "Vehicle.TraveledDistance": "Odometer",
    "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature": "CoolantTemp",
}

# Paths T3.11 added: 1406's time gap (seconds) behind the car ahead, its own DBC signal on frame 321.
ADDED = {"Vehicle.ADAS.ObstacleDetection.Front.Center.TimeGap": "FollowingTimeGap"}
# Path critical events stage 2 D10 (T6.1) added: crash 1407, its own frame 459 CrashStatus.
ADDED_CRASH = {"Vehicle.CMS.Safety.CrashDetected": "CrashDetected"}
# Path fix group B2 added: wheel vibration 1401, its own frame 460 WheelVibration.
ADDED_VIBRATION = {"Vehicle.CMS.Chassis.WheelVibration": "WheelVibration"}


def _value(db, binding: CanBinding, fqn: str) -> float:
    """A nonzero physical value every signal can encode: raw 1 (scale + offset)."""
    fid, name = binding.resolve(fqn)
    sig = db.get_message_by_frame_id(fid).get_signal_by_name(name)
    return sig.offset + sig.scale


def _frames(db, binding: CanBinding, record: dict) -> dict:
    """``{frame_id: bytes}`` for the frames a scenario overlay of ``record`` writes (other signals 0)."""
    by_frame: dict = {}
    for fqn, value in record.items():
        fid, sig = binding.resolve(fqn)
        by_frame.setdefault(fid, {})[sig] = value
    out = {}
    for fid, values in by_frame.items():
        msg = db.get_message_by_frame_id(fid)
        data = {s.name: 0 for s in msg.signals}
        data.update(values)
        out[fid] = bytes(msg.encode(data, strict=False, scaling=True))
    return out


class TestCanBindingMerge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = cantools.database.load_file(_DBC)
        cls.before = CanBinding(fqn_path=_BEFORE)
        cls.after = CanBinding()
        with open(_BEFORE, encoding="utf-8") as fh:
            cls.before_map = json.load(fh)

    def test_bm1_no_new_path(self):
        self.assertEqual(set(self.after.ranges()) - set(self.before.ranges()) - set(CHANGED),
                         set(ADDED) | set(ADDED_CRASH) | set(ADDED_VIBRATION))

    def test_bm2_frames_byte_identical_except_changed(self):
        paths = sorted(p for p in self.after.ranges()
                       if p not in CHANGED and p not in ADDED and p not in ADDED_CRASH and p not in ADDED_VIBRATION)
        record = {p: _value(self.db, self.after, p) for p in paths}
        before, after = _frames(self.db, self.before, record), _frames(self.db, self.after, record)
        diff = sorted(hex(f) for f in set(before) | set(after) if before.get(f) != after.get(f))
        self.assertEqual(diff, [], "frames differ")
        moved = [p for p in paths if self.before.resolve(p) != self.after.resolve(p)]
        self.assertEqual(moved, [])

    def test_bm3_changed_paths_resolve_to_the_decoded_signal(self):
        for path, sig in CHANGED.items():
            with self.subTest(path=path):
                self.assertEqual(self.after.resolve(path)[1], sig)
                before_names = {n for n, p in self.before_map.items() if p == path}
                self.assertTrue(before_names)
                self.assertNotIn(sig, before_names)

    def test_bm4_retired_old_paths_do_not_resolve(self):
        with open(_RENAMES, encoding="utf-8") as fh:
            renames = json.load(fh)
        new_paths = set(self.after.ranges())
        gone = sorted(p for p in set(self.before_map.values()) if p in renames and p not in new_paths)
        self.assertEqual(len(gone), 68)
        for p in gone:
            with self.assertRaises(KeyError):
                self.after.resolve(p)

    def test_bm5_added_time_gap_path(self):
        for path, sig in ADDED.items():
            with self.subTest(path=path):
                self.assertEqual(self.after.resolve(path), (321, sig))
                self.assertEqual(self.after.ranges()[path], (0.0, 10.0))
                self.assertEqual(self.db.get_message_by_frame_id(321).get_signal_by_name(sig).unit, "s")

    def test_bm7_added_crash_path(self):
        for path, sig in ADDED_CRASH.items():
            with self.subTest(path=path):
                self.assertEqual(self.after.resolve(path), (459, sig))
                self.assertEqual(self.after.ranges()[path], (0.0, 1.0))

    def test_bm8_added_wheel_vibration_path(self):
        for path, sig in ADDED_VIBRATION.items():
            with self.subTest(path=path):
                self.assertEqual(self.after.resolve(path), (460, sig))
                self.assertEqual(self.after.ranges()[path], (0.0, 20.0))

    def test_bm6_lateral_g_labelled_in_its_canonical_unit(self):
        """Frame 321 LateralG feeds 127 (m/s^2, 3D.3a); the label follows, factor/offset/range unchanged (3D.4 U7)."""
        sig = self.db.get_message_by_frame_id(321).get_signal_by_name("LateralG")
        self.assertEqual((sig.unit, sig.scale, sig.offset, sig.minimum, sig.maximum), ("m/s^2", 0.01, -5, -5, 5.23))


if __name__ == "__main__":
    unittest.main()
