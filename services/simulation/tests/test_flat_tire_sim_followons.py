# SPDX-License-Identifier: Apache-2.0
"""Flat-tire follow-on properties (brief B, prompt-96 hygiene batch).

MUST #1  Multi-wheel simple/threshold rule → compute_degradation_targets targets only
         the front-left key of each key family, plus any no-wheel field.
         For the real flat_tire row: exactly {tire_pressure_fl, tire_fl} (FWE/simulator
         and OEM1 keys; FWE's tiresFLPressure was retired by VSS 6.1 D10), each below 15 PSI.

MUST #2  Single-wheel rule or no-wheel rule keeps every field it has today.

MUST #3  TIRE_SLOW_LEAK_FLOOR_PSI is a module constant in realtime_telemetry_simulator.
         In kPa (TIRE_SLOW_LEAK_FLOOR_KPA, the unit of the MQTT frame and of the rules
         since VSS 6.1 U4a) it is strictly above the flat_tire threshold (103.42 kPa,
         15 PSI) and strictly below the lowest maintenance.tire_pressure P2 threshold
         among its sources: 172.36 kPa (25 PSI) in seed_signal_catalog.py,
         seed_event_catalog.py and align_event_catalog_signals.py DESIRED.
         So a slow leak can never raise the P0 flat. It raises P2 only once the leaked
         value accumulates (today generate_telemetry_data never writes it back to
         VehicleState, finding F1) and the live P2 row has json_fields (it has none today).

MUST #4  The real generate_telemetry_data, slow-leak preset on, FL state just above the
         floor: every tick emits exactly the floor (the branch ran, and the floor held).

Mutants (each must turn ≥1 test RED):
  M1  drive every wheel    → test_flat_tire_targets_exactly_fl_keys
  M2  keep RR instead of FL → test_flat_tire_targets_exactly_fl_keys
  M3  drop no-wheel fields  → test_no_wheel_rule_keeps_all_fields
  M4  floor → 12.0          → test_floor_above_flat_threshold
  M5  floor → 30.0          → test_floor_below_p2_threshold

Run from worktree root:
    services/simulation/.venv/bin/python -B -m pytest -q -p no:cacheprovider \\
        services/simulation/tests/test_flat_tire_sim_followons.py
"""
from __future__ import annotations

import os
import random
import sys
import unittest
from decimal import Decimal

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_SIM_DIR))
_SCRIPTS = os.path.join(_REPO, "deployment", "scripts")

for _p in (_HERE, _SIM_DIR, _SCRIPTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")

import realtime_telemetry_simulator as rts          # noqa: E402
import event_catalog_driver as ecd                 # noqa: E402
import seed_vsa_demo_events as _vsa                # noqa: E402
import seed_event_catalog as _sec                  # noqa: E402


# ── helpers ──────────────────────────────────────────────────────────────────

def _signal_catalog_p2_threshold() -> float:
    """maintenance.tire_pressure's threshold in seed_signal_catalog.py, read from its source.

    Not imported: that module builds a boto3 Session at import time. Its EVENTS rows are
    (event_id, category, severity, description, signal, op, threshold, dtc) tuples.
    """
    import ast
    tree = ast.parse(open(os.path.join(_SCRIPTS, "seed_signal_catalog.py")).read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "EVENTS" for t in node.targets):
            rows = [r for r in ast.literal_eval(node.value) if r[0] == "maintenance.tire_pressure"]
            assert len(rows) == 1, rows
            return float(rows[0][6])
    raise AssertionError("seed_signal_catalog.py EVENTS not found")


def _seed_row(events, event_id: str) -> dict:
    return next(e for e in events if e["event_id"] == event_id)


def _make_driver(seed_row: dict) -> ecd.EventCatalogDriver:
    """Build a driver pre-loaded with one event, without touching DynamoDB."""
    driver = object.__new__(ecd.EventCatalogDriver)
    eid = seed_row["event_id"]
    driver.events = {
        eid: {
            "event_id": eid,
            "category": seed_row.get("category", "maintenance"),
            "description": seed_row.get("description", ""),
            "condition_type": seed_row.get("condition_type", "simple"),
            "threshold_operator": seed_row["threshold_operator"],
            "threshold_value": float(seed_row["threshold_value"]),
            "json_fields": list(seed_row["json_fields"]),
            "composite_condition": seed_row.get("composite_condition"),
            "severity": int(seed_row.get("severity", 1)),
            "duration_ms": int(seed_row.get("duration_ms", 0)),
        }
    }
    driver.active_events = [eid]
    return driver


# ── seed rows used across tests ───────────────────────────────────────────────

_FLAT_TIRE_ROW = _seed_row(_vsa.EVENTS, "maintenance.flat_tire")
_BRAKE_ROW     = _seed_row(_vsa.EVENTS, "maintenance.brake_system_fault")
_WSS_RF_ROW    = _seed_row(_vsa.EVENTS, "maintenance.wheel_speed_sensor_rf")
_TIRE_P2_ROW   = _seed_row(_sec.EVENTS, "maintenance.tire_pressure")

# Flat-tire threshold: < 103.42 kPa (15 PSI)
_FLAT_THRESHOLD = float(_FLAT_TIRE_ROW["threshold_value"])

# P2 tire-pressure threshold: < 172.36 kPa (25 PSI, user decision 2026-12-10)
#   (seed_event_catalog.py EVENTS id='maintenance.tire_pressure')
_P2_THRESHOLD = min(float(_TIRE_P2_ROW["threshold_value"]), _signal_catalog_p2_threshold())


# ── MUST #1 ───────────────────────────────────────────────────────────────────

class TestFlatTireTargetsFLOnly(unittest.TestCase):
    """compute_degradation_targets for flat_tire targets exactly the FL key of each family."""

    def setUp(self):
        self.driver = _make_driver(_FLAT_TIRE_ROW)

    def test_flat_tire_targets_exactly_fl_keys(self):
        """M1 (drive all wheels) and M2 (keep RR) both turn this RED."""
        targets = self.driver.compute_degradation_targets()
        self.assertEqual(
            set(targets.keys()),
            {"tire_pressure_fl", "tire_fl"},
            "Expected exactly the two FL-family keys; got: " + str(set(targets.keys())),
        )

    def test_flat_tire_targets_are_below_threshold(self):
        targets = self.driver.compute_degradation_targets()
        for field, value in targets.items():
            with self.subTest(field=field):
                self.assertLess(
                    value,
                    _FLAT_THRESHOLD,
                    f"{field}={value} not below flat threshold {_FLAT_THRESHOLD}",
                )

    def test_fl_family_coverage(self):
        """Each of the two key families is represented exactly once."""
        targets = self.driver.compute_degradation_targets()
        self.assertIn("tire_pressure_fl", targets)   # suffix _fl (FWE emitted, simulator)
        self.assertIn("tire_fl", targets)            # suffix _fl (OEM1 short form)

    def test_no_non_fl_wheels_in_targets(self):
        targets = self.driver.compute_degradation_targets()
        for field in targets:
            with self.subTest(field=field):
                pos = ecd._wheel_pos(field)
                self.assertNotIn(pos, ("fr", "rl", "rr"),
                                 f"{field} has wheel pos {pos!r}; only fl expected")


# ── MUST #2 ───────────────────────────────────────────────────────────────────

class TestSingleAndNoWheelRulesUnchanged(unittest.TestCase):
    """Single-wheel and no-wheel rules keep ALL their fields."""

    def test_no_wheel_rule_keeps_all_fields(self):
        """M3 (drop no-wheel fields) turns this RED."""
        driver = _make_driver(_BRAKE_ROW)
        targets = driver.compute_degradation_targets()
        # brake_system_fault and brake_fault_active have no wheel position
        for field in _BRAKE_ROW["json_fields"]:
            with self.subTest(field=field):
                self.assertIn(field, targets,
                              f"No-wheel field {field!r} was dropped from targets")

    def test_mixed_rule_no_wheel_fields_preserved(self):
        """M3 specifically: multi-wheel rule that also has a no-wheel field keeps it.
        M3 mutation is _fl_only_fields dropping None-position fields from the filter list.
        """
        driver = object.__new__(ecd.EventCatalogDriver)
        driver.events = {
            "test.mixed_wheel": {
                "event_id": "test.mixed_wheel",
                "category": "maintenance",
                "description": "multi-wheel + a no-wheel field",
                "condition_type": "simple",
                "threshold_operator": "<",
                "threshold_value": 10.0,
                # 4 wheels + 1 no-wheel field
                "json_fields": [
                    "tire_pressure_fl", "tire_pressure_fr",
                    "tire_pressure_rl", "tire_pressure_rr",
                    "general_fault",
                ],
                "composite_condition": None,
                "severity": 1,
                "duration_ms": 0,
            }
        }
        driver.active_events = ["test.mixed_wheel"]
        targets = driver.compute_degradation_targets()
        # FL kept, non-FL wheels dropped, no-wheel field kept
        self.assertIn("tire_pressure_fl", targets)
        self.assertIn("general_fault", targets, "no-wheel field must NOT be dropped")
        self.assertNotIn("tire_pressure_fr", targets)
        self.assertNotIn("tire_pressure_rr", targets)

    def test_single_wheel_rule_keeps_its_field(self):
        """wheel_speed_sensor_rf_fault: rf suffix doesn't match _fl/_fr/_rl/_rr pattern."""
        driver = _make_driver(_WSS_RF_ROW)
        targets = driver.compute_degradation_targets()
        for field in _WSS_RF_ROW["json_fields"]:
            with self.subTest(field=field):
                self.assertIn(field, targets,
                              f"Single-wheel field {field!r} was dropped from targets")

    def test_composite_rule_unchanged(self):
        """Composite events pass through without wheel filtering."""
        # Construct a minimal composite event with two-wheel fields
        driver = object.__new__(ecd.EventCatalogDriver)
        driver.events = {
            "test.composite": {
                "event_id": "test.composite",
                "category": "maintenance",
                "description": "test",
                "condition_type": "composite",
                "threshold_operator": "<",
                "threshold_value": 10.0,
                "json_fields": [],
                "composite_condition": {
                    "operator": "AND",
                    "conditions": [
                        {"operator": "<", "value": 10.0,
                         "json_fields": ["tire_pressure_fl", "tire_pressure_rr"]},
                    ],
                },
                "severity": 1,
                "duration_ms": 0,
            }
        }
        driver.active_events = ["test.composite"]
        targets = driver.compute_degradation_targets()
        # Composite: both wheels kept (filtering only applies to simple/threshold)
        self.assertIn("tire_pressure_fl", targets)
        self.assertIn("tire_pressure_rr", targets)


# ── MUST #3 ───────────────────────────────────────────────────────────────────

class TestSlowLeakFloor(unittest.TestCase):
    """TIRE_SLOW_LEAK_FLOOR_PSI is a module constant in the right range."""

    def test_constant_exists(self):
        self.assertTrue(
            hasattr(rts, "TIRE_SLOW_LEAK_FLOOR_PSI"),
            "rts.TIRE_SLOW_LEAK_FLOOR_PSI not found",
        )

    def test_floor_above_flat_threshold(self):
        """M4 (floor → 12.0 PSI) turns this RED: 82.74 kPa < 103.42 kPa flat threshold."""
        self.assertGreater(
            rts.TIRE_SLOW_LEAK_FLOOR_KPA,
            _FLAT_THRESHOLD,
            f"floor {rts.TIRE_SLOW_LEAK_FLOOR_KPA} kPa must be > flat threshold {_FLAT_THRESHOLD}",
        )

    def test_floor_below_p2_threshold(self):
        """M5 (floor → 30.0 PSI, 206.84 kPa) turns this RED: the lowest P2 threshold is
        172.36 kPa (25 PSI) in every source (kPa since U4a, 25 PSI since 2026-12-10).
        """
        self.assertEqual(_P2_THRESHOLD, 172.36, "lowest P2 threshold moved; re-check the floor")
        self.assertLess(
            rts.TIRE_SLOW_LEAK_FLOOR_KPA,
            _P2_THRESHOLD,
            f"floor {rts.TIRE_SLOW_LEAK_FLOOR_KPA} kPa must be < P2 threshold {_P2_THRESHOLD}",
        )


# ── MUST #4 ───────────────────────────────────────────────────────────────────

class TestSlowLeakThroughTheSimulator(unittest.TestCase):
    """Architect addition (prompt 96): run the real generate_telemetry_data, not a copy of
    the formula, so a literal floor left in the slow-leak branch is caught.

    generate_telemetry_data computes the leaked FL value from the VehicleState each tick but
    never writes it back (issue 2026-12-09-flat-tire-follow-ons, finding F1), so the preset
    does not accumulate on its own. The test therefore starts the state just above the floor,
    where one tick's 0.3-0.8 PSI loss would cross a lower floor."""

    def test_emitted_fl_pressure_never_below_the_floor(self):
        from test_healthy_trip_baseline import _make_simulator
        random.seed(20261209)
        sim = _make_simulator()
        vs = rts.VehicleState()
        vs.current_driver_id = "DRV-TEST-1"
        vs.tire_slow_leak = True
        vehicle = {"vehicleId": "VEH-TEST-LEAK", "fuelType": "electric", "mileage": 1000,
                   "location": {"latitude": 33.749, "longitude": -84.388}}
        emitted = []
        for _ in range(40):
            vs.tire_pressure_fl = rts.TIRE_SLOW_LEAK_FLOOR_PSI + 0.1
            emitted.append(sim.generate_telemetry_data(vehicle, vs, False)["tire_pressure_fl"])
        # Each tick loses at least 0.3 PSI from floor + 0.1, so every tick must land exactly on
        # the floor: a lower floor shows a lower value, and a skipped slow-leak branch (natural
        # variation, ~20.0-20.2) shows values off the floor.
        self.assertEqual(set(emitted), {rts.TIRE_SLOW_LEAK_FLOOR_PSI},
                         f"slow leak emitted FL {sorted(set(emitted))}, expected only the floor")
        # The frame is PSI (the CAN encoder's unit); the MQTT frame and the rule are kPa.
        self.assertEqual({round(rts.to_mqtt_vss_units({"tire_pressure_fl": v})["tire_pressure_fl"], 2)
                          for v in emitted}, {round(rts.TIRE_SLOW_LEAK_FLOOR_KPA, 2)})
        self.assertGreater(rts.TIRE_SLOW_LEAK_FLOOR_KPA, _FLAT_THRESHOLD)


if __name__ == "__main__":
    unittest.main()
