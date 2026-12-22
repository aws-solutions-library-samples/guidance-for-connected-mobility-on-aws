# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Read one stored setting from the committed per-stage configuration.

Spec: .kiro/specs/2026-10-04-cms-adp-convergence-stage2, task 6.6.

Why this module exists
----------------------
A CDK context flag lasts one deploy: a later ``make`` target or a bare
``cdk deploy cms-<stage>-simulation`` that does not pass it synthesizes the
default again and silently reverts the setting. A setting that must survive
every deploy is stored in ``deployment/config/<stage>.env`` (tracked, and
publish-excluded, so a public deploy never inherits it) and read here at synth.
The Makefile sources the same file, but the stack reads it itself so a deploy
that never goes through Make sees the same value.

The file is shell-sourced, so this reads plain ``KEY=value`` and
``export KEY=value`` lines; the last assignment of a key wins, as it does when
the shell sources the file. Other shell forms (inline comments, expansions) are
returned as written, so a boolean setting written that way fails the synth.
"""

from __future__ import annotations

import re
from pathlib import Path

# Module-level so tests can point it at a temporary directory.
CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"

_STAGE_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
# `export KEY=value` is the same assignment to the shell that sources the file
# (review sticky c1 W1); config/clean-deploy.env uses that form.
_LINE_RE = re.compile(r"^(?:export\s+)?([A-Z][A-Z0-9_]*)=(.*)$")


def read_stage_setting(stage: str, key: str) -> str | None:
    """Return the stored value of ``key`` for ``stage``, or None.

    None means the stage has no config file or the file does not set ``key``.
    A stage name outside ``[a-z0-9-]`` also returns None, so a stage string is
    never used to build a path outside ``CONFIG_DIR``.
    """
    if not _STAGE_RE.match(stage or ""):
        return None
    path = CONFIG_DIR / f"{stage}.env"
    if not path.is_file():
        return None
    value: str | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        m = _LINE_RE.match(raw.strip())
        if m and m.group(1) == key:
            v = m.group(2).strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            value = v
    return value


def read_stage_bool(stage: str, key: str) -> bool | None:
    """Return the stored boolean ``key`` for ``stage``, or None if not stored.

    Only ``true`` and ``false`` (any case) are accepted. Anything else raises
    ValueError at synth, so a typo fails the deploy instead of quietly
    reverting the setting.
    """
    raw = read_stage_setting(stage, key)
    if raw is None:
        return None
    low = raw.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    raise ValueError(
        f"deployment/config/{stage}.env: {key} must be true or false, got {raw!r}"
    )
