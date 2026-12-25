# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""One CDK synth at a time per checkout: a lock around deployment/stacks/.build/.

The stack modules stage Lambda assets into fixed repo-relative directories under
``deployment/stacks/.build/<name>`` (commands_stack.py, simulation_stack.py, ota_stack.py and
others): each synth deletes its directory and copies the sources in again. ``--output`` moves
``cdk.out`` but not these, so two ``cdk synth|diff|deploy`` runs in one checkout at the same time
write into the same directories. The loser used to die with ``FileExistsError: ... stacks/.build/
sim_service``, and the natural response (delete the directory) breaks the other run.
issues/2026-09-16-concurrent-cdk-synth-collides-on-shared-build-dir/.

``acquire()`` takes an exclusive ``flock`` on ``deployment/.cdk-synth.lock`` for the life of the
process. The kernel drops it when the process exits, crash or not, so there is no stale lock to
clean up. A second synth prints who holds it and waits; after ``CMS_CDK_SYNTH_LOCK_TIMEOUT``
seconds (default 1800) it exits non-zero with a message saying not to delete ``stacks/.build``.

Limits: only ``app.py`` takes the lock. pytest synths that build the same stacks in-process don't,
so a test run alongside a synth in the same checkout can still collide. Separate checkouts
(worktrees) have separate ``.build`` directories and separate locks.
"""

from __future__ import annotations

import fcntl
import os
import sys
import time
from pathlib import Path
from typing import IO, Optional

LOCK_PATH = Path(__file__).resolve().parent / ".cdk-synth.lock"
TIMEOUT_ENV = "CMS_CDK_SYNTH_LOCK_TIMEOUT"
DEFAULT_TIMEOUT_S = 1800.0
_POLL_S = 2.0

_held: Optional[IO[str]] = None


def _timeout() -> float:
    raw = os.environ.get(TIMEOUT_ENV, "").strip()
    if not raw:
        return DEFAULT_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        raise SystemExit(f"{TIMEOUT_ENV}={raw!r} is not a number of seconds")
    if value < 0:
        raise SystemExit(f"{TIMEOUT_ENV}={raw!r} must be 0 or more seconds")
    return value


def _holder(fh: IO[str]) -> str:
    fh.seek(0)
    text = fh.read().strip()
    return text or "unknown process"


def acquire(path: Path = LOCK_PATH, timeout: Optional[float] = None, out=sys.stderr) -> IO[str]:
    """Hold the synth lock until the process exits. Returns the open lock file; calling again in a process that
    holds it returns the same file."""
    global _held
    if _held is not None and not _held.closed:
        return _held
    wait = _timeout() if timeout is None else timeout
    fh = open(path, "a+", encoding="utf-8")
    deadline = time.monotonic() + wait
    told = False
    while True:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if not told:
                print(
                    f"⏳ Another CDK synth in this checkout holds {path.name} ({_holder(fh)}). It stages assets in "
                    f"deployment/stacks/.build/, which two synths can't share; waiting up to {wait:.0f}s "
                    f"({TIMEOUT_ENV}).",
                    file=out,
                )
                told = True
            if time.monotonic() >= deadline:
                holder = _holder(fh)
                fh.close()
                raise SystemExit(
                    f"❌ Gave up after {wait:.0f}s waiting for the CDK synth lock ({path}), held by {holder}. "
                    "Do NOT delete deployment/stacks/.build/: that breaks the other run. Wait for it, or use a "
                    "separate worktree."
                )
            time.sleep(_POLL_S)
    fh.seek(0)
    fh.truncate()
    fh.write(f"pid {os.getpid()} since {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}: {' '.join(sys.argv)[:200]}\n")
    fh.flush()
    _held = fh
    return fh
