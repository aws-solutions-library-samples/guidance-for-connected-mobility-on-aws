# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Every proto path the deployment scripts build with os.path.join must exist.

The FWE protos moved from modules/flink to modules/fwe-decode (spec 2026-12-01-fwe-every-sample-stored T4.1) while
stage 1 added scripts that read the old path; both branches were green and the merge broke the manifest runbook
(issues/2026-12-04-stage1-scripts-read-moved-proto). This test fails on the next such move, in one place.

Mutant: one script's path set back to "modules", "flink", ... → fails.
"""
from __future__ import annotations

import re
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1]
_REPO_ROOT = _SCRIPTS.parents[1]

# "modules", "<module>", "src", "main", "proto"[, "<file>.proto"] with any whitespace/newlines between parts.
_PATH_RE = re.compile(
    r'"modules",\s*"([^"]+)",\s*"src",\s*"main",\s*"proto"\s*,?\s*(?:"([^"]+\.proto)")?'
)


def _references():
    for py in sorted(_SCRIPTS.rglob("*.py")):
        if py.name == Path(__file__).name:
            continue
        for m in _PATH_RE.finditer(py.read_text()):
            yield py, m.group(1), m.group(2)


def test_scripts_reference_at_least_the_known_readers():
    readers = {py.name for py, _, _ in _references()}
    assert {"fwe_sync_preflight.py", "generate_decoder_manifest.py"} <= readers, readers


def test_every_referenced_proto_exists():
    missing = []
    for py, module, proto in _references():
        target = _REPO_ROOT / "modules" / module / "src" / "main" / "proto"
        if proto:
            target = target / proto
        if not target.exists():
            missing.append(f"{py.relative_to(_REPO_ROOT)}: {target.relative_to(_REPO_ROOT)}")
    assert missing == [], "proto paths that don't exist:\n  " + "\n  ".join(missing)
