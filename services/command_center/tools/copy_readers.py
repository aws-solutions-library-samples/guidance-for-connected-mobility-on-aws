"""Copy the reader modules the Command Center providers import into ``_shared/``.

The Command Center Lambda's asset root is ``services/command_center``, so modules that
live in other packages (``main_api``, ``fleet_intelligence``) do not ship with it. This
tool copies them byte-for-byte; the copies are tracked files.

    python services/command_center/tools/copy_readers.py            # write the copies
    python services/command_center/tools/copy_readers.py --check    # exit 1 if any differs

``--check`` is what the stack bundling calls, so a source edit without a re-copy fails
the build instead of shipping a stale reader. ``_shared`` has no ``__init__.py`` on
purpose: the copies import each other flat (their ``except ModuleNotFoundError``
fallbacks) and the folder is put on ``sys.path``.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
PKG_DIR = os.path.dirname(_HERE)
REPO_ROOT = os.path.abspath(os.path.join(PKG_DIR, "..", ".."))
DEFAULT_DEST = os.path.join(PKG_DIR, "_shared")

# Repo-relative source paths. The copy keeps the file name.
SOURCES = (
    "modules/cms_ui/source/handlers/main_api/connection_status.py",
    "services/fleet_intelligence/lifecycle_cache.py",
    "services/fleet_intelligence/recall_source.py",
    "services/fleet_intelligence/maker.py",
    "services/fleet_intelligence/_auth.py",
    "services/fleet_intelligence/adp_rollup.py",
)


def _read(path: str) -> bytes | None:
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def differences(dest: str = DEFAULT_DEST, root: str = REPO_ROOT) -> list[str]:
    """Copies that are missing or differ from their source, as ``"<name>: <why>"``."""
    out = []
    for rel in SOURCES:
        src = _read(os.path.join(root, rel))
        if src is None:
            out.append(f"{rel}: source missing")
            continue
        copy = _read(os.path.join(dest, os.path.basename(rel)))
        if copy is None:
            out.append(f"{os.path.basename(rel)}: copy missing")
        elif copy != src:
            out.append(f"{os.path.basename(rel)}: differs from {rel}")
    return out


def copy_all(dest: str = DEFAULT_DEST, root: str = REPO_ROOT) -> None:
    os.makedirs(dest, exist_ok=True)
    for rel in SOURCES:
        shutil.copyfile(os.path.join(root, rel), os.path.join(dest, os.path.basename(rel)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="exit 1 if any copy is missing or differs")
    parser.add_argument("--dest", default=DEFAULT_DEST, help="copy folder (default: _shared)")
    args = parser.parse_args(argv)
    if args.check:
        diffs = differences(args.dest)
        for d in diffs:
            print(d, file=sys.stderr)
        return 1 if diffs else 0
    copy_all(args.dest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
