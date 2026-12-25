# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""`make data-processing` and `make deploy-eval-user` load the stage env and Federate creds in the cdk shell.

Both synthesize the whole app, and the ui stack's provisioning guards refuse synthesis without the Federate creds
(found at the p464 M1 staging deploy, 2026-12-22). `make -n` only (nothing runs). Mutation: drop either line from a
recipe; its case fails.

Run (from ``deployment/``)::

    .venv/bin/python -m pytest scripts/tests/test_makefile_stage_env_preamble.py -q -p no:cacheprovider
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

_DEPLOYMENT = Path(__file__).resolve().parents[2]


def _dry_run(target: str) -> str:
    out = subprocess.run(["make", "-n", "--no-print-directory", target, "DEPLOYMENT_STAGE=staging",
                          "AWS_PROFILE=default", "AWS_REGION=us-west-2"],
                         cwd=_DEPLOYMENT, capture_output=True, text=True, check=True)
    return out.stdout


def _commands(rendered: str) -> list[str]:
    out, cur = [], []
    for line in rendered.splitlines():
        if not cur and line.lstrip().startswith("#"):  # make -n echoes @# comment lines
            continue
        cur.append(line)
        if not line.rstrip().endswith("\\"):
            out.append("\n".join(cur))
            cur = []
    return out


@pytest.mark.parametrize("target", ["data-processing", "deploy-eval-user"])
def test_target_loads_stage_env_and_federate_creds_in_the_cdk_shell(target):
    cdk = [c for c in _commands(_dry_run(target)) if re.search(r"\bcdk deploy\b", c)]
    assert len(cdk) == 1
    cmd = cdk[0]
    env_at = cmd.find(". config/staging.env")
    creds_at = cmd.find(". scripts/load-federate-creds.sh")
    cdk_at = cmd.find("cdk deploy")
    assert 0 <= env_at < creds_at < cdk_at, f"{target}: env file and Federate creds must precede cdk in one shell"
