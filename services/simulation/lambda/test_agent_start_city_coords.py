"""W-a Lambda hop: _agent_start appends --city-lat/--city-lng to the vehicle-ecu
sidecar command when the config carries both coordinates.

Spec: .kiro/specs/2026-10-22-vehicle-data-consistency/
Review finding: W-a (review-laneL-5.4-5.5-cycle2.md)

The vehicle-ecu sidecar launches without --city, so main() sets city_lat/lng
from the argparse default (nyc). During the ~5-minute lead the agent emits
position 40.7128, -74.0060. Fix: pass the drive coordinates when both are
present in the config.

Since 2026-11-04, a config without a usable pair starts the sidecar at the
location the vehicle row names, or is refused when it has none
(issues/2026-11-04-hand-started-agent-idles-in-new-york/,
test_agent_start_home_location.py).

Run:
    cd services/simulation
    ../../.venv/bin/python -m pytest lambda/test_agent_start_city_coords.py -v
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
os.environ.setdefault("WORKER_SUBNETS", "subnet-aaa")
os.environ.setdefault("WORKER_SECURITY_GROUP", "sg-zzz")
os.environ.setdefault("SIMULATIONS_TABLE", "cms-test-simulations")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("FWE_TASK_DEF", "cms-test-fwe-agent")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import simulation_lambda as sl  # noqa: E402


VIN = "1MRDCITYTEST00001"
VEHICLE_ID = "VEH-CITY-TEST"
AGENT_TASK_ARN = "arn:aws:ecs:us-west-2:111:task/cl/agent-city-001"


@pytest.fixture
def fake_ecs(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(sl, "ecs", mock)
    return mock


def _wire(monkeypatch, fake_ecs):
    """Minimal stubs for _agent_start to succeed."""
    fake_ecs.list_container_instances.return_value = {
        "containerInstanceArns": ["arn:aws:ecs:us-west-2:111:container-instance/ci-city"]
    }
    fake_ecs.describe_container_instances.return_value = {
        "containerInstances": [{"agentConnected": True, "ec2InstanceId": "i-city1"}]
    }
    fake_ecs.list_tasks.return_value = {"taskArns": []}
    fake_ecs.describe_tasks.return_value = {"tasks": []}
    fake_ecs.run_task.return_value = {
        "tasks": [{"taskArn": AGENT_TASK_ARN}],
        "failures": [],
    }

    iot_mock = MagicMock()
    iot_mock.describe_endpoint.return_value = {"endpointAddress": "ep.iot.city"}
    monkeypatch.setattr(sl, "iot", iot_mock)

    cert = MagicMock()
    cert.get_item.return_value = {
        "Item": {
            "certificateId": "cert-city-001",
            "certificateArn": "arn:aws:iot:us-west-2:111:cert/cert-city-001",
            "certSecretArn": (
                "arn:aws:secretsmanager:us-west-2:111:secret:"
                "cms/test/cert/VEH-CITY-TEST-AbCd"
            ),
            "certSecretCertificateId": "cert-city-001",
            "vin": VIN,
        }
    }
    monkeypatch.setattr(sl.ddb, "Table", lambda _name: cert)


def _located(monkeypatch):
    """The vehicle row names a location that has coordinates."""
    cert = sl.ddb.Table("cert")
    tables = {
        f"cms-{sl.STAGE}-storage-vehicles": MagicMock(**{"get_item.return_value": {"Item": {
            "fleetId": "fleet-test", "locationId": "loc-test"}}}),
        f"cms-{sl.STAGE}-storage-fleet-locations": MagicMock(**{"get_item.return_value": {
            "Item": {"latitude": 45.49, "longitude": -122.66}}}),
    }
    monkeypatch.setattr(sl.ddb, "Table", lambda name: tables.get(name, cert))


def _ecu_cmd(monkeypatch, fake_ecs, config, located=False):
    """Run _agent_start(config) and return the vehicle-ecu command list."""
    _wire(monkeypatch, fake_ecs)
    if located:
        _located(monkeypatch)
    resp = sl._agent_start(config)
    assert resp["statusCode"] == 200, f"_agent_start failed: {resp}"
    kwargs = fake_ecs.run_task.call_args_list[0].kwargs
    overrides = kwargs.get("overrides", {}).get("containerOverrides", [])
    ecu = next((o for o in overrides if o.get("name") == "vehicle-ecu"), None)
    assert ecu is not None, "vehicle-ecu override must be present"
    return ecu.get("command", [])


class TestAgentStartCityCoords:
    """W-a Lambda hop: --city-lat/--city-lng are appended to vehicle-ecu command
    when config carries both finite numbers.

    Without this fix the sidecar's idle position is always New York (40.7128,
    -74.0060) for the 5-minute lead before the drive.
    """

    def test_city_coords_present_in_vehicle_ecu_command(
        self, monkeypatch, fake_ecs
    ):
        """When config carries cityLat and cityLng, both must appear in the
        vehicle-ecu command with the correct values by value."""
        cmd = _ecu_cmd(monkeypatch, fake_ecs, {
            "vin": VIN,
            "vehicleId": VEHICLE_ID,
            "cityLat": 37.3382,
            "cityLng": -121.8863,
        })
        assert "--city-lat" in cmd, (
            f"vehicle-ecu command must contain --city-lat; got: {cmd}"
        )
        assert "--city-lng" in cmd, (
            f"vehicle-ecu command must contain --city-lng; got: {cmd}"
        )
        lat_idx = cmd.index("--city-lat")
        assert abs(float(cmd[lat_idx + 1]) - 37.3382) < 0.0001, (
            f"--city-lat value must be 37.3382; got {cmd[lat_idx + 1]!r}"
        )
        lng_idx = cmd.index("--city-lng")
        assert abs(float(cmd[lng_idx + 1]) - (-121.8863)) < 0.0001, (
            f"--city-lng value must be -121.8863; got {cmd[lng_idx + 1]!r}"
        )

    def test_one_coordinate_alone_falls_back_to_the_vehicles_location(
        self, monkeypatch, fake_ecs
    ):
        """A config with only cityLat is not a position; the sidecar starts at the
        location the vehicle row names instead (issues/2026-11-04-hand-started-agent-
        idles-in-new-york/; this test used to pin "no flag", i.e. New York)."""
        cmd = _ecu_cmd(monkeypatch, fake_ecs, {
            "vin": VIN,
            "vehicleId": VEHICLE_ID,
            "cityLat": 37.3382,
            # cityLng missing
        }, located=True)
        lat_idx, lng_idx = cmd.index("--city-lat"), cmd.index("--city-lng")
        assert (cmd[lat_idx + 1], cmd[lng_idx + 1]) == ("45.49", "-122.66"), cmd
        assert cmd.count("--city-lat") == 1 and cmd.count("--city-lng") == 1, cmd

    def test_no_coordinates_and_no_vehicle_location_refuses_the_start(
        self, monkeypatch, fake_ecs
    ):
        """No coordinates in the config and none on the vehicle row: refused, nothing
        launched (the old behaviour launched it at New York)."""
        _wire(monkeypatch, fake_ecs)
        resp = sl._agent_start({"vin": VIN, "vehicleId": VEHICLE_ID})
        assert resp["statusCode"] == 409, resp
        assert json.loads(resp["body"])["reason"] == "vehicle_location_unknown"
        fake_ecs.run_task.assert_not_called()
