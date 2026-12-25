# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""`make phase3b` recipe pins (CMS v0.6.1 S10, found by prompt 456).

`cdk deploy cms-<stage>-telemetry-integration` synthesises the whole app, and the ui-stack provisioning guard
fails synth when AmazonFederate is trusted but its credentials are absent. phase4 and the other narrow deploy
targets source the stage env file and `scripts/load-federate-creds.sh` in the same shell as `cdk`; phase3b did
not, so it failed synth on staging. These tests read `make -n` output only (nothing executes, no AWS call):

* the `cdk deploy` command starts by sourcing the stage env file, and loads the Federate creds, in that ONE
  shell command (a split command gives the guard nothing);
* the creds load before `cdk` runs;
* it deploys only the telemetry-integration stack, `--exclusively`, with `GUARD_CTX_FLAGS` expanded.

Run:  cd deployment && .venv/bin/python -m pytest scripts/tests/test_makefile_phase3b.py -q
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_DEPLOYMENT_DIR = os.path.abspath(os.path.join(_HERE, "../.."))

pytestmark = pytest.mark.skipif(shutil.which("make") is None, reason="needs make")


def _dry_run(target: str) -> str:
    env = dict(os.environ)
    # Unset real credentials so `make -n` can never reach AWS.
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
              "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        env.pop(k, None)
    result = subprocess.run(
        ["make", "-n", "--no-print-directory", "-C", _DEPLOYMENT_DIR, target,
         "DEPLOYMENT_STAGE=staging", "AWS_REGION=us-west-2", "AWS_PROFILE=x"],
        capture_output=True, text=True, env=env, timeout=180,
    )
    assert result.returncode == 0, (
        f"make -n {target} exited {result.returncode}:\nstdout: {result.stdout[-1500:]}\n"
        f"stderr: {result.stderr[-800:]}"
    )
    return result.stdout


def _logical_commands(rendered: str) -> list[str]:
    """Join backslash-continued lines of `make -n` output into one string per shell command."""
    out, cur = [], []
    for line in rendered.splitlines():
        cur.append(line)
        if not line.endswith("\\"):
            out.append("\n".join(cur))
            cur = []
    if cur:
        out.append("\n".join(cur))
    return out


@pytest.fixture(scope="module")
def cdk_cmd() -> str:
    cmds = [c for c in _logical_commands(_dry_run("phase3b"))
            if not c.lstrip().startswith("#") and re.search(r"\bcdk deploy\b", c)]
    assert len(cmds) == 1, f"expected exactly one logical command running `cdk deploy`, got {len(cmds)}"
    return cmds[0]


def test_env_file_and_federate_creds_share_the_cdk_shell(cdk_cmd: str) -> None:
    first = cdk_cmd.lstrip().splitlines()[0].strip()
    assert first.startswith("set -a; [ -f config/staging.env ] && . config/staging.env; set +a;"), (
        f"stage env file is not sourced at the start of the cdk deploy command: {first[:120]!r}")
    assert ". scripts/load-federate-creds.sh" in cdk_cmd, "Federate creds are not loaded in the cdk deploy command"
    assert ". .venv/bin/activate" in cdk_cmd


def test_federate_creds_load_before_cdk(cdk_cmd: str) -> None:
    assert cdk_cmd.index(". scripts/load-federate-creds.sh") < cdk_cmd.index("cdk deploy")
    assert cdk_cmd.index("config/staging.env") < cdk_cmd.index(". scripts/load-federate-creds.sh")


def test_deploys_only_telemetry_integration_exclusively(cdk_cmd: str) -> None:
    line = [ln for ln in cdk_cmd.splitlines() if re.search(r"\bcdk deploy\b", ln)][0]
    stacks = line.split("cdk deploy", 1)[1].split("--", 1)[0].split()
    assert stacks == ["cms-staging-telemetry-integration"], stacks
    assert " --exclusively " in f" {line} "
    assert "-c geofencesWritePolicy=" in line, "GUARD_CTX_FLAGS is missing from the cdk deploy line"
    assert "DEPLOY_TELEMETRY_INTEGRATION=true" in cdk_cmd
