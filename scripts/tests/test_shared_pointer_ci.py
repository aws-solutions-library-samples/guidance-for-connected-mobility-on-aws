# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The ``shared-pointer`` CI job (spec 2026-12-17-platform-core-modules D3) and the ``shared/`` submodule config."""
import configparser
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

REPO = Path(__file__).resolve().parents[2]
CI = REPO / ".gitlab-ci.yml"

pytestmark = pytest.mark.skipif(not CI.is_file(), reason=".gitlab-ci.yml is not shipped to the public mirror")


def _job():
    return yaml.safe_load(CI.read_text())["shared-pointer"]


def test_job_clones_the_submodule_and_blocks():
    job = _job()
    assert job["variables"]["GIT_SUBMODULE_STRATEGY"] == "recursive"
    assert job.get("allow_failure") is False
    assert job["rules"] == [{"when": "always"}]


def test_job_runs_the_guard_and_the_pointer_check_against_fetched_main():
    script = _job()["script"]
    fetch = next(i for i, line in enumerate(script) if "fetch" in line)
    assert "refs/heads/main:refs/remotes/origin/main" in script[fetch] and "refs/tags/*" in script[fetch]
    guard = script.index("python3 deployment/shared_guard.py")
    check = next(i for i, line in enumerate(script) if line.startswith("python3 ") and "check_pointer.py" in line)
    assert fetch < guard < check
    assert "--remote-ref origin/main" in script[check] and "--path shared" in script[check]
    assert not any("|| true" in line or line.rstrip().endswith("|| :") for line in script), script


@pytest.mark.skipif(not (REPO / ".gitmodules").is_file(), reason="flattened tree: no .gitmodules")
def test_gitmodules_uses_a_relative_url_with_no_host():
    config = configparser.ConfigParser()
    config.read(REPO / ".gitmodules")
    section = config['submodule "shared"']
    assert section["path"] == "shared"
    assert section["url"] == "../aws-vehicle-platform-shared.git"


def test_pointer_check_runs_from_shared_main_not_the_pinned_commit():
    # An off-main pointer must not bring its own copy of the checker.
    script = _job()["script"]
    show = next(i for i, line in enumerate(script) if "show origin/main:tools/check_pointer.py" in line)
    run = next(i for i, line in enumerate(script) if line.startswith("python3 ") and "check_pointer.py" in line)
    assert show < run
    assert "shared/tools/check_pointer.py" not in script[run]
    out = script[show].split(">")[-1].strip()
    assert script[run].split()[1] == out


def test_publish_gate_job_initialises_the_submodule():
    job = yaml.safe_load(CI.read_text())["verify-publish-archive-clean"]
    assert job["variables"]["GIT_SUBMODULE_STRATEGY"] == "recursive"


def test_new_guard_tests_run_in_ci():
    jobs = yaml.safe_load(CI.read_text())
    drift = " ".join(jobs["drift-guards"]["script"])
    assert "deployment/tests/test_shared_guard.py" in drift and "scripts/tests/test_shared_pointer_ci.py" in drift
    assert "scripts/tests/test_verify_publish_flatten.py" in " ".join(jobs["verify-publish-archive-clean"]["script"])
    # test_make_init_in_a_published_copy_runs_only_the_guard needs make, which python:3.13-slim lacks.
    assert "make" in " ".join(jobs["drift-guards"]["before_script"]).split()
