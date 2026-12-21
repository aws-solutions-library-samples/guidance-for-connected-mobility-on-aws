# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T2.1: DBC cycle-time completeness and layout regression.

Tests
-----
CT1  Every DBC message has a cycle_time or is in EVENT_MESSAGES.
CT2  Every specific cycle-time value equals the table below (57 total: 15 existing + 42 new).
CT3  Message and signal layout (name, frame_id, length, per-signal start/length/scale/offset/
     is_signed) equals the fixture generated from git 413929b00 — no frame or signal change, except
     T3_11_REMOVED / T3_11_ADDED.
CT4  VSS 6.1 T3.11 (spec 2026-12-07-vss-6-1-signal-alignment): Odometer2 (frame 424) and EngineCoolantTemperature
     (frame 425) are gone; FollowingTimeGap (1406, seconds) is the only signal added, in frame 321's free bits 22-31.
"""
from __future__ import annotations

import json
import os
import sys
import unittest

import cantools

# Paths
_HERE = os.path.dirname(__file__)
_SIM = os.path.dirname(_HERE)
_DBC = os.path.join(_SIM, "can", "cms-fleet.dbc")
_FIXTURE = os.path.join(_HERE, "fixtures", "dbc_layout_413929b00.json")

# Import EVENT_MESSAGES from the new module (must exist for CT1)
sys.path.insert(0, _SIM)
from can_cycle_times import EVENT_MESSAGES, cycle_times  # noqa: E402

# VSS 6.1 T3.11: the two DBC signals 243/257's decoder_from replaced, and 1406's time-gap signal.
T3_11_REMOVED = {("CORE_TELEMETRY", "Odometer2"), ("CORE_TELEMETRY_1", "EngineCoolantTemperature")}
T3_11_ADDED = {("ADAS_Safety_2", "FollowingTimeGap"): {"start": 22, "length": 10, "scale": 0.01, "offset": 0.0,
                                                       "is_signed": False}}

# ── expected cycle times (spec § B) ─────────────────────────────────────────
# 15 existing + 42 new = 57 total
_EXPECTED: dict[str, int] = {
    # existing 15 (from original DBC BA_ lines)
    "ECM_Engine_1":   100,
    "ECM_Engine_2":   500,
    "ECM_Engine_3":   100,
    "TCM_Transmission": 200,
    "BCM_Body_1":     500,
    "TPMS_Pressure":  1000,
    "TPMS_Tread":     5000,
    "ADAS_Safety_1":  100,
    "ADAS_Safety_2":  100,
    "BMS_Battery":    1000,
    "BMS_EV":         1000,
    "ICM_Instrument": 200,
    "HVAC_Climate":   2000,
    "MAINT_Indicators": 5000,
    "LIGHT_Systems":  500,
    # new 42 (spec § B)
    "ADAS":           100,
    "ADAS_1":         100,
    "ADAS_2":         100,
    "CORE_TELEMETRY": 100,
    "EV_CHARGING":    100,
    "POWERTRAIN":     100,
    "SAFETY":         100,
    "SAFETY_1":       100,
    "CORE_TELEMETRY_1": 500,
    "CORE_TELEMETRY_2": 500,
    "DOORS":          500,
    "EV_SPECIFIC":    500,
    "LIGHTING":       500,
    "POWERTRAIN_1":   500,
    "POWERTRAIN_2":   500,
    "VEHICLE_CONTROL": 500,
    "VEHICLE_CONTROL_1": 500,
    "WIPERS":         500,
    "CABIN_CLIMATE":  1000,
    "CABIN_CLIMATE_1": 1000,
    "CABIN_CLIMATE_2": 1000,
    "EV_CHARGING_1":  1000,
    "EV_CHARGING_2":  1000,
    "EV_CHARGING_3":  1000,
    "EV_CHARGING_4":  1000,
    "EV_SPECIFIC_1":  1000,
    "MIRRORS":        1000,
    "SECURITY":       1000,
    "TPMS":           1000,
    "TPMS_1":         1000,
    "WINDOWS":        1000,
    "WINDOWS_1":      1000,
    "GPS_Position":   1000,
    "DIAG_FAULT_STATUS": 1000,
    "ENVIRONMENT":    2000,
    "ENVIRONMENT_1":  2000,
    "CONNECTIVITY":   5000,
    "CONNECTIVITY_1": 5000,
    "GEOFENCE":       5000,
    "GEOFENCE_1":     5000,
    "MAINTENANCE":    5000,
    "MAINTENANCE_1":  5000,
}


class TestDbcCycleTimes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = cantools.database.load_file(_DBC)
        cls.by_name = {m.name: m for m in cls.db.messages}

    # CT1 ─ every message has a cycle time or is in EVENT_MESSAGES
    def test_ct1_all_messages_have_cycle_time_or_are_event(self):
        missing = []
        for m in self.db.messages:
            if m.cycle_time is None and m.frame_id not in EVENT_MESSAGES:
                missing.append(f"{m.name}(id={m.frame_id})")
        self.assertEqual(
            missing, [],
            f"Messages with no cycle_time and not in EVENT_MESSAGES: {missing}",
        )

    # CT2 ─ specific values equal the table (57 entries, 15 existing + 42 new)
    def test_ct2_cycle_time_values_match_spec(self):
        self.assertEqual(
            len(_EXPECTED), 57,
            "Sanity: expected table should have exactly 57 entries",
        )
        errors = []
        for name, expected_ms in _EXPECTED.items():
            msg = self.by_name.get(name)
            if msg is None:
                errors.append(f"message {name!r} not in DBC")
                continue
            if msg.cycle_time != expected_ms:
                errors.append(
                    f"{name}: expected {expected_ms} ms, got {msg.cycle_time}"
                )
        self.assertEqual(errors, [], "\n".join(errors))

    # CT2a ─ cycle_times() helper returns the same set for non-EVENT frames
    def test_ct2a_cycle_times_helper(self):
        ct = cycle_times(self.db)
        for name, expected_ms in _EXPECTED.items():
            msg = self.by_name[name]
            if msg.frame_id in EVENT_MESSAGES:
                self.assertNotIn(msg.frame_id, ct)
            else:
                self.assertIn(msg.frame_id, ct, f"{name} missing from cycle_times()")
                self.assertEqual(
                    ct[msg.frame_id], expected_ms,
                    f"{name}: cycle_times() returned {ct[msg.frame_id]}, expected {expected_ms}",
                )

    # CT3 ─ layout regression against 413929b00 fixture
    def test_ct3_layout_unchanged(self):
        with open(_FIXTURE) as f:
            fixture = json.load(f)
        for msg_name, fdata in fixture.items():
            msg = self.by_name.get(msg_name)
            self.assertIsNotNone(msg, f"message {msg_name!r} missing from DBC")
            self.assertEqual(msg.frame_id, fdata["frame_id"], f"{msg_name}: frame_id changed")
            self.assertEqual(msg.length, fdata["length"], f"{msg_name}: length changed")
            for sig_name, sdata in fdata["signals"].items():
                if (msg_name, sig_name) in T3_11_REMOVED:
                    continue
                sig = next((s for s in msg.signals if s.name == sig_name), None)
                self.assertIsNotNone(sig, f"{msg_name}.{sig_name} signal missing")
                self.assertEqual(sig.start, sdata["start"], f"{msg_name}.{sig_name}: start")
                self.assertEqual(sig.length, sdata["length"], f"{msg_name}.{sig_name}: length")
                self.assertAlmostEqual(
                    float(sig.scale), sdata["scale"], places=9,
                    msg=f"{msg_name}.{sig_name}: scale",
                )
                self.assertAlmostEqual(
                    float(sig.offset), sdata["offset"], places=9,
                    msg=f"{msg_name}.{sig_name}: offset",
                )
                self.assertEqual(
                    sig.is_signed, sdata["is_signed"],
                    f"{msg_name}.{sig_name}: is_signed",
                )

    # CT4 ─ T3.11's removals and its one addition, and nothing else new in the fixture's messages
    def test_ct4_t3_11_signal_changes(self):
        with open(_FIXTURE) as f:
            fixture = json.load(f)
        now = {(m.name, s.name): s for m in self.db.messages for s in m.signals}
        before = {(m, s) for m, fdata in fixture.items() for s in fdata["signals"]}
        self.assertEqual(T3_11_REMOVED - before, set(), "T3_11_REMOVED names a signal the fixture lacks")
        self.assertEqual(set(now) & T3_11_REMOVED, set(), "a T3.11-removed signal is back in the DBC")
        # Within the fixture's messages (frame 458 came later, with its own tests).
        added = {k for k in set(now) - before if k[0] in fixture}
        self.assertEqual(added, set(T3_11_ADDED), "DBC signals added beyond T3_11_ADDED")
        for key, sdata in T3_11_ADDED.items():
            sig = now[key]
            got = {"start": sig.start, "length": sig.length, "scale": float(sig.scale),
                   "offset": float(sig.offset), "is_signed": sig.is_signed}
            self.assertEqual(got, sdata, f"{key}: layout")
            self.assertEqual((sig.minimum, sig.maximum, sig.unit), (0, 10, "s"), f"{key}: range/unit")


if __name__ == "__main__":
    unittest.main()
