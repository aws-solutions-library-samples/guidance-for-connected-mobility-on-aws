# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for live_tier_cost_meter.py."""
from __future__ import annotations

import importlib
import sys

import boto3
import pytest
from datetime import timedelta as _td

import readonly_guard  # type: ignore[import]

# ---------------------------------------------------------------------------
# Autouse fixture: restore boto3 default session and uninstall the process guard
# after each test so guard state doesn't bleed between tests.
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _restore_guard():
    """Undo any guard installation so tests are isolated."""
    yield
    # Remove event-level guard from default session if registered
    if boto3.DEFAULT_SESSION is not None:
        try:
            boto3.DEFAULT_SESSION.events.unregister(
                "before-call.*.*", unique_id="readonly-guard"
            )
        except Exception:
            pass
    boto3.DEFAULT_SESSION = None
    # Undo process-level guard
    readonly_guard._uninstall_process_guard_for_tests()


# ---------------------------------------------------------------------------
# Lazy import helper so the module is freshly evaluated in tests that need it
# ---------------------------------------------------------------------------
def _mod():
    if "live_tier_cost_meter" in sys.modules:
        return sys.modules["live_tier_cost_meter"]
    import deployment.scripts.live_tier_cost_meter as m  # noqa: F401
    return sys.modules["deployment.scripts.live_tier_cost_meter"]


# ---------------------------------------------------------------------------
# Step 1 tests — argparse skeleton
# ---------------------------------------------------------------------------
class TestParser:
    def test_defaults(self):
        m = _mod()
        args = m._build_parser().parse_args(
            ["--period-start", "2026-10-01", "--period-end", "2026-11-01"]
        )
        assert args.stage == "staging"
        assert args.region == "us-west-2"
        assert args.step == 25

    def test_ceiling_keys(self):
        m = _mod()
        assert set(m.CEILING_USD) == {25, 50, 100, 200}
        assert m.CEILING_USD[25] == 200
        assert m.CEILING_USD[200] == 1500


class TestPricingConstants:
    def test_fargate_task_hr_is_composite(self):
        m = _mod()
        expected = m.FARGATE_VCPU_HR * 0.5 + m.FARGATE_GB_HR * 1.0
        assert abs(m.FARGATE_TASK_HR - expected) < 1e-9

    def test_all_prices_positive(self):
        m = _mod()
        for name in ("FARGATE_VCPU_HR", "FARGATE_GB_HR", "FARGATE_TASK_HR",
                     "T4G_MEDIUM_HR", "IOT_PER_MILLION",
                     "SECRETS_PER_SECRET_MONTH", "DYNAMO_PER_MILLION_WRU"):
            assert getattr(m, name) > 0, f"{name} must be positive"


# ---------------------------------------------------------------------------
# Fixture builders for totals() tests — items produced by the real planner
# so the tests fail if live_tier_cost_meter reverts to the old `driveType` field.
# Since task 5.3 a FleetWise car's agent items come from plan_live_tier_day (one
# per per-drive agent window); plan_vehicle_day(is_fwe=True) emits drives only.
# ---------------------------------------------------------------------------
from simulation.live_tier.planner import plan_vehicle_day as _pvd  # type: ignore[import]
from simulation.live_tier.planner import plan_live_tier_day as _pltd  # type: ignore[import]

_DUTY_CYCLE = {
    "test-fleet": {
        "weekdays": list(range(7)),
        "trips_per_day": 2,
        "miles_per_trip": 10.0,
        "operating_hours": [8, 18],
        "timezone": "UTC",
        "avg_speed_mph": 30.0,
        "safety_event_rate": 0.0,
    }
}
_PLAN_DATE = "2026-10-06"   # Tuesday — in weekdays [0..6]
_LOCATION = {"locationId": "LOC-TEST", "latitude": 37.0, "longitude": -122.0}
_VEHICLE_A = {"vehicleId": "VEH-A", "vin": "VIN-A001", "fleetId": "test-fleet"}
_VEHICLE_B = {"vehicleId": "VEH-B", "vin": "VIN-B001", "fleetId": "test-fleet"}


def _as_done(item: dict) -> dict:
    """Return a copy of a plan item marked DONE with billing timestamps."""
    return {**item, "status": "DONE",
            "startedAt": item["startAt"], "doneAt": item["endAt"]}


def _live_tier_items(vehicles: list, duty_cycle: dict = _DUTY_CYCLE,
                     n_non_live_tier: int = 1) -> list:
    """The live tier's real plan for *vehicles* on _PLAN_DATE (FleetWise, staggered)."""
    return _pltd(vehicles, _PLAN_DATE, n_non_live_tier=n_non_live_tier,
                 snapshot_fn=lambda _vid: None, duty_cycle=duty_cycle,
                 locations={v["vehicleId"]: _LOCATION for v in vehicles})


def _minutes(item: dict) -> float:
    from datetime import datetime
    t0 = datetime.fromisoformat(item["startAt"].replace("Z", "+00:00"))
    t1 = datetime.fromisoformat(item["endAt"].replace("Z", "+00:00"))
    return (t1 - t0).total_seconds() / 60.0


# VEH-A: mqtt_direct, 2 drives (kind=drive, mode=mqtt_direct), each 10 mi/30 mph = 20 min
_ITEMS_A = [_as_done(it) for it in
            _pvd(_VEHICLE_A, _PLAN_DATE, location=_LOCATION, is_fwe=False,
                 duty_cycle=_DUTY_CYCLE)]
# VEH-B: FWE live tier: 2 drives (mode=fwe, 20 min each, hours apart), each with its
# own agent window [start − 5 min, end + 5 min] = 30 min → 2 agent items, 60 min.
_ITEMS_B = [_as_done(it) for it in _live_tier_items([_VEHICLE_B])]

# Full fixture: 6 DONE items + 3 extra with non-billing statuses
ITEMS_FIXTURE = (
    _ITEMS_A +
    _ITEMS_B +
    [{**_ITEMS_A[0], "status": "FAILED"}] +
    [{**_ITEMS_A[0], "status": "MISSED"}] +
    [{**_ITEMS_B[0], "status": "SKIPPED"}]
)
# Roster entries use 'mode' (not 'driveType')
ROSTER_FIXTURE = [
    {"planDate": "roster", "sk": "VEH-A", "vehicleId": "VEH-A",
     "vin": "VIN-A001", "mode": "mqtt_direct"},
    {"planDate": "roster", "sk": "VEH-B", "vehicleId": "VEH-B",
     "vin": "VIN-B001", "mode": "fwe"},
]
DAYS = 1


class TestTotals:
    """Hand-computed expected values for the 2-vehicle planner fixture.

    VEH-A (mqtt_direct, non-EV): 2 drives × 20 min = 40 min mqtt_direct.
    VEH-B (fwe, non-EV): 2 per-drive agent windows × 30 min = 60 min agent, and 2
    drives (mode=fwe, not billed as Fargate). DAYS = 1.
    """

    def _run(self):
        return _mod().totals(ITEMS_FIXTURE, ROSTER_FIXTURE, DAYS)

    def test_fixture_is_the_per_drive_agent_shape(self):
        agents = [it for it in _ITEMS_B if it["kind"] == "agent"]
        drives = [it for it in _ITEMS_B if it["kind"] == "drive"]
        assert len(drives) == 2 and all(d["mode"] == "fwe" for d in drives), _ITEMS_B
        assert [_minutes(a) for a in agents] == [30.0, 30.0], agents

    def test_failed_missed_skipped_not_billed(self):
        from live_tier_cost_meter import (  # type: ignore[import]
            FARGATE_TASK_HR, T4G_MEDIUM_HR, IOT_PER_MILLION,
            SECRETS_PER_SECRET_MONTH, DYNAMO_PER_MILLION_WRU,
        )
        # kind=drive / mode=mqtt_direct items only (VEH-A DONE drives)
        mqtt_mins = 40.0    # 2 × 20 min
        agent_mins = 60.0   # VEH-B: 2 agent windows × 30 min (SKIPPED copy not billed)

        # W7: FWE tasks on EC2, not Fargate; host = ceil(1/3)×24h×1day
        fargate = (mqtt_mins / 60.0) * FARGATE_TASK_HR
        fwe = 1 * 24 * DAYS * T4G_MEDIUM_HR
        iot = (mqtt_mins * 3.75 + agent_mins * 12.0) / 1e6 * IOT_PER_MILLION
        secrets = 1 * (DAYS / 30.0) * SECRETS_PER_SECRET_MONTH
        wrus = (mqtt_mins + agent_mins) * 4.0 + len(ITEMS_FIXTURE)
        dynamo = wrus / 1e6 * DYNAMO_PER_MILLION_WRU
        expected_total = fargate + fwe + iot + secrets + dynamo

        result = self._run()
        assert abs(result["period_total"] - round(expected_total, 6)) < 5e-6, (  # 5 lines, each rounded to 1e-6
            f"period_total mismatch: {result['period_total']} vs {expected_total:.6f}"
        )

    def test_run_rate_is_30d_projection(self):
        result = self._run()
        expected = result["period_total"] * 30.0 / DAYS
        assert abs(result["run_rate_30d"] - round(expected, 6)) < 1e-9

    def test_line_keys(self):
        result = self._run()
        services = {ln["service"] for ln in result["lines"]}
        assert services == {"fargate", "fwe_host", "iot", "secrets", "dynamodb"}

    def test_all_lines_non_negative(self):
        for ln in self._run()["lines"]:
            assert ln["usd"] >= 0, f"{ln['service']} usd should be >= 0"


class TestAgentBillingWindow:
    """W-L1: real agent items have startedAt==doneAt; bill from planned startAt..endAt."""

    def _iot_usd(self, items):
        result = _mod().totals(items, [], 1)
        return next(ln for ln in result["lines"] if ln["service"] == "iot")["usd"]

    def _agent_item(self):
        # A real FWE live-tier agent item (one per-drive window, 30 min)
        return next(it for it in _live_tier_items([_VEHICLE_B]) if it["kind"] == "agent")

    def test_agent_billing_uses_planned_window_when_startedAt_equals_doneAt(self):
        """Agent item where startedAt==doneAt (dispatcher shape) must bill IoT/DDB from startAt..endAt."""
        from live_tier_cost_meter import (  # type: ignore[import]
            IOT_PER_MILLION, DYNAMO_PER_MILLION_WRU,
        )
        m = _mod()
        agent_item = self._agent_item()
        assert _minutes(agent_item) == 30.0, agent_item
        # Simulate exactly what dispatcher writes: claim tick == finish tick
        now_tick = agent_item["startAt"]
        done_item = {**agent_item, "status": "DONE",
                     "startedAt": now_tick, "doneAt": now_tick}
        result = m.totals([done_item], [], 1)
        iot_line = next(ln for ln in result["lines"] if ln["service"] == "iot")
        ddb_line = next(ln for ln in result["lines"] if ln["service"] == "dynamodb")
        # 30 min × 12 msg/min = 360 IoT messages
        expected_iot = (30.0 * 12.0) / 1_000_000.0 * IOT_PER_MILLION
        assert abs(iot_line["usd"] - round(expected_iot, 6)) < 1e-6, (
            f"agent IoT: {iot_line['usd']} (expected ~{expected_iot:.6f}); "
            "startedAt==doneAt must not zero out agent_minutes"
        )
        expected_ddb = (30.0 * 4.0 + 1) / 1_000_000.0 * DYNAMO_PER_MILLION_WRU
        assert abs(ddb_line["usd"] - round(expected_ddb, 6)) < 1e-9, ddb_line

    def test_stopped_agent_window_is_billed_like_done(self):
        """The dispatcher moves an agent item DONE -> STOPPED when it stops the agent at
        the window's end, so every finished window reads STOPPED and must still bill."""
        agent_item = self._agent_item()
        tick = agent_item["startAt"]
        done = {**agent_item, "status": "DONE", "startedAt": tick, "doneAt": tick}
        stopped = {**done, "status": "STOPPED", "stoppedAt": agent_item["endAt"]}
        assert self._iot_usd([done]) > 0
        assert self._iot_usd([stopped]) == self._iot_usd([done]), (
            "a STOPPED agent window must bill the same as a DONE one")
        result = _mod().totals([stopped], [], 1)
        fwe_line = next(ln for ln in result["lines"] if ln["service"] == "fwe_host")
        assert abs(fwe_line["usd"] - round(24 * _mod().T4G_MEDIUM_HR, 6)) < 1e-9


def _agent(plan_date: str, start: str, end: str, status: str = "DONE") -> dict:
    """An agent item in the dispatcher's real shape: startedAt == doneAt."""
    return {"planDate": plan_date, "kind": "agent", "status": status,
            "startAt": f"{plan_date}T{start}Z", "endAt": f"{plan_date}T{end}Z",
            "startedAt": f"{plan_date}T{start}Z", "doneAt": f"{plan_date}T{start}Z"}


class TestW7FweHostArithmetic:
    """W7: FWE host cost = ceil(n/3) × 24 h × days × T4G_MEDIUM_HR (hand-computed),
    n = the most agents running at once on the date (task 5.3: agents run per drive).
    W-L2: clamped to min(3,max(1,...)); per-date from agent items, not today's roster.
    """

    def _host_usd(self, items, days=1):
        result = _mod().totals(items, [], days)
        return next(ln for ln in result["lines"] if ln["service"] == "fwe_host")["usd"]

    def test_fwe_host_uses_24h_per_day(self):
        """7 FWE cars whose drives coincide (live-tier plan, cap 8) → 7 agents at once
        → ceil(7/3)=3 hosts × 24 h × 1 day."""
        m = _mod()
        vehicles = [{"vehicleId": f"VEH-F{i}", "vin": f"VIN-F{i:03d}", "fleetId": "test-fleet"}
                    for i in range(7)]
        items = [_as_done(it) for it in _live_tier_items(vehicles, n_non_live_tier=0)
                 if it["kind"] == "agent"]
        assert len(items) == 14, "7 cars × 2 per-drive agent windows"
        expected = 3 * 24 * 1 * m.T4G_MEDIUM_HR  # ceil(7/3)=3, clamped min(3,3)=3
        assert abs(self._host_usd(items) - round(expected, 6)) < 1e-9, (
            f"fwe_host usd {self._host_usd(items)} != {expected}"
        )

    def test_fwe_host_10_vehicles_clamped_to_3(self):
        """W-L2: 10 FWE agents running at once → min(3,max(1,ceil(10/3)))=3 hosts, not 4."""
        m = _mod()
        items = [_agent(_PLAN_DATE, "10:00:00", "10:30:00") for _ in range(10)]
        expected = 3 * 24 * 1 * m.T4G_MEDIUM_HR  # ASG max=3
        assert abs(self._host_usd(items) - round(expected, 6)) < 1e-9, (
            f"10 FWE agents must bill 3 hosts (ASG max), got {self._host_usd(items)}"
        )

    def test_fwe_host_counts_agents_at_once_not_agent_items(self):
        """Task 5.3: one car with 4 drives has 4 agent items and never more than 1
        agent running → 1 host, not ceil(4/3)=2. Live-tier plan, 4 trips a day."""
        m = _mod()
        duty = {"test-fleet": {**_DUTY_CYCLE["test-fleet"], "trips_per_day": 4}}
        items = [_as_done(it) for it in _live_tier_items([_VEHICLE_B], duty_cycle=duty)
                 if it["kind"] == "agent"]
        assert len(items) == 4, items
        assert abs(self._host_usd(items) - round(24 * m.T4G_MEDIUM_HR, 6)) < 1e-9, (
            f"4 non-overlapping agent windows must bill 1 host, got {self._host_usd(items)}")

    def test_fwe_host_touching_windows_do_not_overlap(self):
        """Back-to-back windows (one ends as the next starts) don't run at once: 3 agents
        10-11 and 3 more 11-12 are 3 at once (1 host), not 6 (2 hosts); 4 overlapping
        ones are 4 at once (2 hosts)."""
        m = _mod()
        touching = ([_agent(_PLAN_DATE, "10:00:00", "11:00:00") for _ in range(3)]
                    + [_agent(_PLAN_DATE, "11:00:00", "12:00:00") for _ in range(3)])
        assert abs(self._host_usd(touching) - round(24 * m.T4G_MEDIUM_HR, 6)) < 1e-9, (
            f"touching windows billed {self._host_usd(touching)}, expected 1 host")
        overlapping = [_agent(_PLAN_DATE, "10:00:00", f"1{h + 1}:00:00") for h in range(4)]
        assert abs(self._host_usd(overlapping) - round(2 * 24 * m.T4G_MEDIUM_HR, 6)) < 1e-9

    def test_fwe_host_zero_fwe_gets_asg_minimum(self):
        """W-L2: 0 FWE agent items → 1 host (ASG min_capacity=1), not 0."""
        m = _mod()
        result = m.totals([], [], 1)
        fwe_line = next(ln for ln in result["lines"] if ln["service"] == "fwe_host")
        expected = 1 * 24 * 1 * m.T4G_MEDIUM_HR  # ASG min=1
        assert abs(fwe_line["usd"] - round(expected, 6)) < 1e-9, (
            f"0 FWE vehicles must still bill 1 host (ASG min), got {fwe_line['usd']}"
        )

    def test_fwe_host_multi_date_counting(self):
        """W2: 3 dates – date1=3 agents (1 host), date2=7 (3 hosts), date3=none (1 host floor).
        Expected fwe_host_hours = (1+3+1)×24 = 5×24.  Catches Cm3-1 (period sum) and
        Cm3-4 (remaining_days=0 when any date has agents).
        Items in dispatcher's real shape: planDate, kind='agent', status='DONE',
        startAt/endAt=UTC day, startedAt==doneAt.
        """
        m = _mod()
        d1, d2, d3 = "2026-10-04", "2026-10-05", "2026-10-06"

        def _agent_item(plan_date: str) -> dict:
            return {
                "planDate": plan_date,
                "kind": "agent",
                "status": "DONE",
                "startAt": f"{plan_date}T00:00:00Z",
                "endAt": f"{plan_date}T23:59:59Z",
                "startedAt": f"{plan_date}T00:00:00Z",   # dispatcher: startedAt == doneAt
                "doneAt": f"{plan_date}T00:00:00Z",
            }

        items = (
            [_agent_item(d1) for _ in range(3)] +    # ceil(3/3)=1 host
            [_agent_item(d2) for _ in range(7)]      # ceil(7/3)=3 hosts; d3 has none → floor=1
        )
        result = m.totals(items, [], 3)
        fwe_line = next(ln for ln in result["lines"] if ln["service"] == "fwe_host")
        expected = 5 * 24 * m.T4G_MEDIUM_HR
        assert abs(fwe_line["usd"] - round(expected, 6)) < 1e-9, (
            f"fwe_host usd {fwe_line['usd']} != {round(expected, 6)}: "
            f"expected (1+3+1)×24×T4G; Cm3-1 bills period-sum per date, "
            f"Cm3-4 drops remaining_days floor"
        )

    def test_fwe_drives_no_fargate_charge(self, monkeypatch):
        """kind=drive, mode=fwe items must not add to Fargate cost.
        Review c2 (architect): FWE drives are gated off at step 1, so this fixture
        plans them with the gate on; otherwise it holds no FWE drive and the
        `kind == "drive"` mutant (Cm2-4) survives."""
        m = _mod()
        import simulation.live_tier.planner as _planner_mod
        monkeypatch.setattr(_planner_mod, "FWE_LIVE_DRIVES_ENABLED", True)
        # Only FWE drive + agent items — no mqtt_direct
        fwe_items = [_as_done(it) for it in
                     _pvd(_VEHICLE_B, _PLAN_DATE, location=_LOCATION, is_fwe=True,
                          duty_cycle=_DUTY_CYCLE)]
        assert any(it["kind"] == "drive" and it["mode"] == "fwe" for it in fwe_items), \
            "fixture must contain FWE drives"
        result = m.totals(fwe_items, [{"mode": "fwe"}], 1)
        fargate_line = next(ln for ln in result["lines"] if ln["service"] == "fargate")
        assert fargate_line["usd"] == 0.0, (
            f"FWE tasks must not bill at Fargate rates; got {fargate_line['usd']}"
        )

    def test_missing_plan_arn_emits_unverified_and_check_tags_returns_problem(self):
        """W-L3: failures[{reason:MISSING}] for a plan ARN → UNVERIFIED problem; check_tags non-empty."""
        m = _mod()
        plan_arn = "arn:aws:ecs:us-west-2:123456789012:task/test/plan99missing"
        ecs = boto3.client("ecs", **_DCREDS)
        sm = boto3.client("secretsmanager", **_DCREDS)
        sched = boto3.client("scheduler", **_DCREDS)
        es, ss, gs = _bs.Stubber(ecs), _bs.Stubber(sm), _bs.Stubber(sched)
        cluster = "cms-staging-simulation"
        # list_tasks returns nothing (the plan ARN is not currently listed)
        es.add_response("list_tasks", {"taskArns": []}, {"cluster": cluster})
        # describe_tasks for the plan ARN comes back in failures (MISSING — past retention)
        es.add_response(
            "describe_tasks",
            {"tasks": [], "failures": [{"arn": plan_arn, "reason": "MISSING"}]},
            {"cluster": cluster, "tasks": [plan_arn], "include": ["TAGS"]},
        )
        gs.add_response(
            "get_schedule_group",
            {"Arn": "arn:aws:scheduler:us-west-2:123456789012:schedule-group/cms-staging-live-tier",
             "Name": "cms-staging-live-tier", "State": "ACTIVE",
             "CreationDate": _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc),
             "LastModificationDate": _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc)},
            {"Name": "cms-staging-live-tier"},
        )
        gs.add_response(
            "list_tags_for_resource",
            {"Tags": [{"Key": "cms:tier", "Value": "live"}]},
            {"ResourceArn": "arn:aws:scheduler:us-west-2:123456789012:schedule-group/cms-staging-live-tier"},
        )
        with es, ss, gs:
            probs = m.check_tags(
                _fs(ecs=ecs, secretsmanager=sm, scheduler=sched),
                stage="staging",
                roster=[],
                items=[{"taskArn": plan_arn, "status": "DONE"}],
            )
        assert any("UNVERIFIED" in p and plan_arn in p for p in probs), (
            f"Expected UNVERIFIED problem for MISSING plan ARN; got {probs}"
        )

    def test_stopped_live_task_tag_checked(self):
        """W7: a stopped task whose ARN appears in plan items must be tag-checked."""
        m = _mod()
        stopped_arn = "arn:aws:ecs:us-west-2:123456789012:task/test/stopped99"
        ecs = boto3.client("ecs", **_DCREDS)
        sm = boto3.client("secretsmanager", **_DCREDS)
        sched = boto3.client("scheduler", **_DCREDS)
        es, ss, gs = _bs.Stubber(ecs), _bs.Stubber(sm), _bs.Stubber(sched)
        cluster = "cms-staging-simulation"
        es.add_response("list_tasks", {"taskArns": []}, {"cluster": cluster})
        # Secondary describe for the stopped live ARN
        es.add_response(
            "describe_tasks",
            {"tasks": [{"taskArn": stopped_arn, "lastStatus": "STOPPED",
                        "group": "sim:VIN-B001", "tags": []}], "failures": []},
            {"cluster": cluster, "tasks": [stopped_arn], "include": ["TAGS"]},
        )
        gs.add_response(
            "get_schedule_group",
            {"Arn": "arn:aws:scheduler:us-west-2:123456789012:schedule-group/cms-staging-live-tier",
             "Name": "cms-staging-live-tier", "State": "ACTIVE",
             "CreationDate": _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc),
             "LastModificationDate": _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc)},
            {"Name": "cms-staging-live-tier"},
        )
        gs.add_response(
            "list_tags_for_resource",
            {"Tags": [{"Key": "cms:tier", "Value": "live"}]},
            {"ResourceArn": "arn:aws:scheduler:us-west-2:123456789012:schedule-group/cms-staging-live-tier"},
        )
        with es, ss, gs:
            probs = m.check_tags(
                _fs(ecs=ecs, secretsmanager=sm, scheduler=sched),
                stage="staging",
                roster=[{"vehicleId": "VEH-B", "vin": "VIN-B001", "mode": "fwe"}],
                items=[{"taskArn": stopped_arn, "status": "DONE"}],
            )
        assert any(stopped_arn in p for p in probs), (
            "stopped live task without cms:tier=live must be REFUSED"
        )


class TestW7CePerServiceComparison:
    """W7: print_ce_results shows per-service meter vs CE gap when meter_lines given."""

    def test_per_service_gap_column_present(self, capsys):
        m = _mod()
        meter_lines = [
            {"service": "fargate",  "usd": 1.0},
            {"service": "fwe_host", "usd": 2.0},
            {"service": "iot",      "usd": 0.5},
            {"service": "secrets",  "usd": 0.1},
            {"service": "dynamodb", "usd": 0.01},
        ]
        result = {
            "all": {}, "tagged": {"ECS/Fargate": 0.8, "EC2": 1.9},
            "meter_total": 3.61, "tagged_sum": 2.7, "gap": 0.91, "tag_active": True,
        }
        m.print_ce_results(result, meter_lines=meter_lines)
        out = capsys.readouterr().out
        assert "GAP" in out, "per-service gap column must be present"
        assert "ECS/Fargate" in out
        # Meter value 1.0000 and CE tagged 0.8000 both present
        assert "1.0000" in out
        assert "0.8000" in out
        fargate_row = next(ln for ln in out.splitlines() if ln.strip().startswith("ECS/Fargate"))
        assert "+0.2000" in fargate_row, f"Fargate gap must be meter - CE = +0.2000: {fargate_row!r}"

    def test_meter_total_row_shows_period_total_not_ce_unfiltered(self, capsys):
        """N1: TOTAL row METER column must show the meter's period_total, not CE unfiltered sum."""
        m = _mod()
        meter_lines = [
            {"service": "fargate",  "usd": 10.0},
            {"service": "fwe_host", "usd": 5.0},
            {"service": "iot",      "usd": 1.0},
            {"service": "secrets",  "usd": 0.5},
            {"service": "dynamodb", "usd": 0.25},
        ]
        period_total = sum(ln["usd"] for ln in meter_lines)   # 16.75
        result = {
            "all": {"ECS/Fargate": 999.99},   # CE unfiltered — must NOT appear in TOTAL row
            "tagged": {"ECS/Fargate": 9.50},
            "meter_total": 999.99,             # CE unfiltered sum — wrong to print here
            "tagged_sum": 9.50,
            "gap": 990.49, "tag_active": True,
        }
        m.print_ce_results(result, meter_lines=meter_lines, period_total=period_total)
        out = capsys.readouterr().out
        # meter's period_total 16.75 must appear in the TOTAL row
        assert "16.7500" in out, f"period_total 16.7500 must be in TOTAL row; got:\n{out}"
        # CE unfiltered 999.99 must NOT appear anywhere
        assert "999.99" not in out, f"CE unfiltered sum must not be printed; got:\n{out}"

    def test_ec2_row_marked_not_tag_attributable(self, capsys):
        """N1: EC2 row must say 'not tag-attributable' rather than printing a gap value."""
        m = _mod()
        meter_lines = [
            {"service": "fargate",  "usd": 1.0},
            {"service": "fwe_host", "usd": 3.0},  # EC2 row
            {"service": "iot",      "usd": 0.0},
            {"service": "secrets",  "usd": 0.0},
            {"service": "dynamodb", "usd": 0.0},
        ]
        result = {
            "all": {}, "tagged": {},
            "meter_total": 4.0, "tagged_sum": 0.0, "gap": 4.0, "tag_active": True,
        }
        m.print_ce_results(result, meter_lines=meter_lines, period_total=4.0)
        out = capsys.readouterr().out
        assert "not tag-attributable" in out, (
            f"EC2 line must show 'not tag-attributable'; got:\n{out}"
        )


class TestCeTolerance:
    """N1 + L6 meter half: main() exits non-zero when CE tagged Fargate gap exceeds tolerance."""

    _TOLERANCE_PCT = None   # loaded from module constant
    _TOLERANCE_ABS = None

    def _get_tolerance(self):
        m = _mod()
        pct = getattr(m, "CE_FARGATE_TOLERANCE_PCT", None)
        abs_ = getattr(m, "CE_FARGATE_TOLERANCE_ABS", None)
        assert pct is not None, "CE_FARGATE_TOLERANCE_PCT constant must be defined"
        assert abs_ is not None, "CE_FARGATE_TOLERANCE_ABS constant must be defined"
        return pct, abs_

    def _run_main_with_ce(self, monkeypatch, fargate_meter_usd, ce_tagged_ecs_usd):
        """Run main() with mocked plan data and a CE result showing the given tagged ECS."""
        from unittest.mock import MagicMock
        import readonly_guard as _rg
        m = _mod()
        monkeypatch.setattr(_rg, "install_process_guard", lambda: None)
        monkeypatch.setattr(m, "make_session", lambda *_a, **_kw: MagicMock())
        monkeypatch.setattr(m, "read_roster", lambda *_a, **_kw: [])
        monkeypatch.setattr(m, "check_tags", lambda *_a, **_kw: [])

        # Build plan items that produce exactly fargate_meter_usd Fargate cost.
        # 1 mqtt_direct drive whose duration = fargate_meter_usd / FARGATE_TASK_HR hours.
        from datetime import date, datetime, timezone, timedelta
        target_hours = fargate_meter_usd / m.FARGATE_TASK_HR
        _d0 = date.today() - timedelta(days=2)
        _dt0 = datetime(_d0.year, _d0.month, _d0.day, tzinfo=timezone.utc)
        start_ts = _dt0.strftime("%Y-%m-%dT%H:%M:%SZ")
        end_ts = (_dt0 + timedelta(hours=target_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fake_items = [{
            "kind": "drive", "mode": "mqtt_direct", "status": "DONE",
            "startedAt": start_ts, "doneAt": end_ts,
            "startAt": start_ts, "endAt": end_ts,
        }]
        monkeypatch.setattr(m, "query_items", lambda *_a, **_kw: fake_items)

        ce_result = {
            "all": {"ECS/Fargate": ce_tagged_ecs_usd + 1.0},
            "tagged": {"ECS/Fargate": ce_tagged_ecs_usd},
            "meter_total": ce_tagged_ecs_usd + 1.0,
            "tagged_sum": ce_tagged_ecs_usd,
            "gap": 1.0,
            "tag_active": ce_tagged_ecs_usd > 0.0,
        }
        monkeypatch.setattr(m, "query_cost_explorer", lambda *_a, **_kw: ce_result)
        monkeypatch.setattr(m, "print_ce_results", lambda *_a, **_kw: None)

        return m.main(["--period-start", _d0.isoformat(),
                       "--period-end", (date.today() - timedelta(days=1)).isoformat()])

    def test_tolerance_constants_defined(self):
        """N1: CE_FARGATE_TOLERANCE_PCT and CE_FARGATE_TOLERANCE_ABS must be module constants."""
        pct, abs_ = self._get_tolerance()
        assert 0 < pct <= 1.0, f"tolerance pct must be in (0, 1]; got {pct}"
        assert abs_ > 0, f"tolerance abs must be > 0; got {abs_}"

    def test_ce_tagged_zero_while_meter_positive_returns_nonzero(self, monkeypatch):
        """N1: CE tagged = $0 while meter Fargate > $0 → exit non-zero (tag not active)."""
        rc = self._run_main_with_ce(monkeypatch,
                                    fargate_meter_usd=5.0, ce_tagged_ecs_usd=0.0)
        assert rc != 0, (
            "main() must return non-zero when CE tagged ECS=$0 and meter Fargate>$0"
        )

    def test_ce_tagged_within_tolerance_returns_zero(self, monkeypatch):
        """N1: CE tagged close to meter (within tolerance) → exit 0."""
        pct, abs_ = self._get_tolerance()
        meter = 10.0
        # CE tagged = meter × (1 - pct/2): well inside the tolerance band
        ce = meter * (1.0 - pct / 2.0)
        rc = self._run_main_with_ce(monkeypatch,
                                    fargate_meter_usd=meter, ce_tagged_ecs_usd=ce)
        assert rc == 0, (
            f"CE tagged ${ce:.2f} within {pct*100:.0f}% tolerance of meter ${meter:.2f} "
            f"must exit 0; got {rc}"
        )

    def test_ce_tagged_exceeds_meter_beyond_tolerance_returns_nonzero(self, monkeypatch):
        """N1: CE tagged far exceeds meter (2× pct and > abs$) → exit non-zero."""
        pct, abs_ = self._get_tolerance()
        meter = 10.0
        # CE tagged = 3× meter: clearly outside tolerance
        ce = meter * 3.0
        rc = self._run_main_with_ce(monkeypatch,
                                    fargate_meter_usd=meter, ce_tagged_ecs_usd=ce)
        assert rc != 0, (
            f"CE tagged ${ce:.2f} >> meter ${meter:.2f} must exit non-zero; got {rc}"
        )

    def test_ce_above_meter_excess_under_abs_returns_zero(self, monkeypatch):
        """W3 / c4 W3: excess over 25 % but under $1 (the abs half alone) → rc 0."""
        # meter = $0.50, CE = $0.90, excess = $0.40: 80 % (over the pct half) but < $1
        rc = self._run_main_with_ce(monkeypatch,
                                    fargate_meter_usd=0.50, ce_tagged_ecs_usd=0.90)
        assert rc == 0, f"excess $0.40 under abs tolerance must exit 0; got {rc}"

    def test_ce_above_meter_excess_under_pct_returns_zero(self, monkeypatch):
        """W3: CE = meter + $2 at 1.1× (excess > $1 but ratio 10 % < 25 %) → rc 0."""
        # meter = $20, CE = $22, excess = $2 > $1 but $2/$20 = 10 % < 25 %
        rc = self._run_main_with_ce(monkeypatch,
                                    fargate_meter_usd=20.0, ce_tagged_ecs_usd=22.0)
        assert rc == 0, f"CE $22.00 vs meter $20.00 (10 %) must exit 0; got {rc}"

    def test_ce_above_meter_beyond_both_tolerances_returns_3(self, monkeypatch):
        """W3: excess > $1 and > 25 % → rc 3."""
        # meter = $10, CE = $14, excess = $4 > $1 and 40 % > 25 %
        rc = self._run_main_with_ce(monkeypatch,
                                    fargate_meter_usd=10.0, ce_tagged_ecs_usd=14.0)
        assert rc == 3, f"CE $14.00 vs meter $10.00 (40 %, $4 over) must exit 3; got {rc}"

    def test_ce_tagged_zero_while_meter_positive_returns_3(self, monkeypatch):
        """W3: CE tagged $0, meter Fargate > $0 → rc 3 (activate cms:tier tag first)."""
        rc = self._run_main_with_ce(monkeypatch,
                                    fargate_meter_usd=5.0, ce_tagged_ecs_usd=0.0)
        assert rc == 3, f"CE tagged $0 with meter Fargate $5 must exit 3; got {rc}"


# ---------------------------------------------------------------------------
# Step 4: main() installs the guard; a put_item on its DDB client raises
# ---------------------------------------------------------------------------
class TestMainGuard:
    """Verify that main()'s DynamoDB client is covered by the process guard."""

    def test_put_item_raises_readonly_violation(self):
        """Build a session the same way main() does and confirm PutItem is blocked."""
        import botocore
        import botocore.stub

        readonly_guard.install_process_guard()

        # Dummy credentials + unreachable endpoint — no real call attempted
        session = boto3.Session(
            aws_access_key_id="FAKEKEY" + "NOTREAL",
            aws_secret_access_key="fakesecret",
            region_name="us-west-2",
        )
        ddb = session.resource(
            "dynamodb",
            region_name="us-west-2",
            endpoint_url="http://127.0.0.1:1",
        )
        table = ddb.Table("cms-staging-storage-live-plan")

        with pytest.raises(readonly_guard.ReadOnlyViolation, match="PutItem"):
            table.put_item(Item={"planDate": "2026-10-01", "sk": "VEH-X#000"})



# ---------------------------------------------------------------------------
# Shared helpers for stub-based tests
# ---------------------------------------------------------------------------
import datetime as _dt
import botocore.stub as _bs


def _fs(**clients):
    """Return a fake session that hands out pre-made clients by service name."""
    class _S:
        def client(self_, svc, **_):  # noqa: N805
            return clients[svc]
    return _S()


_DCREDS = {
    "aws_access_key_id": "FAKEKEY" + "NOTREAL",
    "aws_secret_access_key": "fakesecret" + "keynotreal",
    "region_name": "us-west-2",
}


# ---------------------------------------------------------------------------
# TestCheckTags
# ---------------------------------------------------------------------------
class TestCheckTags:
    _STAGE = "staging"
    _CLUSTER = "cms-staging-simulation"
    _TASK_ARN = "arn:aws:ecs:us-west-2:123456789012:task/test/abcdef123"
    _GRP_ARN = (
        "arn:aws:scheduler:us-west-2:123456789012:schedule-group/cms-staging-live-tier"
    )
    _GRP_NAME = "cms-staging-live-tier"

    def _mk(self):
        return (
            boto3.client("ecs", **_DCREDS),
            boto3.client("secretsmanager", **_DCREDS),
            boto3.client("scheduler", **_DCREDS),
        )

    def _sched_ok(self, gs):
        """Add stub responses for a scheduler group that IS tagged."""
        gs.add_response(
            "get_schedule_group",
            {
                "Arn": self._GRP_ARN,
                "Name": self._GRP_NAME,
                "State": "ACTIVE",
                "CreationDate": _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc),
                "LastModificationDate": _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc),
            },
            {"Name": self._GRP_NAME},
        )
        gs.add_response(
            "list_tags_for_resource",
            {"Tags": [{"Key": "cms:tier", "Value": "live"}]},
            {"ResourceArn": self._GRP_ARN},
        )

    def test_untagged_running_task_refused(self):
        m = _mod()
        ecs, sm, sched = self._mk()
        es, ss, gs = _bs.Stubber(ecs), _bs.Stubber(sm), _bs.Stubber(sched)
        # Task group uses VIN (sim:{vin}), not vehicleId — matches simulation_lambda._start
        es.add_response(
            "list_tasks", {"taskArns": [self._TASK_ARN]}, {"cluster": self._CLUSTER}
        )
        es.add_response(
            "describe_tasks",
            {"tasks": [{"taskArn": self._TASK_ARN, "lastStatus": "RUNNING",
                        "group": "sim:VIN-X001", "tags": []}], "failures": []},
            {"cluster": self._CLUSTER, "tasks": [self._TASK_ARN], "include": ["TAGS"]},
        )
        self._sched_ok(gs)
        with es, ss, gs:
            probs = m.check_tags(
                _fs(ecs=ecs, secretsmanager=sm, scheduler=sched),
                stage=self._STAGE,
                # vin=VIN-X001 → sim_groups = {"sim:VIN-X001"} with vin-first fix
                roster=[{"vehicleId": "VEH-X", "vin": "VIN-X001", "mode": "fwe"}],
                items=[],
            )
        assert any(self._TASK_ARN in p for p in probs), probs

    def test_tagged_task_passes(self):
        m = _mod()
        ecs, sm, sched = self._mk()
        es, ss, gs = _bs.Stubber(ecs), _bs.Stubber(sm), _bs.Stubber(sched)
        es.add_response(
            "list_tasks", {"taskArns": [self._TASK_ARN]}, {"cluster": self._CLUSTER}
        )
        es.add_response(
            "describe_tasks",
            {"tasks": [{"taskArn": self._TASK_ARN, "lastStatus": "RUNNING",
                        "group": "sim:VIN-X001",
                        "tags": [{"key": "cms:tier", "value": "live"}]}],
             "failures": []},
            {"cluster": self._CLUSTER, "tasks": [self._TASK_ARN], "include": ["TAGS"]},
        )
        self._sched_ok(gs)
        with es, ss, gs:
            probs = m.check_tags(
                _fs(ecs=ecs, secretsmanager=sm, scheduler=sched),
                stage=self._STAGE,
                roster=[{"vehicleId": "VEH-X", "vin": "VIN-X001", "mode": "fwe"}],
                items=[],
            )
        assert probs == [], probs

    def test_untagged_secret_refused(self):
        m = _mod()
        ecs, sm, sched = self._mk()
        es, ss, gs = _bs.Stubber(ecs), _bs.Stubber(sm), _bs.Stubber(sched)
        secret_id = f"cms/{self._STAGE}/vehicle-cert/VEH-Y"
        es.add_response("list_tasks", {"taskArns": []}, {"cluster": self._CLUSTER})
        ss.add_response(
            "describe_secret",
            {"ARN": f"arn:aws:secretsmanager:us-west-2:123456789012:secret:{secret_id}",
             "Name": secret_id, "Tags": []},
            {"SecretId": secret_id},
        )
        self._sched_ok(gs)
        with es, ss, gs:
            probs = m.check_tags(
                _fs(ecs=ecs, secretsmanager=sm, scheduler=sched),
                stage=self._STAGE,
                # mode=mqtt_direct + a roster-minted certificate triggers the secret check
                roster=[{"vehicleId": "VEH-Y", "mode": "mqtt_direct", "mintedByRoster": True}],
                items=[],
            )
        assert any(secret_id in p for p in probs), probs

    def test_secret_the_roster_did_not_mint_is_not_checked(self):
        """c4: a pre-existing (or unproven) certificate's secret is not the tier's and is
        never tagged, so it must not make the report refuse. The roster-minted one beside
        it is still checked (its describe_secret is the only Secrets Manager call)."""
        m = _mod()
        ecs, sm, sched = self._mk()
        es, ss, gs = _bs.Stubber(ecs), _bs.Stubber(sm), _bs.Stubber(sched)
        minted = f"cms/{self._STAGE}/vehicle-cert/VEH-M"
        es.add_response("list_tasks", {"taskArns": []}, {"cluster": self._CLUSTER})
        ss.add_response(
            "describe_secret",
            {"ARN": f"arn:aws:secretsmanager:us-west-2:123456789012:secret:{minted}",
             "Name": minted, "Tags": [{"Key": "cms:tier", "Value": "live"}]},
            {"SecretId": minted},
        )
        self._sched_ok(gs)
        with es, ss, gs:
            probs = m.check_tags(
                _fs(ecs=ecs, secretsmanager=sm, scheduler=sched),
                stage=self._STAGE,
                roster=[{"vehicleId": "VEH-P", "mode": "mqtt_direct", "mintedByRoster": False},
                        {"vehicleId": "VEH-U", "mode": "mqtt_direct"},
                        {"vehicleId": "VEH-M", "mode": "mqtt_direct", "mintedByRoster": True}],
                items=[],
            )
        assert probs == [], probs
        ss.assert_no_pending_responses()

    def test_untagged_sched_group_refused(self):
        m = _mod()
        ecs, sm, sched = self._mk()
        es, ss, gs = _bs.Stubber(ecs), _bs.Stubber(sm), _bs.Stubber(sched)
        es.add_response("list_tasks", {"taskArns": []}, {"cluster": self._CLUSTER})
        gs.add_response(
            "get_schedule_group",
            {
                "Arn": self._GRP_ARN,
                "Name": self._GRP_NAME,
                "State": "ACTIVE",
                "CreationDate": _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc),
                "LastModificationDate": _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc),
            },
            {"Name": self._GRP_NAME},
        )
        gs.add_response(
            "list_tags_for_resource",
            {"Tags": []},
            {"ResourceArn": self._GRP_ARN},
        )
        with es, ss, gs:
            probs = m.check_tags(
                _fs(ecs=ecs, secretsmanager=sm, scheduler=sched),
                stage=self._STAGE,
                roster=[],
                items=[],
            )
        assert any(self._GRP_ARN in p or self._GRP_NAME in p for p in probs), probs



# ---------------------------------------------------------------------------
# TestCostExplorer
# ---------------------------------------------------------------------------
class TestCostExplorer:
    _START = "2026-10-01"
    _END = "2026-10-31"
    _BASE = {
        "TimePeriod": {"Start": _START, "End": _END},
        "Granularity": "DAILY",
        "Metrics": ["UnblendedCost"],
        "GroupBy": [{"Type": "DIMENSION", "Key": "SERVICE"}],
    }
    _TAGGED_FILTER = {"Tags": {"Key": "cms:tier", "Values": ["live"]}}

    def _ce(self):
        creds = {k: v for k, v in _DCREDS.items() if k != "region_name"}
        return boto3.client("ce", region_name="us-east-1", **creds)

    @staticmethod
    def _grp(svc, amount):
        return {"Keys": [svc], "Metrics": {"UnblendedCost": {"Amount": str(amount), "Unit": "USD"}}}

    @staticmethod
    def _page(groups, token=None):
        r = {
            "ResultsByTime": [
                {"TimePeriod": {"Start": "2026-10-01", "End": "2026-10-31"},
                 "Groups": groups, "Estimated": False}
            ],
        }
        if token:
            r["NextPageToken"] = token
        return r

    def test_ce_paging_sums_two_pages(self):
        """CE pages: page-1 ECS $5, page-2 EC2 $3; tagged: ECS $2. Totals must sum both pages."""
        m = _mod()
        ce = self._ce()
        stub = _bs.Stubber(ce)

        # unfiltered: page 1 → ECS $5, NextPageToken
        stub.add_response(
            "get_cost_and_usage",
            self._page([self._grp("Amazon Elastic Container Service", "5.00")], token="tok1"),
            {**self._BASE},
        )
        # unfiltered: page 2 (with token) → EC2 $3, no more pages
        stub.add_response(
            "get_cost_and_usage",
            self._page([self._grp("Amazon Elastic Compute Cloud - Compute", "3.00")]),
            {**self._BASE, "NextPageToken": "tok1"},
        )
        # tagged: single page → ECS $2
        stub.add_response(
            "get_cost_and_usage",
            self._page([self._grp("Amazon Elastic Container Service", "2.00")]),
            {**self._BASE, "Filter": self._TAGGED_FILTER},
        )

        with stub:
            result = m.query_cost_explorer(
                _fs(ce=ce), start=self._START, end=self._END
            )

        assert abs(result["all"].get("ECS/Fargate", 0) - 5.0) < 1e-9
        assert abs(result["all"].get("EC2", 0) - 3.0) < 1e-9
        assert abs(result["meter_total"] - 8.0) < 1e-9
        assert abs(result["tagged_sum"] - 2.0) < 1e-9
        assert abs(result["gap"] - 6.0) < 1e-9
        assert result["tag_active"] is True

    def test_zero_tagged_total_prints_activation_line(self, capsys):
        """When tagged_sum == 0, print_ce_results emits the cost-allocation-tag warning."""
        m = _mod()
        result = {
            "all": {"ECS/Fargate": 4.5},
            "tagged": {},
            "meter_total": 4.5,
            "tagged_sum": 0.0,
            "gap": 4.5,
            "tag_active": False,
        }
        m.print_ce_results(result)
        out = capsys.readouterr().out
        assert "may not be activated as a cost-allocation tag" in out



# ---------------------------------------------------------------------------
# TestMainRefusalOrder — REFUSED lines precede all cost figures
# ---------------------------------------------------------------------------
class TestMainRefusalOrder:
    def test_refused_before_any_dollar(self, capsys, monkeypatch):
        """main() exits 2 and prints REFUSED without any cost $ when check_tags fails."""
        from unittest.mock import MagicMock
        import readonly_guard as _rg
        m = _mod()
        monkeypatch.setattr(_rg, "install_process_guard", lambda: None)
        monkeypatch.setattr(m, "make_session", lambda *_a, **_kw: MagicMock())
        monkeypatch.setattr(m, "query_items", lambda *_a, **_kw: [])
        monkeypatch.setattr(m, "read_roster", lambda *_a, **_kw: [])
        monkeypatch.setattr(
            m, "check_tags", lambda *_a, **_kw: ["REFUSED: t lacks cms:tier=live"]
        )
        from datetime import date, timedelta
        _ps = (date.today() - timedelta(days=3)).isoformat()
        _pe = (date.today() - timedelta(days=1)).isoformat()
        rc = m.main(["--period-start", _ps, "--period-end", _pe])
        out = capsys.readouterr().out
        assert rc == 2
        assert "REFUSED" in out
        assert "$" not in out



# ---------------------------------------------------------------------------
# TestMainUnverifiedContinues — UNVERIFIED (MISSING ARNs) must not block totals/CE
# ---------------------------------------------------------------------------
class TestMainUnverifiedContinues:
    """C1: when check_tags returns only UNVERIFIED (no REFUSED), main() still
    computes totals and runs the CE cross-check."""

    def test_missing_arns_print_unverified_and_still_produce_total_and_ce(
        self, capsys, monkeypatch
    ):
        """All plan ARNs MISSING → UNVERIFIED printed, TOTAL line and CE check still run."""
        from unittest.mock import MagicMock
        import readonly_guard as _rg
        m = _mod()
        monkeypatch.setattr(_rg, "install_process_guard", lambda: None)
        monkeypatch.setattr(m, "make_session", lambda *_a, **_kw: MagicMock())
        monkeypatch.setattr(m, "read_roster", lambda *_a, **_kw: [])
        # check_tags returns only UNVERIFIED entries (no REFUSED)
        unverified_arns = [
            "arn:aws:ecs:us-west-2:123456789012:task/c/agentpre0800",
            "arn:aws:ecs:us-west-2:123456789012:task/c/drive1",
        ]
        monkeypatch.setattr(
            m,
            "check_tags",
            lambda *_a, **_kw: [
                f"UNVERIFIED: {a} stopped beyond ECS retention"
                for a in unverified_arns
            ],
        )
        # One mqtt_direct drive so totals() produces a non-zero figure
        fake_items = [{
            "planDate": "2026-10-06",
            "kind": "drive", "mode": "mqtt_direct", "status": "DONE",
            "startedAt": "2026-10-06T14:00:00Z", "doneAt": "2026-10-06T14:20:00Z",
            "startAt": "2026-10-06T14:00:00Z", "endAt": "2026-10-06T14:20:00Z",
        }]
        monkeypatch.setattr(m, "query_items", lambda *_a, **_kw: fake_items)
        # CE agrees with the meter's Fargate line, so nothing but UNVERIFIED could
        # change the exit code (review c4 C1: with CE tagged $0 this exited 3).
        fargate = next(ln["usd"] for ln in m.totals(fake_items, [], 7)["lines"]
                       if ln["service"] == "fargate")
        assert fargate > 0.0
        ce_called = []
        ce_result = {
            "all": {"ECS/Fargate": fargate}, "tagged": {"ECS/Fargate": fargate},
            "meter_total": fargate, "tagged_sum": fargate, "gap": 0.0, "tag_active": True,
        }
        monkeypatch.setattr(
            m, "query_cost_explorer",
            lambda *_a, **_kw: ce_called.append(1) or ce_result,
        )
        monkeypatch.setattr(m, "print_ce_results", lambda *_a, **_kw: None)

        _ps2 = (m._utc_today() - _td(days=7)).isoformat()
        _pe2 = m._utc_today().isoformat()
        rc = m.main(["--period-start", _ps2, "--period-end", _pe2])
        out = capsys.readouterr().out

        assert "UNVERIFIED    2 plan ARN(s) past ECS stopped-task retention" in out, out
        for a in unverified_arns:
            assert f"UNVERIFIED: {a} stopped beyond ECS retention" in out, out
        assert "TOTAL" in out, "TOTAL line must be printed despite UNVERIFIED ARNs"
        assert ce_called, "Cost Explorer must be queried despite UNVERIFIED ARNs"
        assert rc == 0, f"UNVERIFIED alone must not change the exit code; got {rc}"

    @pytest.mark.parametrize("problem", [
        "UNVERIFIEDx: forged-looking kind",
        "UNVERIFIED",
        "UNVERIFIED_SECRET: a kind check_tags may add later",
    ])
    def test_only_the_exact_unverified_form_continues(self, capsys, monkeypatch, problem):
        """c4 S1: only check_tags' own 'UNVERIFIED: ' form continues; a string that merely
        starts with UNVERIFIED stops the report before any dollar figure."""
        from unittest.mock import MagicMock
        import readonly_guard as _rg
        m = _mod()
        monkeypatch.setattr(_rg, "install_process_guard", lambda: None)
        monkeypatch.setattr(m, "make_session", lambda *_a, **_kw: MagicMock())
        monkeypatch.setattr(m, "read_roster", lambda *_a, **_kw: [])
        monkeypatch.setattr(m, "query_items", lambda *_a, **_kw: [])
        monkeypatch.setattr(m, "check_tags", lambda *_a, **_kw: [problem])
        monkeypatch.setattr(m, "query_cost_explorer", lambda *_a, **_kw: pytest.fail("CE queried"))
        rc = m.main(["--period-start", (m._utc_today() - _td(days=7)).isoformat(),
                     "--period-end", m._utc_today().isoformat()])
        out = capsys.readouterr().out
        assert rc == 2
        assert problem in out and "TOTAL" not in out and "$" not in out

    def test_any_problem_other_than_unverified_blocks_before_dollars(self, capsys, monkeypatch):
        """Fail closed: a check_tags problem that is not UNVERIFIED (today only REFUSED;
        any future kind too) stops main() with exit 2 before any dollar figure."""
        from unittest.mock import MagicMock
        import readonly_guard as _rg
        m = _mod()
        monkeypatch.setattr(_rg, "install_process_guard", lambda: None)
        monkeypatch.setattr(m, "make_session", lambda *_a, **_kw: MagicMock())
        monkeypatch.setattr(m, "read_roster", lambda *_a, **_kw: [])
        monkeypatch.setattr(m, "query_items", lambda *_a, **_kw: [])
        monkeypatch.setattr(m, "check_tags", lambda *_a, **_kw: [
            "UNVERIFIED: arn:aws:ecs:us-west-2:123456789012:task/c/x stopped beyond ECS retention",
            "UNKNOWN: a problem kind check_tags may add later"])
        monkeypatch.setattr(m, "query_cost_explorer", lambda *_a, **_kw: pytest.fail("CE queried"))
        from datetime import date, timedelta
        rc = m.main(["--period-start", (date.today() - timedelta(days=7)).isoformat(),
                     "--period-end", date.today().isoformat()])
        out = capsys.readouterr().out
        assert rc == 2
        assert "UNKNOWN: a problem kind" in out and "TOTAL" not in out and "$" not in out



# ---------------------------------------------------------------------------
# TestMainW1DateGuard — W1: refuse future or TTL-expired periods
# ---------------------------------------------------------------------------
class TestMainW1DateGuard:
    """W1: main() refuses with exit 2 when period_end > tomorrow or period_start > 13 days ago."""

    @staticmethod
    def _no_aws(m, monkeypatch):
        import readonly_guard as _rg
        monkeypatch.setattr(_rg, "install_process_guard", lambda: None)
        monkeypatch.setattr(m, "make_session", lambda *_a, **_kw: pytest.fail("session made"))
        monkeypatch.setattr(m, "query_cost_explorer", lambda *_a, **_kw: pytest.fail("CE queried"))

    @pytest.mark.parametrize("start_days, end_days", [
        (-1, 2),     # ends the day after tomorrow
        (-14, -1),   # starts 14 days ago: its plan items are past the 14-day TTL
    ])
    def test_period_outside_the_bounds_refused_before_any_aws(self, capsys, monkeypatch,
                                                              start_days, end_days):
        """W1 / c4 W2: either bound → exit 2 before any client or Cost Explorer call."""
        m = _mod()
        self._no_aws(m, monkeypatch)
        t = m._utc_today()
        rc = m.main(["--period-start", (t + _td(days=start_days)).isoformat(),
                     "--period-end", (t + _td(days=end_days)).isoformat()])
        assert rc == 2, rc
        assert "$" not in capsys.readouterr().out

    @pytest.mark.parametrize("start_days, end_days", [(-13, 1)])
    def test_period_on_the_bounds_is_measured(self, monkeypatch, start_days, end_days):
        """The other side of both bounds: 13 days ago to tomorrow passes the date checks."""
        m = _mod()
        self._no_aws(m, monkeypatch)
        t = m._utc_today()
        with pytest.raises(pytest.fail.Exception, match="session made"):
            m.main(["--period-start", (t + _td(days=start_days)).isoformat(),
                    "--period-end", (t + _td(days=end_days)).isoformat()])

    def test_bounds_use_the_utc_date(self, monkeypatch):
        """c4 S2: plan dates and their TTL are UTC, so 'today' is the UTC date, not the
        host's local one (west of UTC in the evening they differ by a day)."""
        import datetime as _real
        m = _mod()

        class _Clock(_real.datetime):
            @classmethod
            def now(cls, tz=None):
                assert tz is _real.timezone.utc, tz
                return _real.datetime(2026, 1, 10, 1, 0, tzinfo=_real.timezone.utc)
        monkeypatch.setattr(m, "datetime", _Clock)
        assert m._utc_today() == _real.date(2026, 1, 10)
        self._no_aws(m, monkeypatch)
        assert m.main(["--period-start", "2026-01-03", "--period-end", "2026-01-12"]) == 2
        with pytest.raises(pytest.fail.Exception, match="session made"):
            m.main(["--period-start", "2026-01-03", "--period-end", "2026-01-11"])



# ---------------------------------------------------------------------------
# TestMainGuardOrdering — W4: guard installed before first make_session() call
# ---------------------------------------------------------------------------
class TestMainGuardOrdering:
    """W4: main() must call install_process_guard() before the first make_session().
    The session-factory stub records process_guard_installed() at call time.
    Cm3-3 (replaces install_process_guard() with pass) fails because the stub
    sees process_guard_installed() == False.
    """

    def test_guard_installed_before_first_session(self, monkeypatch):
        from datetime import date, timedelta
        from unittest.mock import MagicMock

        m = _mod()
        guard_seen = []

        def _stub_session(*_a, **_kw):
            guard_seen.append(readonly_guard.process_guard_installed())
            return MagicMock()

        monkeypatch.setattr(m, "make_session", _stub_session)
        monkeypatch.setattr(m, "query_items", lambda *_a, **_kw: [])
        monkeypatch.setattr(m, "read_roster", lambda *_a, **_kw: [])
        monkeypatch.setattr(m, "check_tags", lambda *_a, **_kw: [])
        monkeypatch.setattr(m, "query_cost_explorer", lambda *_a, **_kw: {
            "all": {}, "tagged": {}, "meter_total": 0.0,
            "tagged_sum": 0.0, "gap": 0.0, "tag_active": False,
        })
        monkeypatch.setattr(m, "print_ce_results", lambda *_a, **_kw: None)

        yesterday = (date.today() - timedelta(days=1)).isoformat()
        today = date.today().isoformat()
        m.main(["--period-start", yesterday, "--period-end", today])

        assert guard_seen, "make_session was never called"
        assert guard_seen[0], (
            "process guard must be installed before make_session() is called"
        )
