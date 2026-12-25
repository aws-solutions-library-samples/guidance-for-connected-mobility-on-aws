#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Refuse to synthesize or build when ``shared/`` is not the pinned submodule checkout.

Spec 2026-12-17-platform-core-modules D3. ``shared/`` is the ``aws-vehicle-platform-shared`` submodule. A fresh clone
or ``git worktree add`` leaves it empty, and a checkout of another commit leaves it at the wrong code, so every synth
(``deployment/app.py``) and ``make shared-check`` run this first.

- In a git checkout where the index holds a gitlink for ``shared``: ``shared/`` must be a checkout whose HEAD is that
  commit. The index (not HEAD) is used, so a pointer bump that is staged but not yet committed is what gets checked.
- With no gitlink (the public mirror, where publish flattened ``shared/`` into plain files, or a source archive):
  ``shared/`` must hold files.

Stdlib only, and Python 3.9 or later (Amazon Linux 2023's system ``python3``): it runs before anything from
``shared/`` can be imported.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

FIX = "run `make init` (git submodule update --init shared) from the repo root"


class SharedNotReady(Exception):
    pass


def _git(cwd: Path, *args: str):
    try:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _has_files(path: Path) -> bool:
    return path.is_dir() and any(p.name != ".git" for p in path.iterdir())


def check(repo_root: Path, path: str = "shared") -> str:
    """Return a one-line ok message, or raise ``SharedNotReady`` naming the fix."""
    target = repo_root / path
    listing = _git(repo_root, "ls-files", "--stage", "--", path)
    gitlink = None
    if listing is not None and listing.returncode == 0:
        for line in listing.stdout.splitlines():
            meta, _, name = line.partition("\t")
            parts = meta.split()
            if name == path and len(parts) >= 2 and parts[0] == "160000":
                gitlink = parts[1]
    if gitlink is None:
        if _has_files(target):
            return f"{path}/ present (no submodule pointer: plain files)"
        raise SharedNotReady(f"{path}/ is missing or empty and is not a submodule here; restore it from the release")
    if not _has_files(target) or not (target / ".git").exists():
        raise SharedNotReady(f"{path}/ is not initialised (pinned {gitlink[:12]}); {FIX}")
    top = _git(target, "rev-parse", "--show-toplevel", "--absolute-git-dir")
    sup = _git(repo_root, "rev-parse", "--absolute-git-dir")
    lines = top.stdout.splitlines() if top is not None and top.returncode == 0 else []
    if (len(lines) != 2 or Path(lines[0]).resolve() != target.resolve()
            or (sup is not None and sup.returncode == 0 and Path(lines[1]).resolve() == Path(sup.stdout.strip()).resolve())):
        # An empty .git dir, or a .git file pointing at the superproject: git answers for the superproject.
        raise SharedNotReady(f"{path}/ is not initialised (pinned {gitlink[:12]}); {FIX}")
    head = _git(target, "rev-parse", "HEAD")
    if head is None or head.returncode != 0:
        raise SharedNotReady(f"{path}/ is not a readable git checkout (pinned {gitlink[:12]}); {FIX}")
    actual = head.stdout.strip()
    if actual != gitlink:
        raise SharedNotReady(f"{path}/ is at {actual[:12]} but the pointer pins {gitlink[:12]}; {FIX}, or commit "
                             f"the new pointer with `git add {path}` if the move is intended")
    return f"{path}/ at pinned {gitlink[:12]}"


def repo_root_of(start: Path) -> Path:
    top = _git(start, "rev-parse", "--show-toplevel")
    if top is not None and top.returncode == 0 and top.stdout.strip():
        return Path(top.stdout.strip())
    return start.resolve().parent  # deployment/.. outside a git checkout


def enforce(start: Path | None = None) -> None:
    """Exit 1 with the fix command when ``shared/`` isn't ready. Called by ``deployment/app.py``."""
    root = repo_root_of(start or Path(__file__).resolve().parent)
    try:
        check(root)
    except SharedNotReady as exc:
        print(f"shared guard: {exc}", file=sys.stderr)
        sys.exit(1)


def main() -> int:
    root = repo_root_of(Path(__file__).resolve().parent)
    try:
        print(check(root))
    except SharedNotReady as exc:
        print(f"shared guard: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
