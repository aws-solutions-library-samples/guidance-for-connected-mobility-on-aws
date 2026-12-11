# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""migrate_pm_schedules_to_plans: unit tests with fake DynamoDB tables (no AWS calls)."""
from __future__ import annotations

import os
import sys

import boto3
import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")))

import readonly_guard  # noqa: E402
import migrate_pm_schedules_to_plans as mig  # noqa: E402

# ── expected attribute set (G7-D4, single-vehicle plan) ──────────────────
EXPECTED_KEYS = frozenset({
    "fleetId", "planId", "taskCode", "basis", "interval",
    "vehicleId", "startDate", "completions", "createdBySub", "updatedAt",
})


# ── autouse fixture ───────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    for k in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN",
              "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_ENDPOINT_URL"):
        monkeypatch.delenv(k, raising=False)
    yield
    readonly_guard._uninstall_process_guard_for_tests()
    if boto3.DEFAULT_SESSION is not None:
        try:
            boto3.DEFAULT_SESSION.events.unregister(
                "before-call.*.*", unique_id="readonly-guard"
            )
        except Exception:  # noqa: BLE001
            pass
        boto3.DEFAULT_SESSION = None


# ── fake tables ───────────────────────────────────────────────────────────

class FakePaginatedSchedulesTable:
    """Fake pm-schedules table with 3-page scan pagination."""

    def __init__(self, all_items, guarded=False):
        self._guarded = guarded
        items = list(all_items)
        n = len(items)
        if n == 0:
            self._pages: list[list] = [[]]
        else:
            p1 = max(1, n // 3)
            p2 = max(p1 + 1, 2 * n // 3) if n > 1 else p1
            self._pages = [p for p in [items[:p1], items[p1:p2], items[p2:]] if p]

    def scan(self, ExclusiveStartKey=None, **_kw):
        if self._guarded:
            assert readonly_guard.process_guard_installed(), "scan called before readonly guard"
        idx = 0 if ExclusiveStartKey is None else ExclusiveStartKey["_pi"]
        resp = {"Items": list(self._pages[idx])}
        if idx + 1 < len(self._pages):
            resp["LastEvaluatedKey"] = {"_pi": idx + 1}
        return resp


class FakeVehiclesTable:
    """Fake vehicles table backing get_item by vehicleId."""

    def __init__(self, vehicles: dict, guarded=False):
        self._store = vehicles  # {vehicleId: item_dict}
        self._guarded = guarded

    def get_item(self, Key):
        if self._guarded:
            assert readonly_guard.process_guard_installed(), "get_item called before readonly guard"
        item = self._store.get(Key.get("vehicleId", ""))
        # A vehicle given without a fleetId sits in FLT-1, the schedules' default fleet.
        return {"Item": {"fleetId": "FLT-1", **item}} if item else {}


class FakePlansTable:
    """Fake pm-plans table enforcing attribute_not_exists(planId)."""

    def __init__(self, guarded=False):
        self._store: dict[str, dict] = {}
        self._guarded = guarded
        self.writes: list[dict] = []

    def put_item(self, Item, ConditionExpression=None):  # noqa: N803
        pid = Item["planId"]
        if ConditionExpression is not None and pid in self._store:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException",
                           "Message": "condition failed"}},
                "PutItem",
            )
        self._store[pid] = Item
        self.writes.append(Item)

    def get_item(self, Key):  # noqa: N803 — dry run's read-only existence check
        if self._guarded:
            assert readonly_guard.process_guard_installed(), "get_item called before readonly guard"
        if getattr(self, "missing_table", False):
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "no table"}}, "GetItem")
        item = self._store.get(Key["planId"])
        return {"Item": item} if item is not None else {}



def _factory(schedules, vehicles_dict, *, guarded=False):
    """Return (_build_clients_fn, plans_tbl)."""
    plans_tbl = FakePlansTable(guarded=guarded)

    def _build(stage, region):
        if guarded:
            assert readonly_guard.process_guard_installed(), "_build_clients called before readonly guard"
        return (
            FakePaginatedSchedulesTable(schedules, guarded=guarded),
            FakeVehiclesTable(vehicles_dict, guarded=guarded),
            plans_tbl,
        )

    return _build, plans_tbl


def _sched(
    schedule_id="SCH-001",
    vehicle_id="VEH-001",
    fleet_id="FLT-1",
    basis="mileage",
    interval=5000,
    task_code="OIL_CHANGE",
    last_performed="2026-01-15",
    completions=None,
):
    return {
        "scheduleId": schedule_id,
        "vehicleId": vehicle_id,
        "fleetId": fleet_id,
        "basis": basis,
        "intervalValue": interval,
        "taskCode": task_code,
        "lastPerformedAt": last_performed,
        "nextDueDate": "2026-07-15",
        "nextDueValue": 55000,
        "taskDescription": "Service task",
        "provenance": "seed",
        "completions": completions or [],
    }


# ── tests ─────────────────────────────────────────────────────────────────

def test_n_schedules_produce_n_plans_with_expected_ids():
    scheds = [
        _sched("SCH-A", vehicle_id="VEH-001"),
        _sched("SCH-B", vehicle_id="VEH-002"),
        _sched("SCH-C", vehicle_id="VEH-003"),
    ]
    vehs = {
        "VEH-001": {"vehicleId": "VEH-001", "vin": "VA1"},
        "VEH-002": {"vehicleId": "VEH-002", "vin": "VA2"},
        "VEH-003": {"vehicleId": "VEH-003", "vin": "VA3"},
    }
    factory, plans_tbl = _factory(scheds, vehs)

    rc = mig.run("staging", "us-west-2", apply=True, _build_clients_fn=factory)
    assert rc == 0
    assert len(plans_tbl.writes) == 3
    ids = {p["planId"] for p in plans_tbl.writes}
    assert ids == {"plan-mig-SCH-A", "plan-mig-SCH-B", "plan-mig-SCH-C"}


def test_completions_mapped_and_last_performed_added_once():
    old_comps = [
        {"scheduleId": "S1", "completedDate": "2025-06-01", "provenance": "operator"},
        {"scheduleId": "S1", "completedDate": "2025-09-01", "provenance": "operator"},
    ]
    sched = _sched("S1", last_performed="2026-01-15", completions=old_comps)
    vehs = {"VEH-001": {"vehicleId": "VEH-001", "vin": "V001"}}
    factory, plans_tbl = _factory([sched], vehs)

    rc = mig.run("staging", "us-west-2", apply=True, _build_clients_fn=factory)
    assert rc == 0
    plan = plans_tbl.writes[0]
    dates = [c["completedOn"] for c in plan["completions"]]
    assert sorted(dates) == ["2025-06-01", "2025-09-01", "2026-01-15"]
    for c in plan["completions"]:
        assert c["operatorSub"] == "migration"
        assert c["source"] == "migrated"
        assert c["vin"] == "V001"


def test_last_performed_not_duplicated_when_already_in_completions():
    old_comps = [{"scheduleId": "S1", "completedDate": "2026-01-15", "provenance": "op"}]
    sched = _sched("S1", last_performed="2026-01-15", completions=old_comps)
    vehs = {"VEH-001": {"vehicleId": "VEH-001", "vin": "V001"}}
    factory, plans_tbl = _factory([sched], vehs)

    mig.run("staging", "us-west-2", apply=True, _build_clients_fn=factory)
    plan = plans_tbl.writes[0]
    assert [c["completedOn"] for c in plan["completions"]] == ["2026-01-15"]


def test_unknown_vehicle_is_skipped_and_counted(capsys):
    """A plan belongs to its vehicle's current fleet; with no vehicle there is none
    (architect change after the 2026-10-09 live dry run)."""
    sched = _sched("S1", vehicle_id="VEH-GONE", last_performed="2026-01-15")
    factory, plans_tbl = _factory([sched], {})
    rc = mig.run("staging", "us-west-2", apply=True, _build_clients_fn=factory)
    assert rc == 0
    assert plans_tbl.writes == []
    assert "missing_vehicle=1" in capsys.readouterr().out


def test_plan_goes_under_the_vehicles_current_fleet(capsys):
    """Live dry run 2026-10-09: every schedule's vehicle had moved into a demo fleet."""
    sched = _sched("S1", vehicle_id="VEH-1", fleet_id="FLEET-OLD")
    vehs = {"VEH-1": {"vehicleId": "VEH-1", "vin": "V1", "fleetId": "demo-city-public"}}
    factory, plans_tbl = _factory([sched], vehs)
    assert mig.run("staging", "us-west-2", apply=True, _build_clients_fn=factory) == 0
    assert [w["fleetId"] for w in plans_tbl.writes] == ["demo-city-public"]
    out = capsys.readouterr().out
    assert "moved_fleet=1" in out and "demo-city-public" in out and "FLEET-OLD" not in out.split("Totals")[0]


def test_engine_hours_basis_skipped_and_counted():
    scheds = [
        _sched("S-SKIP", basis="engine_hours", vehicle_id="VEH-001"),
        _sched("S-OK",   basis="mileage",      vehicle_id="VEH-002"),
    ]
    vehs = {
        "VEH-001": {"vehicleId": "VEH-001", "vin": "V1"},
        "VEH-002": {"vehicleId": "VEH-002", "vin": "V2"},
    }
    factory, plans_tbl = _factory(scheds, vehs)

    rc = mig.run("staging", "us-west-2", apply=True, _build_clients_fn=factory)
    assert rc == 0
    assert len(plans_tbl.writes) == 1
    assert plans_tbl.writes[0]["planId"] == "plan-mig-S-OK"


def test_missing_fleet_id_skipped():
    scheds = [
        {"scheduleId": "S-NOFLT", "vehicleId": "VEH-001",
         "basis": "mileage", "intervalValue": 5000,
         "taskCode": "OIL_CHANGE", "lastPerformedAt": "2026-01-01",
         "completions": []},
        _sched("S-OK"),
    ]
    vehs = {"VEH-001": {"vehicleId": "VEH-001", "vin": "V1"}}
    factory, plans_tbl = _factory(scheds, vehs)

    rc = mig.run("staging", "us-west-2", apply=True, _build_clients_fn=factory)
    assert rc == 0
    assert len(plans_tbl.writes) == 1
    assert plans_tbl.writes[0]["planId"] == "plan-mig-S-OK"


def test_dry_run_writes_nothing_and_guard_raises():
    scheds = [_sched()]
    vehs = {"VEH-001": {"vehicleId": "VEH-001", "vin": "V001"}}
    factory, plans_tbl = _factory(scheds, vehs, guarded=True)

    assert not readonly_guard.process_guard_installed()
    rc = mig.run("staging", "us-west-2", apply=False, _build_clients_fn=factory)
    assert rc == 0
    assert readonly_guard.process_guard_installed()
    assert len(plans_tbl.writes) == 0

    from readonly_guard import ReadOnlyViolation
    client = boto3.client("dynamodb", region_name="us-east-1")
    with pytest.raises(ReadOnlyViolation):
        client.put_item(TableName="any", Item={})


def test_apply_twice_is_idempotent():
    scheds = [
        _sched("S1", vehicle_id="VEH-001"),
        _sched("S2", vehicle_id="VEH-002"),
    ]
    vehs = {
        "VEH-001": {"vehicleId": "VEH-001", "vin": "V1"},
        "VEH-002": {"vehicleId": "VEH-002", "vin": "V2"},
    }
    factory, plans_tbl = _factory(scheds, vehs)

    rc1 = mig.run("staging", "us-west-2", apply=True, _build_clients_fn=factory)
    assert rc1 == 0
    first_writes = len(plans_tbl.writes)
    assert first_writes == 2

    rc2 = mig.run("staging", "us-west-2", apply=True, _build_clients_fn=factory)
    assert rc2 == 0
    assert len(plans_tbl.writes) == first_writes  # no new writes on second run


def test_item_attribute_keys_exactly_expected_set():
    scheds = [_sched("S1")]
    vehs = {"VEH-001": {"vehicleId": "VEH-001", "vin": "V001"}}
    factory, plans_tbl = _factory(scheds, vehs)

    mig.run("staging", "us-west-2", apply=True, _build_clients_fn=factory)
    assert len(plans_tbl.writes) == 1
    assert set(plans_tbl.writes[0].keys()) == EXPECTED_KEYS


def test_scan_follows_last_evaluated_key_3_pages():
    # 9 schedule rows → FakePaginatedSchedulesTable splits across 3 pages
    scheds = [_sched(f"S{i}", vehicle_id=f"VEH-{i:03d}") for i in range(9)]
    vehs = {f"VEH-{i:03d}": {"vehicleId": f"VEH-{i:03d}", "vin": f"VIN{i}"}
            for i in range(9)}
    factory, plans_tbl = _factory(scheds, vehs)

    rc = mig.run("staging", "us-west-2", apply=True, _build_clients_fn=factory)
    assert rc == 0
    assert len(plans_tbl.writes) == 9
    assert {p["planId"] for p in plans_tbl.writes} == {f"plan-mig-S{i}" for i in range(9)}



# ── W3 / G7-D15: EV OIL_CHANGE skip ────────────────────────────────────

def test_ev_oil_change_not_migrated_and_counted(capsys):
    """An OIL_CHANGE schedule on an electric vehicle is skipped, not written."""
    scheds = [_sched("S-EV-OIL")]  # task_code="OIL_CHANGE" by default
    vehs = {"VEH-001": {"vehicleId": "VEH-001", "vin": "V1", "fuelType": "electric"}}
    factory, plans_tbl = _factory(scheds, vehs)

    rc = mig.run("staging", "us-west-2", apply=True, _build_clients_fn=factory)
    assert rc == 0
    assert plans_tbl.writes == []
    out = capsys.readouterr().out
    assert "skipped_ev_oil_change=1" in out


@pytest.mark.parametrize("fuel", [
    "electric", "ev", "bev", "battery-electric", "battery_electric",
    "Electric", "EV", "BEV",
])
def test_ev_synonyms_skip_oil_change(fuel, capsys):
    """All EV synonym spellings (case-insensitive) skip OIL_CHANGE."""
    scheds = [_sched("S1")]
    vehs = {"VEH-001": {"vehicleId": "VEH-001", "vin": "V1", "fuelType": fuel}}
    factory, plans_tbl = _factory(scheds, vehs)
    mig.run("staging", "us-west-2", apply=True, _build_clients_fn=factory)
    assert plans_tbl.writes == [], f"OIL_CHANGE was written for fuelType={fuel!r}"
    assert "skipped_ev_oil_change=1" in capsys.readouterr().out


def test_ev_oil_change_controls(capsys):
    """ICE OIL_CHANGE and EV TIRE_ROTATION both produce plans (controls)."""
    scheds = [
        _sched("S-ICE",  vehicle_id="VEH-ICE",  task_code="OIL_CHANGE"),
        _sched("S-TIRE", vehicle_id="VEH-EV",   task_code="TIRE_ROTATION"),
    ]
    vehs = {
        "VEH-ICE": {"vehicleId": "VEH-ICE", "vin": "V1", "fuelType": "gasoline"},
        "VEH-EV":  {"vehicleId": "VEH-EV",  "vin": "V2", "fuelType": "electric"},
    }
    factory, plans_tbl = _factory(scheds, vehs)
    mig.run("staging", "us-west-2", apply=True, _build_clients_fn=factory)
    written_ids = {p["planId"] for p in plans_tbl.writes}
    assert written_ids == {"plan-mig-S-ICE", "plan-mig-S-TIRE"}
    assert "skipped_ev_oil_change=0" in capsys.readouterr().out
