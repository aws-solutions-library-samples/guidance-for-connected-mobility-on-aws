"""Every subscription-plane Lambda logs in JSON, to its own log group.

Issue: `issues/2026-10-02-cs-sales-screen-honesty/` (security review cycle 1, W1).

The handlers write audit lines as
`logger.info("subscription audit", extra={"action": ..., "actor": ..., "outcome": ...})`.
Under Lambda's default Text log format the runtime emits only the message, so
CloudWatch held the bare string "subscription audit" for every cross-tenant read
and every refused probe: no caller, no outcome. JSON format writes the `extra`
keys into each record.

Pinned per function, with the function count pinned too, so a new Lambda added
without the setting, or a test that silently matches zero functions, fails here.

Run with (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_subscriptions_stack_json_logs.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
for _dir in (str(_HERE.parent.parent), str(_HERE.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"   # AWS-documentation placeholder
_REGION = "us-west-2"
_STACK = f"cms-{_STAGE}-subscriptions"

#: Functions this stack creates, written longhand. A new function must be added here.
_EXPECTED_FUNCTIONS = {
    f"cms-{_STAGE}-subscriptions-{suffix}"
    for suffix in (
        "crud-create", "crud-list", "crud-detail",
        "scope-add", "scope-remove",
        "records", "products", "vehicles-available",
        "admin-mark-available", "admin-provision-subscriber", "admin-list-subscriptions",
        "availability-listener",
        "simulate-list-vehicles", "simulate-start",
        "admin-grants",  # spec 2026-11-09-cs-data-products T3.5
        "admin-data-sharing",  # spec 2026-11-09-cs-data-products T3.6
    )
}


@pytest.fixture(scope="module")
def template() -> dict:
    from aws_cdk import App, Environment

    from stacks.subscriptions_stack import SubscriptionsStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App(context={})
    SubscriptionsStack(app, _STACK, stage=_STAGE, env=Environment(account=_ACCOUNT, region=_REGION))
    return json.loads(json.dumps(app.synth().get_stack_by_name(_STACK).template))


@pytest.fixture(scope="module")
def functions(template: dict) -> dict[str, dict]:
    return {
        r["Properties"]["FunctionName"]: r["Properties"]
        for r in template["Resources"].values()
        if r["Type"] == "AWS::Lambda::Function"
    }


def test_function_set_is_exactly_the_expected_sixteen(functions: dict[str, dict]) -> None:
    assert set(functions) == _EXPECTED_FUNCTIONS, (
        f"missing: {sorted(_EXPECTED_FUNCTIONS - set(functions))}, "
        f"unexpected: {sorted(set(functions) - _EXPECTED_FUNCTIONS)}"
    )


@pytest.mark.parametrize("name", sorted(_EXPECTED_FUNCTIONS))
def test_function_logs_in_json(functions: dict[str, dict], name: str) -> None:
    config = functions[name].get("LoggingConfig") or {}
    assert config.get("LogFormat") == "JSON", (
        f"{name} has LoggingConfig {config!r}; under Text format its audit lines lose "
        "every extra field (actor, outcome, subscription)."
    )


# ── Each function can write its own log group ─────────────────────────────────
#
# The crud and scope roles were granted only the base names `...-crud` and `...-scope`
# while the functions are named `...-crud-create` etc., so five Lambdas (including the
# cross-tenant GET /subscriptions/{id} and both scope writes) had no log group at all.


def _resolve(node):
    if isinstance(node, str):
        return node
    if isinstance(node, dict) and "Fn::Join" in node:
        sep, parts = node["Fn::Join"]
        return sep.join(_resolve(p) for p in parts)
    if isinstance(node, dict) and node.get("Ref") == "AWS::Partition":
        return "aws"
    return json.dumps(node)


def _log_resources_for_role(template: dict, role_id: str) -> set[str]:
    out: set[str] = set()
    for res in template["Resources"].values():
        if res["Type"] != "AWS::IAM::Policy":
            continue
        if role_id not in json.dumps(res["Properties"].get("Roles", [])):
            continue
        for st in res["Properties"]["PolicyDocument"]["Statement"]:
            actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
            if "logs:PutLogEvents" in actions:
                resources = st["Resource"] if isinstance(st["Resource"], list) else [st["Resource"]]
                out |= {_resolve(r) for r in resources}
    return out


@pytest.mark.parametrize("name", sorted(_EXPECTED_FUNCTIONS))
def test_function_role_can_write_its_own_log_group(template: dict, name: str) -> None:
    fn = next(
        r for r in template["Resources"].values()
        if r["Type"] == "AWS::Lambda::Function" and r["Properties"].get("FunctionName") == name
    )
    role_id = fn["Properties"]["Role"]["Fn::GetAtt"][0]
    granted = _log_resources_for_role(template, role_id)
    group = f"arn:aws:logs:{_REGION}:{_ACCOUNT}:log-group:/aws/lambda/{name}"
    assert group in granted and f"{group}:*" in granted, (
        f"{name}'s role cannot write /aws/lambda/{name}; it is granted {sorted(granted)}. "
        "The function then runs with no logs and no audit trail."
    )
