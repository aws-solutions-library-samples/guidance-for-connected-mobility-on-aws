"""Runs tests/fi_queue_prefilter_moto_cases.py on moto in a child pytest process.

Issue 2026-10-24-fi-queue-incomplete-carshare. Other main_api test files put a MagicMock in
``sys.modules['boto3']``, which moto can't work with, so the cases run in a child that gets
dummy credentials and none of this process's AWS settings.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
HANDLER_DIR = os.path.dirname(HERE)
CASES = os.path.join(HERE, "fi_queue_prefilter_moto_cases.py")

# The cases file defines this many tests; a child run that collects fewer is broken.
MIN_CASES = 203


def test_prefilter_cases_pass_on_moto_in_a_child_process():
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update({"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                "AWS_DEFAULT_REGION": "us-west-2", "PYTHONDONTWRITEBYTECODE": "1"})
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", CASES],
        cwd=HANDLER_DIR, env=env, capture_output=True, text=True, timeout=900,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-8000:]
    summary = [line for line in proc.stdout.splitlines() if line.strip()][-1]
    passed = re.search(r"(\d+) passed", summary)
    assert passed and int(passed.group(1)) >= MIN_CASES, summary
    assert not re.search(r"skipped|error|failed|xfail|xpass", summary), summary
