# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""R1-R4: five fault rules are reachable on FWE cars after the frame-457 key fix.

Issue 2026-12-05-fwe-unreachable-fault-rules.

Five catalog rules named wrong json_fields (keys no FWE frame carries).
After the fix every rule names the json_field its frame-457 signal carries.

R1  json_fields consistent: seed EVENTS/OEM1_EVENTS, align DESIRED, event-catalog.json
    and signal_catalog_seed.json signal (301, 302, 310, 316, 322) all agree.
R2  Healthy FWE frame: encode _HEALTHY_DICT, build cloud record via vss_path→json_field,
    evaluate the five seed rows — none fires.
R3  Fault injected: for each rule, inject its fault field (via catalog driver target),
    build cloud record, evaluate — that rule fires; the other four don't fire via its key.
R4  No seed or DESIRED rule with threshold_operator '=' and threshold_value 1 names an
    always-on ordinary key (traction_control or abs_act).

Run from services/:  python -m pytest simulation/tests/test_fault_rules_reachable_on_fwe.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import unittest
from decimal import Decimal
from unittest.mock import patch, MagicMock

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_SIM_DIR))
_SCRIPTS = os.path.join(_REPO, "deployment", "scripts")

for _p in (_SIM_DIR, _SCRIPTS, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Import helpers from the existing encoder test (brief: "reuse helpers … by import")
import test_can_encoder_fault_signals as _enc_tests  # noqa: E402

_eval_rule_java = _enc_tests._eval_rule_java
_build_cloud_record = _enc_tests._build_cloud_record
_HEALTHY_DICT = _enc_tests._HEALTHY_DICT

from can_encoder import CANEncoder  # noqa: E402


# ── seed data ────────────────────────────────────────────────────────────────

def _load_seed():
    """Load seed_event_catalog with boto3 patched (same technique as _enc_tests)."""
    try:
        import boto3 as _boto3
        _real = _boto3.Session
        _boto3.Session = MagicMock()
        try:
            import seed_event_catalog as _sec
        finally:
            _boto3.Session = _real
    except ImportError:
        import sys as _sys
        _sys.modules['boto3'] = MagicMock()
        import seed_event_catalog as _sec
    return _sec


_seed_mod = _load_seed()

# EVENTS wins when both lists have the same event_id (seed writes EVENTS unconditionally,
# OEM1 uses conditional put → so EVENTS takes priority in merged lookup).
_SEED_ROWS: dict = {e["event_id"]: e for e in _seed_mod.OEM1_EVENTS + _seed_mod.EVENTS}


def _load_align():
    import align_event_catalog_signals as _align
    return _align


_align = _load_align()


def _json_rows() -> dict:
    path = os.path.join(_REPO, "services", "data_processing", "event-catalog.json")
    doc = json.load(open(path))
    return {eid: dict(evt, event_id=eid)
            for g in doc["event_groups"].values()
            for eid, evt in g["events"].items()}


def _signal_json_field(signal_id: int) -> str:
    """Return the catalog json_field for a signal by signal_id from signal_catalog_seed.json."""
    path = os.path.join(_SCRIPTS, "signal_catalog_seed.json")
    rows = json.load(open(path))
    for r in rows:
        if r.get("signal_id") == signal_id:
            return r["json_field"]
    raise KeyError(signal_id)


# ── five rules under test ────────────────────────────────────────────────────
# (event_id, signal_id, expected_json_field, threshold_operator, threshold_value)
_FIVE = [
    ("maintenance.powertrain_malfunction",    316, "powertrain_malfunction",   "=", Decimal("1")),
    ("safety.lighting_system_failure",        302, "lighting_system_fault",    "=", Decimal("1")),
    ("maintenance.trailer_brake_disconnected", 322, "trailer_brake_fault",     "=", Decimal("0")),
    ("safety.antilock_brake_fault",           301, "abs_fault",                "=", Decimal("1")),
    ("maintenance.traction_control_fault",    310, "traction_control_fault",   "=", Decimal("1")),
]

# Always-on ordinary keys that must NOT appear in any = 1 rule (R4)
_ALWAYS_ON = {"traction_control", "abs_act"}


class TestR1Consistency(unittest.TestCase):
    """R1: json_fields identical in seed, align DESIRED, event-catalog.json, and
    signal_catalog_seed.json for each of the five frame-457 signals."""

    def test_seed_desired_json_and_signal_catalog_agree(self):
        json_rows = _json_rows()
        for eid, sig_id, expected_field, expected_op, expected_val in _FIVE:
            with self.subTest(event_id=eid):
                seed_row = _SEED_ROWS[eid]
                seed_fields = seed_row.get("json_fields", [])
                self.assertEqual(seed_fields, [expected_field],
                                 f"seed {eid}: expected [{expected_field!r}], got {seed_fields}")

                desired_spec = _align.DESIRED[eid]
                desired_fields = desired_spec["simple"]
                self.assertEqual(desired_fields, [expected_field],
                                 f"align DESIRED {eid}: expected [{expected_field!r}], got {desired_fields}")

                sig_field = _signal_json_field(sig_id)
                self.assertEqual(sig_field, expected_field,
                                 f"signal {sig_id} json_field: expected {expected_field!r}, got {sig_field!r}")

                if eid in json_rows:
                    json_fields = json_rows[eid].get("json_fields", [])
                    self.assertEqual(json_fields, [expected_field],
                                     f"event-catalog.json {eid}: expected [{expected_field!r}], got {json_fields}")

    def test_thresholds_pinned(self):
        for eid, _sig_id, _field, expected_op, expected_val in _FIVE:
            with self.subTest(event_id=eid):
                seed_row = _SEED_ROWS[eid]
                self.assertEqual(seed_row.get("threshold_operator"), expected_op,
                                 f"{eid} threshold_operator")
                self.assertEqual(Decimal(str(seed_row.get("threshold_value", 0))), expected_val,
                                 f"{eid} threshold_value")

                desired_spec = _align.DESIRED[eid]
                if "op" in desired_spec:
                    self.assertEqual(desired_spec["op"], expected_op,
                                     f"align DESIRED {eid} op")
                if "val" in desired_spec:
                    self.assertEqual(desired_spec["val"], expected_val,
                                     f"align DESIRED {eid} val")


class TestR2HealthyFrameNoFire(unittest.TestCase):
    """R2: Healthy FWE frame encoded and decoded via CANEncoder / DBC does not fire
    any of the five seed rows."""

    @classmethod
    def setUpClass(cls):
        cls.enc = CANEncoder()
        cls.record = _build_cloud_record(cls.enc, _HEALTHY_DICT)

    def test_healthy_record_carries_all_five_fields(self):
        for _eid, _sig_id, field, _op, _val in _FIVE:
            with self.subTest(field=field):
                self.assertIn(field, self.record,
                              f"cloud record missing {field!r} — DBC/VSS mapping broken")

    def test_no_fault_rule_fires_on_healthy_frame(self):
        for eid, _sig_id, field, _op, _val in _FIVE:
            with self.subTest(event_id=eid):
                row = _SEED_ROWS[eid]
                fired = _eval_rule_java(row, self.record)
                self.assertFalse(fired,
                                 f"{eid} fires on healthy frame; "
                                 f"field {field!r} = {self.record.get(field)}")


class TestR3FaultInjectedFires(unittest.TestCase):
    """R3: Inject each fault the way the simulator catalog driver does (op='=' → target
    = threshold value).  Build the cloud record; the target rule must fire; it must fire
    via its own key and not silently via another rule's field."""

    @classmethod
    def setUpClass(cls):
        cls.enc = CANEncoder()

    def _fault_record(self, field: str, target_value: float) -> dict:
        """Healthy frame + one fault field set to target_value."""
        telemetry = dict(_HEALTHY_DICT)
        telemetry[field] = target_value
        return _build_cloud_record(self.enc, telemetry)

    def test_each_fault_fires_its_own_rule(self):
        for eid, _sig_id, field, op, val in _FIVE:
            with self.subTest(event_id=eid):
                target = float(val)   # op='=' → catalog driver injects exact value
                record = self._fault_record(field, target)
                row = _SEED_ROWS[eid]
                # The target rule fires
                self.assertTrue(_eval_rule_java(row, record),
                                f"{eid} did not fire after injecting {field}={target}")

    def test_fault_fires_only_through_its_own_key(self):
        """When a fault is injected, the other four rules must not fire via that record
        (the injected field must not appear in another rule's json_fields)."""
        for eid, _sig_id, field, op, val in _FIVE:
            with self.subTest(event_id=eid):
                target = float(val)
                record = self._fault_record(field, target)
                for other_eid, _s, other_field, _o, _v in _FIVE:
                    if other_eid == eid:
                        continue
                    other_row = _SEED_ROWS[other_eid]
                    fired = _eval_rule_java(other_row, record)
                    self.assertFalse(fired,
                                     f"Injecting {field}={target} caused {other_eid} to fire "
                                     f"(field {other_field!r}={record.get(other_field)})")


class TestR4NoAlwaysOnKeyInEqOneRules(unittest.TestCase):
    """R4: No EVENTS or OEM1_EVENTS seed row, and no DESIRED row, with
    threshold_operator='=' and threshold_value=1 names traction_control or abs_act."""

    def _seed_eq1_fields(self) -> set:
        result = set()
        for row in _seed_mod.EVENTS + _seed_mod.OEM1_EVENTS:
            if (str(row.get("threshold_operator", "")) == "="
                    and Decimal(str(row.get("threshold_value", 0))) == Decimal("1")):
                result.update(row.get("json_fields", []))
        return result

    def _desired_eq1_fields(self) -> set:
        result = set()
        for _eid, spec in _align.DESIRED.items():
            if spec.get("op") == "=" and spec.get("val") == Decimal("1"):
                result.update(spec.get("simple", []))
        return result

    def test_seed_eq1_rules_contain_no_always_on_key(self):
        fields = self._seed_eq1_fields()
        for key in _ALWAYS_ON:
            with self.subTest(key=key):
                self.assertNotIn(key, fields,
                                 f"Always-on key {key!r} appears in a seed '=1' rule's json_fields")

    def test_desired_eq1_rules_contain_no_always_on_key(self):
        fields = self._desired_eq1_fields()
        for key in _ALWAYS_ON:
            with self.subTest(key=key):
                self.assertNotIn(key, fields,
                                 f"Always-on key {key!r} appears in a DESIRED '=1' rule's simple fields")


class TestR5RealDriverAndDefaults(unittest.TestCase):
    """R5 (architect): the REAL EventCatalogDriver, loaded with the five seed rows, injects a value that the
    encoder carries in frame 457 and the rule fires on the cloud record; with no fault key present at all
    (only the always-present base keys), the encoder's frame-457 defaults fire none of the five."""

    _BASE = {"airbag_warn": 0, "dtc_codes_active": 0, "abs_act": 1, "traction_control": 1}

    @classmethod
    def setUpClass(cls):
        import event_catalog_driver as ecd
        rows = [dict(_SEED_ROWS[eid]) for eid, *_ in _FIVE]
        fake_session = MagicMock()
        fake_session.resource.return_value.Table.return_value.scan.return_value = {"Items": rows}
        with patch.object(ecd.boto3, "Session", return_value=fake_session):
            cls.driver = ecd.EventCatalogDriver(region="us-west-2", stage="staging")
        cls.enc = CANEncoder()

    def test_driver_loaded_the_five_rows(self):
        self.assertEqual(sorted(self.driver.events), sorted(eid for eid, *_ in _FIVE))

    def test_absent_fault_keys_fire_nothing(self):
        record = _build_cloud_record(self.enc, dict(self._BASE))
        for eid, _sig, field, _op, _val in _FIVE:
            with self.subTest(event_id=eid):
                self.assertIn(field, record)
                self.assertFalse(_eval_rule_java(_SEED_ROWS[eid], record), f"{eid}: {field}={record.get(field)}")

    def test_driver_injection_fires_each_rule(self):
        for eid, _sig, field, _op, _val in _FIVE:
            with self.subTest(event_id=eid):
                self.driver.set_active_events([eid])
                targets = self.driver.compute_degradation_targets()
                self.assertEqual(set(targets), {field})
                telemetry = dict(self._BASE)
                telemetry.update(targets)
                record = _build_cloud_record(self.enc, telemetry)
                self.assertTrue(_eval_rule_java(_SEED_ROWS[eid], record), f"{eid}: targets={targets}")


if __name__ == "__main__":
    unittest.main()
