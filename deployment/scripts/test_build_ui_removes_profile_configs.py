# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Guard: `make build-ui` (and so `make phase1`) removes per-developer runtime configs.

Issue: issues/2026-11-08-phase1-ships-per-developer-runtime-configs/

Vite copies the gitignored `public/runtimeConfig.<name>.json` files into `build/`, and
phase1's BucketDeployment uploaded them to the public site. `ui_stack.py` excludes them
from the asset (FRONTEND_ASSET_EXCLUDE, tested in
stacks/tests/test_ui_stack_frontend_asset_excludes.py); build-ui also deletes them so
build/, the credential guard's input and every upload path agree, as ui-quick-deploy
already does.

The test takes the `find ... -delete` command on the build dir that `make -n build-ui`
prints and RUNS it in a sandbox whose layout matches deployment/ (cwd) and
../modules/cms_ui/source/frontend/build/, then checks which files survive. It also
checks the command runs after build-ui's last `yarn build` (Vite would copy the files
back otherwise) and that phase1 runs it before `cdk deploy`.

Mutations checked when this was written (battery in the issue's summary.md): deleting
the recipe line fails both tests; widening it to `-name 'runtimeConfig*.json'` (which
also deletes runtimeConfig.json) fails the sandbox test; moving it in front of the
build fails the ordering check.

Run with:
  cd deployment && .venv/bin/python -m pytest scripts/test_build_ui_removes_profile_configs.py -v
"""
from __future__ import annotations

import os
import re
import subprocess

_HERE = os.path.dirname(os.path.abspath(__file__))
_DEPLOYMENT = os.path.abspath(os.path.join(_HERE, os.pardir))
_BUILD_REL = "../modules/cms_ui/source/frontend/build/"


def _make_n(target: str) -> str:
    proc = subprocess.run(
        ["make", "-n", target, "DEPLOYMENT_STAGE=staging", "AWS_PROFILE=default"],
        cwd=_DEPLOYMENT, capture_output=True, text=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    # One logical command per line: join backslash continuations.
    return re.sub(r"\\\n\s*", " ", proc.stdout)


def _cleanup_commands(joined: str) -> list[str]:
    """`find <build dir> ... -delete` commands; the sandbox judges what they delete."""
    return [
        line.strip() for line in joined.splitlines()
        if line.strip().startswith(f"find {_BUILD_REL}") and "-delete" in line
    ]


def test_build_ui_command_deletes_only_per_developer_configs(tmp_path):
    joined = _make_n("build-ui")
    commands = _cleanup_commands(joined)
    assert len(commands) == 1, f"expected one cleanup command in build-ui, got {commands}"
    command = commands[0]
    assert joined.index(command) > joined.rindex("yarn build"), (
        "the cleanup must run after the build: Vite copies public/ into build/ again"
    )

    cwd = tmp_path / "deployment"
    build = tmp_path / "modules/cms_ui/source/frontend/build"
    (build / "assets").mkdir(parents=True)
    cwd.mkdir()
    keep = ["index.html", "runtimeConfig.json", "favicon.png", "assets/index-abc123.js"]
    drop = ["runtimeConfig.default.json", "runtimeConfig.someone-CMS.json"]
    for name in keep + drop:
        (build / name).write_text("x")

    proc = subprocess.run(["sh", "-c", command], cwd=cwd, capture_output=True, text=True)

    assert proc.returncode == 0, proc.stderr
    left = sorted(p.relative_to(build).as_posix() for p in build.rglob("*") if p.is_file())
    assert left == sorted(keep)


def test_phase1_runs_the_cleanup_before_cdk_deploy():
    joined = _make_n("phase1")
    cleanup = _cleanup_commands(joined)
    assert len(cleanup) == 1, f"expected build-ui's cleanup once in phase1, got {cleanup}"
    deploy_at = [m.start() for m in re.finditer(r"^.*\bcdk deploy cms-", joined, re.M)]
    assert deploy_at, "phase1 prints no cdk deploy"
    assert joined.index(cleanup[0]) < deploy_at[0]
