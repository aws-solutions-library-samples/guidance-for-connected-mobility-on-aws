"""C-3: end-to-end intent test — writer hop → intent → sidecar reader → run_trips.

Spec: .kiro/specs/2026-10-22-vehicle-data-consistency/
Review finding: C-3 (review-laneL-5.4-5.5-cycle2.md)

Three mutants that survived all 632 sim tests (C1-C1b, C1-C3b, C1-C3c):
  C1-C1b: sidecar ignores cityLat/cityLng → drives route from NYC
  C1-C3b: sidecar drops chargePlan → no charging frames on CAN
  C1-C3c: _start doesn't merge --charge-plan → no chargePlan reaches intent
  R2-k1:  sidecar ignores maxCoolantC → coolant unrestricted

Assertions (all by value):
  (a) First CAN frame lat ≈ drive's city (37.3382), not NYC (40.7128).
  (b) At least one frame has isCharging == 1.
  (c) All coolantTemp values ≤ maxCoolantC=50°C ceiling (122°F).

Each assertion is the exact predicate its mutant violates.

Run:
    cd services
    ../.venv/bin/python -m pytest simulation/tests/test_trip_intent_e2e.py -v
"""
from __future__ import annotations

import json
import os
import random
import sys
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_LAMBDA_DIR = os.path.join(_SIM_DIR, "lambda")
_CONN_OEM1 = os.path.normpath(os.path.join(_SIM_DIR, "..", "connectors", "oem1"))

for _p in (_SIM_DIR, _LAMBDA_DIR, _CONN_OEM1, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("STAGE", "test")
os.environ.setdefault("ECS_CLUSTER", "test-cluster")
os.environ.setdefault("WORKER_TASK_DEF", "td")
os.environ.setdefault("WORKER_SUBNETS", "subnet-1")
os.environ.setdefault("WORKER_SECURITY_GROUP", "sg-1")
os.environ.setdefault("SIMULATIONS_TABLE", "cms-test-simulations")
os.environ.setdefault("FWE_TASK_DEF", "cms-test-fwe-agent")

import boto3
from moto import mock_aws

import realtime_telemetry_simulator as rts
from _lib_package import use_lib_package  # noqa: E402

use_lib_package(_CONN_OEM1)  # simulation_lambda imports the OEM1 connector's _lib
import simulation_lambda as sl
import test_can_signals_and_start_values as T  # noqa: E402 — must stay after sys.path
from can_encoder import CANEncoder  # noqa: E402

_VID = "VEH-E2E-INTENT"
_VIN = "MRDTESTE2E000001"
# San Jose coordinates (drive's city)
_CITY_LAT, _CITY_LNG = 37.3382, -121.8863
# NYC coordinates (sidecar argv default before override)
_NYC_LAT, _NYC_LNG = 40.7128, -74.0060
# maxCoolantC=50°C → 122°F ceiling (well below normal coolant ~190°F)
_MAX_COOLANT_C = 50.0
_MAX_COOLANT_F = _MAX_COOLANT_C * 9.0 / 5.0 + 32.0   # 122.0 °F


class TestE2ETripIntentCityChargeAndCoolantCap(unittest.TestCase):
    """C-3: intent writer hop → DDB → sidecar reader hop → run_trips, by value."""

    def _write_intent_via_merge(self, veh_table):
        """Simulate the writer hops: _merge_live_tier_intent_fields → _write_trip_intent.

        This covers C1-C3c (_start merges --charge-plan) by calling
        _merge_live_tier_intent_fields explicitly, which is the exact code
        path the mutant removes.
        """
        charge_entry = {
            "durationS": 60, "rateKw": 50.0, "stationType": "public",
            "powerClass": "dcfc", "planItem": "2026-10-24#drv1#charge",
            "vehicleId": _VID, "vin": _VIN, "fleetId": "demo",
            "latitude": _CITY_LAT, "longitude": _CITY_LNG,
            "batteryCapacityKwh": 75.0, "afterTrip": 1,
        }
        live_tier = {
            "plan_item": "p1",
            "extra_args": [
                "--city-lat", str(_CITY_LAT),
                "--city-lng", str(_CITY_LNG),
                "--charge-plan", json.dumps([charge_entry]),
            ],
        }
        config = {
            "mode": "fwe",
            "vehicles": [{"vin": _VIN, "vehicleId": _VID}],
            "safetyRate": 0.05,
            "startSocPct": 61.4,
            "minSocPct": 20.0,
            "maxCoolantC": _MAX_COOLANT_C,
            "maxOilC": 125.0,
        }
        # Writer hop 1: extra_args → config (C1-C3c tests this path)
        sl._merge_live_tier_intent_fields(live_tier, config)
        # Writer hop 2: config → DDB intent
        sl._write_trip_intent(_VID, "sim-e2e", 1, "arn:task", config)

    def _read_intent(self, veh_table):
        item = veh_table.get_item(Key={"vehicleId": _VID}).get("Item", {})
        return item.get("tripIntent", {})

    def _run_sidecar(self, intent, ddb):
        """Run the sidecar path: resolve overrides → apply → run_trips."""
        random.seed(7)
        sim = T._make_sim(safety_rate=0.0, mode="can")
        sim.can_encoder = CANEncoder()
        # Pre-set NYC default so the override's effect is visible (C1-C1b target)
        sim.city_lat, sim.city_lng = _NYC_LAT, _NYC_LNG
        sim.telemetry_interval = 15
        sim.dynamodb = ddb
        sim.min_soc = 20.0
        pl = rts.PresenceLoop.__new__(rts.PresenceLoop)
        pl._simulator = sim
        pl._vehicle_id = _VID
        pl.vehicle_state = sim._new_vehicle_state()
        pl.vehicle_state.current_driver_id = "DRV-1"
        pl._vehicle = dict(T._EV, vehicleId=_VID, vin=_VIN)
        pl._force_maintenance_alert = False
        pl._trip_uds_overlay = {}
        pl._mqtt_client = MagicMock()
        pl._mqtt_client.disconnected = False
        ov, _ = pl._resolve_trip_overrides(intent)
        snap = pl._snapshot_sim_attrs()
        pl._apply_trip_overrides(ov)
        pl._invalidate_cached_route()
        sent = []
        def _cap(_vid, td, _mqtt):
            sent.append(dict(td))
        sim.publish_can = _cap
        with patch("time.sleep"):
            pl.run_trips(1)
        pl._restore_trip_overrides(snap)
        return sent

    @mock_aws
    def test_e2e_city_lat_charge_and_coolant_cap(self):
        """(a) First frame lat/lng is San Jose; (b) ≥1 frame isCharging=1; (c) cap holds."""
        # Set up moto DDB
        ddb = boto3.resource("dynamodb", region_name="us-west-2")
        veh_table = ddb.create_table(
            TableName=f"cms-test-storage-vehicles",
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId",
                                   "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        ddb.create_table(
            TableName="cms-test-storage-charging-sessions",
            KeySchema=[{"AttributeName": "sessionId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "sessionId",
                                   "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        # Patch sl.ddb so _write_trip_intent uses moto
        orig = sl.ddb
        sl.ddb = ddb
        try:
            self._write_intent_via_merge(veh_table)
            intent = self._read_intent(veh_table)
            self.assertTrue(intent, "intent must be written to the vehicles table")
            frames = self._run_sidecar(intent, ddb)
        finally:
            sl.ddb = orig

        self.assertTrue(frames, "run_trips must produce CAN frames")
        first = frames[0]

        # (a) Route starts at the drive's city — C1-C1b mutant target (lat + lng)
        self.assertAlmostEqual(
            first.get("lat", _NYC_LAT), _CITY_LAT, delta=0.01,
            msg=(
                f"First frame lat must be San Jose ({_CITY_LAT}), not NYC ({_NYC_LAT}). "
                "If lat≈40.7, the sidecar is ignoring the cityLat override (C1-C1b)."
            ),
        )
        self.assertAlmostEqual(
            first.get("lng", _NYC_LNG), _CITY_LNG, delta=0.01,
            msg=(
                f"First frame lng must be San Jose ({_CITY_LNG}), not NYC ({_NYC_LNG}). "
                "W-4 / R3-c1lng mutation: drop overrides['city_lng'] read → lng stays NYC "
                "→ drive routes from wrong longitude → fails."
            ),
        )

        # (b) At least one charging frame — C1-C3b mutant target
        charging = [f for f in frames if f.get("isCharging") in (1, True)]
        self.assertGreater(
            len(charging), 0,
            "At least one CAN frame must have isCharging=1. "
            "If none, the sidecar dropped chargePlan from the intent (C1-C3b) "
            "or _start didn't merge --charge-plan (C1-C3c).",
        )

        # (c) CoolantTemp capped at maxCoolantC=50°C (122°F) — R2-k1 mutant target
        for i, f in enumerate(frames):
            ct = f.get("coolantTemp")
            if ct is None:
                continue
            self.assertLessEqual(
                float(ct), _MAX_COOLANT_F + 1.0,  # +1°F for DBC scale/offset
                f"Frame {i} coolantTemp={ct}°F exceeds {_MAX_COOLANT_C}°C cap "
                f"({_MAX_COOLANT_F}°F). If above cap, sidecar ignored maxCoolantC (R2-k1).",
            )
