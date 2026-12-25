# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The M1 deployment's main_api runs ``ROUTE_OWNER=fleet,platform`` (spec 2026-12-17-platform-core-modules, T3).

At M1 the UI stack carries exactly one main_api function (``index.handler`` with the fleet enrollment table in its
environment) behind the REST API, and it serves both the fleet and platform rows of ``route_owners.py``. Unset would
serve every route; ``platform`` alone would 404 every fleet route. The G5 split test
(``test_both_deployed_main_api_functions_differ_only_in_route_owner``) is red by design until G5, so this is the
green pin for M1.

Synthetic identifiers only: the AWS-documentation account placeholder.

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_route_owner_m1.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parent.parent
for _dir in (str(_DEPLOYMENT), str(_HERE.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"

if not (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").is_dir():
    pytest.skip("synth needs modules/cms_ui/source/frontend/build (yarn build)", allow_module_level=True)


def _synth() -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    overrides = {"DEPLOYMENT_STAGE": _STAGE, "DRIVER_SELF_GUARD_ENABLED": "true"}
    saved = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    try:
        app = App()
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(_UI_STACK).template))
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@pytest.fixture(scope="module")
def template() -> dict:
    return _synth()


def _main_api_functions(template: dict) -> dict:
    return {lid: r["Properties"] for lid, r in template["Resources"].items()
            if r.get("Type") == "AWS::Lambda::Function"
            and r["Properties"].get("Handler") == "index.handler"
            and "FLEET_ENROLLMENT_TABLE_NAME" in ((r["Properties"].get("Environment") or {}).get("Variables") or {})}


def test_m1_has_exactly_one_main_api_function_behind_the_rest_api(template):
    fns = _main_api_functions(template)
    assert len(fns) == 1, f"expected one main_api index.handler function at M1, found {sorted(fns)}"
    (lid,) = fns
    integrations = [r for r in template["Resources"].values()
                    if r.get("Type") == "AWS::ApiGateway::Method"
                    and lid in json.dumps((r.get("Properties") or {}).get("Integration") or {})]
    assert integrations, f"{lid} is not the integration of any REST API method"


def test_m1_main_api_runs_route_owner_fleet_and_platform(template):
    (props,) = _main_api_functions(template).values()
    env = props["Environment"]["Variables"]
    assert env.get("ROUTE_OWNER") == "fleet,platform", env.get("ROUTE_OWNER")
