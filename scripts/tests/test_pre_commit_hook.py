"""`.githooks/pre-commit` on a public clone vs a maintainer clone (prompt 375).

A public clone (the GitHub mirror or a fork of it) never has `.publish-secrets-scan.yml`: it is publish-excluded.
There the hook skips git-defender (unless present) and the staged publish scan, with a message, instead of refusing
every commit. A maintainer clone tracks the file, and both steps stay enforced and fail closed, including when the
file is deleted from the working tree only.

Each test builds a throwaway repository with a copy of the hook, a fake git-defender (pointed at through
`CMS_GIT_DEFENDER_HOOK`) and a fake staged-scan script, then runs a real `git commit`.

Run: python3 -m pytest scripts/tests/test_pre_commit_hook.py -v
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / ".githooks" / "pre-commit"
CONFIG = ".publish-secrets-scan.yml"


def _exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + body + "\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _git(repo: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)


@pytest.fixture
def make_repo(tmp_path):
    def _make(*, config: str, defender: str | None, scan_rc: int = 0):
        """config: 'none' | 'tracked' | 'staged'; defender: None (missing) or a fake's exit code as text."""
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "test")
        _git(repo, "config", "commit.gpgsign", "false")
        hooks = repo / ".githooks"
        hooks.mkdir()
        shutil.copy2(HOOK, hooks / "pre-commit")
        marker = tmp_path / "scan-ran"
        _exe(repo / "scripts" / "lib" / "scan-staged-publish.sh", f'touch "{marker}"\nexit {scan_rc}')
        _git(repo, "add", "scripts")
        if config in ("tracked", "staged"):
            (repo / CONFIG).write_text("forbidden_strings: []\n")
            _git(repo, "add", CONFIG)
        env = dict(os.environ)
        env.pop("GIT_DIR", None)
        env.pop("GIT_INDEX_FILE", None)
        gd_marker = tmp_path / "defender-ran"
        if defender is None:
            env["CMS_GIT_DEFENDER_HOOK"] = str(tmp_path / "no-such-defender")
        else:
            env["CMS_GIT_DEFENDER_HOOK"] = str(_exe(tmp_path / "defender", f'touch "{gd_marker}"\nexit {defender}'))
        if config == "tracked":
            # Commit the base without hooks, so later commits exercise HEAD/index lookups.
            assert _git(repo, "commit", "-q", "-m", "base", env=env).returncode == 0
        _git(repo, "config", "core.hooksPath", ".githooks")
        (repo / "change.txt").write_text("hello\n")
        _git(repo, "add", "change.txt")
        return repo, env, marker, gd_marker
    return _make


def _commit(repo: Path, env: dict) -> subprocess.CompletedProcess:
    return _git(repo, "commit", "-q", "-m", "change", env=env)


# ── Public clone: no scanner config anywhere ─────────────────────────────────


def test_public_clone_without_git_defender_commits_with_a_message(make_repo):
    repo, env, scan_ran, _ = make_repo(config="none", defender=None)
    p = _commit(repo, env)
    assert p.returncode == 0, p.stderr
    assert "public clone" in p.stderr and "skipped" in p.stderr
    assert "run your own secret" in p.stderr
    assert not scan_ran.exists(), "the staged publish scan must not run without its config"


def test_public_clone_still_runs_a_present_git_defender(make_repo):
    repo, env, _, gd_ran = make_repo(config="none", defender="3")
    p = _commit(repo, env)
    assert p.returncode != 0, p.stderr
    assert gd_ran.exists()
    assert "git-defender rejected this commit" in p.stderr


def test_public_clone_with_a_passing_git_defender_commits_and_says_it_ran(make_repo):
    repo, env, scan_ran, gd_ran = make_repo(config="none", defender="0")
    p = _commit(repo, env)
    assert p.returncode == 0, p.stderr
    assert gd_ran.exists() and not scan_ran.exists()
    assert "public clone" in p.stderr and "(git-defender ran)" in p.stderr


# ── Maintainer clone: config tracked → both steps enforced ───────────────────


def test_maintainer_clone_without_git_defender_fails_closed(make_repo):
    repo, env, scan_ran, _ = make_repo(config="tracked", defender=None)
    p = _commit(repo, env)
    assert p.returncode != 0
    assert "git-defender hook not found" in p.stderr
    assert "public clone" not in p.stderr
    assert _git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "1", "the refused commit must not land"


def test_deleting_the_config_from_the_working_tree_does_not_skip_the_checks(make_repo):
    repo, env, _, _ = make_repo(config="tracked", defender=None)
    (repo / CONFIG).unlink()
    p = _commit(repo, env)
    assert p.returncode != 0
    assert "git-defender hook not found" in p.stderr


def test_deleting_and_unstaging_the_config_still_checks_against_head(make_repo):
    repo, env, _, _ = make_repo(config="tracked", defender=None)
    _git(repo, "rm", "-q", CONFIG)
    p = _commit(repo, env)
    assert p.returncode != 0
    assert "git-defender hook not found" in p.stderr


def test_config_only_staged_counts_as_a_maintainer_clone(make_repo):
    """First commit of a new clone: the config is in the index but not yet in HEAD."""
    repo, env, _, _ = make_repo(config="staged", defender=None)
    p = _commit(repo, env)
    assert p.returncode != 0
    assert "git-defender hook not found" in p.stderr


def test_config_staged_but_deleted_from_disk_still_counts(make_repo):
    """In the index only (not in HEAD, not on disk): still a maintainer clone."""
    repo, env, _, _ = make_repo(config="staged", defender=None)
    (repo / CONFIG).unlink()
    p = _commit(repo, env)
    assert p.returncode != 0
    assert "git-defender hook not found" in p.stderr


def test_maintainer_clone_runs_the_staged_scan_and_honours_its_refusal(make_repo):
    repo, env, scan_ran, gd_ran = make_repo(config="tracked", defender="0", scan_rc=1)
    p = _commit(repo, env)
    assert p.returncode != 0
    assert gd_ran.exists() and scan_ran.exists()


def test_maintainer_clone_passes_when_both_steps_pass(make_repo):
    repo, env, scan_ran, gd_ran = make_repo(config="tracked", defender="0", scan_rc=0)
    p = _commit(repo, env)
    assert p.returncode == 0, p.stderr
    assert gd_ran.exists() and scan_ran.exists()
    assert "public clone" not in p.stderr


def test_maintainer_clone_with_a_missing_scan_script_fails_closed(make_repo):
    repo, env, _, _ = make_repo(config="tracked", defender="0")
    (repo / "scripts" / "lib" / "scan-staged-publish.sh").unlink()
    p = _commit(repo, env)
    assert p.returncode != 0
    assert "missing" in p.stderr


def test_an_overridden_git_defender_path_is_announced(make_repo):
    repo, env, _, _ = make_repo(config="tracked", defender="0")
    p = _commit(repo, env)
    assert "overridden by CMS_GIT_DEFENDER_HOOK" in p.stderr


# ── The real repository (security review c1 S2) ──────────────────────────────


def _assigned(path: Path, name: str) -> str:
    import re
    m = re.search(rf'^{name}="([^"]+)"$', path.read_text(), flags=re.M)
    assert m, f"{name}= not found in {path}"
    return m.group(1)


def test_hook_and_staged_scan_name_the_same_config_file():
    """A rename in one but not the other would send every maintainer clone down the public-clone path."""
    root = HOOK.parents[1]
    assert _assigned(HOOK, "SCAN_CONFIG") == _assigned(root / "scripts" / "lib" / "scan-staged-publish.sh", "CONFIG")


def test_maintainer_repository_tracks_the_config_the_hook_looks_for():
    root = HOOK.parents[1]
    if not (root / ".publish-exclude").exists():
        pytest.skip("public clone: the scanner config is not published")
    name = _assigned(HOOK, "SCAN_CONFIG")
    p = subprocess.run(["git", "-C", str(root), "cat-file", "-e", f"HEAD:{name}"], capture_output=True)
    assert p.returncode == 0, f"{name} is not tracked in HEAD, so the hook would treat this clone as public"
