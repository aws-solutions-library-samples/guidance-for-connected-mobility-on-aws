"""W-b: out-of-range intent values must return 400 (not 500), nothing written.

Spec: .kiro/specs/2026-10-22-vehicle-data-consistency/
Review finding: W-b (review-laneL-5.4-5.5-cycle2.md)

Every bound violation, NaN/inf, and city-coordinate out-of-range must:
  1. Return 400 (not 500 and not 200).
  2. Leave the vehicles table unmodified (nothing written).

R2-w1 target: remove the safety-rate ceiling — caught by
test_safetyrate_above_max_returns_400.

Run:
    cd services/simulation
    ../../.venv/bin/python -m pytest lambda/test_trip_intent_bounds.py -v
"""
from __future__ import annotations

import json
import math
import os
import sys
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("ECS_CLUSTER", "test-cluster")
os.environ.setdefault(
    "WORKER_TASK_DEF",
    "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-worker:1",
)
os.environ.setdefault("WORKER_SUBNETS", "subnet-aaa")
os.environ.setdefault("WORKER_SECURITY_GROUP", "sg-zzz")
os.environ.setdefault("SIMULATIONS_TABLE", "cms-test-simulations")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("FWE_TASK_DEF", "cms-test-fwe-agent")
os.environ.setdefault("FWE_SIM_TASK_DEF", "cms-test-fwe-simulator")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import simulation_lambda as sl  # noqa: E402


# ── Fixtures ────────────────────────────────────────────────────────────────

VIN = "1MRDTEST0BOUND0001"
VEHICLE_ID = "VEH-BOUND-TEST"
AGENT_ARN = "arn:aws:ecs:us-west-2:111:task/cl/agent-bound-001"


@pytest.fixture
def fake_ecs(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(sl, "ecs", mock)
    return mock


@pytest.fixture
def fake_sim_table(monkeypatch):
    table = MagicMock()
    monkeypatch.setattr(sl, "SIM_TABLE", table)
    return table


def _wire(monkeypatch, fake_ecs, fake_sim_table):
    """Warm-agent path: running agent found, campaign OK, cert OK."""
    iot_mock = MagicMock()
    iot_mock.describe_endpoint.return_value = {"endpointAddress": "ep.iot.bound"}
    monkeypatch.setattr(sl, "iot", iot_mock)

    camp = MagicMock()
    camp.query.return_value = {
        "Items": [{"status": "RUNNING", "targetArn": f"vehicle:{VIN}",
                   "signalsToCollect": [1]}]
    }
    cert = MagicMock()
    cert.get_item.return_value = {
        "Item": {
            "certificateId": "cert-bound-001",
            "certificateArn": f"arn:aws:iot:us-west-2:111:cert/cert-bound-001",
            "certSecretArn": ("arn:aws:secretsmanager:us-west-2:111:secret:"
                              "cms/test/cert/VEH-BOUND-TEST-AbCd"),
            "certSecretCertificateId": "cert-bound-001",
            "vin": VIN,
        }
    }
    veh = MagicMock()
    veh.get_item.return_value = {"Item": {}}

    def _table(name):
        if name.endswith("-campaigns"):
            return camp
        if "vehicle-certificates" in name:
            return cert
        return veh

    monkeypatch.setattr(sl.ddb, "Table", _table)

    fake_ecs.list_tasks.return_value = {"taskArns": [AGENT_ARN]}
    fake_ecs.describe_tasks.return_value = {
        "tasks": [{
            "taskArn": AGENT_ARN,
            "taskDefinitionArn": (
                "arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:1"
            ),
            "lastStatus": "RUNNING",
            "overrides": {"containerOverrides": [
                {"name": "fwe-agent", "environment": [
                    {"name": "VEHICLE_NAME", "value": VIN},
                    {"name": "CAN_BUS0", "value": "vcan2"},
                ]},
            ]},
        }]
    }
    fake_sim_table.put_item.return_value = {}
    return veh


def _base_config(**extra):
    """Minimal valid fwe warm-agent config with one vehicle."""
    cfg = {
        "mode": "fwe",
        "vehicles": [{"vin": VIN, "vehicleId": VEHICLE_ID}],
    }
    cfg.update(extra)
    return cfg


# ── Bound tests ──────────────────────────────────────────────────────────────

class TestTripIntentBoundsReturn400:
    """W-b: out-of-range intent field → 400, nothing written to the vehicles table.

    The cycle-1 code caught ValueError → 500 (not retryable, drive fails).
    Fix: catch ValueError before the generic Exception handler → 400.

    R2-w1: removing the safetyRate ceiling survives 543 tests today (C1-W5
    verified the same for startSocPct).  These tests close that gap.
    """

    def test_safetyrate_above_max_returns_400(
        self, monkeypatch, fake_ecs, fake_sim_table
    ):
        """R2-w1 target: safetyRate > 1.0 must be 400, not 500."""
        veh = _wire(monkeypatch, fake_ecs, fake_sim_table)
        resp = sl._start(_base_config(safetyRate=1.5), live_tier={
            "plan_item": "p1", "extra_args": [],
        })
        assert resp["statusCode"] == 400, (
            f"safetyRate=1.5 (above max 1.0) must return 400; got {resp['statusCode']}: "
            f"{resp.get('body')}"
        )
        veh.update_item.assert_not_called()

    def test_startsocpct_below_min_returns_400(
        self, monkeypatch, fake_ecs, fake_sim_table
    ):
        """startSocPct < 15 must be 400 (not 500)."""
        veh = _wire(monkeypatch, fake_ecs, fake_sim_table)
        resp = sl._start(_base_config(startSocPct=5.0), live_tier={
            "plan_item": "p2", "extra_args": [],
        })
        assert resp["statusCode"] == 400, (
            f"startSocPct=5.0 (below min 15.0) must return 400; got {resp['statusCode']}"
        )
        veh.update_item.assert_not_called()

    def test_citylat_out_of_bounds_returns_400(
        self, monkeypatch, fake_ecs, fake_sim_table
    ):
        """cityLat > 90 must be caught as out-of-range and return 400.

        Before the fix cityLat had no bounds, so 999 was written silently.
        """
        veh = _wire(monkeypatch, fake_ecs, fake_sim_table)
        resp = sl._start(_base_config(cityLat=999.0), live_tier={
            "plan_item": "p3", "extra_args": [],
        })
        assert resp["statusCode"] == 400, (
            f"cityLat=999 (outside [-90, 90]) must return 400; got {resp['statusCode']}"
        )
        veh.update_item.assert_not_called()

    def test_citylng_out_of_bounds_returns_400(
        self, monkeypatch, fake_ecs, fake_sim_table
    ):
        """cityLng > 180 must be caught and return 400."""
        veh = _wire(monkeypatch, fake_ecs, fake_sim_table)
        resp = sl._start(_base_config(cityLng=200.0), live_tier={
            "plan_item": "p4", "extra_args": [],
        })
        assert resp["statusCode"] == 400, (
            f"cityLng=200 (outside [-180, 180]) must return 400; got {resp['statusCode']}"
        )
        veh.update_item.assert_not_called()

    def test_nan_tripmiles_returns_400(
        self, monkeypatch, fake_ecs, fake_sim_table
    ):
        """NaN tripMiles must be refused with 400, not a 500 TypeError from DDB."""
        veh = _wire(monkeypatch, fake_ecs, fake_sim_table)
        resp = sl._start(_base_config(tripMiles=float("nan")), live_tier={
            "plan_item": "p5", "extra_args": [],
        })
        assert resp["statusCode"] == 400, (
            f"tripMiles=NaN must return 400 (refused before DDB write); "
            f"got {resp['statusCode']}"
        )
        veh.update_item.assert_not_called()

    def test_valid_bounds_still_return_200(
        self, monkeypatch, fake_ecs, fake_sim_table
    ):
        """Positive control: in-range values still return 200 and write intent."""
        veh = _wire(monkeypatch, fake_ecs, fake_sim_table)
        resp = sl._start(
            _base_config(
                safetyRate=0.5,
                startSocPct=60.0,
                cityLat=37.3382,
                cityLng=-121.8863,
            ),
            live_tier={"plan_item": "p6", "extra_args": []},
        )
        assert resp["statusCode"] == 200, (
            f"In-range values must return 200; got {resp['statusCode']}: {resp.get('body')}"
        )
        veh.update_item.assert_called_once()
