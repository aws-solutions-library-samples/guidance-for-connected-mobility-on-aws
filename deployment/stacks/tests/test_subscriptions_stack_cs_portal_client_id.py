"""Synth guard: `CS_PORTAL_CLIENT_ID` reaches exactly the operator Lambdas (prompt 302).

Issue `issues/2026-12-15-cs-portal-backends-aud-pin/`. The `connected-services`
grant is honoured only for an ID token whose `aud` is the CS portal's app client.
The handlers fail closed when the env var is missing, so a Lambda that loses it
locks the portal out, and one that should not have it signals scope drift.

The property is the exact set of functions and the exact value (the UIStack
export), restated here rather than imported from the stack.

Run with (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_subscriptions_stack_cs_portal_client_id.py -v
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
_ACCOUNT = "123456789012"   # AWS-documentation placeholder
_REGION = "us-west-2"
_STACK = f"cms-{_STAGE}-subscriptions"

_P = f"cms-{_STAGE}-subscriptions"
#: Lambdas whose grant is `connected-services` (simulate_vehicle has two functions).
_OPERATOR_FUNCTIONS = {
    f"{_P}-admin-data-sharing",
    f"{_P}-admin-grants",
    f"{_P}-admin-list-subscriptions",
    f"{_P}-admin-mark-available",
    f"{_P}-admin-provision-subscriber",
    f"{_P}-simulate-list-vehicles",
    f"{_P}-simulate-start",
    f"{_P}-products",
}
#: Subscriber routes and the listener: client-agnostic, must not carry the id.
_SUBSCRIBER_FUNCTION_PREFIXES = (
    f"{_P}-crud",
    f"{_P}-scope",
    f"{_P}-records",
    f"{_P}-vehicles-available",
    f"{_P}-availability-listener",
)
#: The CS portal client comes from the platform contract key (G3 T2), not the cms-<stage>-ui-* export.
_EXPECTED_PARAMETER = f"/platform/{_STAGE}/auth/clients/cs-portal"
_PARAMETERS: dict = {}


@pytest.fixture(scope="module")
def functions() -> dict:
    from aws_cdk import App, Environment

    from stacks.subscriptions_stack import SubscriptionsStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App(context={})
    SubscriptionsStack(app, _STACK, stage=_STAGE,
                       env=Environment(account=_ACCOUNT, region=_REGION))
    raw = json.loads(json.dumps(app.synth().get_stack_by_name(_STACK).template))
    _PARAMETERS.update(raw.get("Parameters", {}))
    out = {}
    for res in raw["Resources"].values():
        if res["Type"] != "AWS::Lambda::Function":
            continue
        props = res["Properties"]
        name = props.get("FunctionName")
        if isinstance(name, str):
            out[name] = props.get("Environment", {}).get("Variables", {})
    return out


def test_operator_functions_exist(functions):
    missing = _OPERATOR_FUNCTIONS - set(functions)
    assert not missing, f"renamed? update the constant, don't relax: {sorted(missing)}"


def test_exact_set_carries_cs_portal_client_id(functions):
    have = {n for n, env in functions.items() if "CS_PORTAL_CLIENT_ID" in env}
    assert have == _OPERATOR_FUNCTIONS


@pytest.mark.parametrize("name", sorted(_OPERATOR_FUNCTIONS))
def test_value_is_the_platform_cs_portal_key(functions, name):
    ref = functions[name]["CS_PORTAL_CLIENT_ID"]
    assert isinstance(ref, dict) and set(ref) == {"Ref"}, ref
    parameter = _PARAMETERS[ref["Ref"]]
    assert parameter["Type"] == "AWS::SSM::Parameter::Value<String>"
    assert parameter["Default"] == _EXPECTED_PARAMETER


def test_subscriber_functions_do_not_carry_it(functions):
    subscriber = [n for n in functions if n.startswith(_SUBSCRIBER_FUNCTION_PREFIXES)]
    assert subscriber, "expected subscriber-route Lambdas in the template"
    for n in subscriber:
        assert "CS_PORTAL_CLIENT_ID" not in functions[n], n
