# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The scenario library ships in both deployment units that read it
(spec .kiro/specs/2026-12-04-fwe-sim-scenarios, D3, D8).

The simulation API Lambda refuses scenario requests with ``scenario_library_unavailable`` and
the sidecar fails scenario runs the same way when ``_shared/sim_scenarios/library/`` is missing,
so a bundle without it is a deploy where every scenario is refused. A local import proves
nothing about what ships; these tests read the staged asset directories.

Run with the deployment venv (needs aws_cdk to import the stack module).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent          # deployment/stacks/tests/
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
_LIBRARY_SRC = _DEPLOYMENT.parent / "services" / "_shared" / "sim_scenarios" / "library"

for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

pytest.importorskip("aws_cdk")


def _library_names() -> set:
    names = {p.name for p in _LIBRARY_SRC.glob("*.json")}
    assert {"cruise.json", "hard_braking.json", "collision_avoidance.json"} <= names, names
    return names


def _check_staged(root: str) -> None:
    lib = Path(root) / "_shared" / "sim_scenarios"
    assert (lib / "__init__.py").is_file(), f"{lib}/__init__.py not staged"
    staged = {p.name for p in (lib / "library").glob("*.json")}
    assert staged == _library_names(), (sorted(staged), sorted(_library_names()))
    for name in staged:   # staged byte-for-byte from the source of truth
        assert (lib / "library" / name).read_bytes() == (_LIBRARY_SRC / name).read_bytes(), name
        json.loads((lib / "library" / name).read_text())


def test_simulation_lambda_bundle_carries_the_scenario_library():
    from stacks.simulation_stack import _bundle_sim_lambda
    _check_staged(_bundle_sim_lambda())


def test_sim_service_build_context_carries_the_scenario_library():
    from stacks.simulation_stack import _SIM_SERVICE_BUILD_DIR, _stage_sim_service_context
    _stage_sim_service_context()
    _check_staged(_SIM_SERVICE_BUILD_DIR)
    # The image copies the staged _shared/ next to the sidecar (Dockerfile `COPY _shared/`).
    dockerfile = Path(_SIM_SERVICE_BUILD_DIR) / "Dockerfile"
    if dockerfile.is_file():
        text = dockerfile.read_text()
        assert "_shared" in text, "Dockerfile no longer copies _shared/"
    assert os.path.isdir(os.path.join(_SIM_SERVICE_BUILD_DIR, "scenarios")), "scenarios/ not staged"


# ── VSS 6.1 renames file (spec 2026-12-07-vss-6-1-signal-alignment D5/D8) ──────
# _shared.vss_aliases reads <unit>/_shared/vss/renames-6.1.json in a bundle; without it every
# old-path scenario key is refused (RenamesUnavailable), so both staged units must carry a
# byte-equal copy of the one source file.
_RENAMES_SRC = _DEPLOYMENT / "config" / "vss" / "renames-6.1.json"


def _check_renames_staged(root: str) -> None:
    shared = Path(root) / "_shared"
    assert (shared / "vss_aliases.py").is_file(), f"{shared}/vss_aliases.py not staged"
    staged = shared / "vss" / "renames-6.1.json"
    assert staged.is_file(), f"{staged} not staged"
    assert staged.read_bytes() == _RENAMES_SRC.read_bytes(), "staged renames file differs from canonical"


def test_simulation_lambda_bundle_carries_the_renames_file():
    from stacks.simulation_stack import _bundle_sim_lambda
    _check_renames_staged(_bundle_sim_lambda())


def test_sim_service_build_context_carries_the_renames_file():
    from stacks.simulation_stack import _SIM_SERVICE_BUILD_DIR, _stage_sim_service_context
    _stage_sim_service_context()
    _check_renames_staged(_SIM_SERVICE_BUILD_DIR)
