# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The commands and simulation stacks read the auth keys from the platform contract, not UI exports
(spec 2026-12-17-platform-core-modules, Design § 1, Group 3 T2).

Each template has no ``Fn::ImportValue`` of a ``cms-<stage>-ui-*`` export, and has an
``AWS::SSM::Parameter::Value<String>`` template parameter defaulting to each ``/platform/<stage>/...`` key it reads.

MUTANTS (caught here): commands' pool ARN put back as ``Fn.import_value('cms-<stage>-ui-user-pool-arn')``.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

_DEPLOYMENT = Path(__file__).resolve().parents[2]
if str(_DEPLOYMENT) not in sys.path:
    sys.path.insert(0, str(_DEPLOYMENT))

_STAGE = "test"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"

READS = {
    "commands": [f"/platform/{_STAGE}/auth/user-pool-arn"],
    "simulation": [f"/platform/{_STAGE}/auth/user-pool-arn", f"/platform/{_STAGE}/auth/clients/cs-portal"],
}


def _synth(name: str) -> dict:
    from aws_cdk import App, Environment
    from aws_cdk.assertions import Template

    env = {"DEPLOYMENT_STAGE": _STAGE}
    if name == "simulation":
        env.update(SIM_IMAGE_MODE_CMS_SIM_SERVICE="asset", SIM_IMAGE_ALLOW_STALE="1", DEPLOY_SIMULATION="true")
    cwd = os.getcwd()
    with mock.patch.dict(os.environ, env):
        os.chdir(_DEPLOYMENT)
        try:
            if name == "commands":
                from stacks.commands_stack import CommandsStack as cls
            else:
                from stacks.simulation_stack import SimulationStack as cls
            stack = cls(App(), f"cms-{_STAGE}-{name}", env=Environment(account=_ACCOUNT, region=_REGION))
            return Template.from_stack(stack).to_json()
        finally:
            os.chdir(cwd)


@pytest.fixture(scope="module", params=sorted(READS))
def synthesized(request):
    return request.param, _synth(request.param)


def _imports(node, found: list) -> list:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "Fn::ImportValue":
                found.append(json.dumps(value))
            _imports(value, found)
    elif isinstance(node, list):
        for item in node:
            _imports(item, found)
    return found


def test_no_ui_export_import(synthesized):
    name, template = synthesized
    ui_imports = [v for v in _imports(template, []) if "-ui-" in v]
    assert not ui_imports, f"{name} still imports UI exports: {ui_imports}"


def test_reads_platform_auth_keys_from_ssm(synthesized):
    name, template = synthesized
    ssm_params = {p.get("Default") for p in template.get("Parameters", {}).values()
                  if p.get("Type") == "AWS::SSM::Parameter::Value<String>"}
    missing = [k for k in READS[name] if k not in ssm_params]
    assert not missing, f"{name} does not read {missing} from SSM (has {sorted(filter(None, ssm_params))})"


#: review p464 G3 A cycle 1, S1: where each key is used, not only that a parameter exists.
CONSUMERS = {
    "commands": [("AWS::ApiGateway::Authorizer", "CommandsCognitoAuthori", "ProviderARNs", "auth/user-pool-arn")],
    "simulation": [
        ("AWS::ApiGateway::Authorizer", "SimulationCognitoAutho", "ProviderARNs", "auth/user-pool-arn"),
        ("AWS::Lambda::Function", "SimulationApi", "env:CS_PORTAL_CLIENT_ID", "auth/clients/cs-portal"),
    ],
}


def test_each_consumer_reads_its_key(synthesized):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_importers_read_platform_ssm import assert_consumers

    name, template = synthesized
    assert_consumers(name, json.loads(json.dumps(template)), _STAGE, CONSUMERS[name])
