"""FI Agent activity paged view — task T1.1.

Spec: .kiro/specs/2026-10-29-fi-agent-activity-paging/spec.md D1, D2

Properties (RED on fb32639bc for new behaviour, GREEN for kept):
  * D1: findings query for view=activity carries a ProjectionExpression
    whose resolved attribute set EQUALS the D1 set (set equality, not contains).
  * D2: paged view — limit/cursor/eventType params; nextCursor in every response.
  * Walk at limits 1, 7 and 200 over a fixture with 3-way at-tie inside one fleet
    and cross-fleet ties, decided/status events sharing an at; tied rows returned
    by the fake in both orders — concatenated pages equal the full sorted feed,
    no loss, no repeat, nextCursor null on the last page.
  * activityTotal constant across pages; equals full event count after eventType filter.
  * eventType filter: recommended/decided/status; unknown value → 400 invalid_filter.
  * cursor from another fleet set or eventType filter → 400 invalid_cursor.
  * Decider names looked up only for decided events on the returned page.
  * D5: response shape — view=full, view=summary, view=page keys present and correct.

Mutations checked in T2.1 and recorded in be-notes.md.

Run from modules/cms_ui/source/handlers/main_api/::

    python -m pytest test_fi_activity_page.py -q -p no:cacheprovider
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from decimal import Decimal
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_fi_action_queue import (  # noqa: E402
    ADMIN, NOW, OPERATOR_A, OPERATOR_B, T_ACTIONS, T_FINDINGS,
    caller, finding, health, decision, entry, run_record,
    tables, get_queue, q, DROP, STAGE_ENV, TOKEN,
)
from test_fi_action_queue_decider_name import _MockCognito  # noqa: E402

# ── D1 attribute set ──────────────────────────────────────────────────────────
ACTIVITY_PROJECTION_ATTRS = frozenset({
    "finding_id", "headline", "computed_at", "agent_id", "agent_version",
    "finding_kind", "fleet_id", "recommended_action", "expires_at", "location", "severity",
})

# ── Helpers ───────────────────────────────────────────────────────────────────

class ProjectionCapturingTable:
    """Wraps FakeTable; forwards query() including ProjectionExpression, records both."""
    def __init__(self, inner):
        self._inner = inner
        self.recorded_queries = []

    def query(self, **kwargs):
        self.recorded_queries.append(dict(kwargs))
        return self._inner.query(**kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _wrap_findings(ddb):
    """Replace ddb's findings table with a ProjectionCapturingTable; return the wrapper."""
    inner = ddb.tables[T_FINDINGS]
    cap = ProjectionCapturingTable(inner)
    ddb.tables[T_FINDINGS] = cap
    return cap


def _resolve_projection_attrs(recorded_queries):
    """Resolve attribute names from ProjectionExpression + ExpressionAttributeNames."""
    attrs = set()
    for kw in recorded_queries:
        proj = kw.get("ProjectionExpression")
        if proj is None:
            continue
        names_map = kw.get("ExpressionAttributeNames") or {}
        for token in proj.split(","):
            token = token.strip()
            attrs.add(names_map[token] if token.startswith("#") else token)
    return attrs


def get_activity(c, ddb, **query):
    status, body = get_queue(c, ddb, view="activity", **query)
    assert status == 200, (status, body)
    return body


def all_activity_pages(c, ddb, limit=10, **query):
    events, cursor, pages = [], None, 0
    while True:
        kw = {"limit": limit, **query}
        if cursor:
            kw["cursor"] = cursor
        body = get_activity(c, ddb, **kw)
        events.extend(body["activity"])
        cursor = body.get("nextCursor")
        pages += 1
        if not cursor or pages > 500:
            break
    return events, pages


# ── Fixture helpers ───────────────────────────────────────────────────────────

def _fi(fid, fleet="FLEET-A", computed_at="2026-10-29T10:00:00Z", **over):
    defaults = dict(
        finding_kind="fleet.cost.anomaly", agent_id="agent-fi-cost",
        recommended_action={"action_kind": "acknowledge_only", "target_system": "none",
                            "parameters": {}, "estimated_value_usd": Decimal("40")},
    )
    defaults.update(over)
    return finding(fid, fleet, computed_at=computed_at, **defaults)


def _dec(fid, fleet="FLEET-A", at="2026-10-29T10:00:00Z", trail=(), **over):
    """Decision action for fid created at `at`."""
    return decision(fid, fleet, created_at=at, updated_at=at, trail=trail, **over)


def _ent(at="2026-10-29T10:00:00Z", to_status="executed", **over):
    return entry(to_status, at=at, **over)


# ── 1. Parameter validation ───────────────────────────────────────────────────

class TestActivityParams(unittest.TestCase):

    def test_view_activity_returns_200(self):
        status, body = get_queue(OPERATOR_A, tables([_fi("F1")]), view="activity")
        self.assertEqual(status, 200)

    # ---- NEW behaviour: nextCursor key in response ----

    def test_next_cursor_key_present(self):
        """NEW: view=activity response always contains nextCursor."""
        status, body = get_queue(OPERATOR_A, tables([_fi("F1")]), view="activity")
        self.assertEqual(status, 200)
        self.assertIn("nextCursor", body)

    def test_next_cursor_null_when_all_fit(self):
        rows = [_fi(f"F{i}", computed_at=f"2026-10-29T{10+i:02d}:00:00Z") for i in range(3)]
        body = get_activity(OPERATOR_A, tables(rows), limit=100)
        self.assertIsNone(body["nextCursor"])

    def test_next_cursor_not_null_when_overflow(self):
        rows = [_fi(f"F{i:03d}", computed_at=f"2026-10-29T10:{i:02d}:00Z") for i in range(5)]
        body = get_activity(OPERATOR_A, tables(rows), limit=2)
        self.assertIsNotNone(body["nextCursor"])

    # ---- limit validation ----

    def test_limit_default_100(self):
        """No limit → default 100; gets exactly the first 100 of a full walk."""
        rows = [_fi(f"F{i:03d}",
                    computed_at=f"2026-10-29T{10 + i // 60:02d}:{i % 60:02d}:00Z")
                for i in range(150)]
        ddb = tables(rows)
        body = get_activity(OPERATOR_A, ddb)
        self.assertEqual(len(body["activity"]), 100, "default limit must be exactly 100")
        self.assertIsNotNone(body.get("nextCursor"),
                             "150 events with default limit → nextCursor must be non-null")
        full_events, _ = all_activity_pages(OPERATOR_A, ddb, limit=1)
        self.assertEqual(
            [e["findingId"] for e in body["activity"]],
            [e["findingId"] for e in full_events[:100]],
            "default-limit page must equal the first 100 events of a per-event walk",
        )

    def test_limit_1_returns_1_event(self):
        rows = [_fi("F1"), _fi("F2")]
        body = get_activity(OPERATOR_A, tables(rows), limit=1)
        self.assertEqual(len(body["activity"]), 1)
        self.assertIsNotNone(body.get("nextCursor"))

    def test_limit_200_accepted(self):
        status, _ = get_queue(OPERATOR_A, tables([_fi("F1")]), view="activity", limit=200)
        self.assertEqual(status, 200)

    def test_limit_0_is_400_invalid_limit(self):
        status, body = get_queue(OPERATOR_A, tables([_fi("F1")]), view="activity", limit=0)
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "invalid_limit")

    def test_limit_201_is_400_invalid_limit(self):
        status, body = get_queue(OPERATOR_A, tables([_fi("F1")]), view="activity", limit=201)
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "invalid_limit")

    def test_limit_non_integer_is_400(self):
        status, body = get_queue(OPERATOR_A, tables([_fi("F1")]), view="activity", limit="bad")
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "invalid_limit")

    # ---- eventType validation ----

    def test_event_type_recommended_accepted(self):
        status, _ = get_queue(OPERATOR_A, tables([_fi("F1")]), view="activity",
                               eventType="recommended")
        self.assertEqual(status, 200)

    def test_event_type_decided_status_csv_accepted(self):
        status, _ = get_queue(OPERATOR_A, tables([_fi("F1")]), view="activity",
                               eventType="decided,status")
        self.assertEqual(status, 200)

    def test_event_type_unknown_is_400_invalid_filter(self):
        status, body = get_queue(OPERATOR_A, tables([_fi("F1")]), view="activity",
                                  eventType="unknown_type")
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "invalid_filter")

    def test_event_type_empty_string_treated_as_all(self):
        """Empty eventType = no filter (all events)."""
        status, _ = get_queue(OPERATOR_A, tables([_fi("F1")]), view="activity",
                               eventType="")
        self.assertEqual(status, 200)

    # ---- cursor validation ----

    def test_garbage_cursor_is_400_invalid_cursor(self):
        status, body = get_queue(OPERATOR_A, tables([_fi("F1")]), view="activity",
                                  cursor="!!garbage!!")
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "invalid_cursor")

    def test_cursor_from_different_event_type_filter_is_400(self):
        rows = [_fi(f"F{i:03d}", computed_at=f"2026-10-29T10:{i:02d}:00Z") for i in range(5)]
        ddb = tables(rows)
        body1 = get_activity(OPERATOR_A, ddb, limit=2, eventType="recommended")
        cursor = body1.get("nextCursor")
        self.assertIsNotNone(cursor, "Need a cursor to test rejection")
        status, body = get_queue(OPERATOR_A, ddb, view="activity",
                                  limit=2, cursor=cursor, eventType="decided")
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "invalid_cursor")

    def test_cursor_from_different_fleet_scope_is_400(self):
        """Cursor minted for ADMIN all-fleets rejected by scoped OPERATOR_A."""
        rows = [_fi(f"F{i:03d}", computed_at=f"2026-10-29T10:{i:02d}:00Z") for i in range(5)]
        ddb = tables(rows)
        body1 = get_activity(ADMIN, ddb, limit=2)
        cursor = body1.get("nextCursor")
        self.assertIsNotNone(cursor, "Need a cursor to test rejection")
        status, body = get_queue(OPERATOR_A, ddb, view="activity",
                                  limit=2, cursor=cursor)
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "invalid_cursor")

    def test_cursor_invalid_when_feature_changes(self):
        """Cursor minted without feature filter is rejected when feature is added."""
        rows = [_fi(f"F{i:03d}", computed_at=f"2026-10-29T10:{i:02d}:00Z") for i in range(5)]
        ddb = tables(rows)
        body1 = get_activity(OPERATOR_A, ddb, limit=2)
        cursor = body1.get("nextCursor")
        self.assertIsNotNone(cursor, "Need a cursor to test rejection")
        status, body = get_queue(OPERATOR_A, ddb, view="activity",
                                  limit=2, cursor=cursor, feature="cost")
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "invalid_cursor")

    def test_cursor_invalid_when_status_changes(self):
        """Cursor minted without status filter is rejected when status is added."""
        rows = [_fi(f"F{i:03d}", computed_at=f"2026-10-29T10:{i:02d}:00Z") for i in range(5)]
        ddb = tables(rows)
        body1 = get_activity(OPERATOR_A, ddb, limit=2)
        cursor = body1.get("nextCursor")
        self.assertIsNotNone(cursor, "Need a cursor to test rejection")
        status, body = get_queue(OPERATOR_A, ddb, view="activity",
                                  limit=2, cursor=cursor, status="pending")
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "invalid_cursor")

    def test_cursor_invalid_when_location_changes(self):
        """Cursor minted without location filter is rejected when location is added."""
        rows = [_fi(f"F{i:03d}", computed_at=f"2026-10-29T10:{i:02d}:00Z") for i in range(5)]
        ddb = tables(rows)
        body1 = get_activity(OPERATOR_A, ddb, limit=2)
        cursor = body1.get("nextCursor")
        self.assertIsNotNone(cursor, "Need a cursor to test rejection")
        status, body = get_queue(OPERATOR_A, ddb, view="activity",
                                  limit=2, cursor=cursor, location="LOC123")
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "invalid_cursor")


# ── 2. Page walk ─────────────────────────────────────────────────────────────

class TestActivityWalk(unittest.TestCase):

    def _full_activity(self, c, ddb, **query):
        """Oracle: view=full activity list (up to MAX_ACTIVITY)."""
        status, body = get_queue(c, ddb, view="full", **query)
        self.assertEqual(status, 200)
        return body.get("activity", [])

    def test_walk_limit_1_no_loss_no_repeat(self):
        rows = [_fi(f"F{i:02d}", computed_at=f"2026-10-29T{14-i:02d}:00:00Z")
                for i in range(7)]
        ddb = tables(rows)
        events, pages = all_activity_pages(OPERATOR_A, ddb, limit=1)
        fids = [e["findingId"] for e in events]
        self.assertEqual(len(fids), 7, "items lost")
        self.assertEqual(len(set(fids)), 7, "duplicates")
        self.assertEqual(pages, 7)

    def test_walk_limit_1_order_matches_full(self):
        rows = [_fi(f"F{i:02d}", computed_at=f"2026-10-29T{14-i:02d}:00:00Z")
                for i in range(7)]
        ddb = tables(rows)
        events, _ = all_activity_pages(OPERATOR_A, ddb, limit=1)
        full = self._full_activity(OPERATOR_A, ddb)
        self.assertEqual([e["findingId"] for e in events],
                         [e["findingId"] for e in full])

    def test_walk_limit_7_no_loss_no_repeat(self):
        rows = [_fi(f"F{i:02d}", computed_at=f"2026-10-29T10:{19-i:02d}:00Z")
                for i in range(20)]
        ddb = tables(rows)
        events, _ = all_activity_pages(OPERATOR_A, ddb, limit=7)
        fids = [e["findingId"] for e in events]
        self.assertEqual(len(fids), 20)
        self.assertEqual(len(set(fids)), 20)

    def test_walk_limit_7_order_matches_full(self):
        rows = [_fi(f"F{i:02d}", computed_at=f"2026-10-29T10:{19-i:02d}:00Z")
                for i in range(20)]
        ddb = tables(rows)
        events, _ = all_activity_pages(OPERATOR_A, ddb, limit=7)
        full = self._full_activity(OPERATOR_A, ddb)
        self.assertEqual([e["findingId"] for e in events],
                         [e["findingId"] for e in full])

    def test_walk_limit_200_single_page(self):
        rows = [_fi(f"F{i:02d}", computed_at=f"2026-10-29T{14-i:02d}:00:00Z")
                for i in range(10)]
        ddb = tables(rows)
        events, pages = all_activity_pages(OPERATOR_A, ddb, limit=200)
        self.assertEqual(pages, 1)
        self.assertEqual(len(events), 10)

    def test_last_page_has_null_next_cursor(self):
        rows = [_fi(f"F{i}", computed_at=f"2026-10-29T{10+i:02d}:00:00Z") for i in range(5)]
        ddb = tables(rows)
        _, _ = all_activity_pages(OPERATOR_A, ddb, limit=3)
        # Walk again and check the last page
        cursor = None
        last_body = None
        for _ in range(20):
            kw = {"limit": 3}
            if cursor:
                kw["cursor"] = cursor
            last_body = get_activity(OPERATOR_A, ddb, **kw)
            cursor = last_body.get("nextCursor")
            if not cursor:
                break
        self.assertIsNotNone(last_body)
        self.assertIsNone(last_body["nextCursor"])

    def test_activity_total_constant_across_pages(self):
        rows = [_fi(f"F{i:03d}", computed_at=f"2026-10-29T10:{i:02d}:00Z")
                for i in range(10)]
        ddb = tables(rows)
        totals = []
        cursor = None
        for _ in range(20):
            kw = {"limit": 3}
            if cursor:
                kw["cursor"] = cursor
            body = get_activity(OPERATOR_A, ddb, **kw)
            totals.append(body["activityTotal"])
            cursor = body.get("nextCursor")
            if not cursor:
                break
        self.assertGreater(len(totals), 1, "Only one page — can't test constancy")
        self.assertEqual(len(set(totals)), 1, f"totals vary: {totals}")

    def test_activity_total_equals_full_count(self):
        rows = [_fi(f"F{i:02d}", computed_at=f"2026-10-29T{14-i:02d}:00:00Z")
                for i in range(8)]
        ddb = tables(rows)
        body_paged = get_activity(OPERATOR_A, ddb, limit=3)
        _, body_full = get_queue(OPERATOR_A, ddb, view="full")
        self.assertEqual(body_paged["activityTotal"], len(body_full["activity"]))

    # ---- 3-way at-tie within fleet ----

    def test_3way_at_tie_no_loss_no_repeat_limit_1(self):
        T = "2026-10-29T10:00:00Z"
        rows = [_fi("F-TIE-A", computed_at=T), _fi("F-TIE-B", computed_at=T),
                _fi("F-TIE-C", computed_at=T)]
        ddb = tables(rows)
        events, pages = all_activity_pages(OPERATOR_A, ddb, limit=1)
        fids = [e["findingId"] for e in events]
        self.assertEqual(len(fids), 3)
        self.assertEqual(set(fids), {"F-TIE-A", "F-TIE-B", "F-TIE-C"})
        self.assertEqual(pages, 3)

    def test_3way_at_tie_sorted_by_finding_id_asc(self):
        T = "2026-10-29T10:00:00Z"
        rows = [_fi("F-TIE-C", computed_at=T), _fi("F-TIE-A", computed_at=T),
                _fi("F-TIE-B", computed_at=T)]
        ddb = tables(rows)
        events, _ = all_activity_pages(OPERATOR_A, ddb, limit=100)
        fids = [e["findingId"] for e in events]
        self.assertEqual(sorted(fids), fids, f"Not in findingId order: {fids}")

    def test_tie_order_independent_of_fake_insertion_order(self):
        """Same feed whether fake returns tied rows forward or backward."""
        T = "2026-10-29T10:00:00Z"
        rows_abc = [_fi("F-TIE-A", computed_at=T), _fi("F-TIE-B", computed_at=T),
                    _fi("F-TIE-C", computed_at=T)]
        rows_cba = [_fi("F-TIE-C", computed_at=T), _fi("F-TIE-B", computed_at=T),
                    _fi("F-TIE-A", computed_at=T)]
        events_abc, _ = all_activity_pages(OPERATOR_A, tables(rows_abc), limit=1)
        events_cba, _ = all_activity_pages(OPERATOR_A, tables(rows_cba), limit=1)
        self.assertEqual([e["findingId"] for e in events_abc],
                         [e["findingId"] for e in events_cba])

    # ---- decided + status sharing at ----

    def test_recommended_decided_status_same_at_type_tiebreaker(self):
        """Type order: recommended < decided < status for same at."""
        T = "2026-10-29T10:00:00Z"
        trail = [_ent(at=T, to_status="executed")]
        rows = [_fi("F1", computed_at=T)]
        acts = [_dec("F1", at=T, trail=trail, status="executed")]
        ddb = tables(rows, acts)
        events, pages = all_activity_pages(OPERATOR_A, ddb, limit=1)
        self.assertEqual(len(events), 3)
        self.assertEqual(pages, 3)
        types = [e["type"] for e in events]
        self.assertEqual(types, ["recommended", "decided", "status"])

    def test_two_status_events_same_at_use_position_tiebreaker(self):
        """Multiple status entries at the same at are disambiguated by trail position."""
        T = "2026-10-29T10:00:00Z"
        trail = [_ent(at=T, to_status="in_progress"),
                 _ent(at=T, to_status="executed")]
        rows = [_fi("F1", computed_at=T)]
        acts = [_dec("F1", at=T, trail=trail, status="executed")]
        ddb = tables(rows, acts)
        events, pages = all_activity_pages(OPERATOR_A, ddb, limit=1)
        # 1 recommended + 1 decided + 2 status = 4 events
        self.assertEqual(len(events), 4)
        self.assertEqual(pages, 4)
        # Each event is distinct
        keys = [(e.get("type"), e.get("findingId"), e.get("toStatus", "")) for e in events]
        self.assertEqual(len(keys), len(set(keys)), f"Duplicate events: {keys}")

    # ---- cross-fleet ties ----

    def test_cross_fleet_at_tie_no_loss(self):
        T = "2026-10-29T10:00:00Z"
        rows = [_fi("F-XFA", fleet="FLEET-A", computed_at=T),
                _fi("F-XFB", fleet="FLEET-B", computed_at=T)]
        ddb = tables(rows)
        events, _ = all_activity_pages(ADMIN, ddb, limit=1)
        fids = [e["findingId"] for e in events]
        self.assertEqual(len(fids), 2)
        self.assertEqual(set(fids), {"F-XFA", "F-XFB"})

    def test_cross_fleet_at_tie_sorted_by_finding_id(self):
        T = "2026-10-29T10:00:00Z"
        rows = [_fi("F-ZZZ", fleet="FLEET-A", computed_at=T),
                _fi("F-AAA", fleet="FLEET-B", computed_at=T)]
        ddb = tables(rows)
        events, _ = all_activity_pages(ADMIN, ddb, limit=100)
        fids = [e["findingId"] for e in events]
        self.assertEqual(sorted(fids), fids)


# ── 3. eventType filter ───────────────────────────────────────────────────────

class TestActivityEventTypeFilter(unittest.TestCase):

    def _corpus_rows_acts(self):
        T1 = "2026-10-29T10:00:00Z"
        T2 = "2026-10-29T09:00:00Z"
        trail = [_ent(at=T2, to_status="executed")]
        rows = [_fi("F1", computed_at=T1),
                _fi("F2", computed_at=T2)]
        acts = [_dec("F2", at=T2, trail=trail, status="executed")]
        return rows, acts

    def test_event_type_recommended_only(self):
        rows, acts = self._corpus_rows_acts()
        events, _ = all_activity_pages(OPERATOR_A, tables(rows, acts),
                                        limit=100, eventType="recommended")
        self.assertTrue(all(e["type"] == "recommended" for e in events), events)
        self.assertEqual(len(events), 2)

    def test_event_type_decided_only(self):
        rows, acts = self._corpus_rows_acts()
        events, _ = all_activity_pages(OPERATOR_A, tables(rows, acts),
                                        limit=100, eventType="decided")
        self.assertTrue(all(e["type"] == "decided" for e in events), events)

    def test_event_type_status_only(self):
        rows, acts = self._corpus_rows_acts()
        events, _ = all_activity_pages(OPERATOR_A, tables(rows, acts),
                                        limit=100, eventType="status")
        self.assertTrue(all(e["type"] == "status" for e in events), events)

    def test_event_type_decided_and_status(self):
        rows, acts = self._corpus_rows_acts()
        events, _ = all_activity_pages(OPERATOR_A, tables(rows, acts),
                                        limit=100, eventType="decided,status")
        types = {e["type"] for e in events}
        self.assertTrue(types.issubset({"decided", "status"}), types)

    def test_activity_total_counts_filtered_events_only(self):
        """activityTotal = count of matching events after eventType filter."""
        rows, acts = self._corpus_rows_acts()
        ddb = tables(rows, acts)
        # 2 recommended events only
        body_rec = get_activity(OPERATOR_A, ddb, limit=100, eventType="recommended")
        self.assertEqual(body_rec["activityTotal"], 2)
        # All 4 events (rec F1, rec F2, dec F2, status F2)
        body_all = get_activity(OPERATOR_A, ddb, limit=100)
        self.assertEqual(body_all["activityTotal"], 4)

    def test_activity_total_constant_with_event_type_filter(self):
        rows, acts = self._corpus_rows_acts()
        ddb = tables(rows, acts)
        cursor = None
        totals = []
        for _ in range(10):
            kw = {"limit": 1, "eventType": "recommended"}
            if cursor:
                kw["cursor"] = cursor
            body = get_activity(OPERATOR_A, ddb, **kw)
            totals.append(body["activityTotal"])
            cursor = body.get("nextCursor")
            if not cursor:
                break
        self.assertGreater(len(totals), 1)
        self.assertEqual(len(set(totals)), 1)

    def test_walk_event_type_filter_equals_full_filtered(self):
        rows, acts = self._corpus_rows_acts()
        ddb = tables(rows, acts)
        events_paged, _ = all_activity_pages(OPERATOR_A, ddb, limit=1,
                                              eventType="recommended")
        # Oracle: full activity filtered to recommended
        _, body_full = get_queue(OPERATOR_A, ddb, view="full")
        full_rec = [e for e in body_full["activity"] if e["type"] == "recommended"]
        self.assertEqual([e["findingId"] for e in events_paged],
                         [e["findingId"] for e in full_rec])


# ── 4. D1 Projection ─────────────────────────────────────────────────────────

class TestActivityProjection(unittest.TestCase):

    def test_activity_query_has_projection_expression(self):
        """view=activity findings queries carry ProjectionExpression."""
        ddb = tables([_fi("F1")])
        cap = _wrap_findings(ddb)
        status, body = get_queue(OPERATOR_A, ddb, view="activity")
        self.assertEqual(status, 200)
        self.assertEqual(body.get("queueState"), "data",
                         "Route must answer queueState=data — not unavailable — "
                         "meaning ProjectionCapturingTable must not break the query")
        proj_qs = [kw for kw in cap.recorded_queries if "ProjectionExpression" in kw]
        self.assertGreater(len(proj_qs), 0, "No ProjectionExpression in any findings query")

    def test_activity_projection_attrs_equal_d1_set_exactly(self):
        """Resolved attribute set == D1 set (set equality, not superset/subset)."""
        ddb = tables([_fi("F1")])
        cap = _wrap_findings(ddb)
        status, body = get_queue(OPERATOR_A, ddb, view="activity")
        self.assertEqual(status, 200)
        self.assertEqual(body.get("queueState"), "data",
                         "Route must answer queueState=data — not unavailable — "
                         "meaning ProjectionCapturingTable must not break the query")
        resolved = _resolve_projection_attrs(cap.recorded_queries)
        self.assertEqual(resolved, ACTIVITY_PROJECTION_ATTRS,
                         f"Extra: {resolved - ACTIVITY_PROJECTION_ATTRS!r}, "
                         f"Missing: {ACTIVITY_PROJECTION_ATTRS - resolved!r}")

    def test_full_view_has_no_projection_expression(self):
        """view=full does NOT use ProjectionExpression (unchanged)."""
        ddb = tables([_fi("F1")])
        cap = _wrap_findings(ddb)
        get_queue(OPERATOR_A, ddb, view="full")
        proj_qs = [kw for kw in cap.recorded_queries if kw.get("ProjectionExpression")]
        self.assertEqual(len(proj_qs), 0)

    def test_page_view_has_no_projection_expression(self):
        """view=page does NOT use ProjectionExpression (unchanged)."""
        ddb = tables([_fi("F1")])
        cap = _wrap_findings(ddb)
        get_queue(OPERATOR_A, ddb, view="page")
        proj_qs = [kw for kw in cap.recorded_queries if kw.get("ProjectionExpression")]
        self.assertEqual(len(proj_qs), 0)


# ── 5. Decider names (G7): page scope only ───────────────────────────────────

_STAGE_ENV_WITH_POOL = {**STAGE_ENV, "USER_POOL_ID": "us-east-1_EXAMPLE"}


class TestActivityDeciderNames(unittest.TestCase):

    def setUp(self):
        # Clear the name cache between tests
        q._NAME_CACHE.clear()

    def _make_decided_corpus(self, n=5):
        """n findings each with a decision from a distinct Cognito sub.

        Decision timestamps (14–18:00) are later than finding timestamps (09–13:00)
        so all decided events sort before all recommended events (descending 'at'),
        ensuring the first page contains only decided events.
        """
        rows, acts = [], []
        for i in range(n):
            rec_at = f"2026-10-29T{9 + i:02d}:00:00Z"   # findings at 09–13:00
            dec_at = f"2026-10-29T{14 + i:02d}:00:00Z"  # decisions at 14–18:00 → newer
            # Valid UUID-format sub so _UUID_RE.fullmatch passes
            sub = f"0000000{i}-0000-4000-8000-000000000000"
            rows.append(_fi(f"F{i:02d}", computed_at=rec_at))
            acts.append(_dec(f"F{i:02d}", at=dec_at,
                             decided_by={"kind": "operator", "id": sub}))
        return rows, acts

    def test_no_cognito_calls_when_no_decided_on_page(self):
        """Recommended-only corpus: Cognito never called."""
        rows = [_fi(f"F{i:02d}", computed_at=f"2026-10-29T{14-i:02d}:00:00Z")
                for i in range(5)]
        ddb = tables(rows)
        cognito = MagicMock()
        resp = q.route(method="GET", path=q.ACTIONS_PATH,
                       query={"view": "activity", "limit": 5},
                       raw_body=None, headers={"Authorization": TOKEN},
                       caller=OPERATOR_A, dynamodb=ddb,
                       environ=_STAGE_ENV_WITH_POOL, now=NOW,
                       cognito=cognito)
        self.assertEqual(resp["statusCode"], 200)
        cognito.list_users.assert_not_called()

    def test_cognito_called_only_for_decided_events_on_page(self):
        """G7 looks up names for the current page's decided events, not the full list.

        Walks to page 2 and asserts that looked_up_subs equals page 2's subs and
        that decidedByName on page 2's events equals the resolved names.

        Mutation: if G7 names the first `limit` of the full filtered list instead
        of the returned page, looked_up_subs will contain page 1's subs (F04/F03),
        and page 2's decidedByName will be None for both F02 and F01.
        RED before this fix: assertIn("decidedByName", evt) always passed because
        the key is unconditionally initialised to None.
        """
        rows, acts = self._make_decided_corpus(n=5)
        ddb = tables(rows, acts)

        # Name map: sub_i → "Agent {i}" for i in 0–4.
        names = {f"0000000{i}-0000-4000-8000-000000000000": f"Agent {i}"
                 for i in range(5)}

        # Page 1: obtain the cursor (throw-away MagicMock — we only want the cursor).
        cognito_p1 = MagicMock()
        cognito_p1.list_users.return_value = {"Users": []}
        resp1 = q.route(method="GET", path=q.ACTIONS_PATH,
                        query={"view": "activity", "limit": 2},
                        raw_body=None, headers={"Authorization": TOKEN},
                        caller=OPERATOR_A, dynamodb=ddb,
                        environ=_STAGE_ENV_WITH_POOL, now=NOW,
                        cognito=cognito_p1)
        self.assertEqual(resp1["statusCode"], 200)
        body1 = json.loads(resp1["body"])
        cursor = body1.get("nextCursor")
        self.assertIsNotNone(cursor, "Need a cursor to walk to page 2")

        # Page 2: use _MockCognito to track which subs were looked up.
        cognito_p2 = _MockCognito(names)
        resp2 = q.route(method="GET", path=q.ACTIONS_PATH,
                        query={"view": "activity", "limit": 2, "cursor": cursor},
                        raw_body=None, headers={"Authorization": TOKEN},
                        caller=OPERATOR_A, dynamodb=ddb,
                        environ=_STAGE_ENV_WITH_POOL, now=NOW,
                        cognito=cognito_p2)
        self.assertEqual(resp2["statusCode"], 200)
        body2 = json.loads(resp2["body"])

        act_decided = [e for e in body2.get("activity", []) if e.get("type") == "decided"]
        self.assertEqual(len(act_decided), 2,
                         f"Expected 2 decided events on page 2, got {len(act_decided)}")

        # Page 2 events are dec F02 (sub=...2) and dec F01 (sub=...1), since activity
        # is sorted descending by at: page 1 = [F04 18:00, F03 17:00], page 2 = [F02 16:00, F01 15:00].
        page2_subs = {f"0000000{i}-0000-4000-8000-000000000000" for i in (1, 2)}
        self.assertEqual(set(cognito_p2.looked_up_subs), page2_subs,
                         f"G7 must look up page 2's subs {page2_subs}, "
                         f"got {set(cognito_p2.looked_up_subs)}")

        # Names must be resolved (not None) for each decided event on page 2.
        for evt in act_decided:
            fid = evt.get("findingId", "")
            i = int(fid.lstrip("F").lstrip("0") or "0")
            expected_name = f"Agent {i}"
            self.assertEqual(evt.get("decidedByName"), expected_name,
                             f"Expected decidedByName={expected_name!r} on {fid}, "
                             f"got {evt.get('decidedByName')!r}")


# ── 6. Kept behavior ─────────────────────────────────────────────────────────

class TestResponseShape(unittest.TestCase):
    """Response shapes: view=full, view=summary, view=page keys are present and correct."""

    def test_view_full_returns_activity_and_items(self):
        rows = [_fi("F1")]
        status, body = get_queue(OPERATOR_A, tables(rows), view="full")
        self.assertEqual(status, 200)
        self.assertIn("activity", body)
        self.assertIn("items", body)

    def test_view_summary_has_no_activity_events(self):
        rows = [_fi("F1")]
        status, body = get_queue(OPERATOR_A, tables(rows), view="summary")
        self.assertEqual(status, 200)
        self.assertEqual(body.get("activity"), [])

    def test_view_activity_has_activity_key(self):
        rows = [_fi("F1")]
        status, body = get_queue(OPERATOR_A, tables(rows), view="activity")
        self.assertEqual(status, 200)
        self.assertIn("activity", body)

    def test_view_activity_activity_total_present(self):
        rows = [_fi("F1")]
        status, body = get_queue(OPERATOR_A, tables(rows), view="activity")
        self.assertEqual(status, 200)
        self.assertIn("activityTotal", body)

    def test_view_page_still_works_unchanged(self):
        rows = [_fi("F1")]
        status, body = get_queue(OPERATOR_A, tables(rows), view="page")
        self.assertEqual(status, 200)
        self.assertIn("nextCursor", body)
        self.assertIn("groups", body)

    def test_no_extra_top_level_fields_in_activity_vs_full(self):
        """view=activity adds nextCursor but no other new top-level keys vs view=full."""
        rows = [_fi("F1")]
        _, body_full = get_queue(OPERATOR_A, tables(rows), view="full")
        _, body_act = get_queue(OPERATOR_A, tables(rows), view="activity")
        extra = set(body_act) - set(body_full) - {"nextCursor"}
        self.assertEqual(extra, set(), f"Unexpected new keys in activity: {extra}")

    def test_summary_fields_in_activity_response(self):
        rows = [_fi("F1")]
        status, body = get_queue(OPERATOR_A, tables(rows), view="activity")
        self.assertEqual(status, 200)
        for field in ("summary", "itemsTotal", "agents", "neverRan", "asOf", "queueState"):
            self.assertIn(field, body, field)




# ── 7. _pos stripped: no _pos field in view=activity or view=full events ──────

class TestStripInternal(unittest.TestCase):
    """No event in any view=activity or view=full answer carries _pos.

    _strip_internal() adds the _pos key to each event dict before sending.
    Mutation: change _strip_internal to ``return list(events)`` (no strip).
    → _pos present in events → assertNotIn fails in both tests.
    """

    @classmethod
    def _make_ddb(cls):
        """One finding with a decision + one status trail entry → all three event types."""
        T = "2026-10-29T10:00:00Z"
        rows = [_fi("F1", computed_at=T)]
        trail = [_ent(at=T, to_status="executed")]
        acts = [_dec("F1", at=T, trail=trail, status="executed")]
        return tables(rows, acts)

    def _assert_no_pos(self, view):
        status, body = get_queue(OPERATOR_A, self._make_ddb(), view=view)
        self.assertEqual(status, 200)
        events = body.get("activity", [])
        self.assertGreater(len(events), 0, f"No events in view={view} — fixture error")
        for evt in events:
            self.assertNotIn(
                "_pos", evt,
                f"_pos leaked into view={view} event: {evt!r}",
            )

    def test_activity_events_carry_no_pos(self):
        self._assert_no_pos("activity")

    def test_full_events_carry_no_pos(self):
        self._assert_no_pos("full")


if __name__ == "__main__":
    unittest.main()
