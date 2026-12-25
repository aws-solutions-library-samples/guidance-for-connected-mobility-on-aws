# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fixture tests for tools/check_pointer.py.

Each test builds a throwaway shared repo and superproject under tmp_path and runs the
script as CI would. Git config is isolated to these tests through the env passed to
every git call: no global or system config, fixed author, file protocol allowed.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "check_pointer.py"


@pytest.fixture
def env(tmp_path):
    e = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    e.update(
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.com",
        GIT_CONFIG_COUNT="1",
        GIT_CONFIG_KEY_0="protocol.file.allow",
        GIT_CONFIG_VALUE_0="always",
        HOME=str(tmp_path),
    )
    return e


class Repos:
    def __init__(self, tmp_path: Path, env: dict):
        self.tmp = tmp_path
        self.env = env
        self.shared = tmp_path / "shared-src"
        self.sup = tmp_path / "super"
        self.n = 0

    def git(self, cwd, *args) -> str:
        res = subprocess.run(
            ["git", "-C", str(cwd), *args], env=self.env, capture_output=True, text=True
        )
        assert res.returncode == 0, f"git {args} failed: {res.stderr}"
        return res.stdout.strip()

    def commit(self, repo, tag=None) -> str:
        self.n += 1
        (Path(repo) / f"f{self.n}.txt").write_text(f"{self.n}\n")
        self.git(repo, "add", f"f{self.n}.txt")
        self.git(repo, "commit", "-q", "-m", f"c{self.n}")
        if tag:
            self.git(repo, "tag", tag)
        return self.git(repo, "rev-parse", "HEAD")

    def init_shared(self):
        self.shared.mkdir()
        self.git(self.shared, "init", "-q", "-b", "main")

    def init_super(self):
        self.sup.mkdir()
        self.git(self.sup, "init", "-q", "-b", "main")
        (self.sup / "README.md").write_text("super\n")
        self.git(self.sup, "add", "README.md")
        self.git(self.sup, "commit", "-q", "-m", "init")
        self.git(self.sup, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(self.shared), "shared")
        self.git(self.sup, "commit", "-q", "-m", "add shared")

    @property
    def sub(self) -> Path:
        return self.sup / "shared"

    def fetch(self):
        self.git(self.sub, "fetch", "-q", "--tags", "origin")

    def run(self, sup=None):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--superproject", str(sup or self.sup), "--path", "shared"],
            env=self.env, capture_output=True, text=True,
        )


@pytest.fixture
def repos(tmp_path, env):
    return Repos(tmp_path, env)


def test_ok_prints_one_line(repos):
    repos.init_shared()
    sha = repos.commit(repos.shared, tag="v0.1.0")
    repos.init_super()
    res = repos.run()
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip().splitlines() == [f"shared pointer ok: {sha} (v0.1.0)"]


def test_no_gitlink_exits_2(repos):
    repos.sup.mkdir()
    repos.git(repos.sup, "init", "-q", "-b", "main")
    (repos.sup / "shared").mkdir()
    (repos.sup / "shared" / "x.txt").write_text("plain dir\n")
    repos.git(repos.sup, "add", "shared/x.txt")
    repos.git(repos.sup, "commit", "-q", "-m", "plain")
    res = repos.run()
    assert res.returncode == 2
    assert "not a submodule" in res.stderr


def test_uninitialised_exits_1_with_make_init(repos):
    repos.init_shared()
    repos.commit(repos.shared, tag="v0.1.0")
    repos.init_super()
    clone = repos.tmp / "clone"
    repos.git(repos.tmp, "clone", "-q", str(repos.sup), str(clone))  # no --recursive
    assert (clone / "shared").is_dir() and not any((clone / "shared").iterdir())
    res = repos.run(sup=clone)
    assert res.returncode == 1
    assert "make init" in res.stderr


def test_head_differs_from_gitlink_exits_1(repos):
    repos.init_shared()
    first = repos.commit(repos.shared, tag="v0.1.0")
    repos.commit(repos.shared)
    repos.init_super()  # pins the second commit
    repos.git(repos.sub, "switch", "-q", "--detach", first)  # working tree now differs from the pin
    res = repos.run()
    assert res.returncode == 1
    assert "git submodule update --init shared" in res.stderr


def test_pin_not_on_main_exits_1(repos):
    repos.init_shared()
    repos.commit(repos.shared)
    repos.init_super()
    repos.git(repos.sub, "switch", "-q", "-c", "feature")
    repos.commit(repos.sub)  # local only, never on shared main
    repos.git(repos.sup, "add", "shared")
    repos.git(repos.sup, "commit", "-q", "-m", "pin feature commit")
    res = repos.run()
    assert res.returncode == 1
    assert "pointer is not a commit on shared main" in res.stderr


def test_stale_by_two_minors_exits_1(repos):
    repos.init_shared()
    repos.commit(repos.shared, tag="v0.1.0")
    repos.init_super()
    repos.commit(repos.shared, tag="v0.2.0")
    repos.commit(repos.shared, tag="v0.3.0")
    repos.fetch()
    res = repos.run()
    assert res.returncode == 1
    assert "stale pointer" in res.stderr


def test_one_minor_behind_ok(repos):
    repos.init_shared()
    repos.commit(repos.shared, tag="v0.1.0")
    repos.init_super()
    repos.commit(repos.shared, tag="v0.2.0")
    repos.fetch()
    res = repos.run()
    assert res.returncode == 0, res.stderr
    assert "(v0.1.0)" in res.stdout


def test_major_differs_exits_1(repos):
    repos.init_shared()
    repos.commit(repos.shared, tag="v0.9.0")
    repos.init_super()
    repos.commit(repos.shared, tag="v1.0.0")
    repos.fetch()
    res = repos.run()
    assert res.returncode == 1
    assert "stale pointer" in res.stderr


def test_no_tags_anywhere_ok_with_notice(repos):
    repos.init_shared()
    sha = repos.commit(repos.shared)
    repos.init_super()
    res = repos.run()
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == f"shared pointer ok: {sha} (no tag)"
    assert "notice" in res.stderr


def test_untagged_pin_counts_as_v0_0_0(repos):
    repos.init_shared()
    repos.commit(repos.shared)
    repos.init_super()
    repos.commit(repos.shared, tag="v0.2.0")
    repos.fetch()
    res = repos.run()
    assert res.returncode == 1
    assert "v0.0.0" in res.stderr
