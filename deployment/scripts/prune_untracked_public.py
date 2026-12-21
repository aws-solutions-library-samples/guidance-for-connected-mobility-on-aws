#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Remove build/ copies of files that are untracked in the frontend's public/.

Vite copies everything in ``public/`` into ``build/``, so an untracked file a
developer drops in ``public/`` (a per-developer runtimeConfig, a scratch
``images/`` folder) reaches S3 through both upload paths: CDK
``FrontendDeployment`` and ``make ui-quick-deploy``'s ``aws s3 sync``.

This script deletes only the ``build/`` files that mirror an untracked
``public/`` file. Vite output (``build/assets/*``, ``build/index.html``) and
copies of tracked public files are left alone. Inside a git checkout it fails closed: if the
tracked set cannot be read from git, it exits 2 and deletes nothing.

See issues/2026-11-08-phase1-ships-per-developer-runtime-configs/.

Usage::

    python scripts/prune_untracked_public.py --frontend-dir ../modules/cms_ui/source/frontend
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path


def tracked_public_files(frontend_dir: Path) -> set[str]:
    """Return tracked paths under public/, relative to public/ (posix form).

    Raises RuntimeError if git fails or the directory is not in a work tree.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(frontend_dir), "ls-files", "-z", "--", "public"],
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise RuntimeError(f"could not run git: {exc}") from exc
    if proc.returncode != 0:
        msg = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"git ls-files failed (exit {proc.returncode}): {msg}")
    tracked: set[str] = set()
    for entry in proc.stdout.decode("utf-8", "surrogateescape").split("\0"):
        if entry.startswith("public/"):
            tracked.add(entry[len("public/"):])
    return tracked


def untracked_public_files(public_dir: Path, tracked: set[str]) -> list[str]:
    """List files under public/ (no symlinked dirs followed) not in ``tracked``."""
    found: list[str] = []
    for root, _dirs, files in os.walk(public_dir, followlinks=False):
        for name in files:
            rel = (Path(root) / name).relative_to(public_dir).as_posix()
            if rel not in tracked:
                found.append(rel)
    return sorted(found)


def _in_git_checkout(path: Path) -> bool:
    """True if ``path`` or an ancestor holds a ``.git`` entry (dir, or file for a linked worktree)."""
    return any((p / ".git").exists() or (p / ".git").is_symlink() for p in (path, *path.parents))


def prune(frontend_dir: Path) -> int:
    public_dir = frontend_dir / "public"
    build_dir = frontend_dir / "build"
    if not _in_git_checkout(frontend_dir):
        # A source download without git metadata (e.g. a release ZIP) holds only released files,
        # so nothing in public/ is untracked. Inside a checkout, git errors still fail closed below.
        print(f"WARNING prune_untracked_public: {frontend_dir} is not in a git checkout; nothing pruned")
        return 0
    try:
        tracked = tracked_public_files(frontend_dir)
    except RuntimeError as exc:
        print(f"ERROR: cannot determine tracked files in {public_dir}: {exc}", file=sys.stderr)
        print("Refusing to continue: untracked public/ files could ship to S3.", file=sys.stderr)
        return 2

    if not public_dir.is_dir():
        print(f"prune_untracked_public: no public/ at {public_dir}; nothing to prune")
        return 0

    # Vite follows a directory symlink and copies its target into build/, but the walk
    # below doesn't descend into one, so its files would ship unchecked. Refuse instead.
    linked = sorted(
        (Path(root) / d).relative_to(public_dir).as_posix()
        for root, dirs, _files in os.walk(public_dir, followlinks=False)
        for d in dirs if (Path(root) / d).is_symlink()
    )
    if linked:
        print(f"ERROR: directory symlink(s) in {public_dir}: {', '.join(linked)}", file=sys.stderr)
        print("Refusing to continue: Vite copies their targets into build/ unchecked.", file=sys.stderr)
        return 2

    removed = 0
    emptied_dirs: set[Path] = set()
    for rel in untracked_public_files(public_dir, tracked):
        target = build_dir / rel
        if target.is_file() or target.is_symlink():
            target.unlink()
            removed += 1
            print(f"removed build/{rel} (untracked in public/)")
            parent = target.parent
            while parent != build_dir and build_dir in parent.parents:
                emptied_dirs.add(parent)
                parent = parent.parent

    # Deepest first, so a dir emptied by removing its empty child goes too.
    for d in sorted(emptied_dirs, key=lambda p: len(p.parts), reverse=True):
        try:
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
        except OSError:
            pass

    print(
        f"prune_untracked_public: removed {removed} build/ file(s) mirroring untracked public/ files"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--frontend-dir",
        required=True,
        help="Path to modules/cms_ui/source/frontend",
    )
    args = parser.parse_args(argv)
    return prune(Path(args.frontend_dir).resolve())


if __name__ == "__main__":
    sys.exit(main())
