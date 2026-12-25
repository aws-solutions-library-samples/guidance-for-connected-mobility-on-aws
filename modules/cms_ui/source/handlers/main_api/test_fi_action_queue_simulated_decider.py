# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Simulated fleet operator decisions flow through public_action and the activity projection.

Spec D10f: ``decided_by.kind == "simulated_fleet_operator"`` must be preserved in the
browser-visible ``decidedByKind`` field, while ``decided_by.id`` and any resolved name
MUST NOT appear (no person to attribute).

Run from ``modules/cms_ui/source/handlers/main_api/``::

    python3 -m pytest -p no:cacheprovider -q test_fi_action_queue_simulated_decider.py
"""
from __future__ import annotations

import json
import os
import sys
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("REDIS_ENDPOINT", "")
os.environ.setdefault("SAFETY_EVENTS_TABLE_NAME", "test-safety-events")
os.environ.setdefault("VEHICLES_TABLE_NAME", "test-vehicles")
os.environ.setdefault("FLEETS_TABLE_NAME", "test-fleets")
os.environ.setdefault("DASHBOARD_METRICS_CACHE_TABLE", "test-cache")
os.environ.setdefault("DRIVERS_TABLE_NAME", "test-drivers")
os.environ.setdefault("SERVICE_HISTORY_TABLE_NAME", "test-service-history")
os.environ.setdefault("FLEET_ENROLLMENT_TABLE_NAME", "test-enrollment")
os.environ.setdefault("TRIPS_TABLE_NAME", "test-trips")
os.environ.setdefault("USER_POOL_ID", "us-east-1_EXAMPLE")

from unittest.mock import MagicMock  # noqa: E402

boto3_stub = MagicMock()
boto3_stub.resource = MagicMock(return_value=MagicMock())
boto3_stub.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault("boto3", boto3_stub)
cache_stub = MagicMock()
cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault("cache_client", cache_stub)
sys.modules.setdefault("event_catalog_helper", MagicMock())

import fi_action_queue as q  # noqa: E402

SIM_KIND = "simulated_fleet_operator"
INTERNAL_ID = "sub-internal-simulated-value"


def _make_action(kind: str, action_id: str = "ACT-SIM-1",
                 finding_id: str = "FIND-SIM-1") -> dict:
    return {
        "action_id": action_id,
        "finding_id": finding_id,
        "action_kind": "acknowledge_only",
        "target_system": "none",
        "status": "approved",
        "decision": "approved",
        "decided_by": {"kind": kind, "id": INTERNAL_ID},
        "created_at": "2026-11-02T10:00:00Z",
        "updated_at": "2026-11-02T10:00:00Z",
        "target_ref": None,
        "audit_trail": [],
        "parameters": {},
    }


# ── public_action ────────────────────────────────────────────────────────────

class TestPublicActionSimulatedDecider(unittest.TestCase):
    """public_action passes decidedByKind through for simulated_fleet_operator."""

    def setUp(self):
        self.out = q.public_action(_make_action(SIM_KIND))

    def test_simulated_kind_is_preserved(self):
        """L1 mutant: drop SIM_KIND from the public_action allowlist → fails here."""
        self.assertEqual(self.out["decidedByKind"], SIM_KIND)

    def test_internal_id_never_leaves_cms(self):
        """decided_by.id must not appear anywhere in the output (spec §7)."""
        self.assertIsNone(self.out.get("decidedById"))
        self.assertNotIn(INTERNAL_ID, json.dumps(self.out))

    def test_decided_by_name_is_none_via_read_queue(self):
        """decidedByName is null for simulated_fleet_operator even when Cognito would return a name.

        The old test called public_action() directly where decidedByName is always None.
        This test goes through read_queue with a resolver that WOULD return a name for the sub,
        proving the kind-filter in G7 blocks lookups for simulated_fleet_operator.
        Mutation N1 target: if the kind check were dropped, the name would appear.
        """
        import re
        from test_fi_action_queue import (
            OPERATOR_A as _OP_A,
            NOW as _RQ_NOW,
            STAGE_ENV as _RQ_ENV,
            TOKEN as _RQ_TOKEN,
            finding as _rq_finding,
            decision as _rq_decision,
            tables as _rq_tables,
            FakeAvx as _FakeAvx,
        )
        _SIM_SUB = "eeeeaaaa-0005-4005-8005-eefacebb1234"

        class _MockCog:
            def __init__(self):
                self.looked_up_subs = []
            def list_users(self, *, UserPoolId, Filter, Limit=1):
                m = re.match(r'sub\s*=\s*"([^"]*)"', Filter)
                sub = m.group(1) if m else ""
                self.looked_up_subs.append(sub)
                if sub == _SIM_SUB:
                    return {"Users": [{"Username": sub,
                                       "Attributes": [{"Name": "name",
                                                        "Value": "Sim Operator"}]}]}
                return {"Users": []}

        q._NAME_CACHE.clear()
        fi = _rq_finding("FIND-SIM-1", "FLEET-A")
        act = _rq_decision("FIND-SIM-1", "FLEET-A",
                           decided_by={"kind": SIM_KIND, "id": _SIM_SUB})
        ddb = _rq_tables([fi], [act])
        cog = _MockCog()
        resp = q.route(
            method="GET",
            path=q.ACTIONS_PATH,
            query={},
            raw_body=None,
            headers={"Authorization": _RQ_TOKEN},
            caller=_OP_A,
            dynamodb=ddb,
            environ={**_RQ_ENV, "USER_POOL_ID": "us-east-1_EXAMPLE"},
            opener=_FakeAvx(),
            now=_RQ_NOW,
            cognito=cog,
        )
        body = json.loads(resp["body"])
        items_with_decision = [i for i in body["items"] if i.get("decision")]
        self.assertGreater(len(items_with_decision), 0)
        # No name for simulated kind (catches N1 mutation)
        self.assertIsNone(items_with_decision[0]["decision"]["decidedByName"])
        self.assertNotIn(_SIM_SUB, cog.looked_up_subs,
                         "simulated sub must not be passed to Cognito")

    def test_unknown_kind_maps_to_none(self):
        out = q.public_action(_make_action("unknown_robot"))
        self.assertIsNone(out["decidedByKind"])

    def test_known_kinds_still_pass(self):
        for kind in ("operator", "user", "rule"):
            with self.subTest(kind=kind):
                self.assertEqual(q.public_action(_make_action(kind))["decidedByKind"], kind)


# ── _activity (activity events projection) ──────────────────────────────────

class TestActivityEventsSimulatedDecider(unittest.TestCase):
    """_activity preserves decidedByKind for simulated_fleet_operator."""

    def _events(self, kind: str, fid: str = "FIND-SIM-1"):
        action = _make_action(kind, finding_id=fid)
        findings: list = []
        decisions = {fid: action}
        features = {fid: "fleet_health"}
        return q._activity(findings, decisions, features)

    def test_simulated_kind_preserved_in_activity(self):
        """L1 mutant: drop SIM_KIND from the _activity allowlist → fails here."""
        decided = [e for e in self._events(SIM_KIND) if e.get("type") == "decided"]
        self.assertTrue(decided, "expected a decided event")
        self.assertEqual(decided[0]["decidedByKind"], SIM_KIND)

    def test_activity_decided_by_name_is_none_via_read_queue(self):
        """decidedByName is null on the activity decided event for simulated_fleet_operator.

        Same route-level approach as test_decided_by_name_is_none_via_read_queue: checks both
        items and activity in one call, confirming the kind-filter propagates to _activity too.
        """
        import re
        from test_fi_action_queue import (
            OPERATOR_A as _OP_A2,
            NOW as _RQ_NOW2,
            STAGE_ENV as _RQ_ENV2,
            TOKEN as _RQ_TOKEN2,
            finding as _rq_finding2,
            decision as _rq_decision2,
            tables as _rq_tables2,
            FakeAvx as _FakeAvx2,
        )
        _SIM_SUB2 = "ffff0000-0006-4006-8006-ffeeddccbbaa"

        class _MockCog2:
            def __init__(self):
                self.looked_up_subs = []
            def list_users(self, *, UserPoolId, Filter, Limit=1):
                m = re.match(r'sub\s*=\s*"([^"]*)"', Filter)
                sub = m.group(1) if m else ""
                self.looked_up_subs.append(sub)
                if sub == _SIM_SUB2:
                    return {"Users": [{"Username": sub,
                                       "Attributes": [{"Name": "name",
                                                        "Value": "Sim Operator 2"}]}]}
                return {"Users": []}

        q._NAME_CACHE.clear()
        fid = "FIND-SIM-ACT-1"
        fi = _rq_finding2(fid, "FLEET-A")
        act = _rq_decision2(fid, "FLEET-A",
                            decided_by={"kind": SIM_KIND, "id": _SIM_SUB2})
        ddb = _rq_tables2([fi], [act])
        cog = _MockCog2()
        resp = q.route(
            method="GET",
            path=q.ACTIONS_PATH,
            query={},
            raw_body=None,
            headers={"Authorization": _RQ_TOKEN2},
            caller=_OP_A2,
            dynamodb=ddb,
            environ={**_RQ_ENV2, "USER_POOL_ID": "us-east-1_EXAMPLE"},
            opener=_FakeAvx2(),
            now=_RQ_NOW2,
            cognito=cog,
        )
        body = json.loads(resp["body"])
        decided_evts = [e for e in body.get("activity", []) if e.get("type") == "decided"]
        self.assertGreater(len(decided_evts), 0, "expected a decided event in activity")
        self.assertIsNone(decided_evts[0]["decidedByName"])

    def test_unknown_kind_is_none_in_activity(self):
        decided = [e for e in self._events("unknown_bot") if e.get("type") == "decided"]
        self.assertTrue(decided)
        self.assertIsNone(decided[0]["decidedByKind"])

    def test_known_kinds_still_pass_activity(self):
        for kind in ("operator", "user", "rule"):
            with self.subTest(kind=kind):
                decided = [e for e in self._events(kind) if e.get("type") == "decided"]
                self.assertTrue(decided)
                self.assertEqual(decided[0]["decidedByKind"], kind)


if __name__ == "__main__":
    unittest.main()
