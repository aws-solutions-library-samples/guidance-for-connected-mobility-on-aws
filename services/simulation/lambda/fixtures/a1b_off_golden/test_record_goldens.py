"""Tests that each recorder produces byte-identical output on two runs (T1.2).

Verifies:
- record_start_goldens.py: all 7 cases produce identical JSON on two calls
- record_a1b_frames_golden.py: frames golden is identical on two calls

Run from the worktree root::

    services/simulation/.venv/bin/python -m pytest -q \\
        services/simulation/lambda/fixtures/a1b_off_golden/test_record_goldens.py

Each recorder is called twice on the main tree; the JSON output must be identical.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).parent
_WORKTREE = _HERE.parents[4]  # services/simulation/lambda/fixtures/a1b_off_golden -> worktree root
_MAIN_TREE_ENV = "A1B_MAIN_TREE"  # optional override; default: git archive of HEAD^{/^}

# Determine the main-tree path: use env var if set, otherwise
# look for the pre-extracted tree at /private/tmp/p39-99cd/T1.2/main-tree.
_DEFAULT_TREE = Path("/private/tmp/p39-99cd/T1.2/main-tree")


def _get_tree() -> Path:
    override = os.environ.get(_MAIN_TREE_ENV)
    if override:
        p = Path(override)
        if not p.is_dir():
            pytest.skip("A1B_MAIN_TREE=%s not found" % override)
        return p
    if _DEFAULT_TREE.is_dir():
        return _DEFAULT_TREE
    # Try to find any recent git archive of main
    pytest.skip(
        "Main tree not found at %s; set A1B_MAIN_TREE env var" % _DEFAULT_TREE
    )


# ---------------------------------------------------------------------------
# Start golden recorder tests
# ---------------------------------------------------------------------------

sys.path.insert(0, str(_HERE))
from record_start_goldens import record, CASES  # noqa: E402

RECORDS_SRC_DIR = Path(os.path.join(os.path.dirname(__file__)))


@pytest.mark.parametrize("case", CASES)
def test_start_golden_idempotent(case, tmp_path):
    """Recording a start case twice gives byte-identical JSON output."""
    tree = _get_tree()
    result1 = record(tree=tree, cases=[case])
    result2 = record(tree=tree, cases=[case])

    j1 = json.dumps(result1[case], sort_keys=True, indent=1)
    j2 = json.dumps(result2[case], sort_keys=True, indent=1)

    assert j1 == j2, (
        "case %r: golden not byte-identical across two runs "
        "(first sha=%s, second sha=%s)"
        % (
            case,
            hashlib.sha256(j1.encode()).hexdigest()[:12],
            hashlib.sha256(j2.encode()).hexdigest()[:12],
        )
    )


# ---------------------------------------------------------------------------
# Frames golden recorder test
# ---------------------------------------------------------------------------

_FRAMES_RECORDER = _WORKTREE / "services" / "simulation" / "tests" / "fixtures" / "record_a1b_frames_golden.py"


def test_frames_golden_idempotent():
    """Recording the frames golden twice gives byte-identical JSON output."""
    tree = _get_tree()

    # Import the recorder
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "record_a1b_frames_golden", str(_FRAMES_RECORDER)
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    result1 = mod.record(tree=tree)
    result2 = mod.record(tree=tree)

    j1 = json.dumps(result1, sort_keys=True, indent=1)
    j2 = json.dumps(result2, sort_keys=True, indent=1)

    assert j1 == j2, (
        "frames golden not byte-identical across two runs "
        "(first sha=%s, second sha=%s)"
        % (
            hashlib.sha256(j1.encode()).hexdigest()[:12],
            hashlib.sha256(j2.encode()).hexdigest()[:12],
        )
    )
    assert result1["count"] > 0, "frames golden has zero frames"
    assert len(result1["sha256"]) == 64, "sha256 not 64 hex chars"
