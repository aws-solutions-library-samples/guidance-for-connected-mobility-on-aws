# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``scripts/lib/verify-publish-safety.sh`` flattens ``shared/`` before the scan (spec 2026-12-17-platform-core-modules
D3, toolkit 0.6.0). Runs the real script in a scratch repo with a one-file submodule."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / ".publish-secrets-scan.yml"
COPIED = ["scripts/lib/verify-publish-safety.sh", "scripts/lib/secret-scan.py", "scripts/lib/flatten-submodules.py",
          ".publish-secrets-scan.yml", ".publish-exclude"]
ACCESS_KEY = "AKIA" + "ZQGATETESTCANARY"

pytestmark = pytest.mark.skipif(not CONFIG.is_file(), reason="publish config is not shipped to the mirror")
ENV = {**{k: v for k, v in os.environ.items() if k not in ("CI", "GITLAB_CI", "REF")},
       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
       "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def _git(cwd, *args):
    return subprocess.run(["git", "-c", "protocol.file.allow=always", *args], cwd=cwd, env=ENV, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def scratch(tmp_path):
    repo = tmp_path / "repo"
    for rel in COPIED:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, repo / rel)
    (repo / "src").mkdir()
    (repo / "src" / "ok.py").write_text('GREETING = "hello"\n')
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    return repo


def _with_submodule(repo, text):
    sub = repo.parent / "shared-src"
    sub.mkdir()
    (sub / "lib.py").write_text(text)
    _git(repo.parent, "init", "-q", "-b", "main", str(sub))
    _git(sub, "add", "-A")
    _git(sub, "commit", "-qm", "s")
    _git(repo, "submodule", "add", "-q", str(sub), "shared")
    _git(repo, "commit", "-qm", "sub")
    return _git(sub, "rev-parse", "HEAD")


def _gate(repo, *args):
    return subprocess.run(["bash", str(repo / "scripts/lib/verify-publish-safety.sh"), *args], cwd=repo, env=ENV,
                          capture_output=True, text=True, timeout=120)


def test_submodule_content_is_flattened_and_scanned(scratch):
    _with_submodule(scratch, f'KEY_ID = "{ACCESS_KEY}"\n')
    r = _gate(scratch)
    out = r.stdout + r.stderr
    assert r.returncode == 1, out
    assert "Submodules: 1 flattened" in out and "shared/lib.py" in out and "scanner found findings" in out, out


@pytest.mark.parametrize("args", [(), ("--working-tree",)], ids=["committed", "working-tree"])
def test_clean_submodule_is_flattened_before_a_clean_scan(scratch, args):
    sha = _with_submodule(scratch, 'GREETING = "hi"\n')
    r = _gate(scratch, *args)
    out = r.stdout + r.stderr
    assert f"Submodules: 1 flattened (shared@{sha[:12]})" in out, out
    assert "scanner clean on the publishable tree" in out, out  # later steps need the full repo; not checked here


def test_publish_exclude_that_drops_the_submodule_fails(scratch):
    _with_submodule(scratch, 'GREETING = "hi"\n')
    (scratch / ".publish-exclude").write_text((scratch / ".publish-exclude").read_text() + "\nshared/\n")
    _git(scratch, "commit", "-qam", "drop shared")
    r = _gate(scratch)
    out = r.stdout + r.stderr
    assert r.returncode == 1, out
    assert "submodule verify failed after .publish-exclude" in out, out


def test_uninitialised_submodule_fails(scratch):
    _with_submodule(scratch, 'GREETING = "hi"\n')
    _git(scratch, "submodule", "deinit", "-q", "-f", "shared")
    r = _gate(scratch)
    out = r.stdout + r.stderr
    assert r.returncode == 1 and "submodule flatten failed" in out, out
