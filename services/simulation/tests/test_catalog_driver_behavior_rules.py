# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Driver-behaviour safety rules fire on unsafe frames and only on them.

Issue 2026-10-20-safety-rules-without-json-fields. The live catalog's harsh braking,
harsh acceleration, harsh cornering, speeding, lane departure, AEB and phone-use rows
had no ``json_fields``, so SafetyProcessor skipped them and the simulator's catalog
driver injected nothing. The aligner's DESIRED rows (what ``--apply`` writes) now name
one field both telemetry paths carry, with a threshold in that field's unit.

How the property is checked:
- Rows are evaluated with the Python model of ``SafetyProcessor.evaluateRule`` in
  ``test_catalog_ordinary_fields`` (written from the Java, including its "first field
  present decides" rule and the signal catalog's alternates).
- Frames: real staging telemetry rows (fixture, FWE and MQTT-direct, read 2026-10-20),
  and healthy frames from the real simulator at safety rate 0.
- The harness is shown able to see the defect: the old aliases fire on ordinary live
  frames, and the old injection target never crosses a negative threshold.

Run from services/:  python -m pytest simulation/tests/test_catalog_driver_behavior_rules.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import random
import sys
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

from boto3.dynamodb.types import TypeDeserializer

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import test_catalog_ordinary_fields as base  # noqa: E402  (paths, sim, evaluator model)

rts, align, event_catalog_driver, _d1 = base.rts, base.align, base.event_catalog_driver, base._d1

_FIX = os.path.join(_HERE, "fixtures")

#: The rows this issue switches on, and the one field each must read.
DESIGN = {
    "safety.harsh_braking": ("deceleration", "<", Decimal("-3.9")),
    "safety.harsh_acceleration": ("acceleration", ">", Decimal("3.5")),
    "safety.harsh_cornering": ("harsh_turn", ">", Decimal("45")),   # deg/s (signal 120), issue 2026-12-15
    "safety.speeding": ("speed", ">", Decimal("104.61")),   # km/h (65 mph), VSS 6.1 U4a
    "safety.lane_departure": ("lane_departure_warn", "=", Decimal("1")),
    "safety.aeb_activation": ("aeb_act", "=", Decimal("1")),
    "safety.phone_usage": ("phone_use", "=", Decimal("1")),
}

#: Bands the simulator's forced unsafe events use (realtime_telemetry_simulator: hard
#: braking -4.0..-8.0 m/s², harsh accel 3.8..5.5, harsh cornering 5.0..7.0 m/s² lateral). Ordinary
#: driving in the live rows stays well inside them (decel >= -2.3, accel <= 2.6,
#: cornering <= 1.5 m/s²). Cornering is judged on the capture's lateral acceleration
#: (``_HARSH_TURN_MPS2``), which ``_live_frames`` turns into the yaw rate harsh_turn now carries.
FORCED = {
    "safety.harsh_braking": lambda f: f.get("deceleration", 0) <= -4.0,
    "safety.harsh_acceleration": lambda f: f.get("acceleration", 0) >= 3.8,
    "safety.harsh_cornering": lambda f: f.get("_HARSH_TURN_MPS2", 0) >= 5.0,
}

#: Fields that are 1 on every live frame: "feature on" flags, not events. aeb_active is
#: FWE's retired name (D10) kept as a denylist entry: no row may go back to reading it.
ALWAYS_ON = ("aeb_active", "aebIsActive", "stabControlActive", "stability_control")

#: Flags the simulator raises at random whatever the safety rate
#: (realtime_telemetry_simulator.py frame build: abs_act 0.5%, esc_act 0.3%,
#: airbag_warn 0.01% of frames).
RANDOM_FLAGS = ("abs_act", "esc_act", "airbag_warn")

#: DESIRED rows that read one of those flags on purpose: the simulator's random airbag
#: fault is deliberate (issue 2026-10-16-event-catalog-ordinary-field-faults).
DELIBERATE_RANDOM = {"safety.airbag_warning": "airbag_warn"}


def _live_rows() -> dict:
    deser = TypeDeserializer()
    doc = json.load(open(os.path.join(_FIX, "event_catalog_live_safety_rows_2026-10-20.json")))
    rows = [{k: deser.deserialize(v) for k, v in r.items()} for r in doc["rows"]]
    return {r["event_id"]: r for r in rows}


_SIGNAL_SEED = os.path.join(os.path.dirname(os.path.dirname(_HERE)), os.pardir,
                            "deployment", "scripts", "signal_catalog_seed.json")


def _retired_to_emitted() -> dict:
    """Retired json_field -> its ID's emitted field, from the D10 catalog seed (alias rows)."""
    rows = json.load(open(_SIGNAL_SEED))
    emit_by_id = {r["signal_id"]: r["emit_json_field"] for r in rows if r.get("emit_json_field")}
    return {r["json_field"]: emit_by_id[r["alias_of_signal_id"]] for r in rows
            if r.get("alias_of_signal_id") and r.get("json_field")
            and r["alias_of_signal_id"] in emit_by_id
            and r["json_field"] != emit_by_id[r["alias_of_signal_id"]]}


def _as_emitted_since_d10(frame: dict, renames: dict) -> dict:
    """An FWE record captured before VSS 6.1 D10, named as FWTelemetryProcessor names it now:
    one field per ID, the ID's emitted field, and the canonical's own sample kept when the
    record carries both (spec 2026-12-07-vss-6-1-signal-alignment D-10: the capture stays
    byte-identical, the test maps it at load time)."""
    out = {k: v for k, v in frame.items() if k not in renames}
    for old, new in renames.items():
        if old in frame and new not in out:
            out[new] = frame[old]
    return out


def _raw_live_frames() -> dict:
    """The capture as read on 2026-10-20 (pre-D10 FWE field names)."""
    return json.load(open(os.path.join(_FIX, "safety_telemetry_live_2026-10-20.json")))


def _as_yaw_rate_since_2026_12_15(frame: dict) -> dict:
    """A frame captured when ``harsh_turn`` carried the lateral acceleration (m/s²), with harsh_turn as the simulator
    fills it now: signal 120's yaw rate in deg/s (issue 2026-12-15-harsh-cornering-threshold-unit). The simulator's
    own conversion: a forced corner (>= 5 m/s²) at its corner speed, otherwise the frame's speed (mph in this
    2026-10-20 capture, before D11). The m/s² value is kept as ``_HARSH_TURN_MPS2``, which no rule reads."""
    if "harsh_turn" not in frame:
        return frame
    lat = float(frame["harsh_turn"])
    v = rts.HARSH_CORNER_SPEED_MPS if lat >= 5.0 else float(frame.get("speed", 0)) * 0.44704
    return dict(frame, harsh_turn=rts.harsh_turn_yaw_rate_deg_s(lat, v), _HARSH_TURN_MPS2=lat)


def _live_frames() -> dict:
    frames = _raw_live_frames()
    renames = _retired_to_emitted()
    frames["fwe"] = [_as_emitted_since_d10(f, renames) for f in frames["fwe"]]
    for path in ("fwe", "mqtt"):
        frames[path] = [_as_yaw_rate_since_2026_12_15(f) for f in frames[path]]
    return frames


def _designed(eid: str) -> dict:
    return align._compute_desired(_live_rows()[eid], align.DESIRED[eid])


_BASE_CROSSED = base._crossed


def _safety_eval_op(value: float, op: str, threshold: float) -> bool:
    """SafetyProcessor.evalOp: the shared model's operators plus ``abs>`` (|value| > threshold, 3D.4 U4c), which only
    the safety path knows. Unknown operators are false, as in the Java."""
    if op == "abs>":
        return abs(value) > threshold
    return _BASE_CROSSED(value, op, threshold)


def _fires(row: dict, frame: dict) -> bool:
    """base._safety_fires with SafetyProcessor.evalOp's operator set (the shared ``_crossed`` also models
    EventCatalogEvaluator, which has no ``abs>``)."""
    base._crossed = _safety_eval_op
    try:
        return base._safety_fires(row, frame)
    finally:
        base._crossed = _BASE_CROSSED


#: The FWE record's field <- the simulator frame key FleetWise decodes it from (the
#: former default decoder manifest's signal decoders mapped to cms-fleet.dbc, read 2026-10-20).
FWE_FIELD_SOURCE = {
    "deceleration": "deceleration2",
    "acceleration": "acceleration2",
    "harsh_turn": "safetyHarshTurn",
    "speed": "speed",
    "lane_departure_warn": "laneDepartWarning",
    "aeb_act": "aeb_act",
    "phone_use": "driverPhone",
    # Signal 127 (Vehicle.Acceleration.Lateral, m/s^2, signed): FWE decodes it from frame 447 AccelerationLateral,
    # which the simulator fills from `lateralAccel` (frame 321 LateralG is _NOT_DECODED). The lateral rules read it.
    "lateralG": "lateralAccel",
}


def _fwe_view(frame: dict) -> dict:
    """The fields of a simulator frame as FWTelemetryProcessor names them."""
    return {f: frame[k] for f, k in FWE_FIELD_SOURCE.items() if k in frame}


def _healthy_frames() -> list[dict]:
    random.seed(20261020)
    frames: list[dict] = []
    sim = _d1._sim(safety_rate=0.0)
    for _ in range(30):
        vs = rts.VehicleState()
        vs.safety_rate = 0.0        # VehicleState defaults to 1.0: forced unsafe frames
        vs.route = [{"lat": 47.6 + i * 1e-3, "lng": -122.33} for i in range(60)]
        vs.route_index = 1
        vs.trip_started = vs.engine_on = True
        vs.current_trip_id, vs.current_driver_id = "TRIP-1", "DRV-1"
        for _i in range(40):
            with contextlib.redirect_stdout(io.StringIO()):
                # As the frame leaves the car: MQTT JSON in VSS 6.1 units (spec D11). The FWE
                # view's fields read the same values, since U1's decoder rows convert the CAN
                # signals with the same factors (only `speed` among them is converted).
                frames.append(rts.to_mqtt_vss_units(sim.generate_telemetry_data(_d1._EV, vs, False)))
    return frames


_HEALTHY: list = []


def _healthy() -> list[dict]:
    if not _HEALTHY:
        _HEALTHY.extend(_healthy_frames())
    return _HEALTHY


class TestTheDesignedRows(unittest.TestCase):

    def test_each_row_names_its_one_field_operator_and_threshold(self):
        for eid, (field, op, value) in DESIGN.items():
            row = _designed(eid)
            with self.subTest(eid=eid):
                self.assertEqual(row["json_fields"][0], field)
                self.assertEqual(row["threshold_operator"], op)
                self.assertEqual(Decimal(str(row["threshold_value"])), value)
                self.assertEqual(row["condition_type"], "simple")

    def test_align_would_change_every_designed_row_as_it_is_live(self):
        for eid in DESIGN:
            with self.subTest(eid=eid):
                self.assertTrue(align._diff(_live_rows()[eid], _designed(eid)))

    def test_no_row_reads_a_field_that_is_on_in_every_frame(self):
        for eid, spec in align.DESIRED.items():
            if not eid.startswith("safety."):
                continue
            with self.subTest(eid=eid):
                fields = set(spec.get("simple") or [])
                for patch_ in spec.get("composite") or []:
                    fields |= set(patch_["json_fields"])
                self.assertFalse(fields & set(ALWAYS_ON), f"{eid} reads {fields & set(ALWAYS_ON)}")

    def test_collision_detected_never_reads_the_forward_collision_warning(self):
        """That row carries U3000_CRASH (AVX P0, the 911 directive); fcw_warning is 1 on
        ordinary frames."""
        # Held closed since prompt 185 (_lib/event_gate_holds.GATE_HELD_CLOSED): no fields at all, so nothing arms it.
        self.assertIn("safety.collision_detected", align.GATE_HELD_CLOSED)
        self.assertNotIn("simple", align.DESIRED["safety.collision_detected"])
        frames = _live_frames()
        row = _designed("safety.collision_detected")
        self.assertNotIn("json_fields", row)
        for path in ("fwe", "mqtt"):
            self.assertEqual(sum(_fires(row, f) for f in frames[path]), 0, path)


class TestLiveFrames(unittest.TestCase):
    """Real staging rows: forced unsafe frames fire, ordinary ones do not."""

    def test_the_old_aliases_fire_on_ordinary_live_frames(self):
        """Harness check: harsh_brk / performanceHarshBraking (the old DESIRED aliases,
        threshold 0.3) fire on frames whose braking is ordinary. Reads the raw pre-D10
        capture on purpose: performanceHarshBraking is the retired FWE name the old row read."""
        old = dict(_live_rows()["safety.harsh_braking"],
                   json_fields=["performanceHarshBraking"], threshold_operator=">",
                   threshold_value="0.3")
        ordinary = [f for f in _raw_live_frames()["fwe"] if f["deceleration"] > -2.5]
        self.assertGreater(sum(_fires(old, f) for f in ordinary), 0)

    def test_driving_rules_fire_exactly_on_the_forced_frames(self):
        frames = _live_frames()
        for eid, forced in FORCED.items():
            row = _designed(eid)
            for path in ("fwe", "mqtt"):
                with self.subTest(eid=eid, path=path):
                    want = [i for i, f in enumerate(frames[path]) if forced(f)]
                    got = [i for i, f in enumerate(frames[path]) if _fires(row, f)]
                    self.assertTrue(want, f"no forced {eid} frame in the {path} fixture")
                    self.assertEqual(got, want)

    def test_flag_rules_fire_only_where_the_flag_is_set(self):
        frames = _live_frames()
        for eid in ("safety.lane_departure", "safety.aeb_activation", "safety.phone_usage"):
            row = _designed(eid)
            for path in ("fwe", "mqtt"):
                with self.subTest(eid=eid, path=path):
                    for f in frames[path]:
                        flag = next((f[k] for k in row["json_fields"] if k in f), 0)
                        self.assertEqual(_fires(row, f), flag == 1, f)

    def test_speeding_never_fires_on_the_live_frames(self):
        row = _designed("safety.speeding")
        frames = _live_frames()
        for path in ("fwe", "mqtt"):
            self.assertEqual(sum(_fires(row, f) for f in frames[path]), 0, path)


class TestHealthyFrames(unittest.TestCase):

    def test_no_designed_row_fires_on_a_healthy_simulator_frame(self):
        frames = _healthy()
        self.assertTrue(any(f.get("speed", 0) > 0 for f in frames))
        for eid in DESIGN:
            for view, xs in (("mqtt", frames), ("fwe", [_fwe_view(f) for f in frames])):
                with self.subTest(eid=eid, path=view):
                    self.assertEqual(sum(_fires(_designed(eid), f) for f in xs), 0)

    def _aligned_rows(self):
        """(eid, source, row) for every DESIRED safety row, aligned the way --apply would
        write it over the live staging row and over a fresh stage's seeded row (the
        fixture holds only some live rows)."""
        live, seeded = _live_rows(), base._seed_rows()
        safety = sorted(e for e in align.DESIRED if e.startswith("safety."))
        self.assertGreater(len(safety), len(DESIGN))
        out = []
        for eid in safety:
            sources = [(n, rows[eid]) for n, rows in (("live", live), ("seed", seeded)) if eid in rows]
            self.assertTrue(sources, f"{eid}: no live or seeded row to align")
            out += [(eid, n, align._compute_desired(r, align.DESIRED[eid])) for n, r in sources]
        return out

    @staticmethod
    def _views(row: dict, frames: list[dict]):
        """The MQTT frames, plus the FleetWise view when the row reads a field that view
        carries (``_fwe_view`` maps the seven designed fields and ``lateralG``; for other rows an
        FWE subtest would check nothing)."""
        yield "mqtt", frames
        if set(row.get("json_fields") or []) & set(FWE_FIELD_SOURCE):
            yield "fwe", [_fwe_view(f) for f in frames]

    def test_no_desired_safety_row_fires_on_a_healthy_or_randomly_flagged_frame(self):
        """Every safety row the aligner can write, not only this issue's seven, because an
        unscoped ``--apply`` writes all of DESIRED (review 2026-10-26, W on cdecae1c5:
        safety.esc_activation read esc_act, which the simulator raises at random).

        Seed-independent: besides the healthy frames, each of the simulator's
        rate-independent random flags is set to 1 on copies of them, so a row reading a
        rare random flag fails on every run, not only when the seed happens to raise it.
        The deliberate random airbag fault is exempt and pinned in the next test."""
        frames = _healthy()
        self.assertTrue(any(f.get("speed", 0) > 0 for f in frames))
        sets = [("healthy", frames)] + [
            (f"{flag}=1", [dict(f, **{flag: 1}) for f in frames[:100]]) for flag in RANDOM_FLAGS]
        for eid, source, row in self._aligned_rows():
            if eid in DELIBERATE_RANDOM:
                continue
            for label, xs in sets:
                for view, ys in self._views(row, xs):
                    with self.subTest(eid=eid, source=source, frames=label, path=view):
                        self.assertEqual(sum(_fires(row, f) for f in ys), 0)

    def test_the_deliberate_random_airbag_fault_fires_only_on_its_flag(self):
        """safety.airbag_warning reads airbag_warn, which the simulator raises at random on
        purpose (issue 2026-10-16-event-catalog-ordinary-field-faults keeps the mapping).
        It fires on a frame carrying the flag and on no healthy frame without it."""
        frames = _healthy()
        rows = [(e, s, r) for e, s, r in self._aligned_rows() if e in DELIBERATE_RANDOM]
        self.assertEqual({e for e, _, _ in rows}, set(DELIBERATE_RANDOM))
        for eid, source, row in rows:
            flag = DELIBERATE_RANDOM[eid]
            with self.subTest(eid=eid, source=source):
                self.assertTrue(all(_fires(row, dict(f, **{flag: 1})) for f in frames[:100]))
                self.assertEqual(sum(_fires(row, dict(f, **{flag: 0})) for f in frames), 0)

    def test_a_row_reading_a_random_flag_is_caught(self):
        """Positive control for the check above, independent of the seed: the row the
        aligner used to write for esc_activation fires on the esc_act=1 copies."""
        old = align._compute_desired(_live_rows()["safety.esc_activation"],
                                     {"simple": ["esc_act"], "op": ">", "val": Decimal("0")})
        flagged = [dict(f, esc_act=1) for f in _healthy()[:100]]
        self.assertEqual(sum(_fires(old, f) for f in flagged), len(flagged))


class TestUnsafeLaneChange(unittest.TestCase):
    """3D.4 U4c: unsafe_lane_change compares |lateralG| (signal 127, m/s^2, signed: left +, right -) with ``abs>`` 3,
    so a right-hand lane change counts too. Checked on the FWE record, the path that carries lateralG.

    The FWE view here adds ``turn_signal`` (signal 141's emitted field) from the frame's ``turn_signal_active``:
    ``FWE_FIELD_SOURCE`` does not map it, and without it the row's turn-signal condition is never present.

    Mutants: the seed's lateral operator back to ``>`` -> the right-hand case fails; ``abs>`` modelled as plain ``>``
    -> the right-hand case fails."""

    EID = "safety.unsafe_lane_change"

    def _rows(self):
        seeded = base._seed_rows()[self.EID]
        return [("seed", seeded), ("seed+align", align._compute_desired(seeded, align.DESIRED[self.EID]))]

    @staticmethod
    def _fwe_lane_frame(frame: dict) -> dict:
        view = _fwe_view(frame)
        view["turn_signal"] = int(bool(frame.get("turn_signal_active", 0)))
        return view

    def test_the_rule_compares_the_magnitude(self):
        for name, row in self._rows():
            with self.subTest(row=name):
                self.assertEqual(row["composite_condition"]["conditions"][0]["operator"], "abs>")

    def test_fires_on_a_right_hand_lane_change_without_a_signal(self):
        for name, row in self._rows():
            for lat in (-3.5, 3.5):
                with self.subTest(row=name, lateralG=lat):
                    self.assertTrue(_fires(row, {"lateralG": lat, "turn_signal": 0, "speed": 80.0}))

    def test_does_not_fire_below_the_threshold_or_with_a_signal(self):
        for name, row in self._rows():
            for frame in ({"lateralG": -2.9, "turn_signal": 0, "speed": 80.0},
                          {"lateralG": 2.9, "turn_signal": 0, "speed": 80.0},
                          {"lateralG": -3.5, "turn_signal": 1, "speed": 80.0},
                          {"lateralG": -3.5, "turn_signal": 0, "speed": 50.0}):
                with self.subTest(row=name, frame=frame):
                    self.assertFalse(_fires(row, frame))

    def test_does_not_fire_on_a_healthy_frame(self):
        frames = [self._fwe_lane_frame(f) for f in _healthy()]
        # The check sees something: fast frames with no signal, so only |lateralG| keeps the rule quiet.
        self.assertTrue(any(f.get("speed", 0) > 64.38 and f["turn_signal"] == 0 and "lateralG" in f for f in frames))
        for name, row in self._rows():
            with self.subTest(row=name):
                self.assertEqual(sum(_fires(row, f) for f in frames), 0)
            with self.subTest(row=name, healthy_lateral_scaled_to=-3.5):
                # The same frames with the largest healthy |lateralG| pushed past the threshold do fire: the harness
                # can see a right-hand lane change on these frames.
                pushed = [dict(f, lateralG=-3.5) for f in frames if f.get("speed", 0) > 64.38 and f["turn_signal"] == 0]
                self.assertGreater(sum(_fires(row, f) for f in pushed), 0)


class TestInjection(unittest.TestCase):
    """The simulator's catalog driver drives each designed row's field across it."""

    def _inject(self, eid: str) -> list[dict]:
        row = _designed(eid)
        fake = MagicMock()
        fake.resource.return_value.Table.return_value.scan.return_value = {"Items": [row]}
        with patch.object(event_catalog_driver.boto3, "Session", return_value=fake), \
             contextlib.redirect_stdout(io.StringIO()):
            driver = event_catalog_driver.EventCatalogDriver(region="us-west-2", stage="test")
            driver.set_active_events([eid])
        sim = _d1._sim(safety_rate=0.0)
        sim.event_catalog_driver = driver     # as main() and the presence loop wire it
        sim.event_tick = 0                    # a fresh container's first scenario trip
        sim.degradation_targets = driver.compute_degradation_targets()
        vs = rts.VehicleState()
        vs.safety_rate = 0.0
        vs.route = [{"lat": 47.6 + i * 1e-3, "lng": -122.33} for i in range(60)]
        vs.route_index = 1
        vs.trip_started = vs.engine_on = True
        vs.current_trip_id, vs.current_driver_id = "TRIP-1", "DRV-1"
        random.seed(1)
        with contextlib.redirect_stdout(io.StringIO()):
            # In VSS 6.1 units as emitted (spec D11), as _healthy_frames.
            return [rts.to_mqtt_vss_units(sim.generate_telemetry_data(_d1._EV, vs, False))
                    for _ in range(25)]

    def test_each_designed_row_fires_when_the_simulator_injects_it(self):
        for eid in DESIGN:
            with self.subTest(eid=eid):
                frames = self._inject(eid)
                self.assertTrue(any(_fires(_designed(eid), f) for f in frames),
                                f"an injected {eid} never fires")

    def test_an_injected_event_fires_from_the_first_frames(self):
        """A 15-tick ramp outlasts a short trip (a 15-point route at 15 s a frame), so
        the injected value must cross on the first frames, not the last, on both the
        MQTT frame and the keys FleetWise decodes."""
        for eid in DESIGN:
            frames = self._inject(eid)[:3]
            for view, xs in (("mqtt", frames), ("fwe", [_fwe_view(f) for f in frames])):
                with self.subTest(eid=eid, path=view):
                    self.assertTrue(all(_fires(_designed(eid), f) for f in xs),
                                    f"an injected {eid} does not fire on the first 3 {view} frames")

    def test_gradual_degradations_still_ramp(self):
        """Only safety events and flags are instant: a maintenance '<' target on a field
        the frame carries ramps in over 15 ticks (review 2026-10-26, W on 34a42b942: the
        earlier body only checked instant_fields() and used a field that skips the ramp).
        oilPressure is on every frame (25-45 psi with the engine on) and isn't a
        VehicleState field, so it goes through the ramp."""
        row = {"event_id": "maintenance.low_oil_pressure", "category": "maintenance",
               "json_fields": ["oilPressure"], "threshold_operator": "<",
               "threshold_value": Decimal("103.42"), "condition_type": "simple"}  # kPa (15 PSI)
        fake = MagicMock()
        fake.resource.return_value.Table.return_value.scan.return_value = {"Items": [row]}
        with patch.object(event_catalog_driver.boto3, "Session", return_value=fake), \
             contextlib.redirect_stdout(io.StringIO()):
            driver = event_catalog_driver.EventCatalogDriver(region="us-west-2", stage="test")
            driver.set_active_events(["maintenance.low_oil_pressure"])
        self.assertEqual(driver.instant_fields(), set())

        def frames_for(targets: dict) -> list[dict]:
            sim = _d1._sim(safety_rate=0.0)
            sim.event_catalog_driver = driver
            sim.event_tick = 0
            sim.degradation_targets = targets
            vs = rts.VehicleState()
            vs.safety_rate = 0.0
            vs.route = [{"lat": 47.6 + i * 1e-3, "lng": -122.33} for i in range(60)]
            vs.route_index = 1
            vs.trip_started = vs.engine_on = True
            vs.current_trip_id, vs.current_driver_id = "TRIP-1", "DRV-1"
            random.seed(1)
            with contextlib.redirect_stdout(io.StringIO()):
                # An ICE car: an EV sends no oilPressure (critical events stage 2 T2.3).
                return [sim.generate_telemetry_data(dict(_d1._EV, fuelType="gasoline"), vs, False)
                        for _ in range(20)]

        targets = driver.compute_degradation_targets()
        # The driver's target is in the rule's unit (kPa); the frame is PSI until the MQTT
        # emit converts it (spec D11), so the ramp heads for the target in PSI.
        self.assertAlmostEqual(targets["oilPressure"], 103.42 * 0.7)
        target = rts.vss_unconvert("55", targets["oilPressure"])
        self.assertAlmostEqual(target, 103.42 * 0.7 / 6.894757293168361)
        # The same seed with no target gives each frame's own base value, so the check
        # below holds for any seed (the frame draws a fresh 25-45 psi base every tick).
        base_values = [f["oilPressure"] for f in frames_for({})]
        values = [f["oilPressure"] for f in frames_for(targets)]
        self.assertTrue(all(25.0 <= b <= 45.0 for b in base_values), base_values)
        want = [round(b + (target - b) * min(1.0, i / 15), 1) for i, b in enumerate(base_values)]
        self.assertEqual(values, want)
        # The shape that matters: untouched at tick 0, part-way at tick 7, at the target
        # from tick 15 on.
        self.assertEqual(values[0], base_values[0])
        self.assertNotIn(values[7], (base_values[7], round(target, 1)))
        self.assertEqual(values[15:], [round(target, 1)] * 5)

    def test_a_negative_threshold_gets_a_target_beyond_it(self):
        drv = event_catalog_driver
        self.assertLess(drv._crossing_target("<", -3.9), -3.9)
        self.assertGreater(drv._crossing_target(">", -1.0), -1.0)

    def test_positive_thresholds_keep_the_old_targets(self):
        drv = event_catalog_driver
        self.assertAlmostEqual(drv._crossing_target("<", 20.0), 20.0 * 0.7)
        self.assertAlmostEqual(drv._crossing_target(">", 3.5), 3.5 * 1.15)
        self.assertEqual(drv._crossing_target("=", 1.0), 1.0)


class TestFreshStage(unittest.TestCase):

    def test_seeded_rows_match_the_design_with_and_without_the_aligner(self):
        seeded = base._seed_rows()
        for eid, (field, op, value) in DESIGN.items():
            if eid == "safety.phone_usage":
                continue        # seeded composite (phone AND moving); align makes it simple
            for label, row in (("seed", seeded[eid]),
                               ("seed + align", align._compute_desired(seeded[eid], align.DESIRED[eid]))):
                with self.subTest(eid=eid, source=label):
                    self.assertEqual(row["json_fields"][0], field)
                    self.assertEqual(row["threshold_operator"], op)
                    self.assertEqual(Decimal(str(row["threshold_value"])), value)

    def test_a_seeded_row_is_injected_before_the_aligner_runs(self):
        """The seed names simple comparisons condition_type 'threshold'; the catalog
        driver must inject those as well, or a fresh stage's scenarios do nothing."""
        seeded = base._seed_rows()["safety.harsh_cornering"]
        self.assertEqual(seeded["condition_type"], "simple")
        row = dict(seeded, condition_type="threshold")
        fake = MagicMock()
        fake.resource.return_value.Table.return_value.scan.return_value = {"Items": [row]}
        with patch.object(event_catalog_driver.boto3, "Session", return_value=fake), \
             contextlib.redirect_stdout(io.StringIO()):
            driver = event_catalog_driver.EventCatalogDriver(region="us-west-2", stage="test")
            driver.set_active_events(["safety.harsh_cornering"])
        targets = driver.compute_degradation_targets()
        self.assertEqual(list(targets), ["harsh_turn"])
        self.assertAlmostEqual(targets["harsh_turn"], 45 * 1.15)


if __name__ == "__main__":
    unittest.main()
