"""Tests for the --exit-after-trips flag: allowlist acceptance and RunTask propagation.

Finding B2-C1 (review-g6-B-cycle2.md): every live-tier mqtt_direct drive leaks its
Fargate task because simulate_vehicle_telemetry enters the unbounded presence idle
loop after trips complete.  Fix: --exit-after-trips (store_true) added to the
simulator CLI; live_tier_handlers.start_drive always appends it to extra_args;
simulation_lambda._LIVE_TIER_ALLOWED_FLAGS accepts it as a no-value flag.

Each test is seen failing on the old code first (before the fix).

Run:
    cd services/simulation
    ../../.venv/bin/python -m pytest lambda/test_live_tier_exit_after_trips.py -v
"""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("ECS_CLUSTER", "test-cluster")
os.environ.setdefault(
    "WORKER_TASK_DEF",
    "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-worker:1",
)
os.environ.setdefault("WORKER_SUBNETS", "subnet-aaa,subnet-bbb")
os.environ.setdefault("WORKER_SECURITY_GROUP", "sg-zzz")
os.environ.setdefault("SIMULATIONS_TABLE", "cms-test-simulations")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("FWE_TASK_DEF", "cms-test-fwe-agent")
os.environ.setdefault("FWE_SIM_TASK_DEF", "cms-test-fwe-simulator")

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import simulation_lambda as sl  # noqa: E402

TASK_ARN = "arn:aws:ecs:us-west-2:111:task/cl/worker-exit"


# ── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
def fake_ecs(monkeypatch):
    mock = MagicMock()
    mock.run_task.return_value = {"tasks": [{"taskArn": TASK_ARN}]}
    monkeypatch.setattr(sl, "ecs", mock)
    return mock


@pytest.fixture
def fake_sim_table(monkeypatch):
    table = MagicMock()
    monkeypatch.setattr(sl, "SIM_TABLE", table)
    return table


def _wire_fargate(monkeypatch):
    monkeypatch.setattr(sl, "_resolve_assigned_driver", lambda vid: None)
    monkeypatch.setattr(
        sl.ddb, "Table",
        lambda name: MagicMock(**{"get_item.return_value": {"Item": {}}}),
    )


# ── 1. start_drive always includes --exit-after-trips in extra_args ──────────


class TestStartDriveAlwaysAppendsExitAfterTrips:
    """LiveTierStarter.start_drive must always include --exit-after-trips."""

    def test_exit_after_trips_in_extra_args_passed_to_start(
        self, fake_ecs, fake_sim_table, monkeypatch
    ):
        """start_drive's live_tier extra_args contain --exit-after-trips."""
        _wire_fargate(monkeypatch)
        import live_tier_handlers as lth

        captured_live_tier: dict = {}

        original_start = sl._start

        def _capturing_start(config, *, live_tier=None):
            if live_tier is not None:
                captured_live_tier.update(live_tier)
            return original_start(config, live_tier=live_tier)

        monkeypatch.setattr(sl, "_start", _capturing_start)

        # Minimal item matching what the dispatcher passes to start_drive
        item = {
            "vehicleId": "VEH-TEST-EXIT",
            "vin": "VINEXITTRIP001",
            "planDate": "2026-10-04",
            "sk": "VEH-TEST-EXIT#0",
            "mode": "mqtt_direct",
            "trips": 1,
            "routeLength": 10,
            "safetyRate": 1.0,
            "minSocPct": 20,
            "cityLat": 33.749,
            "cityLng": -84.388,
            "fleetId": "FLT-TEST-001",
            "batteryCapacityKwh": 75.0,
        }

        starter = lth.LiveTierStarter()
        starter.start_drive(item)

        extra_args = captured_live_tier.get("extra_args", [])
        assert "--exit-after-trips" in extra_args, (
            f"--exit-after-trips missing from extra_args: {extra_args!r}"
        )


# ── 2. Allowlist accepts --exit-after-trips as a no-value flag ───────────────


class TestAllowlistAcceptsExitAfterTrips:
    """_LIVE_TIER_ALLOWED_FLAGS and _validate_live_tier_extra_args must accept
    --exit-after-trips without requiring a value argument."""

    def test_exit_after_trips_in_allowed_flags(self):
        assert "--exit-after-trips" in sl._LIVE_TIER_ALLOWED_FLAGS, (
            "--exit-after-trips not found in _LIVE_TIER_ALLOWED_FLAGS"
        )

    def test_validate_accepts_exit_after_trips_alone(self):
        result = sl._validate_live_tier_extra_args(["--exit-after-trips"])
        assert result is None, (
            f"_validate_live_tier_extra_args rejected --exit-after-trips: {result}"
        )

    def test_validate_accepts_exit_after_trips_with_other_flags(self):
        extra_args = [
            "--min-soc", "20",
            "--no-progressive-degradation",
            "--exit-after-trips",
        ]
        result = sl._validate_live_tier_extra_args(extra_args)
        assert result is None, (
            f"_validate_live_tier_extra_args rejected valid combo: {result}"
        )


# ── 3. RunTask command carries --exit-after-trips ─────────────────────────────


class TestStartRunTaskCarriesFlag:
    """_start with live_tier extra_args containing --exit-after-trips must
    propagate the flag into the ECS RunTask container command."""

    def test_run_task_command_carries_exit_after_trips(
        self, fake_ecs, fake_sim_table, monkeypatch
    ):
        _wire_fargate(monkeypatch)
        config = {
            "vehicles": [{"vehicleId": "VEH-MICH-EXIT", "vin": "VINEXIT001"}],
            "mode": "mqtt_direct",
        }
        lt = {
            "plan_item": "2026-10-04#VEH-MICH-EXIT#0",
            "extra_args": [
                "--min-soc", "20",
                "--no-progressive-degradation",
                "--exit-after-trips",
            ],
        }
        resp = sl._start(config, live_tier=lt)
        assert resp["statusCode"] == 200

        cmd = None
        for co in fake_ecs.run_task.call_args.kwargs["overrides"]["containerOverrides"]:
            if co.get("command"):
                cmd = co["command"]
        assert cmd is not None, "No command found in RunTask call"
        assert "--exit-after-trips" in cmd, (
            f"--exit-after-trips not in RunTask command: {cmd!r}"
        )
