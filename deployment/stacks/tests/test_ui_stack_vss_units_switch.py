# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""ui_stack refuses a malformed vssUnitsSwitchMs at synth (VSS 6.1 security review g3d4b cycle 1 S1).

main_api maps an unparseable VSS_UNITS_SWITCH_MS to +inf, so every stored value counts as old units and VSS values
are converted twice (a 180 kPa tire shows ~1,241 kPa, 120 °C coolant ~49 °C). The synth now accepts only a 13-digit
epoch-ms; unset or blank still ships no variable.

MUTANT: ``_vss_units_switch_env`` returning ``{'VSS_UNITS_SWITCH_MS': text}`` without the regex check ->
test_malformed_values_refused and test_synth_refuses_malformed_switch_time fail.

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_vss_units_switch.py -v
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parent.parent
for _dir in (str(_DEPLOYMENT), str(_HERE.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from stacks.ui_stack import _vss_units_switch_env  # noqa: E402

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"


@pytest.mark.parametrize("value", [None, "", "   "])
def test_unset_or_blank_ships_no_variable(value):
    assert _vss_units_switch_env(value) == {}


@pytest.mark.parametrize("value, expected", [
    ("1800000000000", "1800000000000"),
    (" 1765432100000\n", "1765432100000"),
    (1800000000000, "1800000000000"),  # an int from cdk.json
])
def test_thirteen_digit_epoch_ms_accepted(value, expected):
    assert _vss_units_switch_env(value) == {"VSS_UNITS_SWITCH_MS": expected}


@pytest.mark.parametrize("value", [
    "abc",
    "1.765e12",
    "1765432100000x",
    "17654321OOOOO",
    "1" * 12,            # 12 digits (built, so the source holds no 12-digit run)
    "17654321000000",    # 14 digits
    "0765432100000",     # leading zero
    "1765432100000.0",
    "-1765432100000",
    "1765 432100000",
    1.765e12,            # a float from cdk.json
    True,
])
def test_malformed_values_refused(value):
    with pytest.raises(ValueError, match="13-digit epoch-ms"):
        _vss_units_switch_env(value)


def _synth_ui(context: dict) -> None:
    from aws_cdk import App, Environment  # noqa: PLC0415
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    overrides = {"DEPLOYMENT_STAGE": _STAGE, "DRIVER_SELF_GUARD_ENABLED": "true"}
    saved = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    try:
        app = App(context=context)
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        app.synth()
    finally:
        for key, val in saved.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val


@pytest.mark.skipif(
    not (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").is_dir(),
    reason="synth needs modules/cms_ui/source/frontend/build (yarn build)",
)
def test_synth_refuses_malformed_switch_time():
    """The check is wired into main_api's environment, not only defined."""
    with pytest.raises(ValueError, match="13-digit epoch-ms"):
        _synth_ui({"vssUnitsSwitchMs": "abc"})
