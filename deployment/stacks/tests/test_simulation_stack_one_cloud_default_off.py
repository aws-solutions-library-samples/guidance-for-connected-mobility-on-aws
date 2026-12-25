"""Synth tests: without context ``fweOneCloudRevision`` the FWE task is today's revision.

Spec: .kiro/specs/2026-12-10-one-cloud-connection-per-car/ (landing on main, prompt 203).
Groups 1-4 land on CMS ``main`` before the SDV-built agent image exists. Other windows deploy
the simulation stack from ``main``, so the default synth must (a) not be refused for the SDV
image placeholder and (b) register no new revision shape: vehicle-ecu keeps ``--commands-mqtt``
and its cert mount, the task keeps the MQTT Direct worker role, no ``CMS_EDGE_PATH``, no
``car-local`` volume, no ``FweCarTaskRole``, no vcan ``mtu 72``.

The published-image path is the one that refuses the placeholder, so this module synthesizes
with ``cms-fwe-agent`` in PUBLISHED mode (``SIM_IMAGE_ALLOW_STALE=1`` skips only the git
provenance gate, which the placeholder refusal does not honour).

Mutants this must catch (recorded in decisions.md, prompt 203):
  - flag default on (``fwe_one_cloud_revision_enabled`` returns True) -> every test fails;
  - placeholder refusal outside the flag -> ``test_default_synth_has_no_error_annotation``;
  - ``--commands-mqtt`` dropped from the default command -> ``test_vehicle_ecu_command_is_today``.

Run:
    cd deployment && .venv/bin/python -m pytest -q \\
        stacks/tests/test_simulation_stack_one_cloud_default_off.py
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

_TODAY_VEHICLE_ECU_COMMAND = [
    "python3", "realtime_telemetry_simulator.py",
    "--mode", "can",
    "--skip-mqtt",
    "--commands-mqtt",
    "--trips", "0",
    "--vehicles", "1",
]


@pytest.fixture(scope="module")
def synthed():
    try:
        from aws_cdk import App, Environment
        from stacks.simulation_stack import SimulationStack
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"aws_cdk unavailable: {exc}")

    keys = ("DEPLOYMENT_STAGE", "SIM_IMAGE_MODE_CMS_SIM_SERVICE", "SIM_IMAGE_MODE_CMS_FWE_AGENT",
            "SIM_IMAGE_ALLOW_STALE", "DEPLOY_SIMULATION")
    saved = {k: os.environ.get(k) for k in keys}
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ["SIM_IMAGE_MODE_CMS_SIM_SERVICE"] = "asset"
    os.environ.pop("SIM_IMAGE_MODE_CMS_FWE_AGENT", None)  # fwe-agent: published (default)
    os.environ["SIM_IMAGE_ALLOW_STALE"] = "1"
    os.environ.setdefault("DEPLOY_SIMULATION", "true")
    try:
        app = App()
        stack = SimulationStack(app, f"cms-{_STAGE}-simulation",
                                env=Environment(account=_ACCOUNT, region=_REGION))
        raw = app.synth().get_stack_by_name(f"cms-{_STAGE}-simulation").template
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return stack, json.loads(json.dumps(raw))


@pytest.fixture(scope="module")
def template(synthed) -> dict:
    return synthed[1]


def _of_type(t: dict, typ: str) -> dict:
    return {k: v for k, v in t["Resources"].items() if v["Type"] == typ}


def _task_props(t: dict) -> dict:
    for v in _of_type(t, "AWS::ECS::TaskDefinition").values():
        if json.dumps(v["Properties"].get("Family", "")).endswith('fwe-agent"'):
            return v["Properties"]
    pytest.fail("no fwe-agent task definition")


def _containers(t: dict) -> dict[str, dict]:
    return {c["Name"]: c for c in _task_props(t)["ContainerDefinitions"]}


def _env(c: dict) -> dict[str, str]:
    return {e["Name"]: e["Value"] for e in c.get("Environment", []) or []}


def test_flag_helper_is_off_without_context():
    from aws_cdk import App
    from stacks.simulation_stack import fwe_one_cloud_revision_enabled, FWE_ONE_CLOUD_REVISION_CONTEXT
    assert fwe_one_cloud_revision_enabled(App()) is False
    assert fwe_one_cloud_revision_enabled(App(context={FWE_ONE_CLOUD_REVISION_CONTEXT: "false"})) is False
    assert fwe_one_cloud_revision_enabled(App(context={FWE_ONE_CLOUD_REVISION_CONTEXT: "true"})) is True


def test_default_synth_has_no_error_annotation(synthed):
    """The SDV placeholder must not refuse other windows' simulation deploys from main."""
    from aws_cdk.assertions import Annotations, Match
    errors = Annotations.from_stack(synthed[0]).find_error("*", Match.any_value())
    assert errors == [], f"default synth must carry no error annotation, got: {errors}"


def test_fwe_agent_image_is_todays_published_image(template):
    from stacks._sim_image_config import FWE_AGENT_IMAGE_NAME, resolve_sim_image_ref
    image = _containers(template)["fwe-agent"]["Image"]
    assert image == resolve_sim_image_ref(FWE_AGENT_IMAGE_NAME, os.environ), image
    assert "@sha256:" not in json.dumps(image)


def test_vehicle_ecu_command_is_today(template):
    assert _containers(template)["vehicle-ecu"]["Command"] == _TODAY_VEHICLE_ECU_COMMAND


def test_no_container_carries_edge_path(template):
    assert {n for n, c in _containers(template).items() if "CMS_EDGE_PATH" in _env(c)} == set()


def test_vehicle_ecu_keeps_cert_dir_and_mount(template):
    ecu = _containers(template)["vehicle-ecu"]
    assert _env(ecu).get("CERT_DIR") == "/run/cms-vehicle-cert"
    assert {(m["SourceVolume"], m["ContainerPath"], m.get("ReadOnly")) for m in ecu.get("MountPoints", [])} == {
        ("vehicle-cert", "/run/cms-vehicle-cert", True)}


def test_task_volumes_are_todays(template):
    assert {v["Name"] for v in _task_props(template).get("Volumes", [])} == {"vehicle-cert"}


def test_task_role_is_the_worker_role_and_no_car_role_exists(template):
    role_ref = _task_props(template)["TaskRoleArn"]["Fn::GetAtt"][0]
    assert role_ref.startswith("WorkerTaskRole"), role_ref
    names = {json.dumps(v["Properties"].get("RoleName", "")) for v in _of_type(template, "AWS::IAM::Role").values()}
    assert not any("fwe-car-task-role" in n for n in names), names


def test_vcan_bootstrap_sets_no_mtu(template):
    assert "mtu 72" not in json.dumps(template)
