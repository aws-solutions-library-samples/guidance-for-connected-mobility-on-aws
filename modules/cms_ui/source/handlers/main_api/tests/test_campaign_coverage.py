# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The shared campaign-coverage cases, run in a child pytest process.

Spec: ``.kiro/specs/2026-10-22-vehicle-data-consistency/`` § D5, task 2.4.

The cases live in ``campaign_coverage_moto_cases.py`` and use moto with the real
boto3. Other main_api test files put a MagicMock in ``sys.modules['boto3']``, so the
cases can't share this process with them: importing the real boto3 here first made
those files bind real clients, and the certificate tests then called AWS. The child
gets no AWS credentials, profile or endpoint from this process.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
HANDLER_DIR = os.path.dirname(HERE)
CASES = os.path.join(HERE, "campaign_coverage_moto_cases.py")

# The cases file defines this many tests; a child run that collects fewer is broken.
MIN_CASES = 10


def test_campaign_coverage_cases_in_a_child_process():
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update({"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                "AWS_DEFAULT_REGION": "us-west-2", "PYTHONDONTWRITEBYTECODE": "1"})
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", CASES],
        cwd=HANDLER_DIR, env=env, capture_output=True, text=True, timeout=600,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-8000:]
    summary = [line for line in proc.stdout.splitlines() if line.strip()][-1]
    passed = re.search(r"(\d+) passed", summary)
    assert passed and int(passed.group(1)) >= MIN_CASES, summary
    # Task 2.4 landed the module, so every case must pass: no xfail left.
    assert not re.search(r"\bskipped|\berrors?\b|\bfailed|\bxfailed|\bxpassed", summary), summary
