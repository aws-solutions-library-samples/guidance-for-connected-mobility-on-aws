#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Validate every replay fixture in the critical-events/replay directory.

Checks:
  1. No location key at any depth in any record (same list as gen_critical_event_replay_fixtures.py).
  2. Each manifest's record_count equals the actual line count in the JSONL file.

Exits 0 on success, 1 on any failure.

Usage::

    python3 scripts/check_replay_fixtures.py
    python3 scripts/check_replay_fixtures.py --dir path/to/fixtures
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_DIR = (
    _REPO_ROOT / "modules" / "flink" / "src" / "test" / "resources" / "critical-events" / "replay"
)

_LOC_EXACT = frozenset({"lat", "lng", "lon", "latitude", "longitude", "heading"})
_LOC_SUBSTR = ("location", "gps", "geo")


def _is_location_key(k: str) -> bool:
    kl = k.lower()
    return kl in _LOC_EXACT or any(s in kl for s in _LOC_SUBSTR)


def _has_location_key(obj) -> list[str]:
    """Return list of offending keys found at any depth."""
    found: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if _is_location_key(k):
                found.append(k)
            found.extend(_has_location_key(v))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_has_location_key(item))
    return found


def _iter_lines(path: Path):
    """Yield lines from a .jsonl or .jsonl.gz file."""
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            yield from fh
    else:
        yield from path.open("r", encoding="utf-8")


def check_directory(directory: Path) -> bool:
    """Return True if all fixtures pass, False otherwise."""
    jsonl_files = sorted(directory.glob("*.jsonl")) + sorted(directory.glob("*.jsonl.gz"))
    if not jsonl_files:
        print(f"❌ No .jsonl files found in {directory}", file=sys.stderr)
        return False  # Empty fixture directory is a failure (fail-closed)

    all_ok = True
    for jsonl_path in jsonl_files:
        # Derive profile name from stem (strip both .jsonl and optional .gz)
        name = jsonl_path.name
        if name.endswith(".jsonl.gz"):
            profile = name[: -len(".jsonl.gz")]
        else:
            profile = jsonl_path.stem  # strip .jsonl

        manifest_path = directory / f"{profile}.manifest.json"
        if not manifest_path.exists():
            print(f"❌ {profile}: manifest not found ({manifest_path.name})")
            all_ok = False
            continue

        with manifest_path.open("r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        expected_count = manifest.get("record_count", -1)

        line_count = 0
        file_ok = True
        for lineno, line in enumerate(_iter_lines(jsonl_path), start=1):
            line = line.rstrip("\n")
            if not line:
                continue
            line_count += 1
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"❌ {profile} line {lineno}: JSON parse error: {exc}")
                file_ok = all_ok = False
                continue
            offenders = _has_location_key(record)
            if offenders:
                print(f"❌ {profile} line {lineno}: location keys found: {offenders}")
                file_ok = all_ok = False

        if line_count != expected_count:
            print(f"❌ {profile}: manifest says {expected_count} records but file has {line_count}")
            file_ok = all_ok = False

        if file_ok:
            print(f"✅ {profile}: {line_count} records OK")

    return all_ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dir", default=str(_DEFAULT_DIR),
                        help="Directory containing replay fixtures")
    args = parser.parse_args(argv)

    directory = Path(args.dir)
    if not directory.exists():
        print(f"❌ Directory not found: {directory}", file=sys.stderr)
        return 1

    ok = check_directory(directory)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
