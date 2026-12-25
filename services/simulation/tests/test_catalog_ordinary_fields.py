# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""No event-catalog fault row fires on an ordinary simulator frame.

Issue 2026-10-16-event-catalog-ordinary-field-faults (backlog row "Live sim fault
catalog"). Three catalog rows stood in for fault-status signals nothing produces with
ordinary simulator fields, so healthy live drives raised P0620 (``isCharging``), P0607
(``esc_act``) and C0460 (``stability_control``). Each row now names its dedicated fault
field only, in every source that writes the live table.

How the property is checked:
- Frames come from the real simulator (``generate_telemetry_data``): driving frames on a
  trip, and parked frames from a real charge stop (``_run_charge_stop``), seeded.
- Rows are evaluated with Python models of the two Flink evaluators, written from the
  Java (``EventCatalogEvaluator.evaluateSimple`` for maintenance rows,
  ``SafetyProcessor.evaluateRule`` / ``parseDouble`` for safety rows), not from any code
  under test.
- The harness is shown able to see the defect: the live rows (fixture, read 2026-10-16)
  fire on these frames, and the fixed rows still fire when the simulator injects the fault
  through its catalog driver.

Run from services/:  python -m pytest simulation/tests/test_catalog_ordinary_fields.py
"""
from __future__ import annotations

import contextlib
import functools
import importlib.util
import io
import json
import os
import random
import re
import sys
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

from boto3.dynamodb.types import TypeDeserializer

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_SIM_DIR))
_SCRIPTS = os.path.join(_REPO, "deployment", "scripts")
for _p in (_SIM_DIR, _SCRIPTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")

import realtime_telemetry_simulator as rts  # noqa: E402
import event_catalog_driver  # noqa: E402
import align_event_catalog_signals as align  # noqa: E402


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_d1 = _load("_day1_helpers", os.path.join(_HERE, "test_live_tier_day1_findings.py"))

#: Each fault row and the only field that may raise it. Every field here is produced by
#: nothing in CMS today; the simulator writes it only when a run injects the event.
FAULT_FIELDS = {
    "maintenance.charge_system_fault": "charge_system_fault",
    "maintenance.powertrain_malfunction": "powertrain_malfunction",
    "safety.service_steering": "steering_fault",
    # Found by the same probe, beyond the backlog row's three (separate commit).
    "safety.lighting_system_failure": "lighting_system_fault",
    "safety.antilock_brake_fault": "abs_fault",
}

#: The ordinary fields that raised each row live (read from the 2026-10-16 fixture).
LIVE_TRIGGERS = {
    "maintenance.charge_system_fault": "isCharging",
    "maintenance.powertrain_malfunction": "esc_act",
    "safety.service_steering": "stability_control",
    "safety.lighting_system_failure": "frontLightsOn",
    "safety.antilock_brake_fault": "abs_act",
}

_FIXTURE = os.path.join(_HERE, "fixtures", "event_catalog_live_rows_2026-10-16.json")


def _live_rows() -> dict:
    deser = TypeDeserializer()
    doc = json.load(open(_FIXTURE))
    rows = [{k: deser.deserialize(v) for k, v in r.items()} for r in doc["rows"]]
    return {r["event_id"]: r for r in rows}


def _seed_rows() -> dict:
    """The rows a fresh stage gets: seed() puts every EVENTS row unconditionally, then
    seed_oem1_events() writes an OEM1 row only where none exists, so EVENTS wins."""
    with patch("boto3.Session"):
        seed = _load("_seed_event_catalog", os.path.join(_SCRIPTS, "seed_event_catalog.py"))
    return {e["event_id"]: e for e in seed.OEM1_EVENTS + seed.EVENTS}


@functools.lru_cache(maxsize=1)
def _signal_alternates() -> dict:
    """SafetyProcessor.loadCatalogs: json_field -> [json_field, *alternate_json_fields],
    from the signal catalog (deployment/scripts/signal_catalog_seed.json seeds it)."""
    rows = json.load(open(os.path.join(_SCRIPTS, "signal_catalog_seed.json")))
    return {r["json_field"]: [r["json_field"], *r["alternate_json_fields"]]
            for r in rows if r.get("json_field") and r.get("alternate_json_fields")}


def _json_rows() -> dict:
    doc = json.load(open(os.path.join(_REPO, "services", "data_processing", "event-catalog.json")))
    return {eid: dict(evt, event_id=eid)
            for g in doc["event_groups"].values() for eid, evt in g["events"].items()}


# ── models of the two Flink evaluators (from the Java) ────────────────────────

def _crossed(value: float, op: str, threshold: float) -> bool:
    """SafetyProcessor.evalOp's operators, ``abs>`` (|value| > threshold, 3D.4 U4c) included. EventCatalogEvaluator
    has no ``abs>``: _maintenance_fires answers False for it, as thresholdCrossed's default does."""
    return {"<": value < threshold, "<=": value <= threshold, ">": value > threshold,
            ">=": value >= threshold, "=": value == threshold, "==": value == threshold,
            "!=": value != threshold, "abs>": abs(value) > threshold}.get(op, False)


def _maintenance_fires(row: dict, frame: dict) -> bool:
    """EventCatalogEvaluator.evaluateSimple: the first field that crosses wins. Jackson's
    asDouble: numbers as is, booleans 1/0, other non-numbers 0 (and then skipped)."""
    op = row.get("threshold_operator") or "<"
    if op == "abs>":  # EventCatalogEvaluator.thresholdCrossed: unknown operators are false
        return False
    threshold = float(row.get("threshold_value") or 0)
    engine_on = (bool(frame["ignitionOn"]) if "ignitionOn" in frame
                 else float(frame.get("engineRPM") or 0) > 0)
    for field in row.get("json_fields") or []:
        if field not in frame:
            continue
        raw = frame[field]
        is_number = isinstance(raw, (int, float)) and not isinstance(raw, bool)
        value = float(raw) if is_number or isinstance(raw, bool) else 0.0
        if value == 0.0 and not is_number:
            continue
        if not engine_on and value == 0.0 and op == "<":
            continue
        if _crossed(value, op, threshold):
            return True
    return False


def _safety_fires(row: dict, frame: dict) -> bool:
    """SafetyProcessor.evaluateRule over the frame's JSON text: the FIRST field whose
    number parses non-zero or whose key appears decides; parseDouble is a regex."""
    text = json.dumps(frame)
    op = row.get("threshold_operator") or ">"
    threshold = float(row.get("threshold_value") or 0)
    fields = list(row.get("json_fields") or [])
    alternates = _signal_alternates()
    for jf in list(fields):                     # the signal catalog's alternates join the list
        for alt in alternates.get(jf, []):
            if alt not in fields:
                fields.append(alt)
    for field in fields:
        m = re.search('"' + re.escape(field) + r'"\s*:\s*([0-9eE.+-]+)', text)
        try:
            v = float(m.group(1)) if m else 0.0
        except ValueError:
            v = 0.0
        if v != 0 or f'"{field}"' in text:
            break
    else:
        return False
    # A composite row then needs every condition to hold, each on its own json_fields with no alternates
    # (SafetyProcessor.evaluateRule's composite branch; review g3d3a cycle 1 W1). Before g3d3a W1 the seed's
    # composite rows had no top-level json_fields, so the gate above returned False and this branch was never reached.
    conditions = (row.get("composite_condition") or {}).get("conditions")
    if row.get("condition_type") == "composite" and conditions is not None:
        for cond in conditions:
            for f in cond.get("json_fields") or []:
                m = re.search('"' + re.escape(f) + r'"\s*:\s*([0-9eE.+-]+)', text)
                try:
                    cv = float(m.group(1)) if m else 0.0
                except ValueError:
                    cv = 0.0
                if cv != 0 or f'"{f}"' in text:
                    break
            else:
                return False
            if not _crossed(cv, cond.get("operator") or ">", float(cond.get("value") or 0)):
                return False
        return True
    return _crossed(v, op, threshold)


def _fires(row: dict, frame: dict) -> bool:
    return (_safety_fires if row.get("category") == "safety" else _maintenance_fires)(row, frame)


# ── ordinary frames from the real simulator ───────────────────────────────────

def _ordinary_frames() -> list[dict]:
    """2,000 driving frames on 40 trips and the parked frames of 8 charge stops, seeded,
    safety rate 0 and no injected event: a healthy vehicle's telemetry."""
    random.seed(20261016)
    frames: list[dict] = []
    sim = _d1._sim(safety_rate=0.0)
    for _ in range(40):
        vs = rts.VehicleState()
        vs.route = [{"lat": 47.6 + i * 1e-3, "lng": -122.33} for i in range(60)]
        vs.route_index = 1
        vs.trip_started = vs.engine_on = True
        vs.current_trip_id, vs.current_driver_id = "TRIP-1", "DRV-1"
        for _i in range(50):
            with contextlib.redirect_stdout(io.StringIO()):
                frames.append(sim.generate_telemetry_data(_d1._EV, vs, False))
    for _ in range(8):
        got, _out = _d1._run_charge_stop(_d1._sim(safety_rate=0.0),
                                        _d1._state_after_completed_trip(), duration_s=600)
        frames.extend(got)
    return frames


_FRAMES: list = []


def _frames() -> list[dict]:
    if not _FRAMES:
        _FRAMES.extend(_ordinary_frames())
    return _FRAMES


def _fire_count(row: dict) -> int:
    return sum(1 for f in _frames() if _fires(row, f))


class TestHarnessSeesTheDefect(unittest.TestCase):
    """Without these, a 'never fires' result could mean the frames or models are blind."""

    def test_the_ordinary_frames_carry_the_fields_that_raised_each_row(self):
        for eid, field in LIVE_TRIGGERS.items():
            with self.subTest(eid=eid):
                ones = sum(1 for f in _frames() if f.get(field) == 1)
                self.assertGreater(ones, 0, f"no ordinary frame has {field}=1")

    def test_the_live_rows_fire_on_ordinary_frames(self):
        live = _live_rows()
        for eid in FAULT_FIELDS:
            with self.subTest(eid=eid):
                self.assertGreater(_fire_count(live[eid]), 0, f"{eid} as live never fires")


class TestOperatorModel(unittest.TestCase):
    """The models read ``abs>`` as the Java does (3D.4 U4c): SafetyProcessor compares |value|, EventCatalogEvaluator
    doesn't know it (mutant: ``abs>`` dropped from _crossed, or read as ``>`` -> caught)."""

    def test_safety_reads_abs_gt_as_the_magnitude(self):
        for v, want in ((-3.5, True), (3.5, True), (-2.9, False), (3.0, False), (-3.0, False)):
            with self.subTest(value=v):
                self.assertIs(_crossed(v, "abs>", 3.0), want)

    def test_the_seeded_lane_change_fires_on_a_right_hand_change(self):
        row = _seed_rows()["safety.unsafe_lane_change"]
        self.assertTrue(_safety_fires(row, {"lateralG": -3.5, "turn_signal": 0, "speed": 80.0}))

    def test_maintenance_does_not_know_abs_gt(self):
        row = {"threshold_operator": "abs>", "threshold_value": 3, "json_fields": ["x"]}
        self.assertFalse(_maintenance_fires(row, {"x": -5.0, "ignitionOn": 1}))


class TestNoFaultRowFiresOnAnOrdinaryFrame(unittest.TestCase):

    def _check(self, rows: dict, source: str):
        for eid, field in FAULT_FIELDS.items():
            with self.subTest(source=source, eid=eid):
                row = rows[eid]
                self.assertEqual(row.get("json_fields"), [field], f"{source} {eid}")
                self.assertEqual(_fire_count(row), 0, f"{source} {eid} fires on ordinary frames")

    def test_what_align_apply_writes_over_the_live_rows(self):
        """`align_event_catalog_signals.py --apply` (the writer that put the aliases live)
        rewrites the live rows to this."""
        live = _live_rows()
        self._check({eid: align._compute_desired(live[eid], align.DESIRED[eid])
                     for eid in FAULT_FIELDS}, "align over live")
        for eid in FAULT_FIELDS:
            self.assertTrue(align._diff(live[eid], align._compute_desired(live[eid], align.DESIRED[eid])),
                            f"align --apply would leave {eid} as it is live")

    def test_a_fresh_stage_seeded_then_aligned(self):
        """A new stage: seed_event_catalog.py's rows, then the aligner."""
        seeded = _seed_rows()
        self._check({eid: seeded[eid] for eid in FAULT_FIELDS}, "seed")
        self._check({eid: align._compute_desired(seeded[eid], align.DESIRED[eid])
                     for eid in FAULT_FIELDS}, "seed + align")

    def test_the_catalog_json(self):
        self._check(_json_rows(), "event-catalog.json")

    def test_the_rows_keep_their_code_operator_and_threshold(self):
        """Only json_fields change: the fault still means the field equals 1."""
        live = _live_rows()
        for eid in FAULT_FIELDS:
            new = align._compute_desired(live[eid], align.DESIRED[eid])
            with self.subTest(eid=eid):
                for key in ("dtc_code", "threshold_operator", "category", "severity",
                            "condition_type"):
                    self.assertEqual(new.get(key), live[eid].get(key), key)
                self.assertEqual(Decimal(str(new["threshold_value"])), Decimal("1"))
                self.assertEqual(align.DESIRED[eid].get("op"), "=")
                self.assertEqual(align.DESIRED[eid].get("val"), Decimal("1"))

    def test_the_json_carries_the_seeds_code_for_each_row(self):
        """Review B-S5: the JSON copy names the same DTC as the seed (none for antilock)."""
        seeded, documented = _seed_rows(), _json_rows()
        for eid in FAULT_FIELDS:
            with self.subTest(eid=eid):
                self.assertEqual(documented[eid].get("dtc_code"), seeded[eid].get("dtc_code"))


class TestAnInjectedFaultStillFires(unittest.TestCase):
    """The simulator's catalog driver injects a fault by setting the row's json_fields
    (event_catalog_driver.compute_degradation_targets, then generate_telemetry_data). With
    only the dedicated field, an injected fault must still reach the evaluator."""

    def test_each_fixed_row_fires_when_the_simulator_injects_it(self):
        live = _live_rows()
        for eid in FAULT_FIELDS:
            row = align._compute_desired(live[eid], align.DESIRED[eid])
            fake = MagicMock()
            fake.resource.return_value.Table.return_value.scan.return_value = {"Items": [row]}
            with patch.object(event_catalog_driver.boto3, "Session", return_value=fake), \
                 contextlib.redirect_stdout(io.StringIO()):
                driver = event_catalog_driver.EventCatalogDriver(region="us-west-2", stage="test")
                driver.set_active_events([eid])
            sim = _d1._sim(safety_rate=0.0)
            sim.degradation_targets = driver.compute_degradation_targets()
            vs = rts.VehicleState()
            vs.route = [{"lat": 47.6 + i * 1e-3, "lng": -122.33} for i in range(60)]
            vs.route_index = 1
            vs.trip_started = vs.engine_on = True
            vs.current_trip_id, vs.current_driver_id = "TRIP-1", "DRV-1"
            random.seed(1)
            with contextlib.redirect_stdout(io.StringIO()):
                frames = [sim.generate_telemetry_data(_d1._EV, vs, False) for _ in range(20)]
            with self.subTest(eid=eid):
                self.assertTrue(any(_fires(row, f) for f in frames),
                                f"an injected {eid} never fires")
                self.assertTrue(all(f.get(FAULT_FIELDS[eid]) == 1 for f in frames))


if __name__ == "__main__":
    unittest.main()
