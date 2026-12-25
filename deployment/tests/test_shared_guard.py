# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``deployment/shared_guard.py`` against throwaway git repos (spec 2026-12-17-platform-core-modules D3)."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

DEPLOYMENT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEPLOYMENT))
import shared_guard  # noqa: E402

ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def git(cwd, *args):
    return subprocess.run(["git", "-c", "protocol.file.allow=always", *args], cwd=cwd, env=ENV, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repos(tmp_path, monkeypatch):
    for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"):
        monkeypatch.setenv(k, ENV[k])
    return _build_repos(tmp_path)


def _build_repos(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    shared = tmp_path / "shared-src"
    shared.mkdir()
    git(shared, "init", "-q", "-b", "main")
    (shared / "README.md").write_text("one\n")
    git(shared, "add", "README.md")
    git(shared, "commit", "-qm", "one")
    first = git(shared, "rev-parse", "HEAD")
    (shared / "README.md").write_text("two\n")
    git(shared, "commit", "-qam", "two")
    second = git(shared, "rev-parse", "HEAD")
    sup = tmp_path / "super"
    sup.mkdir()
    git(sup, "init", "-q", "-b", "main")
    git(sup, "submodule", "add", "-q", str(shared), "shared")
    git(sup / "shared", "checkout", "-q", first)
    git(sup, "add", "shared")
    git(sup, "commit", "-qm", "pin")
    return sup, shared, first, second


def test_pinned_checkout_passes(repos):
    sup, _, first, _ = repos
    assert shared_guard.check(sup) == f"shared/ at pinned {first[:12]}"


def test_fresh_clone_without_init_fails_with_make_init(repos, tmp_path):
    sup, _, _, _ = repos
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(sup), str(clone))
    assert (clone / "shared").is_dir() and not any((clone / "shared").iterdir())
    with pytest.raises(shared_guard.SharedNotReady, match="make init"):
        shared_guard.check(clone)


def test_init_makes_a_fresh_clone_pass(repos, tmp_path):
    sup, _, first, _ = repos
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(sup), str(clone))
    git(clone, "submodule", "update", "--init", "shared")
    assert shared_guard.check(clone) == f"shared/ at pinned {first[:12]}"


def test_checkout_at_another_commit_fails(repos):
    sup, _, first, second = repos
    git(sup / "shared", "checkout", "-q", second)
    with pytest.raises(shared_guard.SharedNotReady) as caught:
        shared_guard.check(sup)
    assert second[:12] in str(caught.value) and first[:12] in str(caught.value) and "make init" in str(caught.value)


def test_staged_pointer_bump_is_what_gets_checked(repos):
    sup, _, _, second = repos
    git(sup / "shared", "checkout", "-q", second)
    git(sup, "add", "shared")
    assert shared_guard.check(sup) == f"shared/ at pinned {second[:12]}"


def test_files_but_no_git_checkout_under_a_gitlink_fails(repos):
    sup, _, _, _ = repos
    gitfile = sup / "shared" / ".git"
    gitfile.unlink() if gitfile.is_file() else shutil.rmtree(gitfile)
    with pytest.raises(shared_guard.SharedNotReady, match="not initialised"):
        shared_guard.check(sup)


def test_flattened_tree_without_a_gitlink_passes(tmp_path):
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "VERSION").write_text("1.0.0\n")
    assert "plain files" in shared_guard.check(tmp_path)


@pytest.mark.parametrize("make_dir", [True, False])
def test_missing_or_empty_shared_without_a_gitlink_fails(tmp_path, make_dir):
    if make_dir:
        (tmp_path / "shared").mkdir()
    with pytest.raises(shared_guard.SharedNotReady, match="missing or empty"):
        shared_guard.check(tmp_path)


def test_enforce_exits_1_and_names_the_fix(repos, tmp_path):
    sup, _, _, _ = repos
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(sup), str(clone))
    code = f"import sys; sys.path.insert(0, {str(DEPLOYMENT)!r}); import shared_guard, pathlib; " \
           f"shared_guard.enforce(pathlib.Path({str(clone)!r}))"
    result = subprocess.run([sys.executable, "-c", code], env=ENV, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1, result
    assert "make init" in result.stderr, result.stderr


def test_app_runs_the_guard_before_any_stack_import():
    lines = (DEPLOYMENT / "app.py").read_text().splitlines()
    enforce_at = lines.index("shared_guard.enforce()")
    first_stack_import = next(i for i, line in enumerate(lines) if line.startswith("from stacks"))
    assert enforce_at < first_stack_import
    assert enforce_at < next(i for i, line in enumerate(lines) if line.startswith("import synth_lock"))


@pytest.mark.parametrize("shape", ["empty-git-dir", "gitfile-to-superproject"])
def test_git_answering_for_the_superproject_is_not_initialised(repos, shape):
    # shared/ holds files but its .git is an empty dir or points at the superproject: `git rev-parse HEAD` there
    # answers with the superproject's commit, which must not be reported as a pointer move.
    sup, _, _, _ = repos
    gitpath = sup / "shared" / ".git"
    gitpath.unlink() if gitpath.is_file() else shutil.rmtree(gitpath)
    if shape == "empty-git-dir":
        gitpath.mkdir()
    else:
        gitpath.write_text(f"gitdir: {sup / '.git'}\n")
    with pytest.raises(shared_guard.SharedNotReady, match="not initialised") as caught:
        shared_guard.check(sup)
    assert "git add" not in str(caught.value)


def test_guard_imports_on_python_3_9_semantics():
    # Amazon Linux 2023's system python3 is 3.9: annotations like `Path | None` must not be evaluated at import.
    import ast
    tree = ast.parse((DEPLOYMENT / "shared_guard.py").read_text())
    future = any(isinstance(n, ast.ImportFrom) and n.module == "__future__" and
                 any(a.name == "annotations" for a in n.names) for n in tree.body)
    pep604 = [n for n in ast.walk(tree) if isinstance(n, (ast.arg, ast.FunctionDef, ast.AnnAssign))
              for ann in [getattr(n, "annotation", None) or getattr(n, "returns", None)]
              if ann is not None and any(isinstance(x, ast.BinOp) and isinstance(x.op, ast.BitOr)
                                         for x in ast.walk(ann))]
    assert future or not pep604, "shared_guard.py uses X | Y annotations without `from __future__ import annotations`"


def test_make_init_in_a_published_copy_runs_only_the_guard(tmp_path):
    # The public mirror has no .gitmodules (shared/ flattened to files): `make init` must not run git submodule.
    if shutil.which("make") is None:
        pytest.skip("make not installed")
    (tmp_path / "deployment").mkdir()
    shutil.copy(DEPLOYMENT / "shared_guard.py", tmp_path / "deployment" / "shared_guard.py")
    shutil.copy(DEPLOYMENT.parent / "Makefile", tmp_path / "Makefile")
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "VERSION").write_text("version: 0.1.0\n")
    result = subprocess.run(["make", "-s", "init"], cwd=tmp_path, env=ENV, capture_output=True, text=True,
                            timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "plain files" in result.stdout



def test_checkout_path_with_a_space_passes(tmp_path, monkeypatch):
    # macOS paths often hold spaces ("My Projects"); git's output must be read per line, not per word.
    for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"):
        monkeypatch.setenv(k, ENV[k])
    sup, _, first, _ = _build_repos(tmp_path / "dir with space")
    assert shared_guard.check(sup) == f"shared/ at pinned {first[:12]}"
