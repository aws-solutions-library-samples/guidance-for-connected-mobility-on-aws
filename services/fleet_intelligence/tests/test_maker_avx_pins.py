"""Pin CMS maker.py constants to AVX source — task 8.1 part A.

Locate AVX like test_fi_action_queue_storage_pin.py:
  AVX_REPO env var or ~/guidance-for-connected-vehicle-experience-on-aws.
Skip the cross-repo half when AVX is absent.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

from services.fleet_intelligence import maker as _mk


def _avx_root() -> Path | None:
    for candidate in (
        os.environ.get("AVX_REPO"),
        str(Path.home() / "guidance-for-connected-vehicle-experience-on-aws"),
    ):
        if candidate and (Path(candidate) / "agents" / "fi_quality" / "write.py").is_file():
            return Path(candidate)
    return None


AVX = _avx_root()
needs_avx = pytest.mark.skipif(AVX is None, reason="AVX repo not available (set AVX_REPO)")


def _load_module(path: Path, name: str):
    # AVX's repo root goes on sys.path only while the module loads, so AVX's top-level
    # packages (agents, lambdas, scripts) can't shadow CMS modules for later tests.
    avx = _avx_root()
    added = avx is not None and str(avx) not in sys.path
    if added:
        sys.path.insert(0, str(avx))
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    finally:
        if added:
            sys.path.remove(str(avx))
    return mod


def _ast_const(path: Path, varname: str):
    """Extract a top-level constant's value from a Python file via AST (no import)."""
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == varname:
                    return ast.literal_eval(node.value)
    raise KeyError(f"{varname} not found in {path}")



# ============================================================================
# Literal half — always runs; pins CMS maker constants by value
# ============================================================================

def test_population_id_literal():
    assert _mk.POPULATION_ID == "meridian-motors"


def test_quality_agent_literal():
    assert _mk.QUALITY_AGENT == "agent-fi-quality"


def test_lock_prefix_literal():
    assert _mk.LOCK_PREFIX == "lock#"


def test_failure_sentence_literal():
    assert _mk.FAILURE_SENTENCE == "The investigation could not finish. Start it again."


def test_stale_running_default_literal():
    # AVX default: TIER2_FUNCTION_TIMEOUT_SECONDS=900 + 60 = 960
    assert _mk.STALE_RUNNING_AGE_SECONDS == 960


def test_stale_queued_default_literal():
    assert _mk.STALE_QUEUED_AGE_SECONDS == 7200


def test_investigation_id_re_is_uuid_pattern():
    assert _mk.INVESTIGATION_ID_RE.match("3f1c2b9a-7d4e-4c1a-9b2f-5e6d7c8a9b0c")
    assert not _mk.INVESTIGATION_ID_RE.match("lock#pat-1")
    assert not _mk.INVESTIGATION_ID_RE.match("not-a-uuid")


def test_pattern_id_re_accepts_valid_ids():
    assert _mk.PATTERN_ID_RE.match("pat-test-001")
    assert not _mk.PATTERN_ID_RE.match("")


# ============================================================================
# Cross-repo half — skipped when AVX repo is absent
# ============================================================================

@needs_avx
def test_compute_finding_key_matches_avx_on_four_inputs():
    """maker.compute_finding_key is byte-identical to AVX's on 4 inputs."""
    avx_writer = _load_module(AVX / "agents" / "tier2" / "writer.py", "_avx_tier2_writer")
    for kwargs in [
        dict(agent_id="agent-fi-quality", scope_field="population_id",
             scope_value="meridian-motors", finding_kind="quality.investigation",
             subject_key="3f1c2b9a-7d4e-4c1a-9b2f-5e6d7c8a9b0c"),
        dict(agent_id="agent-fi-quality", scope_field="population_id",
             scope_value="meridian-motors", finding_kind="quality.investigation",
             subject_key="thr-test-001/issue"),
        dict(agent_id="agent-fi-quality", scope_field="population_id",
             scope_value="meridian-motors", finding_kind="quality.investigation"),
        dict(agent_id="agent-fi-quality", scope_field="population_id",
             scope_value="meridian-motors", finding_kind="quality.issue",
             subject_key="thr-test-001/issue"),
    ]:
        assert _mk.compute_finding_key(**kwargs) == avx_writer.compute_finding_key(**kwargs), kwargs


@needs_avx
def test_investigation_id_re_matches_avx():
    from services.fleet_intelligence import maker as m
    avx_write = _load_module(AVX / "agents" / "fi_quality" / "write.py", "_avx_fi_quality_write")
    assert m.INVESTIGATION_ID_RE.pattern == avx_write.INVESTIGATION_ID_RE.pattern


@needs_avx
def test_pattern_id_re_matches_avx_handler():
    avx_handler = _load_module(
        AVX / "lambdas" / "api-avx-investigations" / "handler.py", "_avx_handler")
    assert _mk.PATTERN_ID_RE.pattern == avx_handler._PATTERN_ID_RE.pattern


@needs_avx
def test_lock_prefix_matches_avx():
    avx_handler = _load_module(
        AVX / "lambdas" / "api-avx-investigations" / "handler.py", "_avx_handler2")
    assert _mk.LOCK_PREFIX == avx_handler._LOCK_PFX


@needs_avx
def test_failure_sentence_matches_avx():
    avx_handler = _load_module(
        AVX / "lambdas" / "api-avx-investigations" / "handler.py", "_avx_handler3")
    assert _mk.FAILURE_SENTENCE == avx_handler._FAILURE_SENTENCE


@needs_avx
def test_population_id_and_quality_agent_match_avx():
    avx_write = _load_module(AVX / "agents" / "fi_quality" / "write.py", "_avx_fq_write2")
    assert _mk.POPULATION_ID == avx_write.POPULATION_ID
    assert _mk.QUALITY_AGENT == avx_write.AGENT_ID


@needs_avx
def test_stale_limits_match_avx_defaults():
    avx_write = _load_module(AVX / "agents" / "fi_quality" / "write.py", "_avx_fq_write3")
    # AVX reads env; compare default values (env unset → 900+60 and 7200)
    assert _mk.STALE_RUNNING_AGE_SECONDS == int(os.environ.get("TIER2_FUNCTION_TIMEOUT_SECONDS", "900")) + 60
    assert _mk.STALE_QUEUED_AGE_SECONDS == int(os.environ.get("TIER2_STALE_QUEUED_AGE_SECONDS", "7200"))
    assert _mk.STALE_RUNNING_AGE_SECONDS == avx_write._STALE_RUNNING_AGE_SECONDS
    assert _mk.STALE_QUEUED_AGE_SECONDS == avx_write._STALE_QUEUED_AGE_SECONDS


def test_completed_live_days_literal():
    """Pin COMPLETED_LIVE_DAYS; cross-repo half checks AVX _EXPIRY_DAYS."""
    assert _mk.COMPLETED_LIVE_DAYS == 7


@needs_avx
def test_completed_live_days_matches_avx():
    """N6: CMS's 7-day window must equal AVX's _EXPIRY_DAYS so pattern detail agrees
    with what AVX does when the caller POSTs /investigations."""
    avx_write = _load_module(AVX / "agents" / "fi_quality" / "write.py", "_avx_fq_write4")
    assert _mk.COMPLETED_LIVE_DAYS == avx_write._EXPIRY_DAYS


def test_failure_reason_re_matches_main_api():
    """A-W6: maker.FAILURE_REASON_RE pattern must equal main_api's fi_action_queue.FAILURE_REASON_RE."""
    import importlib.util  # noqa: PLC0415
    import sys  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415
    fi_queue_path = (
        Path(__file__).parents[3]
        / "modules" / "cms_ui" / "source" / "handlers" / "main_api" / "fi_action_queue.py"
    )
    spec = importlib.util.spec_from_file_location("_fi_action_queue", fi_queue_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_fi_action_queue"] = mod
    spec.loader.exec_module(mod)
    assert _mk.FAILURE_REASON_RE.pattern == mod.FAILURE_REASON_RE.pattern, (
        "maker.FAILURE_REASON_RE diverged from fi_action_queue.FAILURE_REASON_RE"
    )
