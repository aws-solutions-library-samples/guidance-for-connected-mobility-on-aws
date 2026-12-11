"""FI Action Queue ``view=page`` — decision 10 backend pin.

Spec: decisions.md 2026-10-28 ~17:50Z decision 10.

Property under test:
  A decided item on a *page* carries ``decidedByName``; Cognito lookups cover
  only the page's items, not the whole matching ``shown`` set; group members
  (in ``groups[].members``) carry no ``decidedByName``.

Mutation (M10):
  Change ``for _g7_item in items:`` to ``for _g7_item in shown:`` on the line
  that builds ``_g7_subs_seq`` in the G7 name-resolution block.
  This would cause off-page items' Cognito subs to be looked up, leaking the
  extra lookups into a test that tracks ``cog.looked_up_subs``.

The test may pass already (C1 implemented ``view=page`` correctly);
run the mutation on an archive copy to verify it is caught.

Run from ``modules/cms_ui/source/handlers/main_api/``::

    nice -n 19 python3 -m pytest test_fi_action_queue_page_pin.py -v -p no:cacheprovider

Mutation procedure (never write in the worktree):
    cp fi_action_queue.py /tmp/fi_aq_mutant.py
    # Apply M10: swap 'items' for 'shown' in the _g7_subs_seq loop
    sed -i '' 's/for _g7_item in items:/for _g7_item in shown:/' /tmp/fi_aq_mutant.py
    # Run against the mutant (add /tmp to sys.path before the normal import)
    python3 -c "
    import sys, importlib
    sys.path.insert(0, '/tmp')
    # shadow the real module
    import fi_action_queue as _orig
    import importlib.util, pathlib
    spec = importlib.util.spec_from_file_location('fi_action_queue', '/tmp/fi_aq_mutant.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.modules['fi_action_queue'] = mod
    "
    # (Easier: just run pytest with a monkeypatch that replaces the loop body —
    #  see TestDecision10Pin.test_M10_caught_by_mutation below.)
"""
from __future__ import annotations

import copy
import json
import os
import re
import sys
import types
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

# Reuse harness helpers from the main test and the decider-name test.
from test_fi_action_queue import (  # noqa: E402
    ADMIN, OPERATOR_A, OPERATOR_B,
    T_ACTIONS, T_FINDINGS, NOW, STAGE_ENV, TOKEN,
    caller, finding, decision, run_record, tables, get_queue, q, DROP,
)
from decimal import Decimal

# ── Valid UUID subs (no 12-digit runs) ──────────────────────────────────────
SUB_A = "aaaabbbb-0001-4001-8001-aabbccddeeff"
SUB_B = "bbbbcccc-0002-4002-8002-bbccddeeffaa"
SUB_C = "ccccdddd-0003-4003-8003-ccddee11ffaa"
SUB_D = "ddddeeee-0004-4004-8004-ddeeff22aabb"
SUB_E = "eeeeffff-0005-4005-8005-eeff3344bbcc"

NAME_A = "Alice Adams"
NAME_B = "Bob Brown"
NAME_C = "Carol Clark"
NAME_D = "Dave Davis"
NAME_E = "Eve Evans"

# ── MockCognito (same pattern as test_fi_action_queue_decider_name.py) ───────

class _MockCognito:
    """Records which subs were queried; answers from a names dict."""

    def __init__(self, names: dict[str, str | None]):
        self.names = names
        self.looked_up_subs: list[str] = []

    def list_users(self, *, UserPoolId: str, Filter: str, Limit: int = 1) -> dict:
        m = re.match(r'sub\s*=\s*"([^"]*)"', Filter)
        sub = m.group(1) if m else ""
        self.looked_up_subs.append(sub)
        name = self.names.get(sub)
        if name is None:
            return {"Users": []}
        return {
            "Users": [
                {
                    "Username": sub,
                    "Attributes": [{"Name": "name", "Value": name}],
                }
            ]
        }


def _get_page_with_cognito(c, ddb, cognito_mock, **query):
    """Call GET /actions?view=page … with an injected Cognito mock."""
    env = {**STAGE_ENV, "USER_POOL_ID": "us-east-1_EXAMPLE"}
    resp = q.route(
        method="GET",
        path=q.ACTIONS_PATH,
        query={"view": "page", **query},
        raw_body=None,
        headers={"Authorization": TOKEN},
        caller=c,
        dynamodb=ddb,
        environ=env,
        opener=None,   # no AVX calls needed for these read-only tests
        now=NOW,
        cognito=cognito_mock,
    )
    status = resp["statusCode"]
    body = json.loads(resp["body"]) if resp.get("body") else None
    return status, body


# ── Fixtures ────────────────────────────────────────────────────────────────

def _decided_fi(fid, fleet, sub, computed_at="2026-10-03T14:00:00Z"):
    """A decided FI finding with a known decided_by sub."""
    f = finding(fid, fleet, computed_at=computed_at)
    d = decision(
        fid, fleet,
        decided_by={"kind": "operator", "id": sub},
        status="completed",
        decision_="approved",
    )
    return f, d


def _make_recall(fid, fleet, campaign_id, dealer_id, vin):
    """A pending recall booking finding (not decided — no decided_by)."""
    ev = {"kind": "recall.item", "source": "avx",
          "value": {"campaign_id": campaign_id, "item": "main",
                    "slot": None, "attempt": 1},
          "computed_at": "2026-10-27T05:00:00Z", "provenance": "live", "vin": vin}
    rec = {"action_kind": "book_recall_service", "target_system": "dms",
           "parameters": {"dealer_id": dealer_id}, "estimated_value_usd": Decimal("0")}
    return finding(
        fid, fleet,
        finding_kind="fleet.recall.vehicle",
        agent_id="agent-fi-recall-warranty",
        recommended_action=rec,
        scope={"fleet_id": fleet, "vin": vin},
        evidence=[ev],
    )


# ── Test class ───────────────────────────────────────────────────────────────

class TestDecision10Pin(unittest.TestCase):
    """Decision 10: page-scoped name resolution and group-member anonymity."""

    def setUp(self):
        """Clear the name cache before each test."""
        q._NAME_CACHE.clear()

    # ── Pin 1: decided item on the page carries decidedByName ───────────────

    def test_page_item_with_decision_carries_decidedByName(self):
        """A decided item returned on the current page has decidedByName set."""
        f1, d1 = _decided_fi("FIND-P1", "FLEET-A", SUB_A, "2026-10-03T14:05:00Z")
        ddb = tables([f1], [d1])
        cog = _MockCognito({SUB_A: NAME_A})

        status, body = _get_page_with_cognito(OPERATOR_A, ddb, cog, limit=10)
        self.assertEqual(status, 200, body)

        page_items = body.get("items", [])
        decided = [i for i in page_items if i.get("decision")]
        self.assertGreater(len(decided), 0, "expected at least one decided item on the page")
        for item in decided:
            self.assertIn(
                "decidedByName", item["decision"],
                "decidedByName must be present on a page item's decision",
            )
        # Verify the name is actually resolved.
        item_p1 = next(i for i in page_items if i["findingId"] == "FIND-P1")
        self.assertEqual(item_p1["decision"]["decidedByName"], NAME_A)

    # ── Pin 2: off-page items do NOT cause Cognito lookups ──────────────────

    def test_off_page_items_do_not_cause_cognito_lookup(self):
        """Off-page items (on page 2 when viewing page 1) must NOT trigger name lookups.

        Corpus: 5 decided items; limit=2 → page 1 shows items 0-1, items 2-4 are off-page.
        The G7 loop must iterate over `items` (the 2-item page) not `shown` (all 5).
        Mutation M10 (loop over `shown`) would look up all 5 subs, which this test catches
        by asserting only 2 subs are looked up.
        """
        findings_list = []
        actions_list = []
        subs_by_pos = [SUB_A, SUB_B, SUB_C, SUB_D, SUB_E]
        names = {SUB_A: NAME_A, SUB_B: NAME_B, SUB_C: NAME_C, SUB_D: NAME_D, SUB_E: NAME_E}
        # Items sorted newest-first so positions are deterministic.
        for i, sub in enumerate(subs_by_pos):
            computed_at = f"2026-10-03T{14 + i // 60:02d}:{59 - i:02d}:00Z"
            f, d = _decided_fi(f"FIND-{i:02d}", "FLEET-A", sub, computed_at)
            findings_list.append(f)
            actions_list.append(d)

        ddb = tables(findings_list, actions_list)
        cog = _MockCognito(names)

        # Request page 1 (limit=2) → only the 2 on-page items' subs should be looked up.
        status, body = _get_page_with_cognito(OPERATOR_A, ddb, cog, limit=2)
        self.assertEqual(status, 200, body)

        page_items = body.get("items", [])
        self.assertEqual(len(page_items), 2, f"expected 2 items on page 1, got {len(page_items)}")

        page_subs = set()
        for item in page_items:
            dec = item.get("decision")
            if dec and dec.get("decidedByKind") in ("operator", "user"):
                # We don't have direct access to the raw sub, but we can check
                # the name was resolved for page items and NOT for off-page items.
                pass

        # The critical assertion: at most 2 Cognito lookups (one per page item).
        # M10 would cause 5 lookups (one per shown item).
        self.assertLessEqual(
            len(cog.looked_up_subs), 2,
            f"M10 caught: {len(cog.looked_up_subs)} lookups performed, expected ≤2; "
            f"subs queried: {cog.looked_up_subs!r}",
        )

        # Off-page subs must not have been looked up.
        off_page_subs = subs_by_pos[2:]  # positions 2-4 are off-page
        for sub in off_page_subs:
            self.assertNotIn(
                sub, cog.looked_up_subs,
                f"off-page sub {sub!r} was looked up (M10 defect)",
            )

    # ── Pin 3: group members carry no decidedByName ──────────────────────────

    def test_recall_group_members_carry_no_decidedByName(self):
        """Items in groups[].members must NOT expose decidedByName.

        Members are not included in ``items``, so the G7 name-resolution loop
        (which iterates ``items``) must never touch them.

        Structural note (decisions.md 2026-10-28 ~21:45Z, FC4 item 5):
        This test cannot fail as written because it is a structural guarantee,
        not a mutation test.  The G7 loop iterates ``items`` (the page's
        item list).  Group members live in ``groups[].members`` and are never
        added to ``items``, so there is no code path that would give a member
        a ``decidedByName`` field.  A mutation that changed the loop target
        from ``items`` to ``shown`` (which is what Pin 2 / test M10 catches)
        still would not give a member a name: group members are new dicts
        built with a fixed field list (no ``decidedByName``), and they are all
        pending, so there is no decider to name.  (Grouped items are dropped
        from ``page_items``, not from ``shown``.)

        The test is kept as documentation of the contract and as an explicit
        check that no future refactor accidentally serialises group members
        through the G7 name-resolution path.
        """
        r1 = _make_recall("R-001", "FLEET-A", "MRD-2026-003", "dealer-X", "VIN-001")
        r2 = _make_recall("R-002", "FLEET-A", "MRD-2026-003", "dealer-X", "VIN-002")
        ddb = tables([r1, r2])
        cog = _MockCognito({})  # no names — lookup should not be attempted

        status, body = _get_page_with_cognito(OPERATOR_A, ddb, cog, limit=10)
        self.assertEqual(status, 200, body)

        groups = body.get("groups") or []
        recall_groups = [g for g in groups if g.get("groupType") == "recall_booking"]
        self.assertGreater(len(recall_groups), 0, "expected at least one recall group")

        for group in recall_groups:
            for member in group.get("members", []):
                self.assertNotIn(
                    "decidedByName", member,
                    f"group member {member.get('findingId')!r} must not carry decidedByName",
                )

    # ── Decision 4 VIN rule: grouped items excluded from items whatever the VIN ─

    def test_vin_query_grouped_items_excluded_from_items(self):
        """Decision 4 (decisions.md 2026-10-28 ~17:50Z): with a vin= query, recall
        group members are never returned in ``items`` regardless of whether their
        VINs match the query.

        Corpus: two recall members — R-001 with VIN-001 (matches vin=VIN-001) and
        R-002 with VIN-002 (does not match).  Both belong to the same recall group.

        Property under test:
          * Neither R-001 nor R-002 appears in ``items``.
          * The recall group still appears in ``groups`` (groups are computed before
            the VIN filter and carry all members).
          * ``itemsTotal`` counts only non-grouped, VIN-matching items (= 0 here).

        Mutation to catch (run on an archive copy):
          Remove the ``and i["findingId"] not in grouped_ids`` clause from the
          ``page_items`` list comprehension in fi_action_queue.py.  That would cause
          R-001 (VIN-001 matches) to appear in ``items``, breaking assertion (a).
        """
        r1 = _make_recall("R-001", "FLEET-A", "MRD-2026-003", "dealer-X", "VIN-001")
        r2 = _make_recall("R-002", "FLEET-A", "MRD-2026-003", "dealer-X", "VIN-002")
        ddb = tables([r1, r2])
        cog = _MockCognito({})

        # VIN query matches R-001 but NOT R-002.
        status, body = _get_page_with_cognito(
            OPERATOR_A, ddb, cog, limit=10, vin="VIN-001",
        )
        self.assertEqual(status, 200, body)

        items = body.get("items", [])
        groups = body.get("groups") or []
        items_total = body.get("itemsTotal", -1)

        item_ids = {i["findingId"] for i in items}

        # (a) Grouped members must NOT appear in items, even when VIN matches.
        self.assertNotIn(
            "R-001", item_ids,
            "recall group member R-001 (VIN matches) must not appear in items — "
            "grouped items are excluded from items whatever the VIN",
        )
        self.assertNotIn(
            "R-002", item_ids,
            "recall group member R-002 (VIN does not match) must not appear in items",
        )

        # (b) The recall group must still appear in groups with both members.
        recall_groups = [g for g in groups if g.get("groupType") == "recall_booking"]
        self.assertGreater(
            len(recall_groups), 0,
            "recall group must appear in groups even with a VIN query "
            "(groups are computed before the VIN filter)",
        )
        all_member_ids = {
            m["findingId"]
            for g in recall_groups
            for m in g.get("members", [])
        }
        self.assertIn("R-001", all_member_ids, "R-001 must be in groups[].members")
        self.assertIn("R-002", all_member_ids, "R-002 must be in groups[].members")

        # (c) itemsTotal counts only non-grouped items that pass the VIN filter.
        # With only two recall members (both grouped), itemsTotal must be 0.
        self.assertEqual(
            items_total, 0,
            f"itemsTotal must be 0 (all matching items are grouped); got {items_total}",
        )


if __name__ == "__main__":
    unittest.main()
