"""The sim fwe-agent container carries FWE's script-engine settings (spec 2026-12-23-fwe-python-custom-functions D6).

configure-fwe.sh reads CREDS_ENDPOINT_URL, CREDS_ROLE_ALIAS, SCRIPT_ENGINE_BUCKET_* and ENABLE_MICROPYTHON from
the environment. The names must equal the fleetwise stack's resources (stacks/campaign_scripts.py), and the
credentials endpoint must be the IoT credentials provider endpoint, not the data endpoint.

Run: deployment/.venv/bin/python -m pytest -q deployment/stacks/tests/test_simulation_stack_script_engine.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_DEPLOYMENT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_DEPLOYMENT))

_STAGE, _ACCOUNT, _REGION = "staging", "123456789012", "us-west-2"


@pytest.fixture(scope="module")
def template() -> dict:
    from aws_cdk import App, Environment
    from stacks.simulation_stack import SimulationStack

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ["SIM_IMAGE_ALLOW_STALE"] = "1"
    app = App()
    SimulationStack(app, f"cms-{_STAGE}-simulation", env=Environment(account=_ACCOUNT, region=_REGION))
    return json.loads(json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-simulation").template))


def _agent_env(template: dict) -> dict:
    for res in template["Resources"].values():
        if res["Type"] != "AWS::ECS::TaskDefinition":
            continue
        for c in res["Properties"]["ContainerDefinitions"]:
            if c["Name"] == "fwe-agent":
                return {e["Name"]: e["Value"] for e in c.get("Environment", [])}
    raise AssertionError("no fwe-agent container")


def test_script_engine_env_names_the_fleetwise_resources(template):
    from stacks import campaign_scripts

    env = _agent_env(template)
    assert env["CREDS_ROLE_ALIAS"] == campaign_scripts.role_alias_name(_STAGE)
    assert env["SCRIPT_ENGINE_BUCKET_NAME"] == campaign_scripts.bucket_name(_STAGE, _REGION, _ACCOUNT)
    assert env["SCRIPT_ENGINE_BUCKET_REGION"] == _REGION
    assert env["SCRIPT_ENGINE_BUCKET_OWNER"] == _ACCOUNT
    assert env["ENABLE_MICROPYTHON"] == "true"


def test_credentials_endpoint_is_the_credential_provider(template):
    env = _agent_env(template)
    ref = env["CREDS_ENDPOINT_URL"]
    assert isinstance(ref, dict) and "Fn::GetAtt" in ref
    cr_id = ref["Fn::GetAtt"][0]
    create = json.dumps(template["Resources"][cr_id]["Properties"]["Create"])
    assert "iot:CredentialProvider" in create and "Data-ATS" not in create
