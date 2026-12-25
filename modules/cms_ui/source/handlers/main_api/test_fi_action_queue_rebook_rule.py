# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Stage E G8 (spec 2026-11-02-fi-ground-book-return D7):
# book_fleet_service moves to AUTO_APPROVABLE_KINDS under the rebook rule.
# A first booking (subject_key service/1) never qualifies; a rebooking
# (subject_key service/N, N≥2) does.  A rule-decided item's decision must
# show decidedByKind="rule" with no person's name.

import unittest
from datetime import datetime, timezone

import fi_action_queue as q

NOW = datetime(2026, 11, 2, 12, 0, 0, tzinfo=timezone.utc)

BFS_REC = {
    "action_kind": "book_fleet_service",
    "target_system": "dms",
    "parameters": {"vehicle_vin": "VIN1", "urgency": "this_week", "needs": []},
}


def _bfs_finding(subject_key, **over):
    """A minimal book_fleet_service Finding with a given subject_key."""
    row = {
        "finding_id": "BKG-001",
        "fleet_id": "FLEET-A",
        "agent_id": "agent-fi-fleet-health",
        "finding_kind": "fleet.health.booking",
        "severity": "attention",
        "confidence": "high",
        "headline": "Book fleet service",
        "detail": "detail",
        "computed_at": "2026-11-01T06:00:00Z",
        "expires_at": "2026-11-08T06:00:00Z",
        "agent_version": "1.0.0",
        "scope": {"fleet_id": "FLEET-A"},
        "finding_key": "k",
        "inputs_hash": "h",
        "subject_key": subject_key,
        "tokens_used": 0,
        "cost_usd": 0,
        "audit_trail": [],
        "evidence": [],
        "recommended_action": BFS_REC,
    }
    row.update(over)
    return row


class TestRebookEligibility(unittest.TestCase):
    """autoApprovable reflects the rebook eligibility predicate."""

    def test_rebook_subject_key_n2_is_auto_approvable(self):
        """service/2: second booking → autoApprovable=True."""
        item = q.queue_item(_bfs_finding("service/2"), None, NOW)
        self.assertTrue(item["autoApprovable"])
        self.assertIsNone(item["operatorRequiredReason"])

    def test_rebook_subject_key_n10_is_auto_approvable(self):
        """service/10: any n≥2 qualifies."""
        item = q.queue_item(_bfs_finding("service/10"), None, NOW)
        self.assertTrue(item["autoApprovable"])

    def test_first_booking_subject_key_n1_is_not_auto_approvable(self):
        """service/1: first booking → autoApprovable=False (K1 guard)."""
        item = q.queue_item(_bfs_finding("service/1"), None, NOW)
        self.assertFalse(item["autoApprovable"])

    def test_first_booking_has_operator_required_reason(self):
        """service/1: operatorRequiredReason must be set (spec D7: first booking always needs an operator)."""
        item = q.queue_item(_bfs_finding("service/1"), None, NOW)
        self.assertEqual(item["operatorRequiredReason"], "A first booking needs a fleet operator.")

    def test_rebooking_has_no_operator_required_reason(self):
        """service/2: rebook-eligible → operatorRequiredReason is None (rule can decide)."""
        item = q.queue_item(_bfs_finding("service/2"), None, NOW)
        self.assertIsNone(item["operatorRequiredReason"])

    def test_missing_subject_key_is_not_auto_approvable(self):
        """No subject_key → autoApprovable=False."""
        finding = _bfs_finding("service/2")
        del finding["subject_key"]
        item = q.queue_item(finding, None, NOW)
        self.assertFalse(item["autoApprovable"])

    def test_subject_key_service_zero_is_not_auto_approvable(self):
        """service/0 does not match [1-9]\\d* → False."""
        item = q.queue_item(_bfs_finding("service/0"), None, NOW)
        self.assertFalse(item["autoApprovable"])

    def test_acknowledge_only_autoApprovable_unaffected(self):
        """Other kinds in AUTO_APPROVABLE_KINDS are not gated."""
        ack_finding = {
            "finding_id": "ACK-001",
            "fleet_id": "FLEET-A",
            "agent_id": "agent-fi-cost",
            "finding_kind": "fleet.cost.anomaly",
            "severity": "attention",
            "confidence": "high",
            "headline": "ACK",
            "detail": "d",
            "computed_at": "2026-11-01T06:00:00Z",
            "expires_at": "2026-11-08T06:00:00Z",
            "agent_version": "1.0.0",
            "scope": {"fleet_id": "FLEET-A"},
            "finding_key": "k",
            "inputs_hash": "h",
            "subject_key": "s",
            "tokens_used": 0,
            "cost_usd": 0,
            "audit_trail": [],
            "evidence": [],
            "recommended_action": {
                "action_kind": "acknowledge_only",
                "target_system": "none",
                "parameters": {},
            },
        }
        item = q.queue_item(ack_finding, None, NOW)
        self.assertTrue(item["autoApprovable"])


class TestRuleDecidedItem(unittest.TestCase):
    """A rule-decided book_fleet_service item carries no person's name.

    Tests go through read_queue (via q.route) with a Cognito mock that WOULD
    return a name for the sub — proving that kind='rule' is never resolved,
    not just that public_action returns None in isolation.
    """

    def _get_queue_with_rule_action(self, cog, rule_sub):
        """Call the route with a rule-decided bfs finding and the given Cognito mock."""
        from test_fi_action_queue import (
            OPERATOR_A, NOW as _NOW, STAGE_ENV, TOKEN,
            finding as _tf_finding, decision as _tf_decision,
            tables as _tf_tables, FakeAvx,
        )
        q._NAME_CACHE.clear()
        fi = _tf_finding("FIND-BFS-1", "FLEET-A",
                         recommended_action=BFS_REC)
        act = _tf_decision("FIND-BFS-1", "FLEET-A",
                           decided_by={"kind": "rule", "id": rule_sub},
                           action_kind="book_fleet_service",
                           target_system="dms",
                           status="auto_approved",
                           decision_="approved")
        ddb = _tf_tables([fi], [act])
        resp = q.route(
            method="GET",
            path=q.ACTIONS_PATH,
            query={},
            raw_body=None,
            headers={"Authorization": TOKEN},
            caller=OPERATOR_A,
            dynamodb=ddb,
            environ={**STAGE_ENV, "USER_POOL_ID": "us-east-1_EXAMPLE"},
            opener=FakeAvx(),
            now=_NOW,
            cognito=cog,
        )
        import json as _json
        return resp["statusCode"], (_json.loads(resp["body"]) if resp["body"] else None)

    def test_rule_decided_item_has_no_name_through_read_queue(self):
        """decidedByName is null for kind='rule' even when Cognito has a name for the sub.

        Mutation N2 target: if the kind check in resolve_decider_names were dropped,
        Cognito would be called and the name would appear.
        """
        import re
        rule_sub = "dddd0000-0004-4004-8004-ddeeffaabbcc"

        class _MockCognito:
            def __init__(self):
                self.looked_up_subs = []
            def list_users(self, *, UserPoolId, Filter, Limit=1):
                m = re.match(r'sub\s*=\s*"([^"]*)"', Filter)
                sub = m.group(1) if m else ""
                self.looked_up_subs.append(sub)
                if sub == rule_sub:
                    return {"Users": [{"Username": sub,
                                       "Attributes": [{"Name": "name",
                                                        "Value": "Should-Not-Appear"}]}]}
                return {"Users": []}

        cog = _MockCognito()
        status, body = self._get_queue_with_rule_action(cog, rule_sub)
        self.assertEqual(status, 200)
        items_with_decision = [i for i in body["items"] if i.get("decision")]
        self.assertGreater(len(items_with_decision), 0, "expected at least one decided item")
        # No name for a rule decision (catches M-b / N2 mutation)
        self.assertIsNone(items_with_decision[0]["decision"]["decidedByName"])
        # Cognito was never consulted for the rule sub
        self.assertNotIn(rule_sub, cog.looked_up_subs,
                         "rule sub must not be passed to Cognito")

    def test_rule_decided_item_decidedByKind_is_rule(self):
        """The string 'rule' matches the allowlist in public_action."""
        action = {
            "action_id": "ACT-001",
            "finding_id": "BKG-001",
            "fleet_id": "FLEET-A",
            "action_kind": "book_fleet_service",
            "target_system": "dms",
            "status": "auto_approved",
            "decision": "approved",
            "decided_by": {"kind": "rule", "id": "rule-book_fleet_service"},
            "created_by": "rule-book_fleet_service",
            "created_at": "2026-11-01T07:00:00Z",
            "updated_at": "2026-11-01T07:00:00Z",
            "audit_trail": [],
        }
        public = q.public_action(action)
        # "Approved by an auto-approval rule" / "Auto-approval rule": decidedByKind drives the UI.
        self.assertEqual(public["decidedByKind"], "rule")


if __name__ == "__main__":
    unittest.main()
