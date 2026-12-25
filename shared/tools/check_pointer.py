#!/usr/bin/env python3
"""Check a superproject's pointer to the shared repo (stdlib only).

Run from inside the superproject (CMS or SDV) CI:

    python3 shared/tools/check_pointer.py --superproject . --path shared [--remote-ref origin/main]

Fetching the submodule's remote ref is the caller's job. Exit codes:
  0  pointer ok (prints one line)
  1  pointer problem: uninitialised, checkout differs from the pin, pin not on
     shared main, or pin stale by more than one minor version
  2  usage or setup error: <path> is not a submodule, or a ref can't be resolved
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

SEMVER_TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


class PointerError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def git(cwd: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", cwd, *args], capture_output=True, text=True, check=False
    )


def pinned_commit(superproject: str, path: str) -> str:
    """Return the gitlink commit recorded for <path> in the superproject's HEAD."""
    res = git(superproject, "ls-tree", "HEAD", "--", path)
    if res.returncode != 0:
        raise PointerError(2, f"cannot read HEAD of superproject {superproject}: {res.stderr.strip()}")
    for line in res.stdout.splitlines():
        meta, _, name = line.partition("\t")
        parts = meta.split()
        if name == path and len(parts) == 3 and parts[0] == "160000":
            return parts[2]
    raise PointerError(2, f"{path} is not a submodule in {superproject} HEAD (no mode 160000 gitlink)")


def checked_out_head(superproject: str, path: str) -> str:
    """Return the submodule checkout's HEAD, or fail if it isn't initialised."""
    sub = os.path.join(superproject, path)
    hint = f"{path}/ is not initialised; run `make init` (or `git submodule update --init {path}`)"
    if not os.path.isdir(sub) or not os.listdir(sub):
        raise PointerError(1, hint)
    top = git(sub, "rev-parse", "--show-toplevel")
    # An empty or plain directory resolves to the superproject's top level, not its own.
    if top.returncode != 0 or os.path.realpath(top.stdout.strip()) != os.path.realpath(sub):
        raise PointerError(1, hint)
    head = git(sub, "rev-parse", "HEAD")
    if head.returncode != 0:
        raise PointerError(1, hint)
    return head.stdout.strip()


def latest_tag(sub: str, rev: str) -> str | None:
    res = git(sub, "describe", "--tags", "--abbrev=0", "--match", "v[0-9]*", rev)
    if res.returncode != 0:
        return None
    return res.stdout.strip()


def parse_tag(tag: str) -> tuple[int, int, int]:
    m = SEMVER_TAG.match(tag)
    if not m:
        raise PointerError(2, f"tag {tag} is not vMAJOR.MINOR.PATCH")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def check(superproject: str, path: str, remote_ref: str) -> str:
    pinned = pinned_commit(superproject, path)
    head = checked_out_head(superproject, path)
    if head != pinned:
        raise PointerError(
            1,
            f"{path}/ is checked out at {head[:12]} but the superproject pins {pinned[:12]}; "
            f"run `git submodule update --init {path}`",
        )

    sub = os.path.join(superproject, path)
    if git(sub, "rev-parse", "--verify", "--quiet", f"{remote_ref}^{{commit}}").returncode != 0:
        raise PointerError(2, f"cannot resolve {remote_ref} in {path}/; fetch it first")
    anc = git(sub, "merge-base", "--is-ancestor", pinned, remote_ref)
    if anc.returncode == 1:
        raise PointerError(1, f"pointer is not a commit on shared main: {pinned[:12]} is not in {remote_ref}")
    if anc.returncode != 0:
        raise PointerError(2, f"git merge-base failed: {anc.stderr.strip()}")

    main_tag = latest_tag(sub, remote_ref)
    pin_tag = latest_tag(sub, pinned)
    if main_tag is None:
        print(f"notice: no v* tags on {remote_ref}; skipping the stale-pointer check", file=sys.stderr)
        return f"shared pointer ok: {pinned} (no tag)"

    main_v = parse_tag(main_tag)
    pin_v = parse_tag(pin_tag) if pin_tag else (0, 0, 0)
    pin_label = pin_tag or "v0.0.0"
    if main_v[0] != pin_v[0] or main_v[1] - pin_v[1] > 1:
        raise PointerError(
            1,
            f"stale pointer: pinned {pin_label} but {remote_ref} is at {main_tag} "
            f"(more than one minor version behind, or a different major)",
        )
    return f"shared pointer ok: {pinned} ({pin_tag or 'no tag'})"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--superproject", required=True, help="superproject checkout root")
    ap.add_argument("--path", required=True, help="submodule path inside the superproject")
    ap.add_argument("--remote-ref", default="origin/main", help="shared main ref in the submodule")
    args = ap.parse_args(argv)
    try:
        print(check(args.superproject, args.path, args.remote_ref))
    except PointerError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return exc.code
    return 0


if __name__ == "__main__":
    sys.exit(main())
