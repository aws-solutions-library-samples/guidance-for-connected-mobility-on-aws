# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T4.1: Scenario believability tests (spec B8-B10, M3).

Runs all three library scenarios × ICE / HYBRID / EV × 5 seeds on
``timeline()`` and checks the B8-B10 properties.  Also loads a modified
copy of ``collision_avoidance.json`` (AEB rising at 1.3 s, after decel
crosses −4.5) and verifies the B8 ordering check **fails** (M3).
"""
from __future__ import annotations

import copy
import json
import os
import pathlib
import sys
import tempfile
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM = os.path.dirname(_HERE)
_SERVICES = os.path.dirname(_SIM)
sys.path.insert(0, _SIM)
sys.path.insert(0, _SERVICES)

from scenarios.can_binding import CanBinding                     # noqa: E402
from scenarios.motion import RoutePlan                           # noqa: E402
from scenarios.player import timeline                            # noqa: E402

try:
    from _shared.sim_scenarios import (                          # type: ignore[import]
        load_library, STEADY_FIXED, MOTION_FQNS, TRACK_FQNS,
    )
except ImportError:
    from services._shared.sim_scenarios import (                 # type: ignore[import,no-redef]
        load_library, STEADY_FIXED, MOTION_FQNS, TRACK_FQNS,
    )

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

EARTH_M_PER_DEG_LAT = 111_000.0
TICK_S = 15.0
STEP_S = 0.1
SEEDS = [1, 2, 3, 4, 5]
POWERTRAINS = ["ICE", "HYBRID", "EV"]
N_ROUTE_POINTS = 40          # (40-1) * 15 = 585 s trip
ROUTE_LENGTH_MPH = 30.0      # implied route speed for synthetic route

# B8 timing tolerances (seconds)
_B8_LEAD_TIME = 0.15     # AEB rises at least this long before decel crosses −4.5
_B8_FALL_TIME = 0.15     # AEB falls at least this long after decel recovers
_DECEL_THRESHOLD = -4.5  # m/s²


def _make_route(n: int = N_ROUTE_POINTS, speed_mph: float = ROUTE_LENGTH_MPH) -> list:
    dist = speed_mph * 0.44704 * TICK_S
    lat_step = dist / EARTH_M_PER_DEG_LAT
    return [{"lat": 37.0 + i * lat_step, "lng": -122.0} for i in range(n)]


def _load_lib():
    b = CanBinding()
    return load_library(signal_ranges=b.ranges())


LIBRARY = _load_lib()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get(row, fqn, default=0.0):
    return row.get(fqn, default)


def _run(scenario_name: str, powertrain: str, seed: int) -> list[dict]:
    plan = RoutePlan(points=_make_route(), powertrain=powertrain, tick_s=TICK_S)
    return timeline(LIBRARY[scenario_name], plan, seed=seed)


def _check_b8(rows: list[dict]) -> list[str]:
    """Return a list of B8 violation messages (empty = pass)."""
    errors = []

    aeb = [_get(r, "Vehicle.CMS.ADAS.AEB.Active") for r in rows]
    decel = [_get(r, "Vehicle.CMS.Deceleration") for r in rows]
    fcw = [_get(r, "Vehicle.CMS.ADAS.FCW.IsWarning") for r in rows]
    times = [r["t"] for r in rows]

    # Indices where decel < threshold
    decel_active = [i for i, d in enumerate(decel) if d < _DECEL_THRESHOLD]
    # Indices where AEB == 1
    aeb_active = [i for i, a in enumerate(aeb) if a == 1]
    # Indices where FCW == 1
    fcw_active = [i for i, f in enumerate(fcw) if f == 1]

    if not decel_active:
        # No deep deceleration: nothing to check
        return errors

    # --- Rule 1: AEB == 1 whenever decel < threshold, and speed > 5 mph ---
    for i in decel_active:
        if aeb[i] != 1:
            errors.append(f"B8: decel={decel[i]:.2f} at t={times[i]:.2f} but AEB={aeb[i]}")
        speed = _get(rows[i], "Vehicle.Speed")
        if speed <= 5.0:
            errors.append(
                f"B8: decel={decel[i]:.2f} at t={times[i]:.2f} but speed={speed:.2f} <= 5 mph"
            )

    if not aeb_active:
        errors.append("B8: decel < −4.5 exists but AEB never == 1")
        return errors

    # --- Rule 2: AEB rises ≥ _B8_LEAD_TIME before decel first crosses threshold ---
    t_aeb_first = times[aeb_active[0]]
    t_decel_first = times[decel_active[0]]
    if t_aeb_first > t_decel_first - _B8_LEAD_TIME:
        errors.append(
            f"B8: AEB rises at {t_aeb_first:.3f} s but decel crosses "
            f"threshold at {t_decel_first:.3f} s "
            f"(lead time {t_decel_first - t_aeb_first:.3f} s < {_B8_LEAD_TIME} s)"
        )

    # --- Rule 3: AEB falls ≥ _B8_FALL_TIME after decel last recovers ---
    t_aeb_last = times[aeb_active[-1]]
    t_decel_last = times[decel_active[-1]]
    if t_aeb_last < t_decel_last + _B8_FALL_TIME:
        errors.append(
            f"B8: AEB falls at {t_aeb_last:.3f} s but decel last active "
            f"at {t_decel_last:.3f} s "
            f"(trail time {t_aeb_last - t_decel_last:.3f} s < {_B8_FALL_TIME} s)"
        )

    # --- Rule 4: FCW rises before AEB ---
    if fcw_active:
        t_fcw_first = times[fcw_active[0]]
        if t_fcw_first >= t_aeb_first:
            errors.append(
                f"B8: FCW rises at {t_fcw_first:.3f} s, not before AEB at {t_aeb_first:.3f} s"
            )
    else:
        errors.append("B8: AEB active but FCW never rises")

    return errors


# ---------------------------------------------------------------------------
# B8 tests
# ---------------------------------------------------------------------------

class TestB8CollisionAvoidance(unittest.TestCase):
    """AEB / decel / FCW timing for collision_avoidance (spec B8)."""

    def test_b8_collision_avoidance_all_combos(self):
        failures = []
        for pt in POWERTRAINS:
            for seed in SEEDS:
                rows = _run("collision_avoidance", pt, seed)
                errs = _check_b8(rows)
                if errs:
                    failures.append(f"[{pt}/seed={seed}] " + "; ".join(errs))
        if failures:
            self.fail("\n".join(failures))

    def test_b8_aeb_zero_outside_collision_events(self):
        """AEB must be written (STEADY_FIXED) and 0 outside collision_avoidance events."""
        failures = []
        for pt in POWERTRAINS:
            for seed in SEEDS:
                from scenarios.player import ScenarioPlayer
                plan = RoutePlan(points=_make_route(), powertrain=pt, tick_s=TICK_S)
                doc = LIBRARY["collision_avoidance"]
                p = ScenarioPlayer(doc, plan, seed=seed)
                p.seed_first_tick({})
                evt = p.events[0]  # one event

                trip_s = (N_ROUTE_POINTS - 1) * TICK_S
                t = 0.0
                while t < trip_s:
                    vals = p.advance(STEP_S)
                    # AEB.Active must be written on every row (now in STEADY_FIXED)
                    if "Vehicle.CMS.ADAS.AEB.Active" not in vals:
                        failures.append(
                            f"[{pt}/seed={seed}] AEB.Active absent at t={p._t_s:.2f}"
                        )
                    else:
                        aeb = vals["Vehicle.CMS.ADAS.AEB.Active"]
                        t_now = p._t_s
                        outside = not (evt["startS"] <= t_now <= evt["endS"] + STEP_S)
                        if outside and aeb != 0:
                            failures.append(
                                f"[{pt}/seed={seed}] AEB={aeb} at t={t_now:.2f} outside event "
                                f"[{evt['startS']:.1f}, {evt['endS']:.1f}]"
                            )
                    t += STEP_S
        if failures:
            self.fail("\n".join(failures))

    def test_b8_decel_lt_threshold_only_inside_collision_events(self):
        """Decel < −4.5 only inside collision_avoidance events."""
        failures = []
        for pt in POWERTRAINS:
            for seed in SEEDS:
                from scenarios.player import ScenarioPlayer
                plan = RoutePlan(points=_make_route(), powertrain=pt, tick_s=TICK_S)
                doc = LIBRARY["collision_avoidance"]
                p = ScenarioPlayer(doc, plan, seed=seed)
                p.seed_first_tick({})
                evt = p.events[0]

                trip_s = (N_ROUTE_POINTS - 1) * TICK_S
                t = 0.0
                while t < trip_s:
                    vals = p.advance(STEP_S)
                    d = vals.get("Vehicle.CMS.Deceleration", 0)
                    t_now = p._t_s
                    in_event = (evt["startS"] - 0.5) <= t_now <= (evt["endS"] + STEP_S)
                    if d < _DECEL_THRESHOLD and not in_event:
                        failures.append(
                            f"[{pt}/seed={seed}] decel={d:.2f} at t={t_now:.2f} outside event"
                        )
                    t += STEP_S
        if failures:
            self.fail("\n".join(failures))

    def test_b8_hard_braking_aeb_always_zero(self):
        """hard_braking: AEB must be written and 0 for all rows."""
        failures = []
        for pt in POWERTRAINS:
            for seed in SEEDS:
                rows = _run("hard_braking", pt, seed)
                for row in rows:
                    if "Vehicle.CMS.ADAS.AEB.Active" not in row:
                        failures.append(
                            f"[{pt}/seed={seed}] hard_braking: AEB absent at t={row['t']:.2f}"
                        )
                    elif row["Vehicle.CMS.ADAS.AEB.Active"] != 0:
                        failures.append(
                            f"[{pt}/seed={seed}] hard_braking: "
                            f"AEB={row['Vehicle.CMS.ADAS.AEB.Active']} at t={row['t']:.2f}"
                        )
        if failures:
            self.fail("\n".join(failures))


# ---------------------------------------------------------------------------
# B9 tests
# ---------------------------------------------------------------------------

class TestB9SteadySignals(unittest.TestCase):
    """STEADY_FIXED signals hold one value for the whole trip (spec B9)."""

    def test_steady_fixed_constant_all_scenarios(self):
        """Signals in STEADY_FIXED that are not in any track hold their quiet value."""
        # Signals in STEADY_FIXED that do NOT appear as tracks in library scenarios
        # (FCW.IsWarning CAN be overridden by collision_avoidance tracks — exclude it here)
        always_steady = {
            k: v for k, v in STEADY_FIXED.items()
            if k not in TRACK_FQNS
        }
        if not always_steady:
            self.skipTest("No STEADY_FIXED signals outside TRACK_FQNS to check")

        failures = []
        for name in LIBRARY:
            for pt in POWERTRAINS:
                for seed in SEEDS:
                    rows = _run(name, pt, seed)
                    for fqn, expected in always_steady.items():
                        vals = [row.get(fqn) for row in rows if fqn in row]
                        if not vals:
                            continue   # signal not written → fine
                        bad = [v for v in vals if v != expected]
                        if bad:
                            failures.append(
                                f"[{name}/{pt}/seed={seed}] {fqn} has non-steady values: "
                                f"{bad[:3]}"
                            )
        if failures:
            self.fail("\n".join(failures))

    def test_aeb_active_written_on_every_row_and_zero_outside_events(self):
        """AEB.Active is written on every timeline row; outside collision events it is 0.

        Since AEB.Active is in STEADY_FIXED, the player must include it in every
        advance() output.  MUTANT catch: remove AEB.Active from STEADY_FIXED →
        rows outside events no longer carry the signal and direct indexing raises KeyError.
        """
        failures = []
        for pt in POWERTRAINS:
            for seed in SEEDS[:2]:   # 2 seeds sufficient
                # cruise and hard_braking: AEB written and always 0
                for name in ("cruise", "hard_braking"):
                    rows = _run(name, pt, seed)
                    for row in rows:
                        if "Vehicle.CMS.ADAS.AEB.Active" not in row:
                            failures.append(
                                f"[{name}/{pt}/seed={seed}] AEB absent at t={row['t']:.2f}"
                            )
                        elif row["Vehicle.CMS.ADAS.AEB.Active"] != 0:
                            failures.append(
                                f"[{name}/{pt}/seed={seed}] AEB="
                                f"{row['Vehicle.CMS.ADAS.AEB.Active']} != 0 at t={row['t']:.2f}"
                            )
                # collision_avoidance: AEB written on every row; 0 outside the event
                from scenarios.player import ScenarioPlayer
                plan = RoutePlan(points=_make_route(), powertrain=pt, tick_s=TICK_S)
                doc = LIBRARY["collision_avoidance"]
                p_ref = ScenarioPlayer(doc, plan, seed=seed)
                evt = p_ref.events[0]
                rows = _run("collision_avoidance", pt, seed)
                for row in rows:
                    if "Vehicle.CMS.ADAS.AEB.Active" not in row:
                        failures.append(
                            f"[collision_avoidance/{pt}/seed={seed}] "
                            f"AEB absent at t={row['t']:.2f}"
                        )
                    elif not (evt["startS"] <= row["t"] <= evt["endS"]):
                        aeb = row["Vehicle.CMS.ADAS.AEB.Active"]
                        if aeb != 0:
                            failures.append(
                                f"[collision_avoidance/{pt}/seed={seed}] "
                                f"AEB={aeb} != 0 outside event at t={row['t']:.2f}"
                            )
        if failures:
            self.fail("\n".join(failures))


# ---------------------------------------------------------------------------
# B10 tests
# ---------------------------------------------------------------------------

class TestB10NoForbiddenSignals(unittest.TestCase):
    """No scenario writes forbidden signals (spec B10, D12)."""

    def setUp(self):
        self._binding = CanBinding()
        self._ranges = self._binding.ranges()

        # Signals on frame 457 (DIAG_FAULT_STATUS)
        import cantools
        db = cantools.database.load_file(
            os.path.join(_SIM, "can", "cms-fleet.dbc")
        )
        frame457 = next((m for m in db.messages if m.frame_id == 457), None)
        import json as _json
        fqn_map = _json.load(open(os.path.join(_SIM, "can", "signal_fqn.json")))
        self._frame457_fqns: set = set()
        if frame457:
            for sig in frame457.signals:
                vss = fqn_map.get(sig.name)
                if vss:
                    self._frame457_fqns.add(vss)

        # Forbidden name fragments
        self._forbidden_fragments = ["StateOfCharge", "Coolant", "Oil"]

    def _written_fqns(self, name, pt, seed) -> set:
        rows = _run(name, pt, seed)
        return {fqn for row in rows for fqn in row if fqn != "t"}

    def test_no_frame457_signals(self):
        failures = []
        for name in LIBRARY:
            for pt in POWERTRAINS:
                for seed in SEEDS[:2]:   # 2 seeds sufficient for this check
                    written = self._written_fqns(name, pt, seed)
                    bad = written & self._frame457_fqns
                    if bad:
                        failures.append(f"[{name}/{pt}/seed={seed}] frame-457 signals: {bad}")
        if failures:
            self.fail("\n".join(failures))

    def test_no_forbidden_name_fragments(self):
        failures = []
        for name in LIBRARY:
            for pt in POWERTRAINS:
                for seed in SEEDS[:2]:
                    written = self._written_fqns(name, pt, seed)
                    for fqn in written:
                        for frag in self._forbidden_fragments:
                            if frag in fqn:
                                failures.append(
                                    f"[{name}/{pt}/seed={seed}] forbidden fragment "
                                    f"'{frag}' in written fqn {fqn!r}"
                                )
        if failures:
            self.fail("\n".join(failures))

    def test_all_written_fqns_in_allowed_sets(self):
        """Every written FQN is in MOTION_FQNS ∪ TRACK_FQNS ∪ STEADY_FIXED keys."""
        allowed = MOTION_FQNS | TRACK_FQNS | frozenset(STEADY_FIXED.keys())
        failures = []
        for name in LIBRARY:
            for pt in POWERTRAINS:
                for seed in SEEDS[:2]:
                    written = self._written_fqns(name, pt, seed)
                    bad = {f for f in written if f not in allowed}
                    if bad:
                        failures.append(
                            f"[{name}/{pt}/seed={seed}] unexpected FQNs: {bad}"
                        )
        if failures:
            self.fail("\n".join(failures))

    def test_all_written_fqns_resolvable_by_binding(self):
        """Every written FQN can be resolved by CanBinding."""
        failures = []
        for name in LIBRARY:
            for pt in POWERTRAINS:
                for seed in SEEDS[:2]:
                    written = self._written_fqns(name, pt, seed)
                    for fqn in written:
                        try:
                            self._binding.resolve(fqn)
                        except KeyError:
                            failures.append(
                                f"[{name}/{pt}/seed={seed}] CanBinding cannot resolve {fqn!r}"
                            )
        if failures:
            self.fail("\n".join(failures[:20]))   # first 20 to avoid flooding


# ---------------------------------------------------------------------------
# load_library accepts the library with signal_ranges=binding.ranges()
# ---------------------------------------------------------------------------

class TestLoadLibraryAccepts(unittest.TestCase):
    """load_library(signal_ranges=CanBinding().ranges()) accepts all library files."""

    def test_load_library_with_ranges(self):
        b = CanBinding()
        lib = load_library(signal_ranges=b.ranges())
        self.assertSetEqual(set(lib.keys()), {"cruise", "hard_braking", "collision_avoidance"})


# ---------------------------------------------------------------------------
# M3: modified collision_avoidance.json with AEB rising at 1.3 s fails B8
# ---------------------------------------------------------------------------

class TestM3AebOrderingMutant(unittest.TestCase):
    """M3: a collision_avoidance.json with AEB rising at 1.3 s (after decel
    crosses −4.5 at ~1.24 s) must fail the B8 ordering check."""

    def _make_mutant_doc(self) -> dict:
        """Return a modified collision_avoidance doc where AEB rises at t_in=1.3 s.

        The acceleration profile crosses −4.5 m/s² at ~t_in=1.24 s, so AEB at
        1.3 s rises AFTER decel crosses the threshold: B8 ordering fails.
        """
        doc = copy.deepcopy(LIBRARY["collision_avoidance"])
        aeb_track = doc["events"][0]["tracks"]["Vehicle.CMS.ADAS.AEB.Active"]
        # Original keys: [[1.0, 1], [3.6, 0]]
        # Mutant: AEB rises at 1.3 s (after decel crosses ~1.24 s)
        # MUTANT: AEB_RISE_TIME = 1.3 (was 1.0)
        aeb_track["keys"] = [[1.3, 1], [3.6, 0]]
        return doc

    def test_mutant_aeb_too_late_fails_b8(self):
        """With AEB rising at 1.3 s and decel crossing at ~1.24 s, B8 fails."""
        mutant_doc = self._make_mutant_doc()

        # Validate without signal_ranges (we're testing timing, not range)
        try:
            from _shared.sim_scenarios import validate    # type: ignore[import]
        except ImportError:
            from services._shared.sim_scenarios import validate  # type: ignore[import,no-redef]
        validate(mutant_doc)   # must still be a valid document structurally

        # Write to temp dir and reload
        with tempfile.TemporaryDirectory(prefix="a1-t41-m3-") as tmpdir:
            fname = os.path.join(tmpdir, "collision_avoidance.json")
            with open(fname, "w", encoding="utf-8") as fh:
                json.dump(mutant_doc, fh)
            lib_mutant = load_library(tmpdir)

        plan = RoutePlan(points=_make_route(), powertrain="ICE", tick_s=TICK_S)
        rows = timeline(lib_mutant["collision_avoidance"], plan, seed=1)
        errors = _check_b8(rows)
        self.assertGreater(
            len(errors), 0,
            "M3 mutant (AEB at 1.3 s) must fail B8 ordering check; "
            "if it passes, the check is not catching the wrong AEB timing",
        )

    def test_m3_original_passes(self):
        """The unmodified collision_avoidance passes B8 (sanity check for M3 test)."""
        for seed in SEEDS:
            rows = _run("collision_avoidance", "ICE", seed)
            errs = _check_b8(rows)
            self.assertEqual(errs, [],
                             f"Original collision_avoidance seed={seed} must pass B8: {errs}")


if __name__ == "__main__":
    unittest.main()
