# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""POST /api/v1/vehicles/{vehicleId}/certificate and vehicle_cert_provision.

Spec: .kiro/specs/2026-10-09-provision-vehicle-certificate/spec.md.

The behaviour cases live in ``provision_cert_moto_cases.py`` and run on moto with the real
boto3, so this file runs them in a child pytest process: other main_api test files put a
MagicMock in ``sys.modules['boto3']``, which moto can't work with. The child gets no AWS
credentials or profile from this process.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
HANDLER_DIR = os.path.dirname(HERE)
CASES = os.path.join(HERE, "provision_cert_moto_cases.py")
sys.path.insert(0, HANDLER_DIR)

# The cases file defines this many tests; a child run that collects fewer is broken.
MIN_CASES = 91


def test_provisioning_cases_pass_on_moto_in_a_child_process():
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update({"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                "PYTHONDONTWRITEBYTECODE": "1"})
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


def _import_index():
    sys.modules.setdefault("boto3", mock.MagicMock())
    sys.modules.setdefault("cache_client", mock.MagicMock())
    sys.modules.setdefault("event_catalog_helper", mock.MagicMock())
    os.environ.setdefault("AWS_REGION", "us-east-1")
    import index  # noqa: PLC0415
    return index


def test_onboard_data_sources_match_the_handlers_classification():
    import vehicle_cert_provision as vcp  # noqa: PLC0415
    index = _import_index()
    onboard = {ds for ds in index._VALID_DATA_SOURCES if not index._is_cloud_telemetry(ds)}
    assert vcp.ONBOARD_DATA_SOURCES == onboard
    assert all(index._classify_vehicle({"dataSource": ds}) == "onboard" for ds in onboard)


def test_claim_lease_outlasts_any_lambda_invocation():
    import vehicle_cert_provision as vcp  # noqa: PLC0415
    assert vcp.CLAIM_LEASE_SECONDS >= 900  # Lambda's hard maximum run time


def test_main_api_timeout_is_inside_the_attempt_deadline():
    """Security review S7: the route's writer takes no checkpoints because main_api's
    timeout is far inside the claim lease; pin that against the stack's setting."""
    import vehicle_cert_provision as vcp  # noqa: PLC0415
    repo = HANDLER_DIR
    for _ in range(8):
        repo = os.path.dirname(repo)
        if os.path.isfile(os.path.join(repo, "deployment", "stacks", "ui_stack.py")):
            break
    src = open(os.path.join(repo, "deployment", "stacks", "ui_stack.py"), encoding="utf-8").read()
    start = src.index("fleet_api_kwargs = {")
    block = src[start:src.index('"FleetAPIFunction"', start)]  # main_api's function kwargs
    timeouts = re.findall(r"'timeout': Duration\.seconds\((\d+)\)", block)
    assert len(timeouts) == 1, timeouts
    seconds = int(timeouts[0])
    assert seconds <= vcp.CLAIM_LEASE_SECONDS - vcp.LEASE_MARGIN_SECONDS
