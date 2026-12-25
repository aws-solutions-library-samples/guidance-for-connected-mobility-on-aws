"""FI overview queue contract: one corpus, full and top views, Stage A.

Issue 2026-10-24-fi-queue-incomplete-carshare, overview-followup.
tests-frontend.md Stage A (item 1).

Builds ONE corpus; calls the real route for view=full and view=top; compares
``{"full": ..., "top": ...}`` with the JSON at
``frontend/src/components/fleet-intelligence/overview/overviewQueueContract.json``.

Run from ``modules/cms_ui/source/handlers/main_api/``::

    python3 -m pytest test_fi_action_queue_overview_contract.py -v

Set REGENERATE_OVERVIEW_QUEUE_CONTRACT=1 to (re)write the JSON::

    REGENERATE_OVERVIEW_QUEUE_CONTRACT=1 python3 -m pytest \\
        test_fi_action_queue_overview_contract.py::TestOverviewQueueContract::test_contract -v
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from decimal import Decimal
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

from test_fi_action_queue import (  # noqa: E402 — stubs set up by that module
    NOW, OPERATOR_A, DROP,
    finding, health, decision, tables, get_queue, q,
)

# Contract JSON path relative to this file.
# main_api/ → handlers/ → source/ → frontend/src/components/fleet-intelligence/overview/
_HERE = Path(__file__).parent
CONTRACT_PATH = (
    _HERE
    / "../../frontend/src/components/fleet-intelligence/overview/overviewQueueContract.json"
).resolve()


# ── Corpus helpers ───────────────────────────────────────────────────────────

def _cost(fid: str, value, severity: str, computed_at: str,
          action_kind: str = "acknowledge_only") -> dict:
    """Pending cost finding with an explicit value (or None → key absent)."""
    rec: dict = {"action_kind": action_kind, "target_system": "none", "parameters": {}}
    if value is not None:
        rec["estimated_value_usd"] = Decimal(str(value))
    return finding(fid, "FLEET-A",
                   finding_kind="fleet.cost.anomaly",
                   agent_id="agent-fi-cost",
                   severity=severity,
                   computed_at=computed_at,
                   recommended_action=rec)


def _warranty(fid: str, value, severity: str, computed_at: str,
              action_kind: str = "acknowledge_only") -> dict:
    """Pending warranty finding with an explicit value (or None → key absent)."""
    rec: dict = {"action_kind": action_kind, "target_system": "none", "parameters": {}}
    if value is not None:
        rec["estimated_value_usd"] = Decimal(str(value))
    return finding(fid, "FLEET-A",
                   finding_kind="fleet.warranty.claim_candidate",
                   agent_id="agent-fi-recall-warranty",
                   severity=severity,
                   computed_at=computed_at,
                   recommended_action=rec)


def _build_corpus():
    """One corpus meeting every Stage A requirement.

    - Two features (cost, warranty) with awaiting items at every priority.
    - Values exact in IEEE 754: 40, 12.5, -3.25, 0; one item with value absent.
    - Operator-required kind from q.NEVER_AUTO_APPROVED: submit_warranty_claim (G3).
    - Two agents (agent-fi-cost, agent-fi-recall-warranty) plus COST-NOAG (no agent_id).
    - One informational item (INFO-HEALTH).
    - One decided item (COST-DECIDED, queueStatus=executed — not awaiting).
    - 26 awaiting items total (> q.TOP_ITEMS = 25).

    Timestamps are all distinct so the priority + newest-first sort is deterministic.
    """
    rows = [
        # ── Critical (p0) ─────────────────────────────────────────────────
        _cost("COST-CRIT", 40, "p0", "2026-10-03T15:59:00Z"),
        # Operator-required via G3 (submit_warranty_claim)
        _warranty("WART-CRIT", 40, "p0", "2026-10-03T15:58:00Z",
                  action_kind="submit_warranty_claim"),

        # ── High (attention) ──────────────────────────────────────────────
        _cost("COST-HIGH", Decimal("12.5"), "attention", "2026-10-03T15:57:00Z"),
        # Item with no agent_id key (agent_id=DROP removes the field)
        finding("COST-NOAG", "FLEET-A",
                finding_kind="fleet.cost.anomaly",
                agent_id=DROP,
                severity="attention",
                computed_at="2026-10-03T15:56:00Z",
                recommended_action={"action_kind": "acknowledge_only",
                                    "target_system": "none",
                                    "parameters": {},
                                    "estimated_value_usd": Decimal("40")}),
        _warranty("WART-HIGH", Decimal("12.5"), "attention", "2026-10-03T15:55:00Z"),

        # ── Medium (soon) ─────────────────────────────────────────────────
        _cost("COST-MED", Decimal("-3.25"), "soon", "2026-10-03T15:54:00Z"),
        _warranty("WART-MED", None, "soon", "2026-10-03T15:53:00Z"),  # missing → unvalued
    ]

    # 17 extra warranty medium items to push total awaiting past q.TOP_ITEMS (25)
    for i in range(17):
        rows.append(_warranty(f"WART-EX-{i:02d}", Decimal("10"), "soon",
                               f"2026-10-03T15:{52 - i:02d}:00Z"))

    rows += [
        # ── Low (other severity) ──────────────────────────────────────────
        _cost("COST-LOW", Decimal("0"), "other", "2026-10-03T15:35:00Z"),
        _warranty("WART-LOW", Decimal("0"), "other", "2026-10-03T15:34:00Z"),

        # ── Informational (health — not awaiting) ─────────────────────────
        health("INFO-HEALTH", "FLEET-A", computed_at="2026-10-03T15:33:00Z"),

        # ── Decided (completed action → queueStatus=executed, not awaiting) ─
        _cost("COST-DECIDED", Decimal("40"), "attention", "2026-10-03T15:32:00Z"),
    ]

    actions = [
        decision("COST-DECIDED", "FLEET-A", status="completed", decision_="approved"),
    ]
    return rows, actions


# ── Test ─────────────────────────────────────────────────────────────────────

class TestOverviewQueueContract(unittest.TestCase):
    """Byte-for-byte contract between the Python route and the frontend JSON fixture.

    Corpus: 26 awaiting items (5 cost + 21 warranty), 1 informational, 1 decided.
    view=full: all 28 shown items; view=top: top 25 awaiting by priority + newest.
    """

    @classmethod
    def setUpClass(cls):
        rows, acts = _build_corpus()
        # Build two separate DDB instances so the query calls don't interfere.
        ddb_f = tables(rows, acts)
        ddb_t = tables(rows, acts)
        status_f, full = get_queue(OPERATOR_A, ddb_f)
        status_t, top = get_queue(OPERATOR_A, ddb_t, view="top")
        assert status_f == 200, (status_f, full)
        assert status_t == 200, (status_t, top)
        cls.full = full
        cls.top = top
        cls.contract_text = json.dumps({"full": full, "top": top}, indent=2, sort_keys=True) + "\n"

    # ── Contract match ────────────────────────────────────────────────────

    def test_contract(self):
        """JSON contract matches the route; set REGENERATE_OVERVIEW_QUEUE_CONTRACT=1 to update."""
        regen = os.environ.get("REGENERATE_OVERVIEW_QUEUE_CONTRACT") == "1"
        if regen:
            CONTRACT_PATH.parent.mkdir(parents=True, exist_ok=True)
            CONTRACT_PATH.write_text(self.contract_text)
            self.skipTest("Contract regenerated — run without REGENERATE flag to verify")
        self.assertTrue(
            CONTRACT_PATH.exists(),
            f"Contract not found at {CONTRACT_PATH}; run with REGENERATE_OVERVIEW_QUEUE_CONTRACT=1",
        )
        self.assertEqual(self.contract_text, CONTRACT_PATH.read_text(),
                         "Contract mismatch; regenerate with REGENERATE_OVERVIEW_QUEUE_CONTRACT=1")

    # ── Structural checks on the corpus responses ─────────────────────────

    def test_top_has_top_items_cut_from_26_awaiting(self):
        self.assertEqual(len(self.top["items"]), q.TOP_ITEMS)
        self.assertEqual(self.top["itemsTotal"], 26)

    def test_full_has_all_shown_items_including_non_pending(self):
        ids = {i["findingId"] for i in self.full["items"]}
        # All 26 awaiting + the decided item + the informational health item
        self.assertIn("COST-DECIDED", ids)
        self.assertIn("INFO-HEALTH", ids)
        self.assertEqual(len(self.full["items"]), 28)

    def test_top_order_is_priority_then_newest(self):
        ids = [i["findingId"] for i in self.top["items"]]
        # Critical (p0): newest first
        self.assertEqual(ids[:2], ["COST-CRIT", "WART-CRIT"])
        # High (attention): newest first
        self.assertEqual(ids[2:5], ["COST-HIGH", "COST-NOAG", "WART-HIGH"])
        # Medium (soon): 19 items newest first
        medium_ids = ids[5:24]
        self.assertIn("COST-MED", medium_ids)
        self.assertIn("WART-MED", medium_ids)
        # 25th item = first low (COST-LOW newer than WART-LOW)
        self.assertEqual(ids[24], "COST-LOW")
        # WART-LOW is item 26 — excluded from top
        self.assertNotIn("WART-LOW", ids)

    def test_awaiting_byPriority_in_full_and_top(self):
        for label, body in (("full", self.full), ("top", self.top)):
            bf = body["summary"]["byFeature"]
            for feat in ("cost", "warranty"):
                self.assertIn("awaiting", bf[feat], f"{label}/{feat}")
                bp = bf[feat]["awaiting"]["byPriority"]
                self.assertIn("critical", bp, f"{label}/{feat}")
                self.assertIn("high", bp, f"{label}/{feat}")
                self.assertIn("medium", bp, f"{label}/{feat}")

    def test_full_and_top_awaiting_summary_agree(self):
        # top skips informational rows so total/informational differ; awaitingDecision
        # and byFeature[*].awaiting (the overview-relevant counts) must be identical.
        self.assertEqual(self.full["summary"]["awaitingDecision"],
                         self.top["summary"]["awaitingDecision"])
        for feat in ("cost", "warranty"):
            self.assertEqual(self.full["summary"]["byFeature"][feat]["awaiting"],
                             self.top["summary"]["byFeature"][feat]["awaiting"])

    def test_operator_required_count(self):
        # Only WART-CRIT (submit_warranty_claim) is operator-required.
        aw = self.full["summary"]["byFeature"]["warranty"]["awaiting"]
        self.assertEqual(aw["operatorRequired"], 1)

    def test_no_agent_id_item_makes_null_in_agent_ids(self):
        aw_cost = self.full["summary"]["byFeature"]["cost"]["awaiting"]
        self.assertIn(None, aw_cost["agentIds"])

    def test_unvalued_count_for_wart_med_missing_value(self):
        aw_warranty = self.full["summary"]["byFeature"]["warranty"]["awaiting"]
        self.assertEqual(aw_warranty["unvalued"], 1)

    def test_positive_value_usd_excludes_negatives(self):
        aw_cost = self.full["summary"]["byFeature"]["cost"]["awaiting"]
        # COST-MED has value=-3.25; positiveValueUsd should NOT include it
        # Positive cost items: COST-CRIT(40) + COST-HIGH(12.5) + COST-NOAG(40) = 92.5
        self.assertAlmostEqual(aw_cost["positiveValueUsd"], 92.5, places=5)


if __name__ == "__main__":
    unittest.main()
