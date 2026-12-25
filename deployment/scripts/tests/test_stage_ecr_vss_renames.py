# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""stage_ecr_resources.sh ships the VSS 6.1 renames file in the published sidecar image context.

Spec 2026-12-07-vss-6-1-signal-alignment D5/D8 (review g3c2 cycle 1 W1): the published image (the default
SIM_IMAGE_MODE and the release path) is built from the context this script stages, so it must carry
``_shared/vss/renames-6.1.json`` next to ``_shared/vss_aliases.py``, byte-equal to the one source copy, and refuse to
stage without it. Runs the real script against a scratch repo skeleton (no Docker, no AWS).
"""
from __future__ import annotations

import pathlib
import shutil
import subprocess

_REPO = pathlib.Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "deployment" / "scripts" / "stage_ecr_resources.sh"
_RENAMES = _REPO / "deployment" / "config" / "vss" / "renames-6.1.json"


def _skeleton(root: pathlib.Path, *, with_renames: bool) -> pathlib.Path:
    scripts = root / "deployment" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy2(_SCRIPT, scripts / _SCRIPT.name)
    sim = root / "services" / "simulation"
    sim.mkdir(parents=True)
    (sim / "Dockerfile").write_text("FROM scratch\nCOPY _shared/ ./_shared/\n")
    (sim / "Dockerfile.fwe").write_text("FROM scratch\n")
    shared = root / "services" / "_shared"
    shared.mkdir(parents=True)
    (shared / "vss_aliases.py").write_text("# stand-in\n")
    if with_renames:
        (root / "deployment" / "config" / "vss").mkdir(parents=True)
        shutil.copy2(_RENAMES, root / "deployment" / "config" / "vss" / _RENAMES.name)
    return scripts / _SCRIPT.name


def test_published_context_carries_the_renames_file(tmp_path):
    script = _skeleton(tmp_path, with_renames=True)
    proc = subprocess.run(["bash", str(script)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    staged = tmp_path / "deployment" / "ecr" / "cms-sim-service" / "_shared"
    assert (staged / "vss_aliases.py").is_file()
    assert (staged / "vss" / "renames-6.1.json").read_bytes() == _RENAMES.read_bytes()


def test_staging_refuses_without_the_renames_file(tmp_path):
    script = _skeleton(tmp_path, with_renames=False)
    proc = subprocess.run(["bash", str(script)], capture_output=True, text=True)
    assert proc.returncode != 0
    assert "renames file not found" in proc.stderr
