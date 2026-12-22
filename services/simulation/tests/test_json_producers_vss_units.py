# SPDX-License-Identifier: Apache-2.0
"""The simulator's other JSON producers write VSS 6.1 units (spec 2026-12-07-vss-6-1-signal-alignment D11, 3D.4 U5b).

Each producer draws its values in the old CMS units (mph, PSI, °F) and converts where it writes. Every test
runs the producer twice from the same random seed: once as shipped, once with its conversion step disabled
(an empty key map, or the converter patched to the identity), which gives the old-unit value of the same draw. The shipped value must be convert(old) =
factor * old + offset (deployment/config/vss/conversions-6.1.json), within 0.01, and not the old value.

Mutants (each turns at least one test red; see the U5b hand-back):
  M1  injector trips/events stored in mph (drop the to_storage_vss_units call in inject_enhanced_data)
      -> test_injector_writes_trip_and_event_speeds_in_kmh
  M2  injector history telemetry left in mph/PSI (drop the conversion loop in _generate_trip_telemetry)
      -> test_injector_history_telemetry_in_vss_units
  M3  telemetry_generator payload left in old units (drop to_vss_units(payload))
      -> test_telemetry_generator_payload_in_vss_units
  M4  gps_publisher speed in mph -> test_gps_publisher_speed_in_kmh
  M5  simulation_api mock event speed in mph -> test_simulation_api_safety_event_speed_in_kmh

Run from the worktree root:
    deployment/.venv/bin/python -B -m pytest -q -p no:cacheprovider \\
        services/simulation/tests/test_json_producers_vss_units.py
"""
from __future__ import annotations

import copy
import filecmp
import json
import os
import random
import sys
import types
from decimal import Decimal

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_SIM_DIR))
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

for _k, _v in (("DEPLOYMENT_STAGE", "test"), ("AWS_REGION", "us-east-1"), ("AWS_DEFAULT_REGION", "us-east-1"),
               ("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing")):
    os.environ.setdefault(_k, _v)

import enhanced_historical_data_injector as inj  # noqa: E402
import gps_publisher  # noqa: E402
import simulation_api  # noqa: E402
import telemetry_generator as tg  # noqa: E402

_CONVERSIONS = os.path.join(_REPO, "deployment", "config", "vss", "conversions-6.1.json")
_BUNDLED = os.path.join(_SIM_DIR, "scenarios", "conversions-6.1.json")
#: Read here, independently of the producers' copy.
CONV = {sid: (row["factor"], row["offset"]) for sid, row in json.load(open(_CONVERSIONS)).items()}


def convert(sid, old):
    a, b = CONV[sid]
    return a * float(old) + b


def _assert_converted(sid, got, old, what):
    assert float(got) == pytest.approx(convert(sid, old), abs=0.01), (what, got, old)
    if float(old) != 0:
        assert float(got) != pytest.approx(float(old), abs=0.01), f"{what} still in its old unit"


def test_bundled_conversions_is_the_config_copy():
    assert filecmp.cmp(_CONVERSIONS, _BUNDLED, shallow=False)


# ── history injector ──────────────────────────────────────────────────────────

def _mph_trips_and_events():
    trips = [
        {"tripId": "T1", "averageSpeed": Decimal("31.4"), "maxSpeed": Decimal("47.1")},
        {"tripId": "T2", "averageSpeed": Decimal("62.0"), "maxSpeed": Decimal("75.0")},
    ]
    events = [
        {"eventId": "E1", "tripId": "T1", "severity": "LOW", "eventType": "SPEEDING",
         "speed": Decimal("44"), "signal_values": {"speed": Decimal("44"), "gForce": Decimal("0")},
         "severityDetails": {"followingDistanceSeconds": Decimal("1.4")}},
        {"eventId": "E2", "tripId": "T2", "severity": "HIGH", "eventType": "TAILGATING",
         "speed": Decimal("71"), "signal_values": {"speed": Decimal("71")},
         "severityDetails": {"followingDistanceSeconds": Decimal("0.7")}},
    ]
    return trips, events


def _bare_injector(trips, events, written):
    obj = object.__new__(inj.EnhancedHistoricalDataInjector)
    obj.num_fleets, obj.vehicles_per_fleet = 0, 0
    obj.table_names = {"trips": "trips-table", "safety": "safety-table"}
    obj.safety_event_probability, obj.maintenance_frequency, obj.use_location_services = 0.05, 30, False
    obj.generate_fleet_data = lambda n: []
    obj.generate_vehicle_data = lambda fleets, n: []
    obj.generate_enhanced_trip_data = lambda vehicles, days: trips
    obj.generate_enhanced_safety_events = lambda t: events
    obj.generate_enhanced_maintenance_alerts = lambda vehicles: []
    obj._create_vehicle_certificates = lambda vehicles: None
    obj._write_vehicle_last_known_state = lambda vehicles, t: None
    obj.batch_write_items = lambda table, items, **kw: written.setdefault(table, copy.deepcopy(items))
    return obj


def test_injector_writes_trip_and_event_speeds_in_kmh(capsys):
    trips, events = _mph_trips_and_events()
    old_trips, old_events = copy.deepcopy(trips), copy.deepcopy(events)
    written = {}
    _bare_injector(trips, events, written).inject_enhanced_data(
        days=1, skip_derived=True, skip_warranty=True, skip_vfo=True)
    for got, old in zip(written["trips-table"], old_trips):
        for field in ("averageSpeed", "maxSpeed"):
            _assert_converted("66", got[field], old[field], f"trip {old['tripId']} {field}")
    for got, old in zip(written["safety-table"], old_events):
        _assert_converted("66", got["speed"], old["speed"], f"event {old['eventId']} speed")
        _assert_converted("66", got["signal_values"]["speed"], old["signal_values"]["speed"],
                          f"event {old['eventId']} signal_values.speed")
        # 1406's time gap keeps its seconds key and value.
        assert got["severityDetails"] == old["severityDetails"]


def test_injector_driver_score_still_reads_mph():
    """The score deductions (avg > 80, max > 100) run before the conversion: a 75 mph trip loses nothing."""
    trips, events = _mph_trips_and_events()
    written = {}
    _bare_injector(trips, [], written).inject_enhanced_data(
        days=1, skip_derived=True, skip_warranty=True, skip_vfo=True)
    assert [float(t["driverScore"]) for t in written["trips-table"]] == [100.0, 100.0]


def _history_rows(monkeypatch, identity):
    if identity:  # no conversion step at all: the drawn old-unit values
        monkeypatch.setattr(inj, "TELEMETRY_VSS_SIGNAL_IDS", {})
    obj = object.__new__(inj.EnhancedHistoricalDataInjector)
    random.seed(1406)
    trip = {"tripId": "T1", "vehicleId": "V1", "startTime": 1, "duration": Decimal("10")}
    route = [{"lat": 47.0 + i / 1000, "lng": -122.0} for i in range(40)]
    return obj._generate_trip_telemetry(trip, route)


def test_injector_history_telemetry_in_vss_units(monkeypatch):
    new = _history_rows(monkeypatch, identity=False)
    old = _history_rows(monkeypatch, identity=True)
    assert len(new) == len(old) > 2
    for got, was in zip(new, old):
        for key, sid in {"speed": "66", "oilPressure": "55", "tire_fl": "196", "tire_fr": "199",
                         "tire_rl": "202", "tire_rr": "205"}.items():
            _assert_converted(sid, got[key], was[key], f"history {key}")
        assert got["engineTemp"] == was["engineTemp"]  # 57: not a conversion ID


# ── CLI telemetry generator ───────────────────────────────────────────────────

def _fake_vehicle():
    v = types.SimpleNamespace(
        vin="V1", fleet_id="F1", odometer=12000.0, engine_hours=100.0, driver_score=80, fuel_level=60.0,
        state="driving", current_waypoint=0, last_safety_event_time=0,
        route=types.SimpleNamespace(speed_limits=[65], road_types=["highway"]))
    v.get_current_position = lambda: {"lat": 47.0, "lon": -122.0}
    v.advance_position = lambda speed, dt: None
    return v


def _generator_payload(monkeypatch, identity):
    if identity:  # no conversion step at all: the drawn old-unit values
        monkeypatch.setattr(tg, "PAYLOAD_VSS_SIGNAL_IDS", {})
    random.seed(108)
    return tg.TelemetryGenerator(_fake_vehicle()).generate_complete_payload()


def test_telemetry_generator_payload_in_vss_units(monkeypatch):
    new = _generator_payload(monkeypatch, identity=False)
    old = _generator_payload(monkeypatch, identity=True)
    assert old["cruise_set_speed"] > 35  # anti-vacuity: the cruise branch ran
    for key, sid in {"coolant_temp": "257", "trans_temp": "64", "cruise_set_speed": "108", "cabin_temp": "175",
                     "oil_press": "55", "tire_fl": "196", "tire_fr": "199", "tire_rl": "202",
                     "tire_rr": "205"}.items():
        _assert_converted(sid, new[key], old[key], f"generator {key}")
    assert new["spd"] == old["spd"] and new["odo"] == old["odo"]  # legacy keys, no catalog row


def test_telemetry_generator_map_matches_conversion_ids():
    assert set(tg.PAYLOAD_VSS_SIGNAL_IDS.values()) <= set(CONV)


def test_telemetry_generator_seat_heat_driver_is_a_vss_percent():
    # review g3d4b cycle 1 W3: 189 is 0-100 % on every reader; the generator builds a 0-3 level.
    for level, pct in {0: 0, 1: 33, 2: 67, 3: 100}.items():
        assert tg.to_vss_units({"seat_heat_driver": level})["seat_heat_driver"] == pct
    assert "seat_heat_driver" not in tg.to_vss_units({"seat_heat_driver": 5})  # unmapped: dropped, not raw
    assert tg.to_vss_units({"seat_heat_passenger": 2})["seat_heat_passenger"] == 2  # not a catalog field


def test_telemetry_generator_payload_seat_heat_driver_mapped(monkeypatch):
    new = _generator_payload(monkeypatch, identity=False)
    assert new["seat_heat_driver"] in {0, 33, 67, 100}


# ── gps_publisher ─────────────────────────────────────────────────────────────

def _gps_speeds(monkeypatch, identity):
    published = []

    class _Session:
        def __init__(self, profile_name=None):
            pass

        def client(self, name, region_name=None):
            if name == "location":
                return types.SimpleNamespace(calculate_route=lambda **kw: (_ for _ in ()).throw(RuntimeError("x")))
            return types.SimpleNamespace(publish=lambda **kw: published.append(json.loads(kw["payload"])))

    monkeypatch.setattr(gps_publisher.boto3, "Session", _Session)
    monkeypatch.setattr(gps_publisher.time, "sleep", lambda s: None)
    monkeypatch.setattr(sys, "argv", ["gps_publisher.py", "--vehicle-id", "V1", "--points", "6"])
    if identity:
        monkeypatch.setattr(gps_publisher, "speed_kmh", lambda mph: mph)
    random.seed(66)
    gps_publisher.main()
    return [p["speed"] for p in published]


def test_gps_publisher_speed_in_kmh(monkeypatch, capsys):
    new = _gps_speeds(monkeypatch, identity=False)
    old = _gps_speeds(monkeypatch, identity=True)
    assert len(new) == len(old) == 6 and any(old)
    for got, was in zip(new, old):
        _assert_converted("66", got, was, "gps speed")


# ── simulation_api /api/safety-events ─────────────────────────────────────────

def test_simulation_api_safety_event_speed_in_kmh(monkeypatch):
    vid = "1FLEET0000SIM012"
    monkeypatch.setattr(simulation_api.sim_manager, "simulations", {"s1": {
        "status": "running",
        # The API's marker is U+26A0 U+FE0F and two spaces.
        "logs": [{"message": f"\u26a0\ufe0f  Safety event: hard_braking - Vehicle {vid}", "timestamp": "t"}],
    }})
    with simulation_api.app.test_request_context("/api/safety-events"):
        events = simulation_api.get_safety_events().get_json()
    assert len(events) == 1
    old_mph = 45 + (hash(vid) % 20)
    _assert_converted("66", events[0]["details"]["speed"], old_mph, "api speed")
