"""Test: fwe-agent HealthCheck.Command pins the readlink form.

Spec: .kiro/specs/2026-12-02-fwe-edge-interfaces/ (T11.7 Constraints / Fix A).

The old check ``pgrep -f aws-iot-fleetwise-edge > /dev/null`` matches its own
``/bin/sh -c`` wrapper, so it always passes even when the agent hasn't started
yet.  The new check ``readlink /proc/1/exe | grep -q 'aws-iot-fleetwise-edge'``
examines only PID 1's binary:
  - v0.5.1: PID 1 exec-replaces to /usr/bin/aws-iot-fleetwise-edge → match → 0
  - v0.5.2: PID 1 exec-replaces to /usr/libexec/aws-iot-fleetwise/aws-iot-fleetwise-edge → match → 0
  - During startup (PID 1 = /bin/sh or launcher): no match → non-zero
  - The check's own /bin/sh -c subprocess: no match → non-zero

Run:
    cd deployment && .venv/bin/python -m pytest -q \\
        stacks/tests/test_fwe_agent_health_check.py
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
_ACCOUNT = "123456789012"
_REGION = "us-west-2"

_EXPECTED_COMMAND = ["CMD-SHELL", "readlink /proc/1/exe | grep -q 'aws-iot-fleetwise-edge'"]
_OLD_COMMAND = ["CMD-SHELL", "pgrep -f aws-iot-fleetwise-edge > /dev/null"]

_EXPECTED_HEALTH_CHECK = {
    "Command":     ["CMD-SHELL", "readlink /proc/1/exe | grep -q 'aws-iot-fleetwise-edge'"],
    "Interval":    30,   # seconds between probes
    "Timeout":     5,    # probe timeout
    "Retries":     3,    # failures after start_period to mark UNHEALTHY
    "StartPeriod": 30,   # grace window; failures here don't count
    # StartPeriod + Retries * Interval = 30 + 3*30 = 120 s to reach UNHEALTHY after startup.
}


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

    from aws_cdk import App, Environment
    from stacks.simulation_stack import SimulationStack

    app = App()
    SimulationStack(app, f"cms-{_STAGE}-simulation",
                    env=Environment(account=_ACCOUNT, region=_REGION))
    raw = app.synth().get_stack_by_name(f"cms-{_STAGE}-simulation").template
    return json.loads(json.dumps(raw))


def _fwe_agent_task_def(t: dict) -> dict:
    for v in t["Resources"].values():
        if v["Type"] == "AWS::ECS::TaskDefinition":
            props = v.get("Properties") or {}
            if json.dumps(props.get("Family", "")).endswith('fwe-agent"'):
                return props
    pytest.fail("no AWS::ECS::TaskDefinition with family ending in 'fwe-agent' found")


def _fwe_agent_container(task_props: dict) -> dict:
    for c in task_props.get("ContainerDefinitions", []):
        if c.get("Name") == "fwe-agent":
            return c
    pytest.fail("'fwe-agent' container not found in task def")


def test_health_check_pins_all_fields(template):
    """HealthCheck Command, Interval, Timeout, Retries, and StartPeriod must all be pinned.

    StartPeriod and Retries set the UNHEALTHY window (StartPeriod + Retries*Interval = 120 s).
    Changing either passes the old Command-only test, so they are pinned here.
    """
    task_props = _fwe_agent_task_def(template)
    container = _fwe_agent_container(task_props)
    hc = container.get("HealthCheck", {})
    assert hc == _EXPECTED_HEALTH_CHECK, (
        f"fwe-agent HealthCheck must be exactly:\n  {_EXPECTED_HEALTH_CHECK!r}\ngot:\n  {hc!r}\n"
        "Command, Interval (30 s), Timeout (5 s), Retries (3), and StartPeriod (30 s) "
        "are all load-bearing — see simulation_stack.py health_check comment."
    )
