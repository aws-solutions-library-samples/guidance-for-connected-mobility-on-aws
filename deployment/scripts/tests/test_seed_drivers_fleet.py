# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""seed_drivers.py: a seeded driver row carries its assigned car's fleetId.

Prompt 353 (issues/2026-12-15-remote-command-authz-gaps/): the commands API lets a
driver command their assigned car only while the car is enrolled in the driver row's
fleet. This seed used to write no fleetId at all (staging DRV-0001, DRV-0003), so every
freshly seeded driver would lose remote commands. `seed-fleet-enrollment` builds
enrollment from the vehicles row's fleetId, which is the value copied here.
"""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import seed_drivers  # noqa: E402


def test_assigned_driver_gets_the_cars_fleet():
    assert seed_drivers.driver_fleet_for("V1", {"V1": "demo-city-public"}) == "demo-city-public"


def test_bench_driver_and_fleetless_car_get_no_fleet():
    assert seed_drivers.driver_fleet_for(None, {"V1": "demo-city-public"}) is None
    assert seed_drivers.driver_fleet_for("V2", {"V2": ""}) is None
    assert seed_drivers.driver_fleet_for("V3", {}) is None


class _Table:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def scan(self, **kw):
        self.calls.append(kw)
        return self.pages[len(self.calls) - 1]


class _DDB:
    def __init__(self, table):
        self.table = table

    def Table(self, _name):
        return self.table


def test_vehicle_scan_reads_every_page_with_fleets():
    t = _Table([
        {"Items": [{"vehicleId": "V1", "fleetId": "demo-city-public"}], "LastEvaluatedKey": {"k": 1}},
        {"Items": [{"vehicleId": "V2"}]},
    ])
    assert seed_drivers._scan_real_vehicles(_DDB(t)) == {"V1": "demo-city-public", "V2": ""}
    assert "fleetId" in t.calls[0]["ProjectionExpression"]
    assert t.calls[1]["ExclusiveStartKey"] == {"k": 1}


# ── the written rows (review p353 c1 Warning): main() end to end with a fake DynamoDB ──

class _Batch:
    def __init__(self, sink):
        self.sink = sink

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def put_item(self, Item):
        self.sink.append(Item)


class _FakeResource:
    def __init__(self, vehicles):
        self.vehicles = vehicles
        self.puts = []

    def Table(self, name):
        resource = self

        class _T:
            def scan(self, **_kw):
                return {"Items": [dict(v) for v in resource.vehicles]}

            def batch_writer(self):
                return _Batch(resource.puts)

        assert name in (seed_drivers.VEHICLES_TABLE, seed_drivers.TABLE), name
        return _T()


def test_main_writes_each_assigned_driver_into_its_cars_fleet(monkeypatch):
    vehicles = [{"vehicleId": f"V{i}", "fleetId": f"fleet-{i % 3}"} for i in range(20)]
    vehicles.append({"vehicleId": "V-NOFLEET"})
    fake = _FakeResource(vehicles)
    monkeypatch.setattr(seed_drivers.boto3, "resource", lambda *_a, **_k: fake)
    monkeypatch.setenv("NUM_DRIVERS", "14")
    for var in ("RANDOM_SEED", "DRIVER_UNASSIGNED_SHARE", "VEHICLE_POOL_SIZE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(sys, "argv", ["seed_drivers.py"])
    seed_drivers.main()

    fleets = {v["vehicleId"]: v.get("fleetId") for v in vehicles}
    assert len(fake.puts) == 14
    assigned = [d for d in fake.puts if d.get("assignedVehicleId")]
    bench = [d for d in fake.puts if not d.get("assignedVehicleId")]
    assert assigned and bench  # anti-vacuity
    for d in assigned:
        if fleets[d["assignedVehicleId"]]:
            assert d["fleetId"] == fleets[d["assignedVehicleId"]], d["driverId"]
        else:
            assert "fleetId" not in d, d["driverId"]
    for d in bench:
        assert "fleetId" not in d, d["driverId"]
