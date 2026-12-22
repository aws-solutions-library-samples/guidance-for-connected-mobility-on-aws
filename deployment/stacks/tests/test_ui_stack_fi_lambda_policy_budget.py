"""The FI Lambda's resource-based policy stays inside Lambda's 20,480-byte limit (G8-F2).

Every ``AWS::Lambda::Permission`` on a function becomes one statement of its resource policy,
and ``AddPermission`` fails once the policy passes 20,480 bytes, rolling back the whole
``cms-<stage>-ui`` update. Synth can't see it. The deployed FI policy measured 23 statements and
11,080 bytes on 2026-10-18 (``aws lambda get-policy``, largest statement 498 bytes); with
``LambdaIntegration``'s default of one permission per method, the stage D and E branches reached
45-53 statements (~22-26 KB). The CMSAPI integration is now API-scoped (one permission for every
method) and this test holds the line. AVX spec group8-notes G8-F2.

Run from deployment/:
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_lambda_policy_budget.py -q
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
_UI_STACK = f"cms-{_STAGE}-ui"
_LIMIT_BYTES = 20_480
_BYTES_PER_STATEMENT = 520  # above the largest deployed statement (498), for long rule names
# A deploy creates new and replaced permissions before it deletes the old ones, so the policy
# peaks above both states. From a deployed state within this budget, the margin covers about 7
# statements added or replaced at once. The 8.4 deploy from today's state (23 statements, 11,080
# bytes) peaks at 28 statements, ~13.4 KB (review c2; AVX spec group8-notes G8-F2).
_MARGIN_BYTES = 4_096


@pytest.fixture(scope="module")
def tpl() -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    app = App(context={})
    UIStack(app, _UI_STACK, env=Environment(account="123456789012", region="us-west-2"))
    return json.loads(json.dumps(app.synth().get_stack_by_name(_UI_STACK).template))


def _fi_permissions(tpl: dict) -> list[dict]:
    """Every permission on the FI function, however it names it: ``Fn::GetAtt`` (CDK's
    ``add_permission``), ``Ref`` (``CfnPermission(function_name=fn.function_name)``), or the
    function's literal name (review c2 S1)."""
    res = tpl["Resources"]
    (fi,) = [k for k, v in res.items()
             if v["Type"] == "AWS::Lambda::Function" and k.startswith("FleetIntelligenceFunction")]
    literal = res[fi]["Properties"].get("FunctionName")

    def _names_fi(name) -> bool:
        if isinstance(name, str):
            return isinstance(literal, str) and literal in name
        return json.dumps(name) in (json.dumps({"Fn::GetAtt": [fi, "Arn"]}), json.dumps({"Ref": fi}))

    perms = [v["Properties"] for v in res.values()
             if v["Type"] == "AWS::Lambda::Permission" and _names_fi(v["Properties"]["FunctionName"])]
    assert perms, "no Lambda permission names the FI function"
    return perms


def _cmsapi_id(tpl: dict) -> str:
    (api,) = [k for k, v in tpl["Resources"].items()
              if v["Type"] == "AWS::ApiGateway::RestApi" and v["Properties"]["Name"] == f"{_UI_STACK}-api"]
    return api


def test_the_fi_policy_fits_with_margin(tpl):
    perms = _fi_permissions(tpl)
    budget = (_LIMIT_BYTES - _MARGIN_BYTES) // _BYTES_PER_STATEMENT
    assert len(perms) <= budget, (
        f"{len(perms)} Lambda permissions on the FI function (~{len(perms) * _BYTES_PER_STATEMENT} "
        f"bytes); the budget is {budget}. Use an API-scoped permission, not one per method.")


def test_cmsapi_reaches_the_fi_lambda_only_through_api_wide_grants(tpl):
    """No per-method CMSAPI permission: each one grants exactly what the API-wide one already
    does, and they are what overflowed the policy."""
    api = _cmsapi_id(tpl)
    on_cmsapi = [p for p in _fi_permissions(tpl) if json.dumps({"Ref": api}) in json.dumps(p.get("SourceArn"))]
    assert on_cmsapi, "the FI Lambda has no CMSAPI permission at all"
    for p in on_cmsapi:
        parts = p["SourceArn"]["Fn::Join"][1]
        assert parts[-1] == "/*/*/*", parts
    assert len(on_cmsapi) <= 2, on_cmsapi
