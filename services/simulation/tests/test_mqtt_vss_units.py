# SPDX-License-Identifier: Apache-2.0
"""The simulator's MQTT JSON carries VSS 6.1 units; its CAN input keeps the old ones.

Spec 2026-12-07-vss-6-1-signal-alignment D11, task 3D.4 U5a. The frame
generate_telemetry_data builds is in the producer's old units (mph, PSI, miles, °F, s):
the CAN encoder reads it and U1's decoder rows convert CAN frames. compress_telemetry, the
MQTT emit point, converts every key that carries a conversions-6.1.json ID, with the
JSON's factor and offset.

Mutants (each turns at least one test red; see the hand-back of U5a):
  M1  speed left in mph on MQTT (drop 'speed' from MQTT_VSS_SIGNAL_IDS)
      -> test_every_converted_key_is_emitted_in_its_vss_unit, test_the_key_map_covers_the_catalog
  M2  CAN speed converted too (to_mqtt_vss_units converts the input dict in place)
      -> test_the_can_encoder_input_is_unchanged
  M3  coolant MQTT still °F (×9/5+32 kept: drop the coolant keys)
      -> test_every_converted_key_is_emitted_in_its_vss_unit, test_coolant_cap_is_celsius_on_mqtt
  M4  seat_heat_driver (189) left a 0-3 level on MQTT (drop it from MQTT_VSS_VALUE_MAP_IDS)
      -> test_the_value_map_key_map_covers_the_catalog, test_value_map_keys_are_emitted_mapped,
         test_seat_heat_level_2_is_67_percent, test_an_unmapped_level_drops_the_key (review g3d4b cycle 1 W3)
  M5  oil_press (55) left in PSI next to a kPa oilPressure (drop 'oil_press' from MQTT_VSS_SIGNAL_IDS)
      -> test_both_keys_of_a_pair_leave_in_the_vss_unit (review p237 c3 W1)
  M6  transmissionTemp (64) left in °F next to a Celsius trans_temp (drop it from MQTT_VSS_SIGNAL_IDS)
      -> test_both_keys_of_a_pair_leave_in_the_vss_unit

Run from the worktree root:
    deployment/.venv/bin/python -B -m pytest -q -p no:cacheprovider \\
        services/simulation/tests/test_mqtt_vss_units.py
"""
from __future__ import annotations

import base64
import contextlib
import gzip
import io
import json
import os
import random
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_SIM_DIR))
for _p in (_HERE, _SIM_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")

import realtime_telemetry_simulator as rts   # noqa: E402
from test_healthy_trip_baseline import _make_simulator  # noqa: E402

_CONVERSIONS = os.path.join(_REPO, "deployment", "config", "vss", "conversions-6.1.json")
_CATALOG = os.path.join(_REPO, "deployment", "scripts", "signal_catalog_seed.json")
_VALUE_MAPS = os.path.join(_REPO, "deployment", "config", "vss", "value-maps-6.1.json")

#: Read here, independently of the simulator's copy: the expected value is the JSON's.
CONV = {sid: (row["factor"], row["offset"]) for sid, row in json.load(open(_CONVERSIONS)).items()}
VMAPS = {sid: {int(k): v for k, v in row["map"].items()}
         for sid, row in json.load(open(_VALUE_MAPS)).items() if sid != "about"}


def _expected(sid: str, old_value: float) -> float:
    a, b = CONV[sid]
    return a * float(old_value) + b


def _catalog_keys(ids=None) -> dict:
    """{JSON key: {signal IDs}} for every catalog row of a conversions-6.1.json ID (or of *ids*)."""
    ids = CONV if ids is None else ids
    out: dict = {}
    for r in json.load(open(_CATALOG)):
        sid = str(r.get("signal_id"))
        if sid not in ids:
            continue
        names = [r.get("json_field"), r.get("emit_json_field")] + list(r.get("alternate_json_fields") or [])
        for n in names:
            if n:
                out.setdefault(n, set()).add(sid)
    return out


def _vehicle(fuel: str) -> dict:
    return {"vehicleId": f"VEH-TEST-UNITS-{fuel}", "fuelType": fuel, "mileage": 41000,
            "location": {"latitude": 47.6, "longitude": -122.33}}


def _frames(seed: int = 20261211) -> list[dict]:
    """Real generate_telemetry_data frames: EV and ICE, healthy and forced-maintenance."""
    random.seed(seed)
    sim = _make_simulator()
    frames = []
    for fuel in ("electric", "gasoline"):
        for force in (False, True):
            vs = rts.VehicleState()
            vs.current_driver_id = "DRV-TEST-1"
            vs.route = [{"lat": 47.6 + i * 1e-3, "lng": -122.33} for i in range(60)]
            vs.route_index = 1
            vs.trip_started = vs.engine_on = True
            for _ in range(8):
                with contextlib.redirect_stdout(io.StringIO()):
                    frames.append(sim.generate_telemetry_data(_vehicle(fuel), vs, force))
    return frames


def _emitted(sim, frame: dict) -> dict:
    """What compress_telemetry puts on MQTT, decoded."""
    return json.loads(gzip.decompress(base64.b64decode(sim.compress_telemetry(frame))))


class TestBundledConversions(unittest.TestCase):

    def test_the_image_copy_is_byte_equal_to_the_config(self):
        with open(_CONVERSIONS, "rb") as a, open(rts._VSS_CONVERSIONS_FILE, "rb") as b:
            self.assertEqual(a.read(), b.read())

    def test_the_simulator_uses_the_json_factors(self):
        self.assertEqual(rts.VSS_CONVERSIONS, {k: (float(a), float(b)) for k, (a, b) in CONV.items()})


class TestKeyMap(unittest.TestCase):

    def test_the_key_map_covers_the_catalog(self):
        """Every catalog field of a conversion ID that a simulator frame carries is converted,
        under that ID."""
        catalog = _catalog_keys()
        frame_keys = set().union(*(f.keys() for f in _frames()))
        carried = {k: ids for k, ids in catalog.items() if k in frame_keys}
        self.assertGreaterEqual(len(carried), 10, carried)   # speed, oil, odometer, 4 tyres, ...
        for key, ids in carried.items():
            with self.subTest(key=key):
                self.assertIn(key, rts.MQTT_VSS_SIGNAL_IDS)
                self.assertIn(rts.MQTT_VSS_SIGNAL_IDS[key], ids)

    def test_the_value_map_key_map_covers_the_catalog(self):
        """Every catalog field of a value-map ID that a simulator frame carries is mapped, under that ID
        (review g3d4b cycle 1 W3: seat_heat_driver went out a 0-3 level against a 0-100 % row)."""
        catalog = _catalog_keys(VMAPS)
        frame_keys = set().union(*(f.keys() for f in _frames()))
        carried = {k: ids for k, ids in catalog.items() if k in frame_keys}
        self.assertIn("seat_heat_driver", carried)
        for key, ids in carried.items():
            with self.subTest(key=key):
                self.assertIn(key, rts.MQTT_VSS_VALUE_MAP_IDS)
                self.assertIn(rts.MQTT_VSS_VALUE_MAP_IDS[key], ids)

    def test_every_value_map_key_is_a_value_map_id(self):
        for key, sid in rts.MQTT_VSS_VALUE_MAP_IDS.items():
            with self.subTest(key=key):
                self.assertIn(sid, VMAPS)
                self.assertNotIn(key, rts.MQTT_VSS_SIGNAL_IDS)

    def test_the_value_maps_literal_equals_the_file(self):
        self.assertEqual(rts.VSS_VALUE_MAPS, VMAPS)

    def test_every_mapped_id_is_a_conversion_id(self):
        for key, sid in rts.MQTT_VSS_SIGNAL_IDS.items():
            with self.subTest(key=key):
                self.assertIn(sid, CONV)


class TestMqttValues(unittest.TestCase):

    def test_every_converted_key_is_emitted_in_its_vss_unit(self):
        sim = _make_simulator()
        catalog = _catalog_keys()
        seen = set()
        for frame in _frames():
            out = _emitted(sim, frame)
            for key, ids in catalog.items():
                if key not in frame or not rts._is_number(frame[key]):
                    continue
                self.assertEqual(len(ids), 1, (key, ids))   # one ID per key in the catalog
                (sid,) = ids
                with self.subTest(key=key):
                    self.assertAlmostEqual(out[key], _expected(sid, frame[key]), delta=0.01)
                seen.add(key)
        # The keys D11 names on this path, each seen with a value.
        for key in ("speed", "oilPressure", "odometer", "tire_pressure_fl", "tire_pressure_rr",
                    "following_distance", "cabin_temp", "hvacCabinTemp", "coolant_temp"):
            self.assertIn(key, seen)

    def test_spot_values(self):
        sim = _make_simulator()
        frame = {"speed": 60.0, "oilPressure": 15.0, "odometer": 1.0, "tire_pressure_fl": 32.0,
                 "following_distance": 2.0, "cabin_temp": 212, "coolant_temp": 32.0,
                 "coolantTemp": 194.0, "tire_fl": 30.0, "ignitionOn": True, "lateralG": 1.2}
        out = _emitted(sim, frame)
        self.assertAlmostEqual(out["speed"], 96.56, delta=0.01)
        self.assertAlmostEqual(out["oilPressure"], 103.42, delta=0.01)
        self.assertAlmostEqual(out["odometer"], 1609.34, delta=0.01)
        self.assertAlmostEqual(out["tire_pressure_fl"], 220.63, delta=0.01)
        self.assertAlmostEqual(out["tire_fl"], 206.84, delta=0.01)
        self.assertEqual(out["following_distance"], 2000.0)
        self.assertAlmostEqual(out["cabin_temp"], 100.0, delta=0.01)
        self.assertAlmostEqual(out["coolant_temp"], 0.0, delta=0.01)
        self.assertAlmostEqual(out["coolantTemp"], 90.0, delta=0.01)
        self.assertIs(out["ignitionOn"], True)        # bools untouched
        self.assertEqual(out["lateralG"], 1.2)        # not a conversion ID

    def test_value_map_keys_are_emitted_mapped(self):
        sim = _make_simulator()
        catalog = _catalog_keys(VMAPS)
        seen = set()
        for frame in _frames():
            out = _emitted(sim, frame)
            for key, ids in catalog.items():
                if key not in frame:
                    continue
                (sid,) = ids
                with self.subTest(key=key, value=frame[key]):
                    self.assertEqual(out[key], VMAPS[sid][int(frame[key])])
                seen.add(key)
        self.assertIn("seat_heat_driver", seen)

    def test_seat_heat_level_2_is_67_percent(self):
        sim = _make_simulator()
        for level, pct in ((0, 0), (1, 33), (2, 67), (3, 100), (2.0, 67), (True, 33)):
            with self.subTest(level=level):
                self.assertEqual(_emitted(sim, {"seat_heat_driver": level})["seat_heat_driver"], pct)

    def test_an_unmapped_level_drops_the_key(self):
        sim = _make_simulator()
        for raw in (4, -1, 1.5, "HIGH", float("nan"), 10 ** 400):
            with self.subTest(raw=raw):
                out = rts.to_mqtt_vss_units({"seat_heat_driver": raw, "speed": 60.0})
                self.assertNotIn("seat_heat_driver", out)
                self.assertIn("speed", out)
        self.assertNotIn("seat_heat_driver", _emitted(sim, {"seat_heat_driver": 4}))
        self.assertEqual(rts.to_mqtt_vss_units({"seat_heat_driver": None}), {"seat_heat_driver": None})

    def test_none_values_pass_through(self):
        out = rts.to_mqtt_vss_units({"speed": None, "odometer": "n/a"})
        self.assertEqual(out, {"speed": None, "odometer": "n/a"})

    def test_coolant_cap_is_celsius_on_mqtt(self):
        """_coolant_temp_clamped keeps the CAN value in °F; the MQTT value is the °C cap."""
        sim = _make_simulator()
        sim.max_coolant_c = 90.0
        coolant_f = 200.0
        can_value = rts._coolant_temp_clamped(coolant_f, sim.max_coolant_c)
        self.assertAlmostEqual(can_value, 194.0, delta=1e-9)          # °F, CAN unchanged
        out = _emitted(sim, {"coolant_temp": coolant_f, "coolantTemp": can_value})
        self.assertEqual(out["coolantTemp"], 90.0)                    # °C, exactly the cap
        self.assertAlmostEqual(out["coolant_temp"], 93.33, delta=0.01)


class TestCanUnchanged(unittest.TestCase):

    class _Writer:
        def __init__(self):
            self.frames = []

        def send(self, frames):
            self.frames.extend(frames)

    def _decoded(self, frames) -> dict:
        from can_encoder import CANEncoder
        enc = CANEncoder()
        out = {}
        for f in frames:
            out.update(enc.decode(f))
        return out

    def test_the_can_encoder_input_is_unchanged(self):
        from can_encoder import CANEncoder
        sim = _make_simulator()
        sim.mode = "can"
        sim.can_encoder = CANEncoder()
        sim.can_writer, sim.can_writers = self._Writer(), {}
        # A gasoline frame: since critical events stage 2 an EV frame carries no oilPressure or trans_temp.
        frame = next(f for f in _frames()[16:] if "oilPressure" in f and "trans_temp" in f)
        raw = dict(frame)
        frame["seat_heat_driver"] = 2           # a value-map key on the frame: its CAN input stays the level
        raw = dict(frame)
        sim.compress_telemetry(frame)          # the MQTT emit first: it must not touch the frame
        self.assertEqual(frame, raw)
        self.assertEqual(frame["seat_heat_driver"], 2)
        sim.publish_can(frame["vehicleId"], frame)
        dec = self._decoded(sim.can_writer.frames)
        self.assertAlmostEqual(dec["VehicleSpeed"], raw["speed"], delta=0.01)         # mph
        self.assertAlmostEqual(dec["OilPressure"], raw["oilPressure"], delta=0.1)     # PSI
        self.assertAlmostEqual(dec["Odometer"], raw["odometer"], delta=1.0)           # miles
        self.assertAlmostEqual(dec["CoolantTemp"], raw["coolantTemp"], delta=0.1)     # °F
        self.assertAlmostEqual(dec["FollowingTimeGap"], raw["following_distance"], delta=0.1)  # s
        self.assertAlmostEqual(dec["TransmissionTemp"], raw["transmissionTemp"], delta=0.5)   # °F, DBC scale 0.5 °F


class TestStage2KeyPairs(unittest.TestCase):
    """Critical events stage 2 writes two keys per signal (oilPressure/oil_press 55, trans_temp/transmissionTemp 64):
    on MQTT both leave in the VSS unit and agree (review p237 c3 W1). Mutant: 'oil_press' dropped from the map."""

    def test_both_keys_of_a_pair_leave_in_the_vss_unit(self):
        sim = _make_simulator()
        frame = next(f for f in _frames()[16:] if "oilPressure" in f and "trans_temp" in f)
        frame = dict(frame, oilPressure=3.0, oil_press=3.0, trans_temp=175.0, transmissionTemp=175.0)
        out = _emitted(sim, frame)
        self.assertAlmostEqual(out["oilPressure"], _expected("55", 3.0), delta=0.01)
        self.assertAlmostEqual(out["oil_press"], out["oilPressure"], delta=0.01)
        self.assertAlmostEqual(out["trans_temp"], _expected("64", 175.0), delta=0.01)
        self.assertAlmostEqual(out["transmissionTemp"], out["trans_temp"], delta=0.01)


class TestDegradationTargets(unittest.TestCase):
    """Catalog targets are in the rule's VSS unit (U4a); the frame is in the old one."""

    def test_targets_are_taken_back_to_the_producer_unit(self):
        self.assertAlmostEqual(rts._target_in_producer_unit("speed", 120.3), 120.3 / 1.609344)
        self.assertAlmostEqual(rts._target_in_producer_unit("tire_pressure_fl", 72.39), 72.39 / CONV["196"][0])
        self.assertEqual(rts._target_in_producer_unit("deceleration", -4.5), -4.5)

    def test_a_state_field_target_in_kpa_drives_the_tyre_down(self):
        """flat_tire's target (72.39 kPa, 30% under 103.42) reaches VehicleState as PSI: the
        state heads for ~10.5 PSI and the MQTT value crosses 103.42 kPa. Read as PSI, 72.39
        would pump the tyre up (mutant: the state-target conversion removed)."""
        random.seed(7)
        sim = _make_simulator()
        sim.degradation_targets = {"tire_pressure_fl": 103.42 * 0.7}
        vs = rts.VehicleState()
        vs.current_driver_id = "DRV-TEST-1"
        vs.route = [{"lat": 47.6 + i * 1e-4, "lng": -122.33} for i in range(400)]
        vs.route_index = 1
        vs.trip_started = vs.engine_on = True
        with contextlib.redirect_stdout(io.StringIO()):
            frames = [sim.generate_telemetry_data(_vehicle("electric"), vs, False) for _ in range(80)]
        self.assertLess(frames[-1]["tire_pressure_fl"], 15.0)                              # PSI, CAN
        self.assertLess(_emitted(sim, frames[-1])["tire_pressure_fl"], 103.42)             # kPa, MQTT

    def test_slow_leak_floor_in_kpa(self):
        self.assertAlmostEqual(rts.TIRE_SLOW_LEAK_FLOOR_KPA, _expected("196", rts.TIRE_SLOW_LEAK_FLOOR_PSI))


class TestAlertPayloads(unittest.TestCase):

    def test_maintenance_alert_states_kpa(self):
        from unittest.mock import MagicMock, patch
        sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
        sim.vehicle_states, sim.logger = {}, MagicMock()
        with patch.object(rts.random, "random", lambda: 0.99):
            alerts = sim.generate_maintenance_alerts(
                {"vehicleId": "V1", "timestamp": 1, "oilPressure": 12.0}, force_alert=True)
        a = alerts[0]
        self.assertEqual(a["alertType"], "LOW_OIL_PRESSURE")
        self.assertEqual(a["unit"], "kPa")
        self.assertAlmostEqual(a["thresholdValue"], 103.42, delta=0.01)
        self.assertAlmostEqual(a["currentValue"], _expected("55", 12.0), delta=0.01)

    def test_speeding_alert_states_kmh(self):
        from unittest.mock import patch
        sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
        with patch.object(rts.random, "random", lambda: 0.99), \
             patch.object(rts.random, "choice", lambda xs: "SPEEDING"):
            a = sim.generate_safety_alerts({"vehicleId": "V1", "timestamp": 1, "speed": 70.0})[0]
        self.assertAlmostEqual(a["speed"], 112.65, delta=0.01)
        self.assertAlmostEqual(a["speedLimit"], 88.51, delta=0.01)
        self.assertIn("km/h", a["message"])
        self.assertNotIn("mph", a["message"])


if __name__ == "__main__":
    unittest.main()
