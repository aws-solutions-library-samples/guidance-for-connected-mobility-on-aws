# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for ``deployment/scripts/prune_untracked_public.py`` and its Makefile wiring.

Vite copies public/ into build/, so untracked public/ files would reach S3.
The script deletes only build/ copies of untracked public/ files, and fails
closed (exit 2) when git can't list the tracked set inside a checkout; outside one it warns and prunes nothing.

See issues/2026-11-08-phase1-ships-per-developer-runtime-configs/.

Test run::

    deployment/.venv/bin/python -m pytest -q \\
        deployment/scripts/tests/test_prune_untracked_public.py
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

DEPLOYMENT_DIR = Path(__file__).resolve().parents[2]
SCRIPT = DEPLOYMENT_DIR / "scripts" / "prune_untracked_public.py"
MAKEFILE = DEPLOYMENT_DIR / "Makefile"
PRUNE_CALL = "scripts/prune_untracked_public.py"

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
    )


def _write(path: Path, text: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _run(frontend: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--frontend-dir", str(frontend)],
        capture_output=True,
        text=True,
    )


def _init_repo(root: Path) -> Path:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    return root / "frontend"


def _commit(root: Path, *paths: str) -> None:
    _git(root, "add", "--", *paths)
    _git(root, "commit", "-q", "-m", "fixture")


def _build_files(frontend: Path) -> set[str]:
    build = frontend / "build"
    return {p.relative_to(build).as_posix() for p in build.rglob("*")}


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    frontend = _init_repo(tmp_path)
    _write(frontend / "public" / "tracked.txt")
    _commit(tmp_path, "frontend/public/tracked.txt")
    _write(frontend / "public" / "images" / "demo.png")
    _write(frontend / "public" / "runtimeConfig.alice.json")
    # gitignored in the real repo, so untracked: its build/ copy goes too (uploads write their own).
    _write(frontend / "public" / "runtimeConfig.json")
    for rel in ("tracked.txt", "images/demo.png", "runtimeConfig.alice.json", "runtimeConfig.json",
                "assets/index-abc.js", "index.html"):
        _write(frontend / "build" / rel)
    return frontend


def test_removes_only_untracked_public_copies(repo: Path) -> None:
    result = _run(repo)

    assert result.returncode == 0, result.stderr
    assert _build_files(repo) == {"tracked.txt", "assets", "assets/index-abc.js", "index.html"}
    assert not (repo / "build" / "images").exists()
    assert "removed build/images/demo.png (untracked in public/)" in result.stdout
    assert "removed build/runtimeConfig.alice.json (untracked in public/)" in result.stdout
    assert "removed build/runtimeConfig.json (untracked in public/)" in result.stdout
    assert "removed 3 build/ file(s)" in result.stdout
    # public/ itself is never touched.
    assert (repo / "public" / "images" / "demo.png").exists()


def test_nested_tracked_file_kept_next_to_untracked_sibling(tmp_path: Path) -> None:
    frontend = _init_repo(tmp_path)
    _write(frontend / "public" / "icons" / "logo.svg")
    _commit(tmp_path, "frontend/public/icons/logo.svg")
    _write(frontend / "public" / "icons" / "scratch.svg")
    _write(frontend / "build" / "icons" / "logo.svg")
    _write(frontend / "build" / "icons" / "scratch.svg")

    result = _run(frontend)

    assert result.returncode == 0, result.stderr
    assert _build_files(frontend) == {"icons", "icons/logo.svg"}


def test_outside_git_checkout_warns_and_deletes_nothing(tmp_path: Path) -> None:
    """A source download without .git (e.g. a release ZIP) has no untracked files: warn, exit 0."""
    frontend = tmp_path / "frontend"
    _write(frontend / "public" / "runtimeConfig.alice.json")
    _write(frontend / "build" / "runtimeConfig.alice.json")
    _write(frontend / "build" / "index.html")
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(tmp_path)}

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--frontend-dir", str(frontend)],
        capture_output=True, text=True, env=env,
    )

    assert result.returncode == 0
    assert "WARNING" in result.stdout and "not in a git checkout" in result.stdout
    assert _build_files(frontend) == {"runtimeConfig.alice.json", "index.html"}


def test_git_failure_inside_a_checkout_exits_2_and_deletes_nothing(tmp_path: Path) -> None:
    """Inside a checkout, a git that can't list the tracked set fails closed (never skips the prune)."""
    frontend = tmp_path / "frontend"
    (tmp_path / ".git").write_text("gitdir: /nonexistent/kk160/gitdir\n")  # broken linked-worktree pointer
    _write(frontend / "public" / "runtimeConfig.alice.json")
    _write(frontend / "build" / "runtimeConfig.alice.json")
    _write(frontend / "build" / "index.html")

    result = _run(frontend)

    assert result.returncode == 2
    assert "ERROR" in result.stderr
    assert _build_files(frontend) == {"runtimeConfig.alice.json", "index.html"}


# ── Makefile wiring ─────────────────────────────────────────────────────────


def _recipe(target: str) -> str:
    """Return the Makefile recipe text of ``target`` (up to the next target)."""
    text = MAKEFILE.read_text()
    m = re.search(rf"^{re.escape(target)}:.*?\n(.*?)(?=^[A-Za-z0-9_.-]+:)", text, re.S | re.M)
    assert m, f"target {target} not found"
    return m.group(1)


def _make_dry_run(target: str) -> str:
    if shutil.which("make") is None:
        pytest.skip("make not installed")
    env = {k: v for k, v in os.environ.items() if k != "AWS_PROFILE"}
    env.update(DEPLOYMENT_STAGE="staging", AWS_ACCESS_KEY_ID="x",
               AWS_SECRET_ACCESS_KEY="x", AWS_MAX_ATTEMPTS="1", AWS_DEFAULT_REGION="us-west-2")
    proc = subprocess.run(["make", "-n", target], cwd=DEPLOYMENT_DIR,
                          capture_output=True, text=True, env=env)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _code_lines(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if not ln.strip().lstrip("@").startswith("#")]


def test_build_ui_runs_prune_after_runtime_config_find() -> None:
    assert PRUNE_CALL in _make_dry_run("build-ui")
    lines = _code_lines(_recipe("build-ui"))
    find_i = next(i for i, ln in enumerate(lines) if "runtimeConfig.*.json" in ln)
    prune_i = next(i for i, ln in enumerate(lines) if PRUNE_CALL in ln)
    assert prune_i > find_i
    assert lines[prune_i].lstrip().startswith("@.venv/bin/python")


def test_quick_deploy_runs_prune_before_s3_sync_and_fails_on_error() -> None:
    lines = _code_lines(_recipe("ui-quick-deploy"))
    prune_i = [i for i, ln in enumerate(lines) if PRUNE_CALL in ln]
    sync_i = next(i for i, ln in enumerate(lines) if ln.strip().startswith("aws s3 sync"))
    assert prune_i and prune_i[0] < sync_i
    block = "\n".join(lines[prune_i[0]:sync_i])
    assert "|| {" in block and "exit 1" in block

    dry = _code_lines(_make_dry_run("ui-quick-deploy"))
    d_prune = next(i for i, ln in enumerate(dry) if PRUNE_CALL in ln)
    d_sync = next(i for i, ln in enumerate(dry) if ln.strip().startswith("aws s3 sync"))
    assert d_prune < d_sync


@pytest.mark.parametrize("link_rel", ["scratch", "images/scratch"])
def test_directory_symlink_in_public_is_refused(repo: Path, tmp_path: Path, link_rel: str) -> None:
    """Security review S2: Vite copies a linked dir's target at any depth; the walk doesn't look inside it."""
    secret = tmp_path / "secretsrc"
    _write(secret / "notes.txt")
    (repo / "public" / link_rel).symlink_to(secret)
    _write(repo / "build" / link_rel / "notes.txt")

    result = _run(repo)

    assert result.returncode == 2
    assert f"directory symlink(s) in {repo / 'public'}: {link_rel}" in result.stderr
    # Refused before deleting anything: an untracked copy the prune would otherwise remove is still there.
    assert (repo / "build" / "runtimeConfig.alice.json").exists()
    assert (repo / "build" / "images" / "demo.png").exists()
