#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Run the public mirror's Python CI steps on a stripped publish tree.

Issue: issues/2026-12-11-mirror-lint-tech-md/. The publish dry run and verify-publish-safety.sh scan
the stripped tree but never ran the mirror's own workflow on it, so a shipped test that read a
publish-excluded file (docs/tech.md) passed internally and failed only on the mirror (v0.5.0).

What it does:
  1. Reads <stage>/.github/workflows/lint.yml (the copy that ships, so the steps are the ones the mirror
     runs).
  2. Copies <stage> to a temporary directory without its .git, and commits it as one commit, the way
     the mirror holds a release (one squashed commit). The stage directory itself is not modified.
  3. Runs every `run:` step whose command starts with `python3` or `python`, with the workflow, job and
     step `env:` and the step's `working-directory`, under `bash -e` (the Actions default shell).
     `python3`/`python` resolve to --python. PYTHONPATH and AWS credentials from the caller's
     environment are removed, since the mirror's runner has neither.
  4. Prints PASS/FAIL per step and the tail of each failing step's output.

Steps that are not Python (yamllint, shellcheck, the frontend typecheck) are listed as not run.

Limits (it approximates the mirror; it does not reproduce it):
  * Every step runs on the one --python interpreter. The mirror gives each job a fresh interpreter with
    only that job's `pip install`, so a guard script that starts importing a package its job doesn't
    install passes here and fails there.
  * All jobs share one copied tree, and a failing step doesn't stop later steps of its job.
  * The frontend typecheck job (Node) is not run.

Usage:
  python3 scripts/lib/run_mirror_ci.py <stage-dir> [--python PATH] [--list]

The --python interpreter needs pytest, PyYAML and services/simulation/requirements-test.txt.
Exit codes: 0 all Python steps passed; 1 a step failed; 2 setup error (no workflow file, no Python
steps, PyYAML missing).
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

WORKFLOW = Path(".github/workflows/lint.yml")
_DROP_ENV_PREFIXES = ("AWS_",)
_DROP_ENV = {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
_TAIL = 40
# The job's timeout-minutes, doubled: a loaded local machine or CI runner is slower than GitHub's.
_TIMEOUT_FACTOR = 2


def _load_workflow(stage: Path) -> dict:
    try:
        import yaml
    except ImportError:
        print("[mirror-ci] ERROR: PyYAML is not installed for this interpreter", file=sys.stderr)
        raise SystemExit(2)
    path = stage / WORKFLOW
    if not path.is_file():
        print(f"[mirror-ci] ERROR: {WORKFLOW} not found in {stage}", file=sys.stderr)
        raise SystemExit(2)
    return yaml.safe_load(path.read_text()) or {}


def _is_python_step(cmd: str) -> bool:
    first = next((ln.strip() for ln in cmd.splitlines() if ln.strip()), "")
    return first.split(" ", 1)[0] in ("python3", "python")


def steps(workflow: dict) -> tuple[list[dict], list[str]]:
    """(Python steps to run, labels of run: steps that are not Python)."""
    wf_env = workflow.get("env") or {}
    run, skipped = [], []
    for job_id, job in (workflow.get("jobs") or {}).items():
        job_env = job.get("env") or {}
        job_wd = ((job.get("defaults") or {}).get("run") or {}).get("working-directory")
        timeout_s = int(float(job.get("timeout-minutes") or 360) * 60)
        for i, step in enumerate(job.get("steps") or []):
            cmd = step.get("run")
            if not cmd:
                continue
            label = f"{job_id} / {step.get('name') or f'step {i + 1}'}"
            if not _is_python_step(cmd):
                skipped.append(label)
                continue
            env = {**wf_env, **job_env, **(step.get("env") or {})}
            run.append({
                "label": label,
                "run": cmd,
                "env": {str(k): str(v) for k, v in env.items()},
                "working_directory": step.get("working-directory") or job_wd or ".",
                "timeout_s": int(float(step.get("timeout-minutes") or 0) * 60) or timeout_s,
            })
    return run, skipped


def _base_env(bindir: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _DROP_ENV and not k.startswith(_DROP_ENV_PREFIXES)}
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '/usr/bin:/bin')}"
    env["AWS_CONFIG_FILE"] = os.devnull
    env["AWS_SHARED_CREDENTIALS_FILE"] = os.devnull
    env["CI"] = "true"
    env["GITHUB_ACTIONS"] = "true"
    return env


def _mirror_copy(stage: Path, dest: Path) -> None:
    shutil.copytree(stage, dest, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    git = ["git", "-c", "user.name=mirror-ci", "-c", "user.email=mirror-ci@example.com",
           "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
    for args in (["init", "-q"], ["add", "-A", "-f"], ["commit", "-q", "--no-verify", "-m", "mirror"]):
        subprocess.run(git + args, cwd=dest, check=True, capture_output=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("stage", type=Path, help="stripped publish tree (e.g. the dry run's Staging dir)")
    ap.add_argument("--python", default=sys.executable, help="interpreter the steps' python3 resolves to")
    ap.add_argument("--list", action="store_true", help="print the steps and exit")
    a = ap.parse_args(argv)

    stage = a.stage.resolve()
    todo, skipped = steps(_load_workflow(stage))
    if not todo:
        print(f"[mirror-ci] ERROR: no Python run: steps in {WORKFLOW}", file=sys.stderr)
        return 2
    for label in skipped:
        print(f"[mirror-ci] not run (not a Python step): {label}")
    if a.list:
        for s in todo:
            print(f"[mirror-ci] {s['label']}: env={s['env']} cwd={s['working_directory']} run={s['run'].strip()}")
        return 0

    failed = []
    with tempfile.TemporaryDirectory(prefix="mirror-ci-") as tmp:
        tmp = Path(tmp)
        bindir = tmp / "bin"
        bindir.mkdir()
        for name in ("python3", "python"):
            # A wrapper, not a symlink: a symlink to a venv's python loses the venv (pyvenv.cfg is
            # looked up next to the symlink), so its packages vanish.
            wrapper = bindir / name
            wrapper.write_text(f'#!/bin/sh\nexec "{Path(a.python).absolute()}" "$@"\n')
            wrapper.chmod(0o755)
        tree = tmp / "tree"
        _mirror_copy(stage, tree)
        base = _base_env(bindir)
        for s in todo:
            try:
                proc = subprocess.run(["bash", "-e", "-c", s["run"]], cwd=tree / s["working_directory"],
                                      env={**base, **s["env"]}, capture_output=True, text=True,
                                      timeout=s["timeout_s"] * _TIMEOUT_FACTOR)
            except subprocess.TimeoutExpired as exc:
                def _s(v):
                    return v.decode(errors="replace") if isinstance(v, bytes) else (v or "")
                proc = subprocess.CompletedProcess(exc.cmd, 124, _s(exc.stdout), _s(exc.stderr)
                                                   + f"\ntimed out after {s['timeout_s'] * _TIMEOUT_FACTOR}s")
            ok = proc.returncode == 0
            print(f"[mirror-ci] {'PASS' if ok else 'FAIL'} (exit {proc.returncode}): {s['label']}")
            if not ok:
                failed.append(s["label"])
                tail = (proc.stdout + proc.stderr).splitlines()[-_TAIL:]
                print("\n".join(f"    {ln}" for ln in tail))
    if failed:
        print(f"[mirror-ci] {len(failed)} of {len(todo)} Python step(s) FAILED on the stripped tree; the mirror's "
              "Lint workflow would be red. A shipped test probably reads a publish-excluded file: skip it there "
              "or exclude the test.", file=sys.stderr)
        return 1
    print(f"[mirror-ci] all {len(todo)} Python step(s) passed on the stripped tree")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
