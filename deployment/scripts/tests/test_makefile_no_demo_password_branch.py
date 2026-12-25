# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The UI build targets no longer branch on CMS_DEMO_DEFAULT_PASSWORD (prompt 357).

The frontend stopped reading VITE_SHOW_DEMO_BUTTONS when the persona buttons were removed
(SimpleAuthProvider.test.tsx: "does not render persona buttons even when showDemoButtons is true"), and ui_stack
stopped reading the variable in spec 2026-08-04-cms-demo-credential-out-of-template. The Makefile still printed
"Demo login buttons enabled" and told operators to set the variable for a sign-in password it no longer supplies.

Rendered with `make -n` (nothing runs): build-ui and ui-quick-deploy must carry the gate variables into ONE
`yarn build` with no demo branch, and bootstrap-demo must point at the Secrets Manager secret.
"""
from __future__ import annotations

import os
import subprocess

import pytest

_DEPLOYMENT_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "../.."))


def _dry_run(target: str) -> str:
    env = {k: v for k, v in os.environ.items()
           if k not in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE")}
    env["CMS_DEMO_DEFAULT_PASSWORD"] = "set-but-unused"
    r = subprocess.run(["make", "-n", "--no-print-directory", "-C", _DEPLOYMENT_DIR, target, "DEPLOYMENT_STAGE=staging",
                        "AWS_REGION=us-west-2", "AWS_PROFILE=x"], capture_output=True, text=True, env=env, timeout=180)
    assert r.returncode == 0, r.stderr[-800:]
    return r.stdout


@pytest.mark.parametrize("target", ["build-ui", "ui-quick-deploy"])
def test_ui_build_has_one_yarn_build_and_no_demo_branch(target: str) -> None:
    out = _dry_run(target)
    for gone in ("CMS_DEMO_DEFAULT_PASSWORD", "VITE_SHOW_DEMO_BUTTONS", "Demo login buttons"):
        assert gone not in out, f"{target} still mentions {gone}"
    runs = [i for i, ln in enumerate(out.splitlines()) if ln.strip().rstrip("; \\") == "yarn build"]
    assert len(runs) == 1, f"{target} should run exactly one yarn build, found {len(runs)}"
    before = "\n".join(out.splitlines()[max(0, runs[0] - 3):runs[0]])
    assert 'CMS_GATE_BINDLE_ID="$CMS_GATE_BINDLE_ID"' in before and 'CMS_GATE_SECRET_ARN="$CMS_GATE_SECRET_ARN"' in before


def test_bootstrap_demo_hint_names_the_secret() -> None:
    out = _dry_run("bootstrap-demo")
    assert "CMS_DEMO_DEFAULT_PASSWORD" not in out
    assert "cms-staging-demo-user-password" in out


def test_makefile_source_has_no_demo_password_reference() -> None:
    with open(os.path.join(_DEPLOYMENT_DIR, "Makefile")) as fh:
        src = fh.read()
    assert "CMS_DEMO_DEFAULT_PASSWORD" not in src
    assert "VITE_SHOW_DEMO_BUTTONS" not in src
