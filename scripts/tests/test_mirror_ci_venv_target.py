# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``make mirror-ci-venv`` installs what the GitLab job ``verify-publish-archive-clean`` installs (prompt 277 item 4).

``scripts/lib/verify-publish-safety.sh`` step 3 runs the mirror's Lint Python steps with ``MIRROR_CI_PYTHON``. The
make target builds that interpreter locally; if its ``pip install`` lines drift from the job's before_script, a local
run passes where the job fails (or the reverse). Both files are publish-excluded or internal-only where noted, so the
test skips on a mirror-shaped tree.

MUTANTS (caught): the target's pyyaml pin changed; the requirements-test.txt install dropped from the target; the
venv-name guard removed or widened back to ``*venv*`` (``test_rm_rf_is_guarded``); the verify-publish
export removed (``test_verify_publish_uses_the_venv_when_python_unset``).
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

_ROOT = Path(__file__).resolve().parents[2]
_CI = _ROOT / ".gitlab-ci.yml"
_MAKEFILE = _ROOT / "Makefile"


def _pip_lines(lines: list[str]) -> list[str]:
    out = []
    for ln in lines:
        m = re.search(r"pip\"? install --quiet --no-input (.+)$", ln.strip())
        if m:
            out.append(m.group(1).strip())
    return out


def _target_recipe() -> list[str]:
    lines = _MAKEFILE.read_text().splitlines()
    start = lines.index("mirror-ci-venv:")
    recipe = []
    for ln in lines[start + 1:]:
        if not ln.startswith("\t"):
            break
        recipe.append(ln)
    return recipe


@pytest.mark.skipif(not _CI.is_file(), reason=".gitlab-ci.yml is not shipped to the public mirror")
def test_target_installs_what_the_ci_job_installs():
    job = yaml.safe_load(_CI.read_text())["verify-publish-archive-clean"]
    assert _pip_lines(_target_recipe()) == _pip_lines(job["before_script"])
    assert _pip_lines(job["before_script"]), "the job installs nothing? the parser missed its pip lines"


@pytest.mark.skipif(shutil.which("make") is None, reason="make not installed")
@pytest.mark.parametrize("bad", ["/", ".", "..", "", "/Users", "build", ".venv", "deployment/.venv", "venv"])
def test_rm_rf_is_guarded(bad, tmp_path):
    """The target deletes MIRROR_CI_VENV; a value not naming a venv directory is refused before any rm."""
    # MIRROR_CI_BASE_PYTHON=true so the `command -v` line passes on a machine without python3.13 and the run reaches
    # the guard.
    res = subprocess.run([shutil.which("make"), "-n", "-C", str(_ROOT), "mirror-ci-venv", f"MIRROR_CI_VENV={bad}",
                          "MIRROR_CI_BASE_PYTHON=true"],
                         capture_output=True, text=True, timeout=30)
    script = res.stdout
    guard, rm = script.find("must name a directory matching *mirror*venv*"), script.find("rm -rf")
    assert 0 <= guard < rm, script
    run = subprocess.run(["bash", "-c", script.split("rm -rf")[0]], capture_output=True, text=True, timeout=30,
                         cwd=tmp_path)
    assert run.returncode != 0, (bad, run.stdout, run.stderr)


@pytest.mark.skipif(shutil.which("make") is None, reason="make not installed")
def test_guard_accepts_the_default_name():
    res = subprocess.run([shutil.which("make"), "-n", "-C", str(_ROOT), "mirror-ci-venv", "MIRROR_CI_BASE_PYTHON=true"],
                         capture_output=True, text=True, timeout=30)
    script = res.stdout.split("rm -rf")[0]
    assert subprocess.run(["bash", "-c", script], capture_output=True, timeout=30).returncode == 0


@pytest.mark.skipif(shutil.which("make") is None, reason="make not installed")
def test_verify_publish_uses_the_venv_when_python_unset():
    """verify-publish exports MIRROR_CI_PYTHON=<venv>/bin/python when it is unset and the venv exists."""
    res = subprocess.run([shutil.which("make"), "-n", "-C", str(_ROOT), "verify-publish"],
                         capture_output=True, text=True, timeout=30)
    recipe = res.stdout
    assert 'export MIRROR_CI_PYTHON="' in recipe and '/bin/python"' in recipe, recipe
    assert recipe.index("export MIRROR_CI_PYTHON") < recipe.index("bash scripts/lib/verify-publish-safety.sh"), recipe
    assert '[ -z "${MIRROR_CI_PYTHON:-}" ]' in recipe, "an explicit MIRROR_CI_PYTHON must win"


@pytest.mark.skipif(shutil.which("make") is None, reason="make not installed")
def test_trailing_slash_stripped_before_rm():
    """A symlinked venv path given with a trailing slash would make rm -rf delete the link's target."""
    res = subprocess.run([shutil.which("make"), "-n", "-C", str(_ROOT), "mirror-ci-venv",
                          "MIRROR_CI_VENV=/tmp/x-mirror-ci-venv/", "MIRROR_CI_BASE_PYTHON=true"],
                         capture_output=True, text=True, timeout=30)
    assert 'rm -rf "/tmp/x-mirror-ci-venv"\n' in res.stdout, res.stdout
