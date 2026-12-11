"""Tests for the three FI agents' run status and FEATURE_AGENTS component completeness.

Every agent in FEATURE_AGENTS must have at least one component so agent_runs() can
return state="ran" when a run record exists (T1.1 acceptance criteria).

Run from modules/cms_ui/source/handlers/main_api/::

    python3 -m pytest test_fi_action_queue_agents.py -q
"""
from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fi_action_queue as q  # noqa: E402

# Fixed "now": 2026-10-03 15:00 UTC — well within the 27 h daily staleness window
# for runs started at 2026-10-03 12:00 UTC.
NOW = datetime(2026, 10, 3, 15, 0, 0, tzinfo=timezone.utc)


class _FakeRunsTable:
    """Minimal fake for the AVX agent-runs table.

    Answers query(pk=agent_component=<agent>#<component>) with matching rows,
    ignoring Limit so the caller's own Limit=1 slice still works via items[0].
    """

    def __init__(self, *rows):
        self.items = list(rows)

    def query(self, *, KeyConditionExpression, ExpressionAttributeNames,
              ExpressionAttributeValues, ScanIndexForward=True, Limit=None, **_):
        pk_val = ExpressionAttributeValues.get(":pk")
        rows = [i for i in self.items if i.get(q.RUNS_PK) == pk_val]
        if not ScanIndexForward:
            rows = sorted(rows, key=lambda r: r.get(q.RUNS_SK, ""), reverse=True)
        return {"Items": rows[:Limit] if Limit else rows}


def _run_record(agent_id: str, component: str,
                started: str = "2026-10-03T12:00:00Z") -> dict:
    return {
        q.RUNS_PK: f"{agent_id}#{component}",
        q.RUNS_SK: started,
        "started_at": started,
        "finished_at": started,
        "status": "completed",
    }


# ── Completeness ────────────────────────────────────────────────────────────

class TestFeatureAgentCompleteness(unittest.TestCase):
    """Every agent referenced by FEATURE_AGENTS must have at least one component."""

    def test_every_feature_agent_has_at_least_one_component(self):
        """Red until AGENTS gets cost/recall/warranty/rebalance components (T1.1)."""
        missing = []
        for feature, agent_ids in q.FEATURE_AGENTS.items():
            for agent_id in agent_ids:
                _, components = q.AGENTS[agent_id]
                if not components:
                    missing.append((feature, agent_id))
        self.assertFalse(
            missing,
            "Agents with no components (agent_runs always says never_ran): "
            + ", ".join(f"{a} for {f}" for f, a in missing),
        )


# ── agent_runs() for cost ────────────────────────────────────────────────────

class TestAgentRunsCost(unittest.TestCase):
    def test_ran_when_record_exists(self):
        """agent_runs returns state=ran for cost when a run record is present."""
        table = _FakeRunsTable(_run_record("agent-fi-cost", "cost"))
        out = q.agent_runs(table, ["agent-fi-cost"], NOW)
        self.assertEqual(out[0]["state"], "ran")
        self.assertEqual(out[0]["components"][0]["state"], "ran")
        self.assertEqual(out[0]["components"][0]["component"], "cost")

    def test_never_ran_when_no_record(self):
        table = _FakeRunsTable()
        out = q.agent_runs(table, ["agent-fi-cost"], NOW)
        self.assertEqual(out[0]["state"], "never_ran")


# ── agent_runs() for recall-warranty ────────────────────────────────────────

class TestAgentRunsRecallWarranty(unittest.TestCase):
    def test_ran_when_both_records_exist(self):
        table = _FakeRunsTable(
            _run_record("agent-fi-recall-warranty", "recall"),
            _run_record("agent-fi-recall-warranty", "warranty"),
        )
        out = q.agent_runs(table, ["agent-fi-recall-warranty"], NOW)
        self.assertEqual(out[0]["state"], "ran")
        comps = {c["component"]: c for c in out[0]["components"]}
        self.assertEqual(comps["recall"]["state"], "ran")
        self.assertEqual(comps["warranty"]["state"], "ran")

    def test_never_ran_when_no_records(self):
        table = _FakeRunsTable()
        out = q.agent_runs(table, ["agent-fi-recall-warranty"], NOW)
        self.assertEqual(out[0]["state"], "never_ran")
        comps = {c["component"]: c for c in out[0]["components"]}
        self.assertEqual(comps["recall"]["state"], "never_ran")
        self.assertEqual(comps["warranty"]["state"], "never_ran")


# ── agent_runs() for rebalancing ─────────────────────────────────────────────

class TestAgentRunsRebalancing(unittest.TestCase):
    def test_ran_when_record_exists(self):
        """AVX writes the run record under agent-fi-rebalancing#rebalance (not #rebalancing)."""
        table = _FakeRunsTable(_run_record("agent-fi-rebalancing", "rebalance"))
        out = q.agent_runs(table, ["agent-fi-rebalancing"], NOW)
        self.assertEqual(out[0]["state"], "ran")
        self.assertEqual(out[0]["components"][0]["component"], "rebalance")

    def test_never_ran_when_no_record(self):
        table = _FakeRunsTable()
        out = q.agent_runs(table, ["agent-fi-rebalancing"], NOW)
        self.assertEqual(out[0]["state"], "never_ran")
