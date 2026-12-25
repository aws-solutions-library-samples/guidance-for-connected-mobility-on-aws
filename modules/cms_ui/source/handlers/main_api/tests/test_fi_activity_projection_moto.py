"""Runs tests/fi_activity_projection_moto_cases.py on moto in a child pytest process.

Other main_api test files put a MagicMock in sys.modules['boto3'] which moto can't
use, so the cases run in a child that gets dummy credentials and none of this
process's AWS settings.
"""
from __future__ import annotations

import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
HANDLER_DIR = os.path.dirname(HERE)
CASES = os.path.join(HERE, "fi_activity_projection_moto_cases.py")

# Minimum number of tests the child must collect; a lower count means the file is broken.
MIN_CASES = 7


def test_activity_projection_moto_cases_pass_in_child_process():
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update({
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": "us-east-1",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", CASES],
        cwd=HANDLER_DIR, env=env, capture_output=True, text=True, timeout=300,
    )
    out = proc.stdout + proc.stderr
    # Check that at least MIN_CASES were collected (guards against silent empty run)
    import re
    passed_n = sum(int(m) for m in re.findall(r"(\d+) passed", out))
    failed_n = sum(int(m) for m in re.findall(r"(\d+) failed", out))
    collected_n = passed_n + failed_n
    assert collected_n >= MIN_CASES, (
        f"Child collected only {collected_n} cases (expected ≥{MIN_CASES}).\n{out}"
    )
    assert proc.returncode == 0, f"Moto cases FAILED:\n{out}"
