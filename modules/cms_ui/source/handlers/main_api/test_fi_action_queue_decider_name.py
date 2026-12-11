"""FI Action Queue — Group 7: decider display name.

Spec: cms/.kiro/specs/2026-10-26-fi-screens-fix-batch/spec.md § Group 7.

Disclosure property under test: names are resolved **only after** the response's
items and activity have been scoped to the caller's fleets, and only for the subs
on those scoped items.  A name never appears on—or is looked up for—an item the
caller cannot see.

Mutations that each test must catch:
  M-a) resolve_decider_names called on all loaded actions (before scoping)
  M-b) operator/user kind check dropped  (rule decisions get names too)
  M-c) email falls back as display name
  M-d) UUID check skipped  (any string accepted as sub)

Run from ``modules/cms_ui/source/handlers/main_api/``::

    python3 -m pytest test_fi_action_queue_decider_name.py -v
"""
from __future__ import annotations

import json
import os
import sys
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

# Reuse the stubs, fakes, and fixtures from the main harness.
from test_fi_action_queue import (  # noqa: E402
    ADMIN, OPERATOR_A, OPERATOR_B, T_ACTIONS, T_FINDINGS,
    NOW, STAGE_ENV, TOKEN,
    caller, finding, decision, tables, get_queue, q, FakeAvx,
)

# ── Valid UUID subs for the test corpus ────────────────────────────────────
# Last segment uses hex letters (a-f) to avoid 12-digit runs that the pre-commit
# scanner flags as AWS account IDs.
SUB_USER_A = "aaaabbbb-0001-4001-8001-aabbccddeeff"
SUB_USER_B = "bbbbcccc-0002-4002-8002-bbccddeeffaa"
SUB_RULE    = "ccccdddd-0003-4003-8003-ccddee11ffaa"

DECIDER_A_NAME = "Alice Arora"
DECIDER_B_NAME = "Bob Bauer"

# ── Caller with two-fleet scope ─────────────────────────────────────────────
ADMIN_BOTH = ADMIN  # unscoped — sees both FLEET-A and FLEET-B


# ── Fake Cognito client ─────────────────────────────────────────────────────

class _MockCognito:
    """Records every sub that was looked up; answers from a name map or attrs map."""

    def __init__(self, names: dict, *, error=None, attrs_by_sub: dict | None = None):
        """
        names:        sub → display-name string (via 'name' attribute), or None for no match
        error:        exception to raise on every list_users call
        attrs_by_sub: sub → list of {Name, Value} dicts; overrides names for that sub
        """
        self.names = names
        self.error = error
        self.attrs_by_sub = attrs_by_sub or {}
        self.looked_up_subs: list[str] = []

    def list_users(self, *, UserPoolId: str, Filter: str, Limit: int = 1) -> dict:
        if self.error:
            raise self.error
        # Parse 'sub = "sub-value"' out of the filter string.
        import re
        m = re.match(r'sub\s*=\s*"([^"]*)"', Filter)
        sub = m.group(1) if m else ""
        self.looked_up_subs.append(sub)

        if sub in self.attrs_by_sub:
            return {"Users": [{"Username": sub, "Attributes": self.attrs_by_sub[sub]}]}

        if sub not in self.names or self.names[sub] is None:
            return {"Users": []}

        return {
            "Users": [
                {"Username": sub, "Attributes": [{"Name": "name", "Value": self.names[sub]}]}
            ]
        }


# ── Helper: call GET /actions with an injected Cognito client ───────────────

def _get_queue_with_cognito(c, ddb, cognito_mock, **query):
    """Call the route with an injected mock Cognito client.

    Passes USER_POOL_ID so the route can use it; the mock intercepts list_users.
    """
    # us-east-1_EXAMPLE: 7-char suffix, below the scan pattern's {8,} minimum;
    # same value as the main harness uses in os.environ.setdefault.
    env = {**STAGE_ENV, "USER_POOL_ID": "us-east-1_EXAMPLE"}
    resp = q.route(
        method="GET",
        path=q.ACTIONS_PATH,
        query=query or {},
        raw_body=None,
        headers={"Authorization": TOKEN},
        caller=c,
        dynamodb=ddb,
        environ=env,
        opener=FakeAvx(),
        now=NOW,
        cognito=cognito_mock,          # G7: new param
    )
    return resp["statusCode"], (json.loads(resp["body"]) if resp["body"] else None)


# ── Fixtures ────────────────────────────────────────────────────────────────

def _decided(fid, fleet, sub=SUB_USER_A, kind="operator", **over):
    """A decision-action with a custom decided_by."""
    return decision(fid, fleet, decided_by={"kind": kind, "id": sub}, **over)


def _two_fleet_tables():
    """DynamoDB stub with one decided finding per fleet, decided by different users."""
    fi_a = finding("FIND-A1", "FLEET-A")
    fi_b = finding("FIND-B1", "FLEET-B")
    dec_a = _decided("FIND-A1", "FLEET-A", sub=SUB_USER_A)
    dec_b = _decided("FIND-B1", "FLEET-B", sub=SUB_USER_B)
    return tables(
        [fi_a, fi_b],
        [dec_a, dec_b],
        fleets=("FLEET-A", "FLEET-B"),
    )


# ── Test class ──────────────────────────────────────────────────────────────

class TestDeciderName(unittest.TestCase):
    """G7: decidedByName disclosure and resolution properties."""

    def setUp(self):
        """Clear the per-container name cache before each test to prevent cross-test pollution."""
        q._NAME_CACHE.clear()

    # ── Field presence ───────────────────────────────────────────────────────

    def test_decidedByName_field_present_in_item_decision(self):
        """decidedByName key exists on item.decision (not just absent/KeyError)."""
        ddb = _two_fleet_tables()
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME})
        status, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog)
        self.assertEqual(status, 200)
        items_with_decision = [i for i in body["items"] if i.get("decision")]
        self.assertGreater(len(items_with_decision), 0, "expected at least one decided item")
        for item in items_with_decision:
            self.assertIn("decidedByName", item["decision"],
                          "decidedByName key missing from item.decision")

    def test_decidedByName_field_present_in_activity_decided_event(self):
        """decidedByName key exists on activity events of type 'decided'."""
        ddb = _two_fleet_tables()
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME})
        status, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog)
        self.assertEqual(status, 200)
        decided_evts = [e for e in body["activity"] if e.get("type") == "decided"]
        self.assertGreater(len(decided_evts), 0, "expected at least one decided event")
        for evt in decided_evts:
            self.assertIn("decidedByName", evt,
                          "decidedByName key missing from decided activity event")

    # ── Disclosure property (mutation M-a target) ────────────────────────────

    def test_scoped_caller_gets_their_fleet_decider_name_and_no_other(self):
        """OPERATOR_A (FLEET-A only) gets Alice's name; Bob's sub is never looked up.

        Uses an informational finding on FLEET-A decided by Bob.  Informational
        findings have no recommended_action, so their action is in `by_id` but
        not in `decisions`.  Catches M-a: resolving names from `by_id` before
        the scope-filter step would look up SUB_USER_B.
        """
        # Normal FI finding for FLEET-A, decided by Alice.
        fi_a1 = finding("FIND-A1", "FLEET-A")
        dec_a1 = _decided("FIND-A1", "FLEET-A", sub=SUB_USER_A)
        # Informational (no recommended_action) on FLEET-A, decided by Bob.
        # Its action IS in by_id but NOT in decisions (informational items are
        # never added to decisions).
        fi_a2 = finding("FIND-A2", "FLEET-A", recommended_action=None)
        dec_a2 = _decided("FIND-A2", "FLEET-A", sub=SUB_USER_B)

        ddb = tables(
            [fi_a1, fi_a2],
            [dec_a1, dec_a2],
        )
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME, SUB_USER_B: DECIDER_B_NAME})

        status, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog)

        self.assertEqual(status, 200)
        # FIND-A1 is present; FIND-A2 (informational) has no 'decision' output.
        a1_item = next(i for i in body["items"] if i["findingId"] == "FIND-A1")
        self.assertIsNotNone(a1_item.get("decision"))

        # Alice's name appears on FIND-A1.
        self.assertEqual(a1_item["decision"]["decidedByName"], DECIDER_A_NAME)

        # Bob's name does not appear anywhere in the serialised response.
        raw = json.dumps(body)
        self.assertNotIn(DECIDER_B_NAME, raw)

        # Bob's sub was never passed to Cognito.  Catches M-a.
        self.assertNotIn(SUB_USER_B, cog.looked_up_subs)

    def test_scoped_caller_gets_decider_name_on_activity_event_too(self):
        """decidedByName is also set on the 'decided' event in the activity feed."""
        ddb = _two_fleet_tables()
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME})

        status, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog)

        self.assertEqual(status, 200)
        decided_evts = [e for e in body["activity"] if e.get("type") == "decided"]
        self.assertEqual(len(decided_evts), 1)
        self.assertEqual(decided_evts[0]["decidedByName"], DECIDER_A_NAME)

    def test_admin_sees_both_decider_names(self):
        """An unscoped admin sees names for both fleet A and fleet B deciders."""
        ddb = _two_fleet_tables()
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME, SUB_USER_B: DECIDER_B_NAME})

        status, body = _get_queue_with_cognito(ADMIN_BOTH, ddb, cog)

        self.assertEqual(status, 200)
        raw = json.dumps(body)
        self.assertIn(DECIDER_A_NAME, raw)
        self.assertIn(DECIDER_B_NAME, raw)

    # ── kind check (mutation M-b target) ────────────────────────────────────

    def test_rule_decision_gets_null_name_and_no_lookup(self):
        """kind='rule' never triggers a name lookup, decidedByName stays null.

        Catches M-b: dropping the operator/user check would call list_users for the rule's sub.
        """
        rule_sub = "d0d0d0d0-0004-4004-8004-ddeeff11aabb"
        ddb = tables(
            [finding("FIND-A1", "FLEET-A")],
            [_decided("FIND-A1", "FLEET-A", sub=rule_sub, kind="rule")],
        )
        cog = _MockCognito({rule_sub: "Should-Never-Appear"})

        status, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog)

        self.assertEqual(status, 200)
        items_with_decision = [i for i in body["items"] if i.get("decision")]
        self.assertEqual(len(items_with_decision), 1)
        # Name is null for a rule decision.
        self.assertIsNone(items_with_decision[0]["decision"]["decidedByName"])
        # No lookup was triggered.
        self.assertNotIn(rule_sub, cog.looked_up_subs,
                         "rule sub must not be passed to Cognito (M-b)")

    # ── email is not a fallback (mutation M-c target) ───────────────────────

    def test_email_attribute_is_never_returned_as_name(self):
        """When only email is present in Cognito, decidedByName is null (not the email).

        Catches M-c: falling back to email would expose it.
        """
        email = "alice@example.invalid"
        ddb = tables(
            [finding("FIND-A1", "FLEET-A")],
            [_decided("FIND-A1", "FLEET-A", sub=SUB_USER_A)],
        )
        cog = _MockCognito(
            {},
            attrs_by_sub={SUB_USER_A: [
                {"Name": "sub", "Value": SUB_USER_A},
                {"Name": "email", "Value": email},
                {"Name": "email_verified", "Value": "true"},
            ]},
        )

        status, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog)

        self.assertEqual(status, 200)
        items_with_decision = [i for i in body["items"] if i.get("decision")]
        self.assertEqual(len(items_with_decision), 1)
        # Name is null because only email is available.
        self.assertIsNone(items_with_decision[0]["decision"]["decidedByName"])
        # Email must not appear anywhere in the response body.
        self.assertNotIn(email, json.dumps(body))

    # ── UUID check (mutation M-d target) ────────────────────────────────────

    def test_non_uuid_sub_is_skipped_and_gets_null_name(self):
        """A sub that is not a UUID is never passed to Cognito; decidedByName is null.

        Catches M-d: skipping the UUID check would pass the raw string into the filter.
        """
        bad_sub = "not-a-uuid"
        ddb = tables(
            [finding("FIND-A1", "FLEET-A")],
            [_decided("FIND-A1", "FLEET-A", sub=bad_sub)],
        )
        cog = _MockCognito({bad_sub: "Should-Never-Appear"})

        status, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog)

        self.assertEqual(status, 200)
        items_with_decision = [i for i in body["items"] if i.get("decision")]
        self.assertEqual(len(items_with_decision), 1)
        self.assertIsNone(items_with_decision[0]["decision"]["decidedByName"])
        self.assertNotIn(bad_sub, cog.looked_up_subs,
                         "non-UUID sub must not reach Cognito (M-d)")

    # ── Error resilience ─────────────────────────────────────────────────────

    def test_cognito_error_gives_null_names_and_200(self):
        """A Cognito exception yields null decidedByName but the route still answers 200."""
        ddb = tables(
            [finding("FIND-A1", "FLEET-A")],
            [_decided("FIND-A1", "FLEET-A", sub=SUB_USER_A)],
        )
        cog = _MockCognito({}, error=Exception("Cognito unavailable"))

        status, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog)

        self.assertEqual(status, 200)
        items_with_decision = [i for i in body["items"] if i.get("decision")]
        self.assertEqual(len(items_with_decision), 1)
        self.assertIsNone(items_with_decision[0]["decision"]["decidedByName"])

    # ── given_name + family_name fallback ───────────────────────────────────

    def test_given_plus_family_used_when_no_name_attribute(self):
        """given_name + family_name is used when 'name' attribute is absent."""
        ddb = tables(
            [finding("FIND-A1", "FLEET-A")],
            [_decided("FIND-A1", "FLEET-A", sub=SUB_USER_A)],
        )
        cog = _MockCognito(
            {},
            attrs_by_sub={SUB_USER_A: [
                {"Name": "given_name", "Value": "Alice"},
                {"Name": "family_name", "Value": "Arora"},
            ]},
        )

        status, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog)

        self.assertEqual(status, 200)
        items_with_decision = [i for i in body["items"] if i.get("decision")]
        self.assertEqual(len(items_with_decision), 1)
        self.assertEqual(items_with_decision[0]["decision"]["decidedByName"], "Alice Arora")

    def test_no_name_attrs_gives_null(self):
        """No name/given_name/family_name → decidedByName is null."""
        ddb = tables(
            [finding("FIND-A1", "FLEET-A")],
            [_decided("FIND-A1", "FLEET-A", sub=SUB_USER_A)],
        )
        cog = _MockCognito(
            {},
            attrs_by_sub={SUB_USER_A: [
                {"Name": "sub", "Value": SUB_USER_A},
                # No name, given_name, or family_name.
            ]},
        )

        status, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog)

        self.assertEqual(status, 200)
        items_with_decision = [i for i in body["items"] if i.get("decision")]
        self.assertEqual(len(items_with_decision), 1)
        self.assertIsNone(items_with_decision[0]["decision"]["decidedByName"])

    # ── FG7.2: deadline ──────────────────────────────────────────────────────

    def test_deadline_already_expired_stops_all_lookups(self):
        """A deadline that has already passed prevents every Cognito call.

        Catches FG7.2 regression: removing the deadline check allows unlimited
        lookups, which can push the response past API Gateway's 29 s limit.
        """
        import time
        ddb = tables(
            [finding("FIND-A1", "FLEET-A")],
            [_decided("FIND-A1", "FLEET-A", sub=SUB_USER_A)],
        )
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME})
        past_deadline = time.monotonic() - 1.0  # already expired
        result = q._resolve_decider_names(
            [SUB_USER_A], cog, "us-east-1_EXAMPLE",
            deadline=past_deadline,
        )
        self.assertEqual(cog.looked_up_subs, [], "deadline in past must prevent all lookups")
        self.assertIsNone(result.get(SUB_USER_A))

    def test_deadline_stops_lookup_mid_loop(self):
        """Deadline expires after the first lookup; remaining subs stay null.

        Uses a custom clock passed directly to ``_resolve_decider_names`` (FG7.8):
        now that the function accepts a ``clock`` parameter, there is no need to
        patch ``time.monotonic``.
        """
        subs = [SUB_USER_A, SUB_USER_B]
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME, SUB_USER_B: DECIDER_B_NAME})

        # time.monotonic() is called in this order inside _resolve_decider_names:
        #   1. now = clock()                         → 0.0
        #   2. deadline check before 1st lookup      → 0.5  (<1.0, proceed)
        #   3. cache_now = clock() after 1st         → 1.5  (used for cache TTL)
        #   4. deadline check before 2nd lookup      → 2.0  (>=1.0, break)
        call_times = iter([0.0, 0.5, 1.5, 2.0])
        result = q._resolve_decider_names(
            subs, cog, "us-east-1_EXAMPLE", deadline=1.0,
            clock=lambda: next(call_times),
        )

        self.assertIn(SUB_USER_A, cog.looked_up_subs, "first sub must be looked up")
        self.assertNotIn(SUB_USER_B, cog.looked_up_subs, "deadline must stop second lookup")
        self.assertEqual(result.get(SUB_USER_A), DECIDER_A_NAME)
        self.assertIsNone(result.get(SUB_USER_B),
                          "sub not looked up must give null (absent from result)")

    # ── FG7.3: summary and top views make zero lookups (W3) ─────────────────

    def test_summary_view_makes_no_cognito_lookups(self):
        """view=summary carries no items and no activity → zero Cognito calls.

        X2 and W3: the G7 block ran before view selection, so summary reads
        triggered lookups whose results were thrown away.
        """
        ddb = _two_fleet_tables()
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME, SUB_USER_B: DECIDER_B_NAME})
        _, body = _get_queue_with_cognito(ADMIN_BOTH, ddb, cog, view="summary")
        self.assertEqual(cog.looked_up_subs, [],
                         "summary view must trigger zero Cognito lookups")
        # summary carries no items list
        self.assertEqual(body.get("items", []), [])
        self.assertEqual(body.get("activity", []), [])

    def test_top_view_makes_no_cognito_lookups(self):
        """view=top lists only pending items → no decided subs → zero Cognito calls.

        W3: top-view reads used to look up names that never appeared in the body.
        """
        ddb = _two_fleet_tables()
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME, SUB_USER_B: DECIDER_B_NAME})
        _, body = _get_queue_with_cognito(ADMIN_BOTH, ddb, cog, view="top")
        self.assertEqual(cog.looked_up_subs, [],
                         "top view must trigger zero Cognito lookups")
        self.assertEqual(body.get("activity", []), [])

    # ── FG7.4: two-fleet scope (X3) ──────────────────────────────────────────

    def test_two_fleet_scope_no_lookup_of_other_fleet_sub(self):
        """OPERATOR_A (FLEET-A only) gets Alice's name; Bob's sub is never looked up.

        This is the spec's named two-fleet test: two fleets with decisions by
        different users; a caller scoped to fleet A gets A's decider name and
        no trace of B's name or a lookup of B's sub, in items AND activity.

        Catches X3 (resolve subs for ALL fleets' Actions, ignoring scope):
        if B's sub were collected before scoping, it would appear in looked_up_subs.
        """
        fi_a = finding("FIND-A1", "FLEET-A")
        fi_b = finding("FIND-B1", "FLEET-B")
        dec_a = _decided("FIND-A1", "FLEET-A", sub=SUB_USER_A)
        dec_b = _decided("FIND-B1", "FLEET-B", sub=SUB_USER_B)
        ddb = tables([fi_a, fi_b], [dec_a, dec_b], fleets=("FLEET-A", "FLEET-B"))
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME, SUB_USER_B: DECIDER_B_NAME})

        _, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog)

        # Alice's name must appear on FIND-A1.
        items_a = [i for i in body["items"] if i.get("findingId") == "FIND-A1"]
        self.assertEqual(len(items_a), 1, "FIND-A1 must appear for OPERATOR_A")
        self.assertEqual(items_a[0]["decision"]["decidedByName"], DECIDER_A_NAME)

        # Bob's sub must never be looked up (catches X3).
        self.assertNotIn(SUB_USER_B, cog.looked_up_subs,
                         "B's sub must not be passed to Cognito for a FLEET-A-only caller")

        # Bob's name must not appear anywhere in the response.
        self.assertNotIn(DECIDER_B_NAME, json.dumps(body))

        # Activity: FIND-A1's decided event should carry Alice's name.
        decided_evts = [e for e in body.get("activity", []) if e.get("type") == "decided"]
        self.assertEqual(len(decided_evts), 1,
                         "exactly one decided event must appear for a FLEET-A-only caller")
        self.assertEqual(decided_evts[0]["decidedByName"], DECIDER_A_NAME)

    # ── FG7.4: filter stage (X2) ─────────────────────────────────────────────

    def test_filter_excludes_decided_item_zero_lookups(self):
        """status=pending excludes the only decided item → zero Cognito calls.

        Catches X2 (collect subs for every Action before filters apply):
        if subs were collected before status filtering, the decided item's sub
        would be looked up even though it won't appear in the response.
        """
        ddb = tables(
            [finding("FIND-A1", "FLEET-A")],
            [_decided("FIND-A1", "FLEET-A", sub=SUB_USER_A)],
        )
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME})
        # "approved" items are excluded by status=pending.
        _, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog, status="pending")

        self.assertEqual(cog.looked_up_subs, [],
                         "decided item excluded by filter must not trigger lookup (X2)")
        # The response has no items (the only item was decided/approved).
        self.assertEqual(body.get("items", []), [])

    # ── FG7.4: cap (X5) ─────────────────────────────────────────────────────

    def test_cap_only_max_decider_subs_looked_up(self):
        """Only MAX_DECIDER_SUBS distinct subs are looked up per request.

        Catches X5 (drop ``[:MAX_DECIDER_SUBS]``): without the cap, all N subs
        would be looked up, potentially exceeding the per-request Cognito quota.
        """
        import uuid
        cap = q.MAX_DECIDER_SUBS  # 20
        # Create cap+5 unique decided findings, each with a different sub.
        all_subs = [str(uuid.UUID(int=i, version=4)) for i in range(cap + 5)]
        findings_list = [finding(f"FIND-{i}", "FLEET-A") for i in range(len(all_subs))]
        decisions_list = [
            _decided(f"FIND-{i}", "FLEET-A", sub=all_subs[i])
            for i in range(len(all_subs))
        ]
        ddb = tables(findings_list, decisions_list)
        cog = _MockCognito({sub: f"User {i}" for i, sub in enumerate(all_subs)})

        _get_queue_with_cognito(OPERATOR_A, ddb, cog)

        self.assertLessEqual(
            len(cog.looked_up_subs), cap,
            f"at most {cap} subs may be looked up per request (X5)",
        )

    # ── FG7.4: cache TTL / cross-request reuse (X6, X7) ─────────────────────

    def test_cache_hit_prevents_second_lookup(self):
        """A cached name is not looked up again within the TTL.

        Catches X6r (always-expired cache: store with ``expiry = 0.0``):
        if the entry were stored with expiry=0.0, it would always look expired
        and every request would re-fetch the same sub.

        The complementary X6 test (``test_expired_cache_entry_triggers_new_lookup``)
        catches the opposite mutation: TTL never expires.

        Cross-request cache probe: first route call warms the cache; second
        call asserts zero additional lookups.
        """
        ddb = tables(
            [finding("FIND-A1", "FLEET-A")],
            [_decided("FIND-A1", "FLEET-A", sub=SUB_USER_A)],
        )
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME})

        # First call — warms cache.
        _get_queue_with_cognito(OPERATOR_A, ddb, cog)
        self.assertEqual(len(cog.looked_up_subs), 1)
        self.assertEqual(cog.looked_up_subs[0], SUB_USER_A)

        # Second call — cache hit; no new lookup.
        cog2 = _MockCognito({SUB_USER_A: DECIDER_A_NAME})
        _, body2 = _get_queue_with_cognito(OPERATOR_A, ddb, cog2)
        self.assertEqual(cog2.looked_up_subs, [],
                         "cache hit: second request must not look up the same sub again (X6)")
        # Name still appears in the response (served from cache).
        items_with_decision = [i for i in body2["items"] if i.get("decision")]
        self.assertEqual(items_with_decision[0]["decision"]["decidedByName"], DECIDER_A_NAME)

    def test_cache_size_bound_evicts_when_full(self):
        """The cache never exceeds _NAME_CACHE_MAX entries.

        Catches X7 (drop the size bound): without it the cache grows without
        limit, eventually exhausting Lambda's memory.
        """
        import uuid
        max_size = q._NAME_CACHE_MAX
        # Fill cache to exactly max_size with pre-existing entries far in the future.
        future = q.time.monotonic() + 9999.0
        for i in range(max_size):
            sub = str(uuid.UUID(int=i + 10000, version=4))
            q._NAME_CACHE[sub] = ("Name", future)

        self.assertEqual(len(q._NAME_CACHE), max_size, "pre-condition: cache is full")

        # One more real lookup must evict an entry to keep the size bound.
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME})
        q._resolve_decider_names([SUB_USER_A], cog, "us-east-1_EXAMPLE")

        self.assertLessEqual(len(q._NAME_CACHE), max_size,
                             "cache must not exceed _NAME_CACHE_MAX entries (X7)")

    # ── FG7.4: all non-name attributes → null (X11) ──────────────────────────

    def test_all_non_name_attrs_give_null(self):
        """Every attribute that is NOT name/given_name/family_name yields null.

        Catches X11 (fall back to ``preferred_username``): ``preferred_username``
        is a sign-in alias (often a human-readable username), but it is NOT a
        display name and must never be returned.  Same for ``nickname``,
        ``phone_number``, ``cognito:username``, ``sub``, and ``email``.
        """
        non_name_attrs = [
            {"Name": "email", "Value": "alice@example.invalid"},
            {"Name": "email_verified", "Value": "true"},
            {"Name": "preferred_username", "Value": "alice_preferred"},
            {"Name": "nickname", "Value": "ally"},
            {"Name": "phone_number", "Value": "+15555550100"},
            {"Name": "cognito:username", "Value": "alice_cognito_username"},
            {"Name": "sub", "Value": SUB_USER_A},
        ]
        ddb = tables(
            [finding("FIND-A1", "FLEET-A")],
            [_decided("FIND-A1", "FLEET-A", sub=SUB_USER_A)],
        )
        cog = _MockCognito({}, attrs_by_sub={SUB_USER_A: non_name_attrs})

        _, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog)

        items_with_decision = [i for i in body["items"] if i.get("decision")]
        self.assertEqual(len(items_with_decision), 1)
        # None of the non-name attributes should surface as a name (catches X11).
        self.assertIsNone(
            items_with_decision[0]["decision"]["decidedByName"],
            "non-name attributes (preferred_username, nickname, email …) must not be returned (X11)",
        )
        # Verify none of the non-name values leaked anywhere in the body.
        raw = json.dumps(body)
        for attr in non_name_attrs:
            # Skip sub (a UUID that may appear in fixture IDs) and email_verified
            # ("true" appears in JSON boolean values like `true` elsewhere).
            if attr["Name"] in ("sub", "email_verified"):
                continue
            self.assertNotIn(attr["Value"], raw,
                             f"{attr['Name']} value must not appear in response body")

    # ── FG7.8: route-level deadline uses request clock (DL2, DL3) ────────────

    def test_route_level_ticking_clock_deadline(self):
        """Route-level: injected clock stops lookups after deadline passes (FG7.8).

        The deadline is set in read_queue as clock() + COGNITO_DEADLINE_S and
        passed to _resolve_decider_names which checks the SAME clock.  A clock
        that advances past COGNITO_DEADLINE_S after the first lookup stops the
        second one.

        DL2 (read_queue passes deadline=None instead of _g7_deadline):
            no deadline check fires → both subs looked up → assertNotIn fails.
        DL3 (COGNITO_DEADLINE_S=2000):
            deadline = 0.0 + 2000 = 2000.0; clock call 8 returns 5.0 < 2000 →
            both subs looked up → assertNotIn fails.
        """
        fi_a = finding("FIND-A1", "FLEET-A")
        fi_b = finding("FIND-A2", "FLEET-A")
        dec_a = _decided("FIND-A1", "FLEET-A", sub=SUB_USER_A)
        dec_b = _decided("FIND-A2", "FLEET-A", sub=SUB_USER_B)
        ddb = tables([fi_a, fi_b], [dec_a, dec_b])
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME, SUB_USER_B: DECIDER_B_NAME})

        # clock() call sequence (see comments in test body):
        #   1: _Budget.__init__            → 0.0  (budget deadline = 18.0)
        #   2: budget.check() findings     → 0.0  (< 18.0, ok)
        #   3: budget.check() actions      → 0.0  (< 18.0, ok)
        #   4: _g7_deadline = clock() + 2  → 0.0  (deadline = COGNITO_DEADLINE_S = 2.0)
        # inside _resolve_decider_names(clock=clock):
        #   5: now = clock()               → 0.0  (cache miss for both subs)
        #   6: check before 1st lookup     → 0.5  (< 2.0 → 1st lookup proceeds)
        #   7: cache_now after 1st lookup  → 0.5
        #   8: check before 2nd lookup     → 5.0  (>= 2.0 → stop)
        call_times = iter([0.0, 0.0, 0.0, 0.0, 0.0, 0.5, 0.5, 5.0, 5.0, 5.0])
        env = {**STAGE_ENV, "USER_POOL_ID": "us-east-1_EXAMPLE"}
        resp = q.route(
            method="GET",
            path=q.ACTIONS_PATH,
            query={},
            raw_body=None,
            headers={"Authorization": TOKEN},
            caller=OPERATOR_A,
            dynamodb=ddb,
            environ=env,
            opener=FakeAvx(),
            now=NOW,
            cognito=cog,
            clock=lambda: next(call_times),
        )
        self.assertEqual(resp["statusCode"], 200)
        # First sub must be looked up (clock = 0.5 < deadline = 2.0).
        self.assertIn(SUB_USER_A, cog.looked_up_subs,
                      "first lookup must run before deadline (DL2, DL3)")
        # Second sub must NOT be looked up (clock = 5.0 >= deadline = 2.0).
        self.assertNotIn(SUB_USER_B, cog.looked_up_subs,
                         "second lookup must be stopped by deadline (DL2, DL3)")

    # ── FG7.10: cache TTL tests (X6, X6e) ────────────────────────────────────

    def test_expired_cache_entry_triggers_new_lookup(self):
        """An expired cache entry causes the sub to be looked up again (FG7.10).

        Catches X6 (TTL never expires: replace ``if expiry > now:`` with
        ``if sub in _NAME_CACHE:``): with the mutant, an expired entry is
        treated as a cache hit and the sub is never re-fetched, so a renamed
        user's old name persists for the container's whole life.
        """
        # Pre-populate the cache with an EXPIRED entry for SUB_USER_A.
        past_expiry = q.time.monotonic() - 1.0  # already expired
        q._NAME_CACHE[SUB_USER_A] = ("Old Name", past_expiry)

        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME})
        q._resolve_decider_names([SUB_USER_A], cog, "us-east-1_EXAMPLE")

        self.assertIn(SUB_USER_A, cog.looked_up_subs,
                      "expired cache entry must trigger a new lookup (X6)")

    def test_exception_cached_with_short_ttl(self):
        """A lookup exception is cached for ~_NAME_CACHE_EXCEPTION_TTL_S, not the full TTL (FG7.10).

        Catches X6e (cache exceptions for _NAME_CACHE_TTL_S = 300 s instead of
        _NAME_CACHE_EXCEPTION_TTL_S = 30 s): with the mutant, a throttling burst
        blanks names for 5 minutes, not ~30 seconds.
        """
        error = Exception("Throttling")
        cog = _MockCognito({}, error=error)
        q._resolve_decider_names([SUB_USER_A], cog, "us-east-1_EXAMPLE")

        # The entry must be in the cache (exception is cached).
        self.assertIn(SUB_USER_A, q._NAME_CACHE)
        _, expiry = q._NAME_CACHE[SUB_USER_A]
        now = q.time.monotonic()
        ttl = expiry - now
        self.assertGreater(ttl, 0, "exception entry must be cached (ttl > 0)")
        # Expiry must be close to _NAME_CACHE_EXCEPTION_TTL_S (~30s), not the 300s TTL.
        self.assertLessEqual(
            ttl, q._NAME_CACHE_EXCEPTION_TTL_S + 2,
            f"exception must be cached for at most ~{q._NAME_CACHE_EXCEPTION_TTL_S}s (X6e); "
            f"got {ttl:.1f}s",
        )
        # Explicitly below the full 300s TTL.
        self.assertLess(
            ttl, q._NAME_CACHE_TTL_S / 2,
            f"exception TTL ({ttl:.1f}s) must be well below the "
            f"normal {q._NAME_CACHE_TTL_S}s TTL (X6e)",
        )

    # ── FG7.11: non-string decided_by.id (non-string-id mutant) ──────────────

    def test_non_string_id_gives_200_with_null_name(self):
        """A non-string decided_by.id skips the lookup and gives 200 with null name (FG7.11).

        Catches the non-string-id mutant (drop the isinstance(id, str) check):
        without the guard, dict.fromkeys or name_by_sub.get raises TypeError for
        an unhashable id (list, dict), and the route answers 500.  On main the
        same row answers 200 with null (spec G7 'a failure gives null / 200').
        """
        non_string_id_action = decision(
            "FIND-A1", "FLEET-A",
            decided_by={"kind": "operator", "id": [1, 2, 3]},  # list: unhashable
        )
        ddb = tables(
            [finding("FIND-A1", "FLEET-A")],
            [non_string_id_action],
        )
        cog = _MockCognito({})

        status, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog)

        self.assertEqual(status, 200, "non-string id must not cause a 500 (non-string-id mutant)")
        items_with_decision = [i for i in body.get("items", []) if i.get("decision")]
        self.assertEqual(len(items_with_decision), 1)
        self.assertIsNone(
            items_with_decision[0]["decision"]["decidedByName"],
            "non-string id must give null decidedByName (non-string-id mutant)",
        )
        # No Cognito lookup for a non-string id.
        self.assertEqual(cog.looked_up_subs, [],
                         "non-string id must not trigger a Cognito lookup")

    def test_patch_loop_guards_protect_against_malformed_id(self):
        """Malformed id row next to a valid sub: named on valid, null on malformed (NS-p1, NS-p2).

        The collection phase (NS-c1/NS-c2) skips FIND-A1's list id so _g7_subs is
        non-empty (Alice's sub from FIND-A2).  This forces the patch loops to run,
        exercising the isinstance guards inside them:

          NS-p1: drop isinstance at fi_action_queue.py:1278 (items patch loop)
                 → name_by_sub.get([1, 2, 3]) → TypeError: unhashable type → 500
          NS-p2: drop isinstance at fi_action_queue.py:1285 (activity patch loop)
                 → same TypeError in the activity events loop → 500

        view=full exercises both loops; view=activity exercises the activity loop (NS-p2).
        """
        malformed_action = decision(
            "FIND-A1", "FLEET-A",
            decided_by={"kind": "operator", "id": [1, 2, 3]},  # list: unhashable
        )
        valid_action = _decided("FIND-A2", "FLEET-A", sub=SUB_USER_A)
        ddb = tables(
            [finding("FIND-A1", "FLEET-A"), finding("FIND-A2", "FLEET-A")],
            [malformed_action, valid_action],
        )
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME})

        # view=full: exercises both the items-patch-loop (NS-p1 :1278) and the
        # activity-patch-loop (NS-p2 :1285).  Without the isinstance guard the
        # route raises TypeError when it calls name_by_sub.get([1, 2, 3]).
        status, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog)

        self.assertEqual(
            status, 200,
            "malformed id row must not cause 500 when a valid sub is present (NS-p1/NS-p2)",
        )

        # Items: FIND-A2 (Alice) named; FIND-A1 (malformed list id) null (NS-p1 :1278).
        items = body.get("items", [])
        a2_item = next((i for i in items if i.get("findingId") == "FIND-A2"), None)
        a1_item = next((i for i in items if i.get("findingId") == "FIND-A1"), None)
        self.assertIsNotNone(a2_item, "FIND-A2 must appear in items")
        self.assertIsNotNone(a1_item, "FIND-A1 must appear in items")
        self.assertEqual(
            a2_item["decision"]["decidedByName"], DECIDER_A_NAME,
            "valid sub (Alice) must be named in items (NS-p1 :1278)",
        )
        self.assertIsNone(
            a1_item["decision"]["decidedByName"],
            "list id must give null in items, not raise TypeError (NS-p1 :1278)",
        )

        # Activity: same checks via the activity-patch-loop (NS-p2 :1285).
        activity = body.get("activity", [])
        decided = [e for e in activity if e.get("type") == "decided"]
        a2_evt = next((e for e in decided if e.get("findingId") == "FIND-A2"), None)
        a1_evt = next((e for e in decided if e.get("findingId") == "FIND-A1"), None)
        self.assertIsNotNone(a2_evt, "FIND-A2 must appear in activity decided events")
        self.assertIsNotNone(a1_evt, "FIND-A1 must appear in activity decided events")
        self.assertEqual(
            a2_evt["decidedByName"], DECIDER_A_NAME,
            "valid sub (Alice) must be named in activity (NS-p2 :1285)",
        )
        self.assertIsNone(
            a1_evt["decidedByName"],
            "list id must give null in activity, not raise TypeError (NS-p2 :1285)",
        )

        # view=activity: exercises the activity-patch-loop (NS-p2) while items is empty.
        cog2 = _MockCognito({SUB_USER_A: DECIDER_A_NAME})
        status_act, body_act = _get_queue_with_cognito(OPERATOR_A, ddb, cog2, view="activity")
        self.assertEqual(status_act, 200, "malformed id must not cause 500 in view=activity (NS-p2)")
        act_decided = [e for e in body_act.get("activity", []) if e.get("type") == "decided"]
        a2_act = next((e for e in act_decided if e.get("findingId") == "FIND-A2"), None)
        a1_act = next((e for e in act_decided if e.get("findingId") == "FIND-A1"), None)
        self.assertIsNotNone(a2_act, "FIND-A2 must appear in view=activity decided events")
        self.assertIsNotNone(a1_act, "FIND-A1 must appear in view=activity decided events")
        self.assertEqual(
            a2_act["decidedByName"], DECIDER_A_NAME,
            "valid sub named in view=activity (NS-p2 :1285)",
        )
        self.assertIsNone(
            a1_act["decidedByName"],
            "list id must give null in view=activity (NS-p2 :1285)",
        )

    # ── FG7.12: Suggestions (VG2, S1r, X7b, X7c, S4r) ───────────────────────

    def test_activity_view_shows_decider_names(self):
        """view=activity includes decidedByName on decided events (FG7.12 / VG2).

        Catches VG2 (skip name collection for view=activity): names in the
        activity feed must be resolved when view=activity carries decided events.
        """
        ddb = tables(
            [finding("FIND-A1", "FLEET-A")],
            [_decided("FIND-A1", "FLEET-A", sub=SUB_USER_A)],
        )
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME})

        _, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog, view="activity")

        # activity view: no items list, but activity feed is populated.
        self.assertEqual(body.get("items", []), [], "activity view must carry no items")
        decided_evts = [e for e in body.get("activity", []) if e.get("type") == "decided"]
        self.assertEqual(len(decided_evts), 1, "activity view must include decided events")
        self.assertEqual(
            decided_evts[0]["decidedByName"], DECIDER_A_NAME,
            "view=activity must resolve decider names (VG2)",
        )
        self.assertIn(SUB_USER_A, cog.looked_up_subs,
                      "the sub must be looked up for view=activity (VG2)")

    def test_list_order_preserved_past_20_deciders(self):
        """The cap takes the first MAX_DECIDER_SUBS (20) in display order; last 5 of 25 are null (S1t, S1r).

        Catches:
          S1t (to_fetch[-MAX_DECIDER_SUBS:]): uses the LAST 20 subs in display order,
              leaving the top-5 items (display positions 0-4) unnamed → assertIsNotNone fails.
          S1r (replace dict.fromkeys with set): hash-based ordering → the looked-up
              subs differ from all_subs[:MAX_DECIDER_SUBS] in content or order,
              so assertEqual(cog.looked_up_subs, all_subs[:MAX_DECIDER_SUBS]) fails.
        """
        import uuid
        # 25 findings, each with a unique sub and a unique timestamp so display order
        # is deterministic.  FIND-0 is newest (position 0); FIND-24 is oldest (position 24).
        num = 25  # 5 beyond MAX_DECIDER_SUBS to exercise the cap
        all_subs = [str(uuid.UUID(int=i + 200, version=4)) for i in range(num)]
        findings_list = [
            finding(
                f"FIND-{i}", "FLEET-A",
                # Unique seconds ensure FIND-0 is always first in display order.
                computed_at=f"2026-10-03T00:{num - i - 1:02d}:00Z",
            )
            for i in range(num)
        ]
        decisions_list = [
            _decided(f"FIND-{i}", "FLEET-A", sub=all_subs[i])
            for i in range(num)
        ]
        ddb = tables(findings_list, decisions_list)
        cog = _MockCognito({sub: f"User {i}" for i, sub in enumerate(all_subs)})

        status, body = _get_queue_with_cognito(OPERATOR_A, ddb, cog)
        self.assertEqual(status, 200)

        # Exact ordered equality: looked-up subs must be the first MAX_DECIDER_SUBS
        # in display order (catches S1r if hash order differs in content or sequence).
        self.assertEqual(
            cog.looked_up_subs, all_subs[:q.MAX_DECIDER_SUBS],
            "looked-up subs must equal the first MAX_DECIDER_SUBS in display order (S1r / S1t)",
        )

        # Build findingId → decidedByName map from the response items.
        name_by_fid = {
            item["findingId"]: (item.get("decision") or {}).get("decidedByName")
            for item in body.get("items", [])
            if item.get("findingId")
        }

        # Display positions 0-19 (FIND-0 … FIND-19): must carry names (within cap).
        for i in range(q.MAX_DECIDER_SUBS):
            self.assertIsNotNone(
                name_by_fid.get(f"FIND-{i}"),
                f"FIND-{i} (display position {i}) must have a name — "
                f"cap must take the FIRST {q.MAX_DECIDER_SUBS} subs, not the last (S1t)",
            )

        # Display positions 20-24 (FIND-20 … FIND-24): beyond cap → null.
        for i in range(q.MAX_DECIDER_SUBS, num):
            self.assertIsNone(
                name_by_fid.get(f"FIND-{i}"),
                f"FIND-{i} (display position {i}) must be null — beyond the cap of "
                f"{q.MAX_DECIDER_SUBS} (S1t)",
            )

    def test_expired_entries_purged_on_insert(self):
        """Expired entries are removed when the cache is full, before evicting live entries (FG7.12 / X7b).

        Catches X7b (skip the expired-entry purge loop): without purging, expired
        entries occupy slots and LIVE entries are evicted prematurely.

        Setup: 100 live entries at the HEAD (inserted first), then 400 expired
        entries at the TAIL.  Without the purge, the single fallback eviction
        removes a LIVE entry (the oldest = head).  With the purge, all 400
        expired entries are removed first and no live entry is evicted.
        """
        import uuid
        max_size = q._NAME_CACHE_MAX  # 500
        now_t = q.time.monotonic()
        # Live entries at the HEAD (inserted first → first to be evicted without purge).
        live_subs = [str(uuid.UUID(int=i + 1000, version=4)) for i in range(100)]
        for sub in live_subs:
            q._NAME_CACHE[sub] = ("LiveName", now_t + 9999.0)
        # Expired entries at the TAIL (inserted after).
        for i in range(400):
            sub = str(uuid.UUID(int=i + 1, version=4))
            q._NAME_CACHE[sub] = ("OldName", now_t - 1.0)
        self.assertEqual(len(q._NAME_CACHE), max_size, "pre-condition: cache is full (500)")
        # Without purge, eviction hits live_subs[0] (the head / oldest entry).
        self.assertEqual(list(q._NAME_CACHE.keys())[0], live_subs[0],
                         "pre-condition: live entry is at head (first eviction target)")

        # One more lookup triggers the full-cache path.
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME})
        q._resolve_decider_names([SUB_USER_A], cog, "us-east-1_EXAMPLE")

        # ALL 100 live entries must survive (expired entries were removed first, X7b).
        for sub in live_subs:
            self.assertIn(
                sub, q._NAME_CACHE,
                f"live entry {sub[:8]}… must survive when expired ones are purged first (X7b)",
            )

    def test_pop_before_reinsert_moves_to_tail(self):
        """Re-inserting a refreshed entry moves it to the cache's insertion-order tail (FG7.12 / X7c).

        Catches X7c (drop the pop before re-insert): without the pop, the
        existing key stays at its original dict position and eviction sees it
        as old even after a fresh TTL is written.
        """
        import uuid
        now_t = q.time.monotonic()
        filler_sub = str(uuid.UUID(int=600, version=4))
        # Place sub-A at the head, then filler after it.
        q._NAME_CACHE[SUB_USER_A] = ("Old", now_t - 1.0)  # expired → will be re-fetched
        q._NAME_CACHE[filler_sub]  = ("Filler", now_t + 9999.0)
        # Verify sub-A is at the head before the lookup.
        self.assertEqual(list(q._NAME_CACHE.keys())[0], SUB_USER_A,
                         "pre-condition: sub-A is at the head")

        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME})
        q._resolve_decider_names([SUB_USER_A], cog, "us-east-1_EXAMPLE")

        # After re-insert, sub-A must be at the TAIL (last key), not the head.
        keys = list(q._NAME_CACHE.keys())
        self.assertEqual(
            keys[-1], SUB_USER_A,
            "refreshed entry must move to tail after pop + re-insert (X7c)",
        )
        self.assertNotEqual(
            keys[0], SUB_USER_A,
            "refreshed entry must NOT remain at original head position (X7c)",
        )

    def test_fullmatch_rejects_trailing_newline_in_sub(self):
        """A sub with a trailing newline is rejected by fullmatch (FG7.12 / S4r).

        Catches S4r (replace fullmatch with match): Python's re.match with ``$``
        accepts ``"<uuid>\\n"`` because ``$`` matches before a trailing newline.
        fullmatch rejects it, preventing a poisoned Cognito filter string.
        """
        sub_with_newline = SUB_USER_A + "\n"
        cog = _MockCognito({SUB_USER_A: DECIDER_A_NAME})

        result = q._resolve_decider_names([sub_with_newline], cog, "us-east-1_EXAMPLE")

        self.assertEqual(cog.looked_up_subs, [],
                         "sub with trailing newline must be rejected by fullmatch (S4r)")
        self.assertNotIn(sub_with_newline, result)


if __name__ == "__main__":
    unittest.main()
