# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Subprocess proof that each re-VIN CLI is read-only from process start in a dry run.

Each case runs the real CLI in a child process with dummy credentials, no config files and
every AWS endpoint pointed at a closed local port. A driver makes the FIRST boto3 session
the process builds also issue a DynamoDB ``PutItem`` through a separate botocore session,
standing in for any code path that forgets to check ``--apply``.

* With the guard installed at process start, that write raises ``ReadOnlyViolation`` before
  a request is built, so the closed port is never contacted for it.
* The positive control makes the same write with no CLI and gets ``EndpointConnectionError``:
  the two outcomes are distinguishable, so a CLI that installed the guard late, on one
  session only, or not at all fails this test.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap

import pytest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PY = sys.executable

DRIVER = textwrap.dedent(
    """
    import os, runpy, sys
    SCRIPTS = os.environ["REVIN_SCRIPTS"]
    sys.path.insert(0, SCRIPTS)
    import boto3, botocore.session

    def write():
        c = botocore.session.get_session().create_client("dynamodb", region_name="us-west-2")
        c.put_item(TableName="cms-staging-storage-vehicles", Item={"vehicleId": {"S": "guard-probe"}})

    mode, script, args = sys.argv[1], sys.argv[2], sys.argv[3:]
    if mode == "control":
        write()
        raise SystemExit("control write did not fail")
    original = boto3.Session.__init__
    state = {"done": False}

    def init(self, *a, **k):
        original(self, *a, **k)
        if not state["done"]:
            state["done"] = True
            write()

    boto3.Session.__init__ = init
    sys.argv = [script, *args]
    runpy.run_path(os.path.join(SCRIPTS, script), run_name="__main__")
    """
)


def _run(tmp_path, mode: str, script: str, *args: str) -> subprocess.CompletedProcess:
    driver = tmp_path / "driver.py"
    driver.write_text(DRIVER)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "REVIN_SCRIPTS": SCRIPTS,
        "AWS_ACCESS_KEY_ID": "guard-test",
        "AWS_SECRET_ACCESS_KEY": "guard-test",
        "AWS_DEFAULT_REGION": "us-west-2",
        "AWS_CONFIG_FILE": os.devnull,
        "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
        "AWS_ENDPOINT_URL": "http://127.0.0.1:1",
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_MAX_ATTEMPTS": "1",
        "AWS_RETRY_MODE": "standard",
    }
    return subprocess.run([PY, str(driver), mode, script, *args], capture_output=True, text=True,
                          env=env, timeout=120, cwd=str(tmp_path))


def test_positive_control_write_reaches_the_closed_port(tmp_path):
    r = _run(tmp_path, "control", "-")
    assert r.returncode != 0
    assert "Could not connect to the endpoint URL" in r.stderr
    assert "ReadOnlyViolation" not in r.stderr


@pytest.mark.parametrize("script,args", [
    ("revin_non_mrd_meridian.py", ["--stage", "staging"]),
    ("revin_non_mrd_meridian.py", ["--stage", "staging", "--phase", "iot"]),
    ("revin_non_mrd_meridian.py", ["--stage", "staging", "--apply", "--phase", "baseline",
                                   "--account-id", "123456789012"]),
    ("revin_non_mrd_meridian.py", ["--stage", "staging", "--apply", "--phase", "verify",
                                   "--account-id", "123456789012"]),
    ("rename_tesla_fleet.py", ["--stage", "staging"]),
    ("rename_tesla_fleet.py", ["--stage", "staging", "--create-only"]),
])
def test_dry_run_cli_refuses_a_write_at_process_start(tmp_path, script, args):
    if script == "revin_non_mrd_meridian.py":
        args = [*args, "--state-dir", str(tmp_path)]
    r = _run(tmp_path, "inject", script, *args)
    assert r.returncode != 0
    assert "ReadOnlyViolation" in r.stderr and "PutItem" in r.stderr, r.stderr[-2000:]
    assert "Could not connect" not in r.stderr, "the injected write was sent"
    assert not [n for n in os.listdir(tmp_path)
                if n.startswith(("revin_phase", "revin_prebaseline", "staging_vin_remap"))]
