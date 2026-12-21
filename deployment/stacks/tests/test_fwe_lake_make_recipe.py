# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Run the real ``diff-fwe-lake`` / ``deploy-fwe-lake`` / ``destroy-fwe-lake`` recipes with fake ``aws`` and ``cdk``.

Spec 2026-12-01-fwe-every-sample-stored, Fix Group 12 F17.1 (review-g10-12-cycle1 Critical and Warnings 1-2).
``make -n`` doesn't run a recipe, which is how an unbound-variable abort got past review once, so these tests run
the recipe in a scratch copy of ``deployment/`` (the real Makefile and the real ``load-federate-creds.sh``; a minimal
env file that sets ``FEDERATE_OIDC_SECRET_ID`` so the helper turns ``set -u`` on). No AWS call leaves the machine:
``aws`` and ``cdk`` on ``PATH`` are stubs that log their arguments.

Mutants tried (each makes at least one test below fail):
- ``$${DEPLOY_FWE_LAKE_WRITER:-}`` → ``$$DEPLOY_FWE_LAKE_WRITER`` in the writer-switch check after the helper.
- The ``ResourceNotFoundException`` check removed from the writer guard (any error = absent).
- The retention guard removed.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

_DEPLOYMENT = Path(__file__).resolve().parents[2]
_STAGE = "recipetest"

_FAKE_AWS = r"""#!/bin/bash
echo "aws $*" >> "$FAKE_LOG_DIR/aws.log"
case "$1 $2" in
  "configure list-profiles") echo default; exit 0;;
  "configure get") echo us-west-2; exit 0;;
  "kinesisanalyticsv2 describe-application")
    case "${FAKE_WRITER:-missing}" in
      exists) echo RUNNING; exit 0;;
      missing) echo "An error occurred (ResourceNotFoundException) when calling the DescribeApplication operation" >&2; exit 254;;
      denied) echo "An error occurred (ExpiredTokenException) when calling the DescribeApplication operation" >&2; exit 254;;
    esac;;
  "scheduler get-schedule")
    case "${FAKE_SCHEDULE:-missing}" in
      ENABLED|DISABLED) echo "$FAKE_SCHEDULE"; exit 0;;
      noisy-ENABLED) echo "WARNING: Python 3.8 is deprecated" >&2; echo ENABLED; exit 0;;
      noisy-DISABLED) echo "WARNING: Python 3.8 is deprecated" >&2; echo DISABLED; exit 0;;
      none) echo None; exit 0;;
      empty) exit 0;;
      missing) echo "An error occurred (ResourceNotFoundException) when calling the GetSchedule operation" >&2; exit 254;;
      denied) echo "An error occurred (AccessDeniedException) when calling the GetSchedule operation" >&2; exit 254;;
    esac;;
  "secretsmanager get-secret-value") echo '{"s": "{\"client_id\":\"x\",\"client_secret\":\"y\",\"oidc_issuer\":\"https://example.invalid\"}", "v": "00000000-0000-4000-8000-000000000001"}'; exit 0;;
  "cloudformation describe-stacks") echo "arn:aws:kafka:us-west-2:123456789012:cluster/fake/uuid"; exit 0;;
  "kafka get-bootstrap-brokers") echo "b-1.fake:9098"; exit 0;;
  "sts get-caller-identity") echo 123456789012; exit 0;;
esac
echo "UNHANDLED aws $*" >&2; exit 99
"""

_FAKE_CDK = r"""#!/bin/bash
echo "cdk $* | DEPLOY_FWE_LAKE=${DEPLOY_FWE_LAKE:-} BOOTSTRAP_SERVERS=${BOOTSTRAP_SERVERS:-}" >> "$FAKE_LOG_DIR/cdk.log"
"""


def _write_exec(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture(scope="module")
def sandbox(tmp_path_factory) -> Path:
    if shutil.which("make") is None:
        pytest.skip("make not available")
    root = tmp_path_factory.mktemp("fwe-lake-recipe")
    dep = root / "deployment"
    (dep / "config").mkdir(parents=True)
    (dep / "scripts").mkdir()
    (dep / ".venv" / "bin").mkdir(parents=True)
    shutil.copy(_DEPLOYMENT / "Makefile", dep / "Makefile")
    shutil.copy(_DEPLOYMENT / "scripts" / "load-federate-creds.sh", dep / "scripts" / "load-federate-creds.sh")
    (dep / ".venv" / "bin" / "activate").write_text("# stub\n")
    bin_dir = root / "bin"
    bin_dir.mkdir()
    _write_exec(bin_dir / "aws", _FAKE_AWS)
    _write_exec(bin_dir / "cdk", _FAKE_CDK)
    return root


_ENV_FILE = "FEDERATE_OIDC_SECRET_ID=fake-secret\n"


def _run(sandbox: Path, target: str, env_file: str = _ENV_FILE,
         **env_overrides: str) -> tuple[subprocess.CompletedProcess, str, str]:
    (sandbox / "deployment" / "config" / f"{_STAGE}.env").write_text(env_file)
    logs = sandbox / "logs"
    if logs.exists():
        shutil.rmtree(logs)
    logs.mkdir()
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("FWE_LAKE_", "DEPLOY_FWE_LAKE", "FAKE_", "FEDERATE_", "BOOTSTRAP_SERVERS"))}
    env["PATH"] = f"{sandbox / 'bin'}{os.pathsep}{env.get('PATH', '')}"
    env["FAKE_LOG_DIR"] = str(logs)
    env["FWE_LAKE_ALARM_EMAIL"] = "ops@example.com"
    env.update(env_overrides)
    proc = subprocess.run(
        ["make", "--no-print-directory", target, f"DEPLOYMENT_STAGE={_STAGE}", "AWS_PROFILE=default",
         "AWS_REGION=us-west-2"],
        cwd=sandbox / "deployment", env=env, capture_output=True, text=True, timeout=120,
    )
    aws_log = (logs / "aws.log").read_text() if (logs / "aws.log").exists() else ""
    cdk_log = (logs / "cdk.log").read_text() if (logs / "cdk.log").exists() else ""
    return proc, aws_log, cdk_log


def test_step1_writer_absent_switch_unset_reaches_cdk(sandbox):
    """DEPLOYMENT.md step 1: no writer yet, no switches. Was an unbound-variable abort (review Critical)."""
    proc, _, cdk = _run(sandbox, "diff-fwe-lake")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # The dry run must not write: no template upload, no change set (deploy plan rehearsal 2026-12-05).
    assert f"cdk diff --method=template --no-change-set cms-{_STAGE}-fwe-lake --exclusively --profile default" in cdk
    assert "DEPLOY_FWE_LAKE=true" in cdk
    assert "-c fwe_lake_alarm_email=ops@example.com" in cdk
    assert "-c fwe_lake_retention_enabled=false" in cdk


def test_writer_present_switch_unset_is_refused(sandbox):
    proc, _, cdk = _run(sandbox, "deploy-fwe-lake", FAKE_WRITER="exists")
    assert proc.returncode != 0
    assert "would delete it" in proc.stdout + proc.stderr
    assert cdk == ""


def test_writer_lookup_error_is_refused(sandbox):
    """An expired token must not read as "writer absent" (review Warning 1)."""
    proc, _, cdk = _run(sandbox, "deploy-fwe-lake", FAKE_WRITER="denied")
    assert proc.returncode != 0
    assert "Can't tell whether" in proc.stdout + proc.stderr
    assert cdk == ""


def test_remove_writer_on_purpose_reaches_cdk(sandbox):
    proc, _, cdk = _run(sandbox, "deploy-fwe-lake", FAKE_WRITER="exists", FWE_LAKE_REMOVE_WRITER="yes")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"cdk deploy --require-approval never cms-{_STAGE}-fwe-lake" in cdk


def test_writer_switch_on_skips_writer_lookup_and_sets_bootstrap(sandbox):
    proc, aws, cdk = _run(sandbox, "deploy-fwe-lake", FAKE_WRITER="exists", DEPLOY_FWE_LAKE_WRITER="true")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "describe-application" not in aws
    assert "BOOTSTRAP_SERVERS=b-1.fake:9098" in cdk


def test_retention_enabled_and_flag_unset_is_refused(sandbox):
    """A later lake deploy would switch retention off silently (review Warning 2)."""
    proc, _, cdk = _run(sandbox, "deploy-fwe-lake", FAKE_SCHEDULE="ENABLED", DEPLOY_FWE_LAKE_WRITER="true")
    assert proc.returncode != 0
    assert "switch retention off" in proc.stdout + proc.stderr
    assert cdk == ""


def test_retention_lookup_error_is_refused(sandbox):
    proc, _, cdk = _run(sandbox, "deploy-fwe-lake", FAKE_SCHEDULE="denied", DEPLOY_FWE_LAKE_WRITER="true")
    assert proc.returncode != 0
    assert "Can't read the retention schedule" in proc.stdout + proc.stderr
    assert cdk == ""


def test_retention_flag_true_keeps_it_on(sandbox):
    proc, aws, cdk = _run(sandbox, "deploy-fwe-lake", FAKE_SCHEDULE="ENABLED", DEPLOY_FWE_LAKE_WRITER="true",
                          FWE_LAKE_RETENTION_ENABLED="true")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "get-schedule" not in aws
    assert "-c fwe_lake_retention_enabled=true" in cdk


def test_retention_disabled_schedule_does_not_block(sandbox):
    proc, _, cdk = _run(sandbox, "deploy-fwe-lake", FAKE_SCHEDULE="DISABLED", DEPLOY_FWE_LAKE_WRITER="true")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert cdk != ""


def test_destroy_skips_guards(sandbox):
    proc, aws, cdk = _run(sandbox, "destroy-fwe-lake", FAKE_WRITER="exists", FAKE_SCHEDULE="ENABLED")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "describe-application" not in aws and "get-schedule" not in aws
    assert f"cdk destroy --force cms-{_STAGE}-fwe-lake --exclusively" in cdk


def test_missing_alarm_email_is_refused(sandbox):
    proc, _, cdk = _run(sandbox, "diff-fwe-lake", FWE_LAKE_ALARM_EMAIL="")
    assert proc.returncode != 0
    assert "FWE_LAKE_ALARM_EMAIL is not set" in proc.stdout + proc.stderr
    assert cdk == ""


def test_env_file_is_read_before_the_guards(sandbox):
    """The guards must see what app.py sees: an env file setting the switch to false wins (review-g10-12-cycle2 W1).

    Mutant: the env-file read moved below the guards → this test fails.
    """
    proc, _, cdk = _run(sandbox, "deploy-fwe-lake", env_file=_ENV_FILE + "DEPLOY_FWE_LAKE_WRITER=false\n",
                        FAKE_WRITER="exists", DEPLOY_FWE_LAKE_WRITER="true")
    assert proc.returncode != 0
    assert "would delete it" in proc.stdout + proc.stderr
    assert cdk == ""


def test_alarm_email_from_env_file(sandbox):
    proc, _, cdk = _run(sandbox, "diff-fwe-lake", env_file=_ENV_FILE + "FWE_LAKE_ALARM_EMAIL=ops-file@example.com\n",
                        FWE_LAKE_ALARM_EMAIL="")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "-c fwe_lake_alarm_email=ops-file@example.com" in cdk


def test_retention_state_with_stderr_noise_is_refused(sandbox):
    """A warning on stderr plus ENABLED must still refuse (review-g10-12-cycle2 W4)."""
    proc, _, cdk = _run(sandbox, "deploy-fwe-lake", FAKE_SCHEDULE="noisy-ENABLED", DEPLOY_FWE_LAKE_WRITER="true")
    assert proc.returncode != 0
    assert "switch retention off" in proc.stdout + proc.stderr
    assert cdk == ""


def test_retention_disabled_with_stderr_noise_proceeds(sandbox):
    proc, _, cdk = _run(sandbox, "deploy-fwe-lake", FAKE_SCHEDULE="noisy-DISABLED", DEPLOY_FWE_LAKE_WRITER="true")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert cdk != ""


@pytest.mark.parametrize("state", ["none", "empty"])
def test_retention_state_other_than_disabled_is_refused(sandbox, state):
    """Only an exact DISABLED lets the deploy through (review-g10-12-cycle3 W1).

    Mutant MK16: the check changed to ``= "ENABLED"`` → these tests fail.
    """
    proc, _, cdk = _run(sandbox, "deploy-fwe-lake", FAKE_SCHEDULE=state, DEPLOY_FWE_LAKE_WRITER="true")
    assert proc.returncode != 0
    assert "switch retention off" in proc.stdout + proc.stderr
    assert cdk == ""


def test_env_file_is_read_before_the_retention_guard(sandbox):
    """An env file setting FWE_LAKE_RETENTION_ENABLED=false beats the caller's true (cycle-3 Suggestion 1, MK4d)."""
    proc, _, cdk = _run(sandbox, "deploy-fwe-lake", env_file=_ENV_FILE + "FWE_LAKE_RETENTION_ENABLED=false\n",
                        FAKE_SCHEDULE="ENABLED", DEPLOY_FWE_LAKE_WRITER="true", FWE_LAKE_RETENTION_ENABLED="true")
    assert proc.returncode != 0
    assert "switch retention off" in proc.stdout + proc.stderr
    assert cdk == ""
