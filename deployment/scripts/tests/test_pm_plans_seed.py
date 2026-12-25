# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""seed_pm_plans: unit tests with fake DynamoDB tables (no AWS calls)."""
from __future__ import annotations

import datetime
import os
import sys

import boto3
import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")))

import readonly_guard  # noqa: E402
import seed_pm_plans as seed  # noqa: E402

# ── expected attribute set (G7-D4) ────────────────────────────────────────
EXPECTED_KEYS = frozenset({
    "fleetId", "planId", "taskCode", "basis", "interval",
    "appliesTo", "completions", "createdBySub", "updatedAt", "startDate",
})

TODAY = datetime.date(2026, 10, 1)


# ── fixture ───────────────────────────────────────────────────────────────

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

class FakePaginatedTable:
    """Splits items across exactly 3 pages (or fewer if len < 3)."""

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

    def scan(self, ProjectionExpression=None, ExclusiveStartKey=None, **_kw):
        if self._guarded:
            assert readonly_guard.process_guard_installed(), "scan called before readonly guard"
        idx = 0 if ExclusiveStartKey is None else ExclusiveStartKey["_pi"]
        resp = {"Items": list(self._pages[idx])}
        if idx + 1 < len(self._pages):
            resp["LastEvaluatedKey"] = {"_pi": idx + 1}
        return resp


class FakePlansTable:
    """Fake plans table that enforces attribute_not_exists(planId)."""

    def __init__(self, guarded=False):
        self._guarded = guarded
        self._store: dict[str, dict] = {}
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

    def scan(self, **_kw):  # not used but keeps interface consistent
        return {"Items": []}


def _fake_factory(fleets, vehicles, *, guarded=False):
    """Return a _build_clients_fn that injects fake tables."""
    plans_tbl = FakePlansTable(guarded=guarded)

    def _build(stage, region):
        if guarded:
            assert readonly_guard.process_guard_installed(), "_build_clients called before readonly guard"
        return (
            FakePaginatedTable(fleets, guarded=guarded),
            FakePaginatedTable(vehicles, guarded=guarded),
            plans_tbl,
        )

    return _build, plans_tbl


# ── powertrain plan counts ─────────────────────────────────────────────────

def test_electric_fleet_gets_exactly_5_plans_no_oil_change():
    plans = seed.build_plans("F1", "default", ["ev"], TODAY)
    assert len(plans) == 5
    assert all(p["taskCode"] != "OIL_CHANGE" for p in plans)
    assert any(p["taskCode"] == "HV_BATTERY_CHECK" for p in plans)


def test_hybrid_fleet_gets_6_plans():
    plans = seed.build_plans("F1", "default", ["hybrid"], TODAY)
    assert len(plans) == 6
    assert any(p["taskCode"] == "OIL_CHANGE" for p in plans)
    assert any(p["taskCode"] == "HV_BATTERY_CHECK" for p in plans)


def test_gasoline_gets_5_plans_with_oil_change_no_hv_battery():
    plans = seed.build_plans("F1", "default", ["ice"], TODAY)
    assert len(plans) == 5
    assert any(p["taskCode"] == "OIL_CHANGE" for p in plans)
    assert all(p["taskCode"] != "HV_BATTERY_CHECK" for p in plans)


def test_mixed_fleet_gets_per_powertrain_plans():
    plans = seed.build_plans("F1", "default", ["ev", "ice"], TODAY)
    pts = {p["appliesTo"]["powertrains"][0] for p in plans}
    assert pts == {"ev", "ice"}
    ev_tasks = {p["taskCode"] for p in plans if p["appliesTo"]["powertrains"] == ["ev"]}
    ice_tasks = {p["taskCode"] for p in plans if p["appliesTo"]["powertrains"] == ["ice"]}
    assert "HV_BATTERY_CHECK" in ev_tasks
    assert "HV_BATTERY_CHECK" not in ice_tasks
    assert "OIL_CHANGE" in ice_tasks
    assert "OIL_CHANGE" not in ev_tasks


def test_fleet_with_no_vehicles_gets_no_plans():
    plans = seed.build_plans("F1", "default", [], TODAY)
    assert plans == []


# ── W4: EV synonyms + unknown powertrain count ────────────────────────────

def test_ev_fueltype_synonym_gets_ev_plans():
    """fuelType 'EV' (uppercase) is a known synonym → ev plans, no OIL_CHANGE."""
    fleets = [{"fleetId": "FLT-U", "fleetType": "default"}]
    vehicles = [{"fleetId": "FLT-U", "fuelType": "EV"}]
    factory, plans_tbl = _fake_factory(fleets, vehicles)
    assert seed.run("staging", "us-west-2", apply=True, _build_clients_fn=factory) == 0
    assert len(plans_tbl.writes) == 5
    task_codes = {p["taskCode"] for p in plans_tbl.writes}
    assert "HV_BATTERY_CHECK" in task_codes
    assert "OIL_CHANGE" not in task_codes


def test_fleet_of_unknown_powertrains_prints_count_not_zero(capsys):
    """A fleet whose vehicles have no recognised fuelType prints an unknown count."""
    fleets = [{"fleetId": "FLT-U", "fleetType": "default"}]
    vehicles = [
        {"fleetId": "FLT-U", "fuelType": "hydrogen"},
        {"fleetId": "FLT-U"},  # missing fuelType
    ]
    factory, plans_tbl = _fake_factory(fleets, vehicles)
    assert seed.run("staging", "us-west-2", apply=False, _build_clients_fn=factory) == 0
    out = capsys.readouterr().out
    assert "2 vehicles, powertrain unknown" in out
    assert "0 vehicles" not in out
    assert plans_tbl.writes == []



def test_mixed_fleet_line_names_its_unknown_powertrain_vehicles(capsys):
    """Review cycle 2 B-W1: a fleet with known and unknown powertrains shows both counts."""
    fleets = [{"fleetId": "FLT-M", "fleetType": "default"}]
    vehicles = [
        {"fleetId": "FLT-M", "fuelType": "electric"},
        {"fleetId": "FLT-M", "fuelType": "hydrogen"},
        {"fleetId": "FLT-M"},
    ]
    factory, plans_tbl = _fake_factory(fleets, vehicles)
    assert seed.run("staging", "us-west-2", apply=False, _build_clients_fn=factory) == 0
    line = next(l for l in capsys.readouterr().out.splitlines() if "FLT-M [" in l)
    assert "vehicles(ev=1, unknown=2 (no plans))" in line
    assert plans_tbl.writes == []


# ── plan id determinism ────────────────────────────────────────────────────

def test_plan_id_literal_pinned():
    """Pin the exact SHA for ('FLT-1','OIL_CHANGE','ice') — mutant B-M7 fails here."""
    assert seed._plan_id("FLT-1", "OIL_CHANGE", "ice") == "plan-90f9fc6d9850abdd"


def test_plan_ids_are_deterministic():
    a = seed.build_plans("F1", "default", ["ev"], TODAY)
    b = seed.build_plans("F1", "default", ["ev"], TODAY)
    assert [p["planId"] for p in a] == [p["planId"] for p in b]


def test_plan_ids_start_with_plan_prefix():
    plans = seed.build_plans("F1", "default", ["ice"], TODAY)
    assert all(p["planId"].startswith("plan-") for p in plans)
    assert all(len(p["planId"]) == len("plan-") + 16 for p in plans)


# ── attribute names ────────────────────────────────────────────────────────

def test_every_item_has_exactly_the_expected_attributes():
    for pt in ("ev", "hybrid", "ice"):
        plans = seed.build_plans("F1", "default", [pt], TODAY)
        for plan in plans:
            assert set(plan.keys()) == EXPECTED_KEYS, f"bad keys for {pt}: {set(plan.keys())}"


# ── delivery intervals shorter than rental ────────────────────────────────

def test_delivery_intervals_shorter_than_rental():
    for pt in ("ev", "hybrid", "ice"):
        delivery = seed.build_plans("F1", "delivery", [pt], TODAY)
        rental = seed.build_plans("F1", "rental", [pt], TODAY)
        del_map = {p["taskCode"]: p["interval"] for p in delivery}
        rent_map = {p["taskCode"]: p["interval"] for p in rental}
        for code in del_map:
            assert del_map[code] < rent_map[code], (
                f"{code} delivery={del_map[code]} rental={rent_map[code]}"
            )


# ── dry run installs guard, writes nothing ────────────────────────────────

def test_dry_run_writes_nothing_and_installs_guard():
    fleets = [{"fleetId": "FLT-1", "fleetType": "default"}]
    vehicles = [{"fleetId": "FLT-1", "fuelType": "electric"}]
    factory, plans_tbl = _fake_factory(fleets, vehicles, guarded=True)

    assert not readonly_guard.process_guard_installed()
    rc = seed.run("staging", "us-west-2", apply=False, _build_clients_fn=factory)
    assert rc == 0
    assert readonly_guard.process_guard_installed()
    assert len(plans_tbl.writes) == 0


# ── apply twice: second run writes 0, all present ─────────────────────────

def test_apply_twice_second_run_writes_nothing():
    fleets = [{"fleetId": "FLT-A", "fleetType": "default"}]
    vehicles = [{"fleetId": "FLT-A", "fuelType": "electric"} for _ in range(3)]
    factory, plans_tbl = _fake_factory(fleets, vehicles)

    today1 = datetime.date(2026, 10, 1)
    rc1 = seed.run("staging", "us-west-2", apply=True, _build_clients_fn=factory, _today=today1)
    assert rc1 == 0
    first_writes = len(plans_tbl.writes)
    assert first_writes == 5  # ev powertrain

    # Different date: proves idempotency is date-independent (guards against B-M7)
    today2 = datetime.date(2026, 10, 8)
    rc2 = seed.run("staging", "us-west-2", apply=True, _build_clients_fn=factory, _today=today2)
    assert rc2 == 0
    # second run: all already present, no new writes appended
    assert len(plans_tbl.writes) == first_writes


# ── pagination: fleets and vehicles scanned over 3 pages ──────────────────

def test_scans_follow_last_evaluated_key_3_pages():
    # 9 fleet rows → 3 pages of 3
    fleets = [{"fleetId": f"FLT-{i}", "fleetType": "default"} for i in range(9)]
    vehicles = [{"fleetId": f"FLT-{i}", "fuelType": "gasoline"} for i in range(9)]
    factory, plans_tbl = _fake_factory(fleets, vehicles)

    rc = seed.run("staging", "us-west-2", apply=True, _build_clients_fn=factory)
    assert rc == 0
    # 9 fleets × 5 ice tasks = 45 plans
    assert len(plans_tbl.writes) == 9 * 5



# ── dry run reads what is already there (architect, G7) ───────────────────

def test_dry_run_after_apply_reports_every_plan_present(capsys):
    fleets = [{"fleetId": "FLT-A", "fleetType": "default"}]
    vehicles = [{"fleetId": "FLT-A", "fuelType": "hybrid"}]
    factory, plans_tbl = _fake_factory(fleets, vehicles)
    assert seed.run("staging", "us-west-2", apply=True, _build_clients_fn=factory) == 0
    capsys.readouterr()
    readonly_guard._uninstall_process_guard_for_tests()
    assert seed.run("staging", "us-west-2", apply=False, _build_clients_fn=factory) == 0
    out = capsys.readouterr().out
    assert "plans planned=6 written=0 present=6" in out
    assert len(plans_tbl.writes) == 6


def test_dry_run_before_the_table_exists_says_so_and_writes_nothing(capsys):
    fleets = [{"fleetId": "FLT-A", "fleetType": "default"}]
    vehicles = [{"fleetId": "FLT-A", "fuelType": "electric"}]
    factory, plans_tbl = _fake_factory(fleets, vehicles)
    plans_tbl.missing_table = True
    assert seed.run("staging", "us-west-2", apply=False, _build_clients_fn=factory) == 0
    out = capsys.readouterr().out
    assert "not deployed yet" in out and "plans planned=5 written=0 present=0" in out
    assert plans_tbl.writes == []
