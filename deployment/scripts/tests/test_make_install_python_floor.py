# SPDX-License-Identifier: Apache-2.0
"""`make install` refuses an interpreter older than Python 3.10 before building deployment/.venv, and builds the
venv with `$(PYTHON)` (issues/2026-12-16-python-prerequisite-al2023/).

The fake interpreter runs the recipe's real `-c` check under this test's Python with `sys.version_info` replaced
by the case's version, so the comparison itself is tested, not its text. It records every call and refuses
`-m venv`. The Makefile runs from a copy in `tmp_path` (review cycle 1 W2), so even a recipe that regresses to a
real interpreter builds its venv there, never in a checkout's `deployment/.venv`.
"""
from __future__ import annotations

import os
import pathlib
import shlex
import shutil
import stat
import subprocess
import sys

import pytest

_DEPLOYMENT = pathlib.Path(__file__).resolve().parents[2]


def _run(tmp_path: pathlib.Path, version: tuple) -> tuple[subprocess.CompletedProcess, list[str]]:
    work = tmp_path / "deployment"
    work.mkdir()
    shutil.copy(_DEPLOYMENT / "Makefile", work / "Makefile")
    log = tmp_path / "calls.log"
    fake = tmp_path / "fakepython"
    patch = f"import sys; sys.version_info = {version!r}; "
    fake.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> {shlex.quote(str(log))}\n'
        'if [ "$1" = "-c" ]; then\n'
        f'  exec {shlex.quote(sys.executable)} -c {shlex.quote(patch)}"$2"\n'
        "fi\n"
        "exit 7\n"  # -m venv: stop the recipe here
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update({"AWS_PROFILE": "none", "DEPLOYMENT_STAGE": "dev", "AWS_REGION": "us-west-2"})
    r = subprocess.run(["make", "-s", "-f", str(work / "Makefile"), "install", f"PYTHON={fake}"], cwd=work,
                       env=env, capture_output=True, text=True, timeout=120)
    calls = log.read_text().splitlines() if log.exists() else []
    return r, calls


@pytest.mark.parametrize("version", [(3, 9, 18, "final", 0), (3, 8, 20, "final", 0)])
def test_old_python_is_refused_before_the_venv(tmp_path, version) -> None:
    r, calls = _run(tmp_path, version)
    out = r.stdout + r.stderr
    assert r.returncode != 0
    assert "older than Python 3.10" in out and "PYTHON=python3.12" in out
    assert calls and calls[0].startswith("-c "), calls
    assert not any(c.startswith("-m venv") for c in calls), calls


@pytest.mark.parametrize("version", [(3, 10, 0, "final", 0), (3, 12, 1, "final", 0), (3, 14, 0, "final", 0)])
def test_new_enough_python_builds_the_venv_with_PYTHON(tmp_path, version) -> None:
    r, calls = _run(tmp_path, version)
    assert "older than Python" not in r.stdout + r.stderr
    assert r.returncode != 0  # the fake refuses `-m venv`
    assert calls and calls[0].startswith("-c "), calls
    assert calls[-1] == "-m venv .venv", calls
    assert not (tmp_path / "deployment" / ".venv").exists()
