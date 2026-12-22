# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""GUARD_CTX_FLAGS carries vssUnitsSwitchMs (VSS 6.1 review g3d4b cycle 2 W3).

Every target that passes GUARD_CTX_FLAGS synthesizes cms-<stage>-ui. Until readiness R23 (prompt 412) `make
data-processing` also deployed it (its dependency) without --exclusively; it passes --exclusively now, but the flag
stays so a ui stack synthesized or deployed through GUARD_CTX_FLAGS keeps the switch time. Without it, ui_stack.py
omits VSS_UNITS_SWITCH_MS and main_api reads every value as VSS, with no error.

How the env file is pointed at: GUARD_CTX_FLAGS reads ``config/$(DEPLOYMENT_STAGE).env`` relative to make's working
directory, so the test runs ``make -n -C <tmp>`` (``<tmp>/Makefile`` a symlink to deployment/Makefile) with ``<tmp>/config/vsstest.env`` and
DEPLOYMENT_STAGE=vsstest. config/staging.env is never read or edited. ``make -n`` doesn't run recipes, and PATH puts a
fake ``aws`` first so the Makefile's parse-time ``aws configure`` lookups stay local.

MUTANT: the vssUnitsSwitchMs addition removed from GUARD_CTX_FLAGS -> test_data_processing_threads_switch_time fails.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_MAKEFILE = Path(__file__).resolve().parents[2] / "Makefile"
_SWITCH = "1800000000000"


def _render(tmp_path: Path, target: str, env_lines: list[str]) -> str:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "vsstest.env").write_text("\n".join(env_lines) + "\n")
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    (fakebin / "aws").write_text("#!/bin/sh\necho x\n")
    (fakebin / "aws").chmod(0o755)
    # A symlink, not -f: recipes call $(MAKE) <sub-target>, which reads ./Makefile.
    (tmp_path / "Makefile").symlink_to(_MAKEFILE)
    env = {"PATH": f"{fakebin}:/usr/bin:/bin", "HOME": str(tmp_path)}
    res = subprocess.run(
        [shutil.which("make"), "-n", "-C", str(tmp_path), target,
         "DEPLOYMENT_STAGE=vsstest", "AWS_REGION=us-west-2", "AWS_PROFILE=x"],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert res.returncode == 0, res.stdout[-1500:] + res.stderr[-500:]
    return res.stdout


def _cdk_line(out: str, stack: str) -> str:
    return next(ln for ln in out.splitlines() if "cdk deploy" in ln and stack in ln)


def test_data_processing_threads_switch_time(tmp_path):
    out = _render(tmp_path, "data-processing", [f"VSS_UNITS_SWITCH_MS={_SWITCH}"])
    line = _cdk_line(out, "cms-vsstest-data-processing")
    assert f"-c vssUnitsSwitchMs={_SWITCH}" in line, line


@pytest.mark.parametrize("target,stack", [("phase3", "cms-vsstest-msk")])
def test_other_guard_ctx_targets_thread_switch_time(tmp_path, target, stack):
    out = _render(tmp_path, target, [f"VSS_UNITS_SWITCH_MS={_SWITCH}"])
    assert f"-c vssUnitsSwitchMs={_SWITCH}" in _cdk_line(out, stack)


def test_absent_switch_time_adds_no_flag(tmp_path):
    out = _render(tmp_path, "data-processing", ["DMS_EVENT_BUS_NAME=bus-x"])
    line = _cdk_line(out, "cms-vsstest-data-processing")
    assert "vssUnitsSwitchMs" not in line
    assert "-c dmsEventBusName=bus-x" in line, "the temp env file was not read"


def test_ui_stack_reads_the_key_guard_ctx_passes():
    """Pins the key name on both sides (review M12: the ui_stack key renamed survived)."""
    src = (_MAKEFILE.parent / "stacks" / "ui_stack.py").read_text()
    assert "try_get_context('vssUnitsSwitchMs')" in src
    assert "'VSS_UNITS_SWITCH_MS'" in src
    mk = _MAKEFILE.read_text()
    guard = next(ln for ln in mk.splitlines() if ln.startswith("GUARD_CTX_FLAGS :="))
    assert "-c vssUnitsSwitchMs=$$vsw" in guard and "s/^VSS_UNITS_SWITCH_MS=//p" in guard
