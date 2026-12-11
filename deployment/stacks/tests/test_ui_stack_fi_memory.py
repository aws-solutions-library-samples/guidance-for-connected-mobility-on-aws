"""Synth guard for the Fleet Intelligence Lambda's memory size.

Issue: issues/2026-10-28-fi-snapshot-refresh-memory-near-limit/.

The scheduled refresh that re-reads the cost snapshot peaked at 510 of 512 MB on
2026-10-28. An out-of-memory kill publishes nothing, and the cost views go stale.
The function now has 1024 MB. This pins it against the synthesized
``cms-staging-ui`` template, so a change back to 512 MB (or any other value) fails
here first.

Run from deployment/:
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_memory.py -q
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
_REPO = _DEPLOYMENT.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS), str(_REPO)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_UI_STACK = f"cms-{_STAGE}-ui"
_FI_MEMORY_MB = 1024


@pytest.fixture(scope="module")
def ui_template() -> dict:
    from aws_cdk import App, Environment

    from stacks.ui_stack import UIStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    app = App(context={})
    UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region="us-west-2"))
    raw = app.synth().get_stack_by_name(_UI_STACK).template
    return json.loads(json.dumps(raw))


def _fi_function(template: dict) -> dict:
    fns = [
        v["Properties"] for k, v in template["Resources"].items()
        if v["Type"] == "AWS::Lambda::Function" and k.startswith("FleetIntelligenceFunction")
    ]
    assert len(fns) == 1, f"expected one FleetIntelligenceFunction, got {len(fns)}"
    return fns[0]


def test_fi_function_has_1024_mb(ui_template) -> None:
    assert _fi_function(ui_template)["MemorySize"] == _FI_MEMORY_MB
