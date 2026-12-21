# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The repo-root scripts/ directory is not gitignored.

.gitignore's bare `scripts` rule matches a directory of that name anywhere, and git never looks inside an excluded
directory, so the per-file `!scripts/<file>` negations that used to follow it re-included nothing: `git add
scripts/<file>` failed and every file there had to be force-added
(issues/2026-09-15-scripts-gitignore-negations-are-decorative/). `!/scripts/` right after the rule re-includes the
root directory. Checked with `git check-ignore --no-index`, which ignores the index: for a tracked file the plain
form answers nothing, which is how the decorative negations went unnoticed.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]

# Root scripts/ files another .gitignore rule still excludes on purpose (tracked by force-add). Each must match the
# named pattern, not the `scripts` rule.
_IGNORED_BY_OTHER_RULES = {
    "scripts/lib/secret-scan.py": "*secret*",
    "scripts/lib/test_secret_scan.py": "*secret*",
}


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=_REPO, capture_output=True, text=True)


pytestmark = pytest.mark.skipif(
    _git("rev-parse", "--is-inside-work-tree").stdout.strip() != "true", reason="needs a git checkout"
)


def _ignored(paths: list[str]) -> dict[str, str]:
    """path -> the pattern that ignores it (negations, which un-ignore, are dropped)."""
    proc = _git("check-ignore", "--no-index", "-v", "--", *paths)
    assert proc.returncode in (0, 1), proc.stderr
    out = {}
    for line in proc.stdout.splitlines():
        source, path = line.split("\t", 1)
        pattern = source.split(":", 2)[2]
        if not pattern.startswith("!"):
            out[path] = pattern
    return out


def test_tracked_root_scripts_are_not_ignored_by_the_scripts_rule() -> None:
    tracked = _git("ls-files", "--", "scripts").stdout.split()
    assert len(tracked) >= 40, f"expected the root scripts/ files, got {len(tracked)}"
    ignored = _ignored(tracked)
    assert ignored == _IGNORED_BY_OTHER_RULES, (
        "root scripts/ files .gitignore excludes (path -> pattern); a `scripts` here means the directory rule "
        f"is back in force: {ignored}"
    )


@pytest.mark.parametrize("path", ["scripts/new_tool.py", "scripts/lib/new_helper.py", "scripts/tests/test_new.py"])
def test_a_new_root_script_can_be_added_without_force(path: str) -> None:
    assert _ignored([path]) == {}, f"`git add {path}` would need -f"


@pytest.mark.parametrize("path", ["services/example/scripts/tool.py", "modules/example/scripts/tool.py"])
def test_other_scripts_directories_stay_excluded(path: str) -> None:
    assert _ignored([path]).get(path) == "scripts"


def test_no_per_file_root_scripts_negations() -> None:
    """A `!scripts/<file>` line reads as an exception that works; with the directory re-included it is redundant,
    and without it, decorative. Either way it misleads the next reader."""
    lines = (_REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    bad = [ln for ln in lines if ln.startswith(("!scripts/", "!/scripts/")) and ln != "!/scripts/"]
    assert not bad, bad
    assert "!/scripts/" in lines
    assert lines.index("!/scripts/") > lines.index("scripts"), "the re-include must come after the `scripts` rule"


def test_editor_backups_under_root_scripts_stay_ignored() -> None:
    """Security review p390 S1: re-including scripts/ made a local *.py.m16bak (with account IDs) addable."""
    for path in ("scripts/provision-cms-subscriber.py.m16bak", "scripts/lib/x.py.bak"):
        assert _ignored([path]).get(path), f"{path} must stay ignored"
