"""P440: PresenceLoop.run parks idle at route end after one intent trip.

Review finding:
    issues/2026-11-11-trip-end-two-position-writers/review-c1.md § Critical

Drives PresenceLoop.run through exactly one trip intent in CAN mode with a
known 3-point route whose end (48.0°N, 123.0°W) differs from the simulator's
home city_lat/city_lng (Seattle, 47.6°N, 122.3°W), then lets it take one
idle tick after the trip and stops with _stop_event.

Asserts: GPS lat/lng in idle frames emitted AFTER the trip equal route[-1]
and NOT the home coordinates.

Mutants that must FAIL (apply each to a scratch copy, never to the worktree):
  S1: in run()'s finally after _restore_trip_overrides(snapshot), add:
          self._invalidate_cached_route()
      Old text (run, finally block):
          self._restore_trip_overrides(snapshot)
          self._restore_catalog_overrides(catalog_snapshot)
      New text (S1):
          self._restore_trip_overrides(snapshot)
          self._invalidate_cached_route()
          self._restore_catalog_overrides(catalog_snapshot)

  S3: in run_trips, call vs.reset() just before:
          if completed_trips >= trips_count: break
      Old text (run_trips, end of trip-complete section):
          if completed_trips >= trips_count:
              break
      New text (S3):
          vs.reset()
          if completed_trips >= trips_count:
              break

Both clear vs.route after the trip, forcing idle_emit to fall back to
city_lat/city_lng (home). The assertAlmostEqual on route[-1] and
assertNotAlmostEqual on home coordinates catch each mutation.

Run (from worktree root):
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=services AWS_CONFIG_FILE=/dev/null \\
    ~/connected-mobility-guidance-on-aws/deployment/.venv/bin/python \\
    -m pytest -q -p no:cacheprovider \\
    services/simulation/tests/test_intent_trip_parks_at_route_end.py
"""
from __future__ import annotations

import os
import sys
import threading
import unittest
from unittest.mock import MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
for _p in (_SIM_DIR, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")

import realtime_telemetry_simulator as rts  # noqa: E402
import test_can_signals_and_start_values as T  # noqa: E402

# ── Constants ──────────────────────────────────────────────────────────────────

_VID = "VEH-P440-PARKS-AT-ROUTE-END"
_VIN = "MRDP440PARK00001"

# Home / city coordinates — the simulator's configured city (Seattle).
# idle_emit falls back here when vs.route is empty.
_HOME_LAT = 47.6062
_HOME_LNG = -122.3321

# Known 3-point route where route[-1] is well away from home (> 0.3° in both
# axes so the delta test tolerances cannot accidentally pass for the wrong point).
_ROUTE = [
    {"lat": _HOME_LAT,        "lng": _HOME_LNG},          # start (home)
    {"lat": _HOME_LAT + 0.3,  "lng": _HOME_LNG - 0.3},    # mid-route
    {"lat": 48.0,             "lng": -123.0},              # END — assertion target
]
_END_LAT = _ROUTE[-1]["lat"]   # 48.0  — not home
_END_LNG = _ROUTE[-1]["lng"]   # -123.0 — not home

_VEHICLE = {
    "vehicleId": _VID,
    "vin": _VIN,
    "make": "Meridian",
    "model": "Azimuth",
    "mileage": 1000,
    "fuelType": "electric",
    "location": {"latitude": _HOME_LAT, "longitude": _HOME_LNG},
}

# Minimal intent: one trip, no special overrides (city stays home).
_INTENT = {"simulationId": "sim-p440-parks", "tripsCount": 1}


# ── Helpers ────────────────────────────────────────────────────────────────────

def _make_presence_loop():
    """Return (pl, sim) with CAN mode, home city set, DDB/MQTT stubbed."""
    # _make_sim from test_can_signals_and_start_values builds a simulator without
    # spawning subprocesses or making AWS calls.
    sim = T._make_sim(mode="can", safety_rate=0.0)
    sim.city_lat = _HOME_LAT
    sim.city_lng = _HOME_LNG
    # Required by _snapshot_catalog_attrs / _restore_catalog_overrides.
    sim.degradation_targets = {}
    sim.event_catalog_driver = None
    # Required by run_trips (caches last full frame for CAN final-broadcast).
    sim._last_telemetry = {}
    # Required by _snapshot_sim_attrs / _restore_trip_overrides: provide every
    # overridable attribute so the snapshot/restore cycle is a clean no-op.
    sim.progressive_degradation = False
    sim.random_maintenance_rate = 0.0
    sim.charge_plan = None
    sim.min_soc = None
    sim.start_soc = None
    sim.trip_miles = None
    sim.max_coolant_c = None
    sim.max_oil_c = None
    sim.start_odometer = None
    sim.start_tread = None

    pl = rts.PresenceLoop.__new__(rts.PresenceLoop)
    pl._simulator = sim
    pl._vehicle_id = _VID
    # Fresh VehicleState; route starts empty so tick-1 idle uses city_lat/city_lng.
    pl.vehicle_state = rts.VehicleState()
    pl.vehicle_state.trip_started = True
    # _vehicle must be set so run_trips drives real telemetry (Mode 1).
    pl._vehicle = _VEHICLE
    pl._force_maintenance_alert = False
    pl._trip_uds_overlay = {}
    pl._mqtt_client = MagicMock()
    pl._mqtt_client.disconnected = False
    pl._mqtt_client.publish.return_value = MagicMock(rc=0)

    # Stub every method that touches DDB or MQTT so no AWS call escapes.
    pl._mark_simulation_running = MagicMock()
    pl._mark_simulation_completed = MagicMock()
    pl.heartbeat = MagicMock()
    pl.reconcile_fault_state = MagicMock()

    return pl, sim


def _make_gen_fn(route):
    """generate_telemetry_data stub that drives through *route* in 3 calls.

    Call 1 — driving:   set vs.route, park at index 0, return a driving frame.
    Call 2 — trip end:  advance vs.route_index to route's last → triggers the
                        trip-complete branch in run_trips.
    Call 3 — final:     return ignition-off frame (the CAN broadcast call).
    """
    calls = [0]

    def gen(_self, vehicle, vs, force=False, parked=False):
        calls[0] += 1
        if calls[0] == 1:
            vs.route = list(route)       # populate the known route
            vs.route_index = 0
            vs.trip_started = True
            return {"ignitionOn": True, "speed": 30.0, "timestamp": 1000}
        if calls[0] == 2:
            vs.route_index = len(vs.route) - 1   # reach the last point
            vs.trip_started = True
            return {"ignitionOn": True, "speed": 5.0, "timestamp": 2000}
        # Third call: final ignition-off frame for the CAN broadcast.
        return {"ignitionOn": False, "speed": 0.0, "timestamp": 3000}

    return gen


# ── Tests ──────────────────────────────────────────────────────────────────────

class TestIntentTripParksAtRouteEnd(unittest.TestCase):
    """P440: idle frames after a trip must use route[-1], never city_lat/city_lng.

    The two surviving mutants (S1, S3) both clear vs.route after the trip, which
    makes idle_emit fall back to city_lat/city_lng (Seattle home). This test
    catches that regression by asserting the post-trip idle coordinate equals
    route[-1] and is not close to home.
    """

    def test_idle_after_trip_uses_route_end_not_home(self):
        """PresenceLoop.run: post-trip idle emit lat/lng equals route[-1], not home.

        Tick 1: idle_emit fires with empty route → uses home; then poll returns
                intent → run_trips drives through the 3-point route and completes.
        Tick 2: idle_emit fires AFTER the trip → must use vs.route[-1] = (48.0, -123.0).

        S1 adds _invalidate_cached_route() in the finally after run_trips,
        clearing vs.route before tick 2 → idle_emit falls back to home → FAILS.
        S3 adds vs.reset() before the break at trip end, clearing vs.route inside
        run_trips → idle_emit falls back to home → FAILS.
        """
        pl, sim = _make_presence_loop()

        # ── Poll: return intent once, then None + set stop ────────────
        stop_event = threading.Event()
        poll_calls = [0]

        def mock_poll():
            poll_calls[0] += 1
            if poll_calls[0] == 1:
                return dict(_INTENT)
            # Second call: no more intents.  Arm the stop event NOW — after this
            # call returns, run() checks _stop_event.is_set() and breaks.  The
            # idle_emit for this tick already ran (it precedes the poll in run()),
            # so the post-trip idle frame has already been captured.
            stop_event.set()
            return None

        pl.poll_trip_intent = mock_poll
        pl.consume_trip_intent = MagicMock(return_value=True)

        # ── Capture idle_emit telemetry via can_encoder.encode ────────
        # idle_emit builds an idle_telemetry dict with 'lat' and 'lng' keys and
        # passes it to sim.can_encoder.encode().  Capturing each call lets us
        # inspect the GPS coordinates without touching the real CAN encoder.
        encode_calls = []

        def capture_encode(td):
            encode_calls.append(dict(td))
            return [b"\x00" * 8]   # non-empty → idle_emit calls can_writer.send

        sim.can_encoder = MagicMock()
        sim.can_encoder.encode.side_effect = capture_encode
        fake_can_writer = MagicMock()

        # ── Run ───────────────────────────────────────────────────────
        with patch.object(rts.RealtimeTelemetrySimulator,
                          "generate_telemetry_data", _make_gen_fn(_ROUTE)), \
             patch.object(rts.RealtimeTelemetrySimulator,
                          "publish_can", MagicMock()), \
             patch("time.sleep"):
            pl.run(
                can_writer=fake_can_writer,
                idle_interval=0,
                _stop_event=stop_event,
            )

        # ── Structural check ──────────────────────────────────────────
        # Expect ≥2 encode calls: tick-1 idle (pre-trip, using home) and
        # tick-2 idle (post-trip, the assertion target).
        self.assertGreaterEqual(
            len(encode_calls), 2,
            f"Expected ≥2 idle_emit encode calls (pre-trip + post-trip); "
            f"got {len(encode_calls)}. The loop may not have completed the trip "
            "or the stop event fired too early.",
        )

        # The LAST encode call is from the post-trip idle tick.
        post_td = encode_calls[-1]

        # ── (a) Post-trip idle position must be route[-1] ─────────────
        self.assertAlmostEqual(
            post_td.get("lat"), _END_LAT, delta=0.001,
            msg=(
                f"Post-trip idle lat must be route[-1].lat={_END_LAT}, "
                f"got {post_td.get('lat')!r}. "
                "S1 or S3 is clearing vs.route after the trip, "
                "causing idle_emit to fall back to city_lat (home)."
            ),
        )
        self.assertAlmostEqual(
            post_td.get("lng"), _END_LNG, delta=0.001,
            msg=(
                f"Post-trip idle lng must be route[-1].lng={_END_LNG}, "
                f"got {post_td.get('lng')!r}. "
                "Same cause as lat failure above."
            ),
        )

        # ── (b) Must NOT be home — the assertNotAlmostEqual catches S1 and S3 ──
        # _HOME_LAT and _HOME_LNG differ from _END_LAT/_END_LNG by > 0.3 degrees,
        # so a delta of 0.1 gives plenty of margin.
        self.assertNotAlmostEqual(
            post_td.get("lat"), _HOME_LAT, delta=0.1,
            msg=(
                f"Post-trip idle lat={post_td.get('lat')!r} must NOT be home "
                f"({_HOME_LAT}). S1 or S3 cleared vs.route and idle_emit fell "
                "back to city_lat (home)."
            ),
        )
        self.assertNotAlmostEqual(
            post_td.get("lng"), _HOME_LNG, delta=0.1,
            msg=(
                f"Post-trip idle lng={post_td.get('lng')!r} must NOT be home "
                f"({_HOME_LNG}). S1 or S3 cleared vs.route and idle_emit fell "
                "back to city_lng (home)."
            ),
        )
