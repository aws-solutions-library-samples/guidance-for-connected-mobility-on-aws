# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T4.1: ScenarioPlayer unit tests.

Covers: event placement, lead-in speed reached, skip rules M12,
determinism per seed, on_event fired once each, null first value,
track precedence over motion.
"""
from __future__ import annotations

import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM = os.path.dirname(_HERE)
_SERVICES = os.path.dirname(_SIM)
sys.path.insert(0, _SIM)
sys.path.insert(0, _SERVICES)

from scenarios.motion import RoutePlan                           # noqa: E402
from scenarios.player import ScenarioPlayer, timeline, _accel_interp  # noqa: E402

try:
    from _shared.sim_scenarios import (                          # type: ignore[import]
        load_library, STEADY_FIXED, MOTION_FQNS, TRACK_FQNS,
    )
except ImportError:
    from services._shared.sim_scenarios import (                 # type: ignore[import,no-redef]
        load_library, STEADY_FIXED, MOTION_FQNS, TRACK_FQNS,
    )

# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

EARTH_M_PER_DEG_LAT = 111_000.0
TICK_S = 15.0
STEP_S = 0.1


def _make_route(speed_mph: float, n_points: int = 40) -> list:
    """Straight-north route implying *speed_mph* at TICK_S per tick."""
    dist = speed_mph * 0.44704 * TICK_S
    lat_step = dist / EARTH_M_PER_DEG_LAT
    return [{"lat": 37.0 + i * lat_step, "lng": -122.0} for i in range(n_points)]


def _load_lib():
    from scenarios.can_binding import CanBinding                 # noqa: E402
    b = CanBinding()
    return load_library(signal_ranges=b.ranges())


# ---------------------------------------------------------------------------
# A minimal synthetic scenario with one event (for unit tests)
# ---------------------------------------------------------------------------

SYNTHETIC_DOC = {
    "schemaVersion": 1,
    "name": "test_event",
    "title": "Test event",
    "description": "Synthetic scenario for unit tests.",
    "minTripSeconds": 240,
    "motion": "route",
    "steady": {},
    "events": [
        {
            "name": "evt",
            "atTripFraction": 0.5,
            "entrySpeedMph": [30.0, 40.0],
            "leadInSeconds": 10.0,
            "durationSeconds": 3.0,
            "acceleration": {
                "keys": [
                    [0.0, 0.0],
                    [1.5, -4.0],
                    [3.0, 0.0],
                ],
            },
            "tracks": {
                "Vehicle.CMS.ADAS.AEB.Active": {
                    "interp": "step",
                    "keys": [[0.5, 1], [2.5, 0]],
                },
                "Vehicle.CMS.ADAS.FollowingDistance": {
                    "interp": "linear",
                    "keys": [[0.0, None], [1.5, 5.0], [3.0, 10.0]],
                },
            },
        }
    ],
}


class TestEventPlacement(unittest.TestCase):
    """Event startS / endS match spec D3 formula."""

    def _make_plan(self, n: int = 40) -> RoutePlan:
        return RoutePlan(points=_make_route(30.0, n), powertrain="ICE", tick_s=TICK_S)

    def test_event_start_at_fraction_of_trip(self):
        plan = self._make_plan(40)
        trip_s = (40 - 1) * TICK_S
        p = ScenarioPlayer(SYNTHETIC_DOC, plan, seed=42)
        evt = p.events[0]
        self.assertAlmostEqual(evt["startS"], 0.5 * trip_s, places=6)

    def test_event_end_equals_start_plus_duration(self):
        plan = self._make_plan(40)
        p = ScenarioPlayer(SYNTHETIC_DOC, plan, seed=42)
        evt = p.events[0]
        self.assertAlmostEqual(evt["endS"], evt["startS"] + 3.0, places=6)

    def test_trip_index_in_event_dict(self):
        plan = self._make_plan(40)
        p = ScenarioPlayer(SYNTHETIC_DOC, plan, seed=7, trip_index=2)
        self.assertEqual(p.events[0]["trip"], 2)

    def test_index_field_matches_position(self):
        plan = self._make_plan(40)
        p = ScenarioPlayer(SYNTHETIC_DOC, plan, seed=0)
        self.assertEqual(p.events[0]["index"], 0)


class TestLeadInSpeedReached(unittest.TestCase):
    """Speed near start of event should be close to entry speed (lead-in works)."""

    def test_speed_approaches_entry_speed_during_event(self):
        plan = RoutePlan(points=_make_route(30.0, 40), powertrain="ICE", tick_s=TICK_S)
        trip_s = (40 - 1) * TICK_S   # 585 s
        p = ScenarioPlayer(SYNTHETIC_DOC, plan, seed=1)
        p.seed_first_tick({})

        evt = p.events[0]
        entry_mph = evt["entrySpeedMph"]
        start_s = evt["startS"]

        t = 0.0
        speed_at_start = None
        while t < trip_s:
            vals = p.advance(STEP_S)
            # Record speed just before the event starts (within one step)
            if abs(t - start_s) < STEP_S + 0.01:
                speed_at_start = vals.get("Vehicle.Speed")
            t += STEP_S

        self.assertIsNotNone(speed_at_start)
        # Speed should be within 15 mph of target (lead-in of 10 s is short)
        self.assertAlmostEqual(speed_at_start, entry_mph, delta=15.0,
                               msg=f"speed {speed_at_start:.1f} not near entry {entry_mph:.1f} mph")


class TestSkipRuleM12(unittest.TestCase):
    """Events placed too early or too late are skipped (spec M12)."""

    def _make_early_doc(self):
        """Event where lead_in_start < 90 s: fraction=0.1 → start=58.5, lead_in_start=48.5."""
        import copy
        doc = copy.deepcopy(SYNTHETIC_DOC)
        doc["events"][0]["atTripFraction"] = 0.1   # 0.1 * 585 = 58.5; 58.5 - 10 = 48.5 < 90
        return doc

    def _make_late_doc(self):
        """Event where end + 30 > trip_s: fraction=0.95 → start=555.75, end=558.75, +30=588.75 > 585."""
        import copy
        doc = copy.deepcopy(SYNTHETIC_DOC)
        doc["events"][0]["atTripFraction"] = 0.95
        return doc

    def test_early_event_skipped_with_reason(self):
        plan = RoutePlan(points=_make_route(30.0, 40), powertrain="ICE", tick_s=TICK_S)
        p = ScenarioPlayer(self._make_early_doc(), plan, seed=1)
        self.assertTrue(p.events[0]["skipped"])
        self.assertIn("reason", p.events[0])
        self.assertIn("90", p.events[0]["reason"])

    def test_late_event_skipped_with_reason(self):
        plan = RoutePlan(points=_make_route(30.0, 40), powertrain="ICE", tick_s=TICK_S)
        p = ScenarioPlayer(self._make_late_doc(), plan, seed=1)
        self.assertTrue(p.events[0]["skipped"])
        self.assertIn("reason", p.events[0])

    def test_valid_event_not_skipped(self):
        plan = RoutePlan(points=_make_route(30.0, 40), powertrain="ICE", tick_s=TICK_S)
        p = ScenarioPlayer(SYNTHETIC_DOC, plan, seed=1)
        self.assertFalse(p.events[0]["skipped"])

    def test_skipped_event_does_not_fire_callbacks(self):
        plan = RoutePlan(points=_make_route(30.0, 40), powertrain="ICE", tick_s=TICK_S)
        doc = self._make_early_doc()
        p = ScenarioPlayer(doc, plan, seed=1)
        p.seed_first_tick({})
        fired = []
        p.on_event(lambda kind, ev: fired.append(kind))
        trip_s = (40 - 1) * TICK_S
        t = 0.0
        while t < trip_s:
            p.advance(STEP_S)
            t += STEP_S
        self.assertEqual(fired, [], "skipped event must not fire callbacks")

    def test_m12_mutant_detection(self):
        """MUTANT check: if skip rule removed, early event must NOT appear as not-skipped.

        This test verifies the skip rule is enforced by checking that a scenario
        with lead_in_start < 90 s is skipped.  A mutant that drops the 90 s check
        would cause this test to fail.
        """
        plan = RoutePlan(points=_make_route(30.0, 40), powertrain="ICE", tick_s=TICK_S)
        doc = self._make_early_doc()
        p = ScenarioPlayer(doc, plan, seed=1)
        # Must be skipped — if mutant removes the rule, skipped=False and this fails
        self.assertTrue(
            p.events[0]["skipped"],
            "M12 skip rule: event with lead-in start < 90 s must be skipped",
        )


class TestDeterminism(unittest.TestCase):
    """Same seed → identical timeline; different seed → different entry speed."""

    def _run(self, seed, n=40):
        plan = RoutePlan(points=_make_route(30.0, n), powertrain="ICE", tick_s=TICK_S)
        lib = _load_lib()
        rows = timeline(lib["hard_braking"], plan, seed=seed)
        return rows

    def test_same_seed_same_output(self):
        rows1 = self._run(seed=99)
        rows2 = self._run(seed=99)
        self.assertEqual(rows1, rows2)

    def test_different_seed_different_entry(self):
        plan = RoutePlan(points=_make_route(30.0, 40), powertrain="ICE", tick_s=TICK_S)
        lib = _load_lib()
        p1 = ScenarioPlayer(lib["hard_braking"], plan, seed=1)
        p2 = ScenarioPlayer(lib["hard_braking"], plan, seed=2)
        # Entry speeds drawn from the same range but with different seeds
        self.assertNotAlmostEqual(
            p1.events[0]["entrySpeedMph"],
            p2.events[0]["entrySpeedMph"],
            places=6,
        )

    def test_trip_index_affects_entry_speed(self):
        plan = RoutePlan(points=_make_route(30.0, 40), powertrain="ICE", tick_s=TICK_S)
        lib = _load_lib()
        p0 = ScenarioPlayer(lib["hard_braking"], plan, seed=42, trip_index=0)
        p1 = ScenarioPlayer(lib["hard_braking"], plan, seed=42, trip_index=1)
        self.assertNotAlmostEqual(
            p0.events[0]["entrySpeedMph"],
            p1.events[0]["entrySpeedMph"],
            places=6,
        )


class TestOnEventOnceEach(unittest.TestCase):
    """on_event('start') and on_event('end') fire exactly once per event."""

    def _run_full(self, doc, n=40, seed=1):
        plan = RoutePlan(points=_make_route(30.0, n), powertrain="ICE", tick_s=TICK_S)
        trip_s = (n - 1) * TICK_S
        p = ScenarioPlayer(doc, plan, seed=seed)
        p.seed_first_tick({})
        fired = []
        p.on_event(lambda kind, ev: fired.append((kind, ev["name"])))
        t = 0.0
        while t < trip_s:
            p.advance(STEP_S)
            t += STEP_S
        return fired

    def test_start_fires_once(self):
        fired = self._run_full(SYNTHETIC_DOC)
        starts = [k for k, _ in fired if k == "start"]
        self.assertEqual(len(starts), 1)

    def test_end_fires_once(self):
        fired = self._run_full(SYNTHETIC_DOC)
        ends = [k for k, _ in fired if k == "end"]
        self.assertEqual(len(ends), 1)

    def test_start_before_end(self):
        order = []
        plan = RoutePlan(points=_make_route(30.0, 40), powertrain="ICE", tick_s=TICK_S)
        trip_s = (40 - 1) * TICK_S
        p = ScenarioPlayer(SYNTHETIC_DOC, plan, seed=1)
        p.seed_first_tick({})
        p.on_event(lambda kind, ev: order.append(kind))
        t = 0.0
        while t < trip_s:
            p.advance(STEP_S)
            t += STEP_S
        self.assertEqual(order, ["start", "end"])

    def test_cruise_no_events_no_callbacks(self):
        lib = _load_lib()
        fired = self._run_full(lib["cruise"], n=20)
        self.assertEqual(fired, [])


class TestNullFirstValue(unittest.TestCase):
    """A track with null first value takes the motion value at event start."""

    def test_null_resolved_to_motion_value(self):
        """FollowingDistance track has null first key; it should output the
        motion model's value at event start, not None or 0."""
        plan = RoutePlan(points=_make_route(30.0, 40), powertrain="ICE", tick_s=TICK_S)
        trip_s = (40 - 1) * TICK_S
        p = ScenarioPlayer(SYNTHETIC_DOC, plan, seed=1)
        p.seed_first_tick({})

        evt = p.events[0]
        start_s = evt["startS"]

        # Collect FollowingDistance values during the event
        t = 0.0
        fd_during_event = []
        while t < trip_s:
            vals = p.advance(STEP_S)
            if start_s <= p._t_s <= evt["endS"]:
                fd_val = vals.get("Vehicle.CMS.ADAS.FollowingDistance")
                if fd_val is not None:
                    fd_during_event.append(fd_val)
            t += STEP_S

        self.assertGreater(len(fd_during_event), 0)
        # First value should be a sensible motion value (> 0), not 0 or None
        self.assertGreater(fd_during_event[0], 0.0,
                           "null first value must resolve to motion model's value (> 0)")


class TestTrackPrecedence(unittest.TestCase):
    """Active track value overrides motion model value (spec D5).

    MUTANT check: if track and motion are swapped, AEB would be driven by
    the motion model (which outputs 0 for AEB.Active, as it is not in MOTION_FQNS
    and not set by the motion model) rather than the track, and this test fails.
    """

    def test_track_overrides_motion_during_event(self):
        """Vehicle.CMS.ADAS.AEB.Active from track (1) must override motion (absent/0)."""
        plan = RoutePlan(points=_make_route(30.0, 40), powertrain="ICE", tick_s=TICK_S)
        trip_s = (40 - 1) * TICK_S
        p = ScenarioPlayer(SYNTHETIC_DOC, plan, seed=1)
        p.seed_first_tick({})

        evt = p.events[0]
        start_s = evt["startS"]
        # Track sets AEB=1 from t_in=0.5 to t_in=2.5
        aeb_one_start = start_s + 0.5
        aeb_one_end = start_s + 2.5

        t = 0.0
        aeb_during_track = []
        while t < trip_s:
            vals = p.advance(STEP_S)
            # Collect AEB values while track should be writing 1
            if aeb_one_start <= p._t_s - STEP_S <= aeb_one_end:
                aeb_during_track.append(vals.get("Vehicle.CMS.ADAS.AEB.Active"))
            t += STEP_S

        # At least some values should be 1 (track overrides motion)
        ones = [v for v in aeb_during_track if v == 1]
        self.assertGreater(len(ones), 0,
                           "Track must write AEB=1 during event; motion must not suppress it")

    def test_steady_fixed_outside_event(self):
        """STEADY_FIXED signals hold their quiet value outside any track."""
        plan = RoutePlan(points=_make_route(30.0, 40), powertrain="ICE", tick_s=TICK_S)
        trip_s = (40 - 1) * TICK_S
        p = ScenarioPlayer(SYNTHETIC_DOC, plan, seed=1)
        p.seed_first_tick({})

        evt = p.events[0]
        horn_outside = []
        t = 0.0
        while t < trip_s:
            vals = p.advance(STEP_S)
            # Horn.Active is STEADY_FIXED=0, not in any track
            if p._t_s < evt["startS"] or p._t_s > evt["endS"]:
                horn_outside.append(vals.get("Vehicle.Body.Horn.IsActive"))
            t += STEP_S

        non_zero = [v for v in horn_outside if v != 0]
        self.assertEqual(non_zero, [],
                         "STEADY_FIXED Horn.Active must be 0 outside any track")

    def test_track_precedence_mutant_detection_following_distance(self):
        """Track overrides motion for Vehicle.CMS.ADAS.FollowingDistance.

        FollowingDistance is in BOTH MOTION_FQNS and TRACK_FQNS.
        Inside the collision_avoidance event the track drives it to ~9 m at t_in=1.0 s,
        while the motion model at ~45 mph would give ~32 m.
        If motion wins over track (reversed precedence), following distance during the event
        stays near ~32 m; this test fails.

        MUTANT catch: a mutant that swaps motion over track would see FD >> 9 m here.
        """
        lib = _load_lib()
        plan = RoutePlan(points=_make_route(30.0, 40), powertrain="ICE", tick_s=TICK_S)
        p = ScenarioPlayer(lib["collision_avoidance"], plan, seed=1)
        p.seed_first_tick({})
        evt = p.events[0]  # one event in collision_avoidance
        trip_s = (40 - 1) * TICK_S

        # Collect FollowingDistance around t_in=1.0 s (where track sets 9.0 m)
        target_t = evt["startS"] + 1.0
        t = 0.0
        fd_at_track_active = None
        while t < trip_s:
            vals = p.advance(STEP_S)
            # Grab the value near t_in=1.0 s (track just wrote 9.0 m)
            if abs(p._t_s - target_t) < 0.3:
                fd_at_track_active = vals.get("Vehicle.CMS.ADAS.FollowingDistance")
            t += STEP_S

        self.assertIsNotNone(fd_at_track_active)
        # Track value is 9.0 m; motion at 45 mph is ~32 m.
        # If track wins (correct): fd ≈ 9 m (< 20 m).
        # If motion wins (mutant): fd ≈ 32 m (> 20 m) → test fails.
        self.assertLess(
            fd_at_track_active, 20.0,
            f"FollowingDistance {fd_at_track_active:.1f} m should be ~9 m from track "
            "(if motion overrides track, this will be ~32 m — mutant catch)",
        )

    def test_track_precedence_fcw_overrides_steady_fixed(self):
        """Track overrides STEADY_FIXED for Vehicle.CMS.ADAS.FCW.IsWarning.

        STEADY_FIXED has FCW=0; the collision_avoidance track sets FCW=1 from t_in=0.4.
        If STEADY_FIXED wins over track (reversed precedence), FCW stays 0 all trip.
        MUTANT catch: if steady_fixed is applied after tracks, FCW never rises.
        """
        lib = _load_lib()
        plan = RoutePlan(points=_make_route(30.0, 40), powertrain="ICE", tick_s=TICK_S)
        rows = timeline(lib["collision_avoidance"], plan, seed=1)
        fcw_values = [row.get("Vehicle.CMS.ADAS.FCW.IsWarning", 0) for row in rows]
        self.assertIn(1, fcw_values,
                      "FCW.IsWarning must rise to 1 inside collision_avoidance event; "
                      "if STEADY_FIXED overrides track this never happens (mutant catch)")


class TestTimelineFunction(unittest.TestCase):
    """timeline() produces one row per step through the full trip."""

    def test_row_count_matches_trip(self):
        plan = RoutePlan(points=_make_route(30.0, 20), powertrain="ICE", tick_s=TICK_S)
        trip_s = (20 - 1) * TICK_S
        lib = _load_lib()
        rows = timeline(lib["cruise"], plan, seed=0)
        expected = int(trip_s / STEP_S)
        # Allow ±1 for floating-point boundary
        self.assertAlmostEqual(len(rows), expected, delta=1)

    def test_rows_have_t_key(self):
        plan = RoutePlan(points=_make_route(30.0, 10), powertrain="ICE", tick_s=TICK_S)
        lib = _load_lib()
        rows = timeline(lib["cruise"], plan, seed=0)
        self.assertIn("t", rows[0])

    def test_first_row_t_is_zero(self):
        plan = RoutePlan(points=_make_route(30.0, 10), powertrain="ICE", tick_s=TICK_S)
        lib = _load_lib()
        rows = timeline(lib["cruise"], plan, seed=0)
        self.assertAlmostEqual(rows[0]["t"], 0.0, places=6)

    def test_rows_have_speed(self):
        plan = RoutePlan(points=_make_route(30.0, 10), powertrain="ICE", tick_s=TICK_S)
        lib = _load_lib()
        rows = timeline(lib["cruise"], plan, seed=0)
        for row in rows:
            self.assertIn("Vehicle.Speed", row)


def test_advance_splits_long_steps_into_short_ones():
    """Architect review: a 3 s overlay gap must give the same state as 30 steps of 0.1 s."""
    import scenarios.player as P
    from scenarios.motion import RoutePlan
    try:
        from _shared.sim_scenarios import load_library
    except ImportError:
        from services._shared.sim_scenarios import load_library
    doc = load_library()["collision_avoidance"]
    pts = [{"lat": 47.6 + i * 0.0018, "lng": -122.3} for i in range(40)]
    a = P.ScenarioPlayer(doc, RoutePlan(points=pts, powertrain="ICE"), seed=3)
    b = P.ScenarioPlayer(doc, RoutePlan(points=pts, powertrain="ICE"), seed=3)
    va = a.advance(3.0)
    for _ in range(30):
        vb = b.advance(0.1)
    assert abs(va["Vehicle.Speed"] - vb["Vehicle.Speed"]) < 1e-6


def test_doc_steady_overrides_the_quiet_default():
    import scenarios.player as P
    from scenarios.motion import RoutePlan
    try:
        from _shared.sim_scenarios import load_library
    except ImportError:
        from services._shared.sim_scenarios import load_library
    doc = dict(load_library()["cruise"])
    # Use a STEADY_FIRST_TICK signal (accepts any numeric value in steady; not restricted to quiet)
    doc["steady"] = {"Vehicle.CMS.Connectivity.OTA.IsUpdateAvailable": 1}
    pts = [{"lat": 47.6 + i * 0.0018, "lng": -122.3} for i in range(10)]
    p = P.ScenarioPlayer(doc, RoutePlan(points=pts, powertrain="EV"), seed=1)
    p.seed_first_tick({})
    v = p.advance(0.1)
    assert v["Vehicle.CMS.Connectivity.OTA.IsUpdateAvailable"] == 1
    assert v["Vehicle.CMS.ADAS.FCW.IsWarning"] == 0


# ---------------------------------------------------------------------------
# W6: advance(dt_s <= 0) returns current values without stepping
# ---------------------------------------------------------------------------

class TestAdvanceNonPositiveDt(unittest.TestCase):
    """ScenarioPlayer.advance(dt_s ≤ 0) returns current values without advancing (W6).

    MUTANT catch: remove the ``if dt_s <= 0`` guard in advance() →
    _advance_one(0.0) calls MotionModel.step(0.0) which raises ZeroDivisionError
    (or if the MotionModel guard is also removed, produces nonsense).
    """

    def _warm_player(self, n_steps: int = 50):
        """Return a player advanced n_steps * STEP_S from t=0."""
        plan = RoutePlan(points=_make_route(30.0, 40), powertrain="ICE", tick_s=TICK_S)
        p = ScenarioPlayer(SYNTHETIC_DOC, plan, seed=1)
        p.seed_first_tick({})
        for _ in range(n_steps):
            p.advance(STEP_S)
        return p

    def test_advance_zero_does_not_advance_time(self):
        """advance(0.0) returns values without advancing self._t_s."""
        p = self._warm_player()
        t_before = p._t_s
        vals = p.advance(0.0)
        self.assertEqual(p._t_s, t_before,
                         "advance(0.0): time must not change")
        self.assertIsInstance(vals, dict)
        self.assertIn("Vehicle.Speed", vals)

    def test_advance_negative_does_not_advance_time(self):
        """advance(-1.0) returns values without advancing self._t_s."""
        p = self._warm_player()
        t_before = p._t_s
        vals = p.advance(-1.0)
        self.assertEqual(p._t_s, t_before,
                         "advance(-1.0): time must not change")
        self.assertIsInstance(vals, dict)
        self.assertIn("Vehicle.Speed", vals)

    def test_advance_zero_steady_fixed_present(self):
        """advance(0.0) still writes STEADY_FIXED signals (AEB, FCW)."""
        p = self._warm_player()
        vals = p.advance(0.0)
        self.assertEqual(vals.get("Vehicle.CMS.ADAS.AEB.Active"), 0,
                         "advance(0.0): AEB.Active must be 0 (STEADY_FIXED)")
        self.assertEqual(vals.get("Vehicle.CMS.ADAS.FCW.IsWarning"), 0,
                         "advance(0.0): FCW.IsWarning must be 0 (STEADY_FIXED)")


# ---------------------------------------------------------------------------
# W8: min_route_length points places every event unskipped
# ---------------------------------------------------------------------------

class TestMinRouteLengthPlacesEventsUnskipped(unittest.TestCase):
    """Every library scenario played at exactly min_route_length(doc) has zero skips (W8).

    MUTANT catch: remove the ``+ 1`` in min_route_length() → trip_s =
    (n − 1) × 15 < minTripSeconds, so lead-in starts at < 90 s and the
    event is skipped.  This test fails.
    """

    def test_all_library_scenarios_no_skips_at_min_route_length(self):
        """At min_route_length points, every event in every library scenario is unskipped."""
        from scenarios.can_binding import CanBinding
        try:
            from _shared.sim_scenarios import load_library, min_route_length
        except ImportError:
            from services._shared.sim_scenarios import load_library, min_route_length

        b = CanBinding()
        lib = load_library(signal_ranges=b.ranges())

        failures = []
        for name, doc in lib.items():
            n = min_route_length(doc)
            route = _make_route(30.0, n)
            plan = RoutePlan(points=route, powertrain="ICE", tick_s=TICK_S)
            p = ScenarioPlayer(doc, plan, seed=1)
            skipped = [e for e in p.events if e["skipped"]]
            if skipped:
                failures.append(
                    f"{name} at {n} points: {len(skipped)} event(s) skipped — "
                    + ", ".join(e.get("reason", "?") for e in skipped)
                )

        if failures:
            self.fail(
                "Events skipped at min_route_length (W8 fix incomplete):\n"
                + "\n".join(failures)
            )


if __name__ == "__main__":
    unittest.main()
