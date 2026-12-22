# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The vehicle-ecu sidecar's task definition gives it no SIM_ID.

Issue: issues/2026-10-08-sim-mqtt-duplicate-client-id/. The simulator picks its
MQTT client ID from SIM_ID (``realtime_telemetry_simulator.mqtt_client_id``): a
process with one connects as ``<VIN>-sim-<SIM_ID>``, the sidecar (none) as
``<VIN>-sim``. A static SIM_ID on the sidecar would give every agent on every
vehicle one shared run suffix, and the sidecar's stable ID (which keeps its
queued commands across restarts) would be gone. The Lambda side of the same
contract is pinned in ``services/simulation/tests/test_mqtt_client_id.py``.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"


@pytest.fixture(scope="module")
def template() -> dict:
    try:
        from aws_cdk import App, Environment
        from stacks.simulation_stack import SimulationStack
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"aws_cdk unavailable: {exc}")

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ["SIM_IMAGE_MODE_CMS_SIM_SERVICE"] = "asset"
    os.environ["SIM_IMAGE_ALLOW_STALE"] = "1"
    os.environ.setdefault("DEPLOY_SIMULATION", "true")

    app = App()
    SimulationStack(app, f"cms-{_STAGE}-simulation",
                    env=Environment(account="123456789012", region="us-west-2"))
    raw = app.synth().get_stack_by_name(f"cms-{_STAGE}-simulation").template
    return json.loads(json.dumps(raw))


def _containers(template: dict, family_suffix: str) -> dict[str, dict]:
    for res in template["Resources"].values():
        if res["Type"] != "AWS::ECS::TaskDefinition":
            continue
        props = res.get("Properties") or {}
        if json.dumps(props.get("Family", "")).endswith(f'{family_suffix}"'):
            return {c["Name"]: c for c in props.get("ContainerDefinitions", [])}
    pytest.fail(f"no task definition with family ending in {family_suffix!r}")


def _env_names(container: dict) -> set[str]:
    """Names delivered as plain environment or as ECS secrets (review cycle 1 S)."""
    return ({e["Name"] for e in container.get("Environment", [])}
            | {e["Name"] for e in container.get("Secrets", [])})


def test_vehicle_ecu_runs_the_simulator_with_no_sim_id(template):
    ecu = _containers(template, "fwe-agent")["vehicle-ecu"]
    assert "realtime_telemetry_simulator.py" in ecu["Command"]
    assert "SIM_ID" not in _env_names(ecu), _env_names(ecu)


@pytest.mark.parametrize("family,container", [("fwe-simulator", "fwe-simulator"),
                                              ("sim-worker", "worker")])
def test_run_containers_get_their_sim_id_only_at_launch(template, family, container):
    """SIM_ID is per run (Lambda override), never a static value shared by all runs."""
    c = _containers(template, family)[container]
    assert "realtime_telemetry_simulator.py" in c["Command"]
    assert "SIM_ID" not in _env_names(c), _env_names(c)
