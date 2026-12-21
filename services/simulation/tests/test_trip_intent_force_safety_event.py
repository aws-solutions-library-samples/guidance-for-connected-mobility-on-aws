"""The sidecar applies a trip intent's `forceSafetyEvent` (spec 2026-12-10 D8, R5 (a)).

A trip task gets `--force-safety-event X`: main() puts X on the simulator and
apply_forced_alert_params copies it to the VehicleState, whose `force_safety_event` the
generator reads. A warm sidecar's VehicleState is long-lived, so the intent's value is
written to both for the trip and restored after it, like `safetyRate`. An unknown value
is ignored with a log line and the trip still runs.
"""
import os
import sys
import unittest
import unittest.mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
for _p in (_SIM_DIR, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import test_trip_intent_overrides as tio  # noqa: E402

CHOICES = ("hard_braking", "collision_avoidance", "seatbelt_violation", "phone_usage",
           "harsh_cornering")


def _intent(**kw):
    return dict({"simulationId": "sim-fse", "tripsCount": 1}, **kw)


def _drive(pl, intent):
    """Run the presence loop for one intent; return what the trip saw."""
    seen = {}
    real_drive = tio._drive_one_intent

    def spy(trips_count, **kwargs):
        seen["called"] = True
        seen["sim"] = getattr(pl._simulator, "force_safety_event", "<absent>")
        seen["vs"] = pl.vehicle_state.force_safety_event

    # _drive_one_intent installs its own run_trips spy; wrap it by patching after.
    orig_run = pl.run

    def run(**kw):
        pl.run_trips = spy
        return orig_run(**kw)
    pl.run = run
    real_drive(pl, intent)
    return seen


class TestForceSafetyEventFromIntent(unittest.TestCase):

    def test_each_choice_reaches_the_trips_vehicle_state(self):
        for value in CHOICES:
            with self.subTest(value=value):
                pl, sim = tio._make_presence()
                sim.force_safety_event = None
                pl.vehicle_state.force_safety_event = None
                seen = _drive(pl, _intent(forceSafetyEvent=value))
                self.assertTrue(seen.get("called"))
                self.assertEqual((seen["sim"], seen["vs"]), (value, value))

    def test_the_setting_is_restored_after_the_trip(self):
        pl, sim = tio._make_presence()
        sim.force_safety_event = None
        pl.vehicle_state.force_safety_event = None
        _drive(pl, _intent(forceSafetyEvent="phone_usage"))
        self.assertEqual((sim.force_safety_event, pl.vehicle_state.force_safety_event),
                         (None, None))

    def test_absent_or_empty_leaves_the_container_value(self):
        for raw in (None, ""):
            with self.subTest(raw=raw):
                pl, sim = tio._make_presence()
                sim.force_safety_event = "harsh_cornering"   # a trip task's own argv value
                pl.vehicle_state.force_safety_event = "harsh_cornering"
                intent = _intent() if raw is None else _intent(forceSafetyEvent=raw)
                overrides, _ = pl._resolve_trip_overrides(intent)
                self.assertEqual(set(overrides) & {"force_safety_event"}, set())
                seen = _drive(pl, intent)
                self.assertEqual((seen["sim"], seen["vs"]),
                                 ("harsh_cornering", "harsh_cornering"))

    def test_an_unknown_value_is_ignored_with_a_log_line(self):
        for raw in ("emergency_braking", "HARD_BRAKING", 7, ["hard_braking"]):
            with self.subTest(raw=raw):
                pl, sim = tio._make_presence()
                sim.force_safety_event = None
                pl.vehicle_state.force_safety_event = None
                with unittest.mock.patch("builtins.print") as p:
                    overrides, _ = pl._resolve_trip_overrides(_intent(forceSafetyEvent=raw))
                self.assertEqual(set(overrides) & {"force_safety_event"}, set())
                logged = " ".join(str(c.args[0]) for c in p.call_args_list if c.args)
                self.assertIn("unknown forceSafetyEvent", logged)
                seen = _drive(pl, _intent(forceSafetyEvent=raw))
                self.assertTrue(seen.get("called"))
                self.assertEqual((seen["sim"], seen["vs"]), (None, None))

    def test_the_reader_resolves_the_same_value_the_argv_would(self):
        pl, _ = tio._make_presence()
        overrides, _ = pl._resolve_trip_overrides(_intent(forceSafetyEvent="collision_avoidance"))
        self.assertEqual(overrides["force_safety_event"], "collision_avoidance")


if __name__ == "__main__":
    unittest.main()
