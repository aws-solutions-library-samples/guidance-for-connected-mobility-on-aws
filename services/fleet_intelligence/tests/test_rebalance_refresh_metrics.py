"""EMF metrics record emitted by the rebalance refresh task.

Pins the key set, Stage dimension value, and succeeded/failed values
using the constants from rebalance_refresh, so a rename on either side
or a swap of the two aliases fails here.

Mutants caught:
  b2-own-stage-member  — record "Stage" → "StageName": set(record) mismatch
  b2-alias-swap        — SUCCEEDED/FAILED aliases swapped: record[_S]==1 fails
"""
from __future__ import annotations

import json
import os
import sys

import pytest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from services.fleet_intelligence import index, rebalance_refresh  # noqa: E402

# Read the metric names from the constants, not by copying them — a rename
# on either side will cause a test failure on its own assertion.
_S = rebalance_refresh.METRIC_REBALANCE_REFRESH_SUCCEEDED
_F = rebalance_refresh.METRIC_REBALANCE_REFRESH_FAILED


@pytest.fixture
def stage_env(monkeypatch):
    monkeypatch.setenv("ADP_STAGE", "staging")


def _records(captured: str) -> list[dict]:
    """Every stdout line that is an EMF record."""
    out = []
    for line in captured.splitlines():
        if "CloudWatchMetrics" in line:
            out.append(json.loads(line))
    return out


def test_succeeded_emits_correct_key_set_and_values(stage_env, capsys):
    index._emit_rebalance_refresh_metrics(succeeded=True)
    (record,) = _records(capsys.readouterr().out)
    assert set(record) == {"_aws", "Stage", _S, _F}
    assert record["Stage"] == "staging"
    assert record[_S] == 1
    assert record[_F] == 0


def test_failure_emits_correct_key_set_and_values(stage_env, capsys):
    index._emit_rebalance_refresh_metrics(succeeded=False)
    (record,) = _records(capsys.readouterr().out)
    assert set(record) == {"_aws", "Stage", _S, _F}
    assert record["Stage"] == "staging"
    assert record[_S] == 0
    assert record[_F] == 1
