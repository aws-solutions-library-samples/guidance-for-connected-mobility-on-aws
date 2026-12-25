# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Four of the five Cognito-authorizer stacks (OTA: see _CASES) rebuild the CMS pool ARN in their own account and Region.

Security review p464 G3 A cycle 1, Warning remediation 1 (spec 2026-12-17-platform-core-modules, Design § 1). The
``/platform/<stage>/auth/user-pool-arn`` value is a mutable SSM parameter, so a stack keeps only its pool-ID part and
builds ``arn:<partition>:cognito-idp:<own region>:<own account>:userpool/<id>`` (``_platform_keys.user_pool_arn_for``).
A planted foreign-account ARN then names a pool that doesn't exist here, and the deploy fails.

Each stack is synthesized alone. For each:

* every ``AWS::ApiGateway::Authorizer`` of type ``COGNITO_USER_POOLS`` has ``ProviderARNs`` entries that are an
  ``Fn::Join`` carrying ``{"Ref": "AWS::AccountId"}``, ``{"Ref": "AWS::Region"}`` and the SSM parameter, never a
  raw ``Ref`` to it;
* every reference to the ``auth/user-pool-arn`` SSM parameter anywhere in the template (authorizers, IAM resources,
  ``from_user_pool_arn`` derivations) sits inside an ``Fn::Split``, so no use takes the raw value as an ARN.

Mutation (caught here): one stack's pool ARN put back as the raw
``ssm.StringParameter.value_for_string_parameter(self, f"/platform/{stage}/auth/user-pool-arn")``.

Run (from ``deployment/``)::

    .venv/bin/python -m pytest stacks/tests/test_authorizer_pool_is_own_account.py -q -p no:cacheprovider
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
_REPO = _DEPLOYMENT.parent
for _dir in (str(_DEPLOYMENT), str(_HERE), str(_REPO)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "test"
_ACCOUNT = "123456789012"  # AWS documentation placeholder
_REGION = "us-west-2"
_SSM_TYPE = "AWS::SSM::Parameter::Value<String>"
_POOL_KEY = f"/platform/{_STAGE}/auth/user-pool-arn"


def _template(stack) -> dict:
    from aws_cdk.assertions import Template

    return json.loads(json.dumps(Template.from_stack(stack).to_json()))


def _env():
    from aws_cdk import Environment

    return Environment(account=_ACCOUNT, region=_REGION)


def _synth_subscriptions() -> dict:
    from aws_cdk import App

    from stacks.subscriptions_stack import SubscriptionsStack

    with mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": _STAGE}):
        return _template(SubscriptionsStack(App(context={}), f"cms-{_STAGE}-subscriptions", stage=_STAGE,
                                            env=_env()))


def _synth_data_processing() -> dict:
    from aws_cdk import App

    from stacks.data_processing_stack import DataProcessingStack

    with mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": _STAGE}):
        return _template(DataProcessingStack(App(context={}), f"cms-{_STAGE}-data-processing", env=_env()))


def _synth_commands_or_simulation(name: str) -> dict:
    from aws_cdk import App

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
            return _template(cls(App(), f"cms-{_STAGE}-{name}", env=_env()))
        finally:
            os.chdir(cwd)


_CASES = {
    "commands": lambda: _synth_commands_or_simulation("commands"),
    "simulation": lambda: _synth_commands_or_simulation("simulation"),
    "subscriptions": _synth_subscriptions,
    "data-processing": _synth_data_processing,
    # ota: its pool stays the UI stack's export until M2 (create-only UserPoolId; issue
    # 2026-12-22-m1-importer-switch-forces-replacement, option 2). An export can't change while it is imported.
}
_TEMPLATES: dict[str, dict] = {}


def _tpl(name: str) -> dict:
    if name not in _TEMPLATES:
        _TEMPLATES[name] = _CASES[name]()
    return _TEMPLATES[name]


def _pool_params(template: dict) -> set[str]:
    return {lid for lid, p in template.get("Parameters", {}).items()
            if p.get("Type") == _SSM_TYPE and p.get("Default") == _POOL_KEY}


def _contains(node, target) -> bool:
    if node == target:
        return True
    if isinstance(node, dict):
        return any(_contains(v, target) for v in node.values())
    if isinstance(node, list):
        return any(_contains(v, target) for v in node)
    return False


def _refs_outside_split(node, params: set[str], inside_split: bool = False) -> list:
    """Every ``{"Ref": <pool param>}`` in ``node`` that is not inside an ``Fn::Split``."""
    found: list = []
    if isinstance(node, dict):
        if set(node) == {"Ref"} and node["Ref"] in params and not inside_split:
            found.append(node)
        for key, value in node.items():
            found.extend(_refs_outside_split(value, params, inside_split or key == "Fn::Split"))
    elif isinstance(node, list):
        for value in node:
            found.extend(_refs_outside_split(value, params, inside_split))
    return found


def _cognito_authorizers(template: dict) -> dict:
    return {lid: r["Properties"] for lid, r in template["Resources"].items()
            if r["Type"] == "AWS::ApiGateway::Authorizer" and r["Properties"].get("Type") == "COGNITO_USER_POOLS"}


@pytest.mark.parametrize("name", sorted(_CASES))
def test_authorizer_provider_arns_are_rebuilt_in_own_account_and_region(name):
    template = _tpl(name)
    params = _pool_params(template)
    assert len(params) == 1, f"{name}: expected one SSM parameter for {_POOL_KEY}, found {sorted(params)}"
    (param,) = params
    authorizers = _cognito_authorizers(template)
    assert authorizers, f"{name}: no COGNITO_USER_POOLS authorizer"
    for lid, props in authorizers.items():
        arns = props["ProviderARNs"]
        assert arns, f"{name}/{lid}: empty ProviderARNs"
        assert any(_contains(a, {"Ref": param}) for a in arns), f"{name}/{lid}: no entry reads {_POOL_KEY}"
        for arn in arns:
            assert isinstance(arn, dict) and set(arn) == {"Fn::Join"}, f"{name}/{lid}: {arn} is not an Fn::Join"
            assert arn != {"Ref": param}
            assert _contains(arn, {"Ref": "AWS::AccountId"}), f"{name}/{lid}: {arn} lacks AWS::AccountId"
            assert _contains(arn, {"Ref": "AWS::Region"}), f"{name}/{lid}: {arn} lacks AWS::Region"
            assert _contains(arn, {"Ref": param}), f"{name}/{lid}: {arn} doesn't read {_POOL_KEY}"


@pytest.mark.parametrize("name", sorted(_CASES))
def test_no_use_takes_the_raw_pool_arn_value(name):
    """IAM resources and everything derived from ``from_user_pool_arn`` take the rebuilt value too."""
    template = _tpl(name)
    raw = _refs_outside_split(template["Resources"], _pool_params(template))
    assert not raw, f"{name}: {len(raw)} use(s) of {_POOL_KEY} outside an Fn::Split (raw ARN)"
