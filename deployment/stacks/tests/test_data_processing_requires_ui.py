# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""`make data-processing` refuses without the ui stack, and otherwise deploys only its own stack (readiness R23).

Runs the REAL recipe (not ``make -n``) in a temp dir: ``<tmp>/Makefile`` is a symlink to deployment/Makefile, and
``<tmp>/.venv/bin/python``, ``<tmp>/.venv/bin/activate``, ``aws``, ``cdk`` and ``python3`` are stubs on PATH. The
fake ``aws`` answers the ui ``describe-stacks`` with ``$FAKE_POOL`` (and ``$FAKE_AWS_ERR`` on stderr); the fake
``cdk`` appends its argv to ``cdk.log``. ``MAKEFILE_DIR=<tmp>/`` on the command line keeps the recipe off the
checkout (the Makefile sets it from the symlink's realpath and prepends ``$(MAKEFILE_DIR)scripts`` to PATH, which
holds the real ``cdk`` harness-lock shim; the parse-time CDK pin guard is skipped because ``<tmp>`` has no
``requirements.txt``). No AWS call is made and nothing is deployed.

MUTANTS (issue 2026-12-17-data-processing-deploys-ui-without-context, review c1 W3):
- refusal ``exit 1`` -> ``exit 0``: test_refuses_without_ui_pool fails (rc 0 / cdk called).
- drop ``|| [ "$$CMS_USER_POOL_ID" = "None" ]``: the ``None`` case fails (cdk called).
- drop ``--exclusively``: test_deploys_only_data_processing fails.
- drop ``--region $(AWS_REGION)`` from the ui lookup: the fake ``aws`` answers nothing, so the deploy test fails.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_MAKEFILE = Path(__file__).resolve().parents[2] / "Makefile"


def _run(tmp_path: Path, pool: str, aws_err: str = "") -> tuple[subprocess.CompletedProcess, str]:
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "dptest.env").write_text("")
    venv = tmp_path / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").write_text("#!/bin/sh\nexit 0\n")
    (venv / "activate").write_text("")
    (fakebin / "aws").write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *"describe-stacks --stack-name cms-dptest-ui --region us-west-2 "*) printf "%s" "$FAKE_POOL"; '
        '[ -n "$FAKE_AWS_ERR" ] && echo "$FAKE_AWS_ERR" >&2; exit 0;;\n'
        '  *get-caller-identity*) echo 111111111111;;\n'
        "esac\nexit 0\n"
    )
    (fakebin / "cdk").write_text(f'#!/bin/sh\necho "$*" >> "{tmp_path}/cdk.log"\nexit 0\n')
    (fakebin / "python3").write_text("#!/bin/sh\nexit 0\n")
    for f in ("aws", "cdk", "python3"):
        (fakebin / f).chmod(0o755)
    (venv / "python").chmod(0o755)
    (tmp_path / "Makefile").symlink_to(_MAKEFILE)
    env = {
        "PATH": f"{fakebin}:/usr/bin:/bin", "HOME": str(tmp_path), "DEPLOY_ALLOW_NOT_MAIN": "1",
        "FAKE_POOL": pool, "FAKE_AWS_ERR": aws_err,
    }
    res = subprocess.run(
        [shutil.which("make"), "-C", str(tmp_path), "data-processing",
         "DEPLOYMENT_STAGE=dptest", "AWS_REGION=us-west-2", "AWS_PROFILE=x",
         f"MAKEFILE_DIR={tmp_path}/"],  # else realpath(Makefile) puts the checkout's scripts/cdk shim first on PATH
        capture_output=True, text=True, env=env, timeout=120,
    )
    log = tmp_path / "cdk.log"
    return res, (log.read_text() if log.exists() else "")


@pytest.mark.parametrize("pool", ["", "None"])
def test_refuses_without_ui_pool(tmp_path, pool):
    res, cdk_log = _run(tmp_path, pool, aws_err="An error occurred (ValidationError): Stack does not exist")
    assert res.returncode != 0, res.stdout[-1500:]
    assert "run 'make phase1' first" in res.stdout
    assert "aws: An error occurred (ValidationError)" in res.stdout
    assert cdk_log == "", cdk_log


def test_deploys_only_data_processing(tmp_path):
    res, cdk_log = _run(tmp_path, "us-west-2_abc")
    deploys = [ln for ln in cdk_log.splitlines() if ln.startswith("deploy ")]
    assert len(deploys) == 1, cdk_log + res.stdout[-1500:]
    words = deploys[0].split()
    assert words[1] == "cms-dptest-data-processing"
    assert words[2] == "--exclusively", deploys[0]
    assert "cms-dptest-ui" not in words and "make phase1" not in res.stdout
