"""Synth guard: the ui stack no longer hands main_api the retired VFO action-queue table.

CMS issue 2026-10-23-vfo-action-queue-last-references. `FleetAPIFunction` carried
`VFO_ACTION_QUEUE_TABLE_NAME` after the routes that read it were deleted (VFO teardown,
2026-09-05) and after the table itself was deleted (2026-10-04/05). No handler read it.

Synth helpers follow test_ui_stack_live_plan_roster_read.py. Synthetic identifiers only.

Run (from deployment/)::
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_no_vfo_action_queue.py -v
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
for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"

if not (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").is_dir():
    pytest.skip(
        "synth needs modules/cms_ui/source/frontend/build (yarn build)",
        allow_module_level=True,
    )


def _synth() -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    saved = {}
    overrides = {"DEPLOYMENT_STAGE": _STAGE, "DRIVER_SELF_GUARD_ENABLED": "true"}
    for key, value in overrides.items():
        saved[key] = os.environ.get(key)
        os.environ[key] = value
    try:
        app = App(context={})
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        raw = app.synth().get_stack_by_name(_UI_STACK).template
        return json.loads(json.dumps(raw))
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@pytest.fixture(scope="module")
def template():
    return _synth()


def _main_api_env(template: dict) -> dict:
    found = []
    for logical_id, resource in template.get("Resources", {}).items():
        if resource.get("Type") != "AWS::Lambda::Function":
            continue
        props = resource.get("Properties", {})
        env = (props.get("Environment") or {}).get("Variables") or {}
        if props.get("Handler") == "index.handler" and "FLEET_ENROLLMENT_TABLE_NAME" in env:
            found.append((logical_id, env))
    assert len(found) == 1, f"expected 1 main_api Lambda, found {[f[0] for f in found]}"
    return found[0][1]


def test_main_api_env_has_no_action_queue_variable(template):
    env = _main_api_env(template)
    assert len(env) > 10, f"main_api env looks empty ({len(env)} vars); the lookup is wrong"
    assert "VFO_ACTION_QUEUE_TABLE_NAME" not in env
    assert not [k for k in env if "ACTION_QUEUE" in k.upper()], sorted(env)


def test_ui_template_names_the_table_nowhere(template):
    body = json.dumps(template)
    assert "vfo-action-queue" not in body
