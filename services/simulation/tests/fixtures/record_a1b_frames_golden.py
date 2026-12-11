#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Recorder for the sidecar frames golden (spec 2026-12-07-fwe-realistic-bus-switch T1.2).

Records PresenceLoop.run_trips from the unmodified main tree with:
  - seeded random
  - fixed clock (no real sleeps)
  - an intent WITHOUT realisticBus
  - two short trips

Output golden: services/simulation/tests/fixtures/a1b_frames_golden.json
  {count, sha256, frames}  (first 300 frames if list > ~1 MB)

CLI::

    python record_a1b_frames_golden.py --tree <repo root> --out <file>

The child runner is ``_a1b_frames_child.py`` in the same directory.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

_HERE = Path(__file__).parent
_CHILD_SCRIPT = _HERE / "_a1b_frames_child.py"

_MAX_BYTES = 1_000_000  # ~1 MB: truncate to first 300 frames if exceeded


def record(tree: "str | Path") -> dict:
    """Record the frames golden from the given source tree.

    Returns:
        dict with keys: count (int), sha256 (str), frames (list)
    """
    tree = Path(tree)
    child_input = json.dumps({"tree": str(tree)})

    env = os.environ.copy()
    env["PYTHONHASHSEED"] = "0"
    for var in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        env.pop(var, None)
    env["AWS_MAX_ATTEMPTS"] = "1"
    env["AWS_CONFIG_FILE"] = "/dev/null"
    env["AWS_SHARED_CREDENTIALS_FILE"] = "/dev/null"

    result = subprocess.run(
        [sys.executable, str(_CHILD_SCRIPT)],
        input=child_input,
        capture_output=True,
        text=True,
        env=env,
    )

    if result.returncode != 0:
        raise RuntimeError(
            "frames child failed (exit %d):\nSTDERR:\n%s\nSTDOUT:\n%s"
            % (result.returncode, result.stderr, result.stdout)
        )
    if result.stderr.strip():
        for line in result.stderr.strip().splitlines():
            print("[frames] %s" % line, file=sys.stderr)

    output = json.loads(result.stdout)
    all_frames = output["frames"]
    count = len(all_frames)

    # Canonical sha256 of the full frame list
    canonical = json.dumps(all_frames, sort_keys=True, separators=(",", ":"))
    sha = hashlib.sha256(canonical.encode()).hexdigest()

    # Truncate if the full list would exceed ~1 MB
    full_json = json.dumps(all_frames)
    if len(full_json.encode()) > _MAX_BYTES:
        kept_frames = all_frames[:300]
        print(
            "Frames list %d bytes; keeping first 300 of %d frames" % (
                len(full_json.encode()), count,
            ),
            file=sys.stderr,
        )
    else:
        kept_frames = all_frames

    return {"count": count, "sha256": sha, "frames": kept_frames,
            "gen_calls": output["gen_calls"], "overrides": output["overrides"],
            "catalog": output["catalog"], "after": output["after"]}


def _main() -> None:  # pragma: no cover
    ap = argparse.ArgumentParser(
        description=(
            "Record sidecar frames golden from an unmodified source tree."
        )
    )
    ap.add_argument(
        "--tree", required=True,
        help="Absolute path to the repo root (git archive).",
    )
    ap.add_argument(
        "--out", required=True,
        help="Output JSON file path.",
    )
    args = ap.parse_args()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    golden = record(tree=args.tree)
    out_path.write_text(
        json.dumps(golden, sort_keys=True, indent=1) + "\n",
        encoding="utf-8",
    )
    print(
        "Wrote %d frames (sha256=%s...) -> %s"
        % (golden["count"], golden["sha256"][:12], out_path)
    )


if __name__ == "__main__":
    _main()
