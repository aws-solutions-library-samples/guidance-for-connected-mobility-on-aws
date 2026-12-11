"""view=activity projection equivalence, checked by real DynamoDB via moto.

Spec: .kiro/specs/2026-10-29-fi-agent-activity-paging/spec.md D1

moto honours ProjectionExpression; the unit FakeTable now also honours it (since
commit eed10d557). These cases
verify that using a projection for view=activity yields the same answer as
view=full on the same full rows — and that view=activity adds nextCursor.

Run by tests/test_fi_activity_projection_moto.py in a child process (other
main_api test files stub boto3 with a MagicMock which moto can't use), or
directly::

    python -m pytest -q tests/fi_activity_projection_moto_cases.py
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

HANDLER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HANDLER_DIR)
import fi_action_queue as q  # noqa: E402

NOW = datetime(2026, 10, 29, 12, 0, 0, tzinfo=timezone.utc)
REGION = "us-east-1"
STAGE = "moto-act-test"
T_FINDINGS = f"vsa-{STAGE}-avx-findings"
T_ACTIONS = f"vsa-{STAGE}-avx-actions"
T_RUNS = f"vsa-{STAGE}-avx-agent-runs"
T_RULES = f"vsa-{STAGE}-avx-approval-rules"
T_FLEETS = f"vsa-{STAGE}-fleets"
FLEET = "FLEET-MOTO"
ENV = {
    "DEPLOYMENT_STAGE": STAGE,
    "FLEETS_TABLE_NAME": T_FLEETS,
    "USER_POOL_ID": "",
    "AVX_API_ENDPOINT": "https://avx.example.invalid/",
}


def _finding(fid, fleet=FLEET, computed_at="2026-10-29T10:00:00Z", **over):
    row = {
        "finding_id": fid, "fleet_id": fleet, "agent_id": "agent-fi-cost",
        "finding_kind": "fleet.cost.anomaly", "severity": "attention",
        "confidence": "high", "headline": f"{fid} headline",
        "computed_at": computed_at, "expires_at": "2026-10-30T10:00:00Z",
        "agent_version": "1.0.0", "scope": {"fleet_id": fleet},
        "finding_key": "k", "inputs_hash": "h", "subject_key": "s",
        "tokens_used": Decimal("0"), "cost_usd": Decimal("0"),
        "recommended_action": {
            "action_kind": "acknowledge_only", "target_system": "none",
            "parameters": {}, "estimated_value_usd": Decimal("40"),
        },
        "evidence": [], "audit_trail": [],
    }
    row.update(over)
    return row


def _action(fid, fleet=FLEET, created_at="2026-10-29T11:00:00Z"):
    return {
        "action_id": q.decision_id(fid), "finding_id": fid, "fleet_id": fleet,
        "action_kind": "acknowledge_only", "target_system": "none",
        "status": "pending_execution", "decision": "approved",
        "decided_by": {"kind": "rule", "id": "rule-1"},
        "created_by": "rule-1", "created_at": created_at, "updated_at": created_at,
        "parameters": {}, "audit_trail": [],
    }


@pytest.fixture(scope="module")
def moto_env():
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name=REGION)
        # Findings table
        ft = ddb.create_table(
            TableName=T_FINDINGS,
            KeySchema=[{"AttributeName": "finding_id", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "finding_id", "AttributeType": "S"},
                {"AttributeName": "fleet_id", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "by_fleet",
                "KeySchema": [{"AttributeName": "fleet_id", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            }],
            BillingMode="PAY_PER_REQUEST",
        )
        # Actions table
        at = ddb.create_table(
            TableName=T_ACTIONS,
            KeySchema=[{"AttributeName": "action_id", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "action_id", "AttributeType": "S"},
                {"AttributeName": "fleet_id", "AttributeType": "S"},
                {"AttributeName": "updated_at", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "by_fleet",
                "KeySchema": [
                    {"AttributeName": "fleet_id", "KeyType": "HASH"},
                    {"AttributeName": "updated_at", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }],
            BillingMode="PAY_PER_REQUEST",
        )
        # Runs table
        rt = ddb.create_table(
            TableName=T_RUNS,
            KeySchema=[
                {"AttributeName": "agent_component", "KeyType": "HASH"},
                {"AttributeName": "started_at", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "agent_component", "AttributeType": "S"},
                {"AttributeName": "started_at", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        # Rules table
        rlt = ddb.create_table(
            TableName=T_RULES,
            KeySchema=[
                {"AttributeName": "fleet_id", "KeyType": "HASH"},
                {"AttributeName": "rule_id", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "fleet_id", "AttributeType": "S"},
                {"AttributeName": "rule_id", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        # Fleets table
        flt = ddb.create_table(
            TableName=T_FLEETS,
            KeySchema=[{"AttributeName": "fleetId", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "fleetId", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        flt.put_item(Item={"fleetId": FLEET})

        # Seed: 6 live findings + 1 expired FI finding (M-F7) + 1 expired informational
        # (M-I1).  M-F7 and M-I1 are used to guard expires_at in the projection (M1).
        # Without expires_at in the projection, _expired() returns False for every row:
        #   M-F7 (FI) is counted as pending instead of expired → summary.byStatus differs
        #   M-I1 (informational) is not filtered out → extra event in activity walk
        # Both are caught by test_summary_matches and test_activity_equals_full_activity_list.
        # M-F2's location is used to guard location in the projection (M2), via
        # test_location_filter_activity_equals_full.
        findings = [
            _finding("M-F1", computed_at="2026-10-29T10:05:00Z",
                     severity="attention", agent_id="agent-fi-cost",
                     agent_version="1.0.0"),
            _finding("M-F2", computed_at="2026-10-29T10:04:00Z",
                     severity="issue", agent_id="agent-fi-recall",
                     agent_version="2.0.0",
                     location={"location_id": "LOC-1"}),
            _finding("M-F3", computed_at="2026-10-29T10:03:00Z",
                     severity="critical", agent_id="agent-fi-cost",
                     agent_version="1.1.0"),
            _finding("M-F4", computed_at="2026-10-29T10:02:00Z",
                     severity="attention", agent_id="agent-fi-cost",
                     agent_version="1.0.5"),
            _finding("M-F5", computed_at="2026-10-29T10:01:00Z",
                     severity="issue", agent_id="agent-fi-recall",
                     agent_version="3.0.0"),
            _finding("M-F6", computed_at="2026-10-29T10:00:00Z",
                     severity="low", agent_id="agent-fi-cost",
                     agent_version="1.0.0"),
            # Expired FI finding: expires_at before NOW (2026-10-29T12:00Z).
            # In view=full: queueStatus=expired (summary.byStatus.expired=1).
            # In view=activity with expires_at dropped: queueStatus=pending instead →
            # test_summary_matches fails (M1).
            _finding("M-F7", computed_at="2026-10-29T09:59:00Z",
                     severity="attention", agent_id="agent-fi-cost",
                     agent_version="1.0.0",
                     expires_at="2026-10-28T10:00:00Z"),
        ]
        # Expired informational finding: no recommended_action, expires_at before NOW.
        # In view=full: filtered out (expired informational items are hidden).
        # In view=activity with expires_at dropped: NOT filtered out → extra recommended
        # event → test_activity_equals_full_activity_list fails (M1).
        _exp_info = {k: v for k, v in
                     _finding("M-I1", computed_at="2026-10-28T09:00:00Z",
                               severity="low", agent_id="agent-fi-cost",
                               agent_version="1.0.0",
                               expires_at="2026-10-28T10:00:00Z").items()
                     if k != "recommended_action"}
        actions = [
            _action("M-F2", created_at="2026-10-29T10:04:00Z"),
            _action("M-F4", created_at="2026-10-29T10:02:00Z"),
        ]
        for item in findings:
            ft.put_item(Item=item)
        ft.put_item(Item=_exp_info)
        for item in actions:
            at.put_item(Item=item)

        yield ddb


def _call(ddb, view, **extra):
    caller = q.Caller(
        groups=frozenset({"platform-admin"}), fleet_ids=(), unscoped=True,
        read_only=False, sub="sub-admin",
    )
    resp = q.route(
        method="GET", path=q.ACTIONS_PATH,
        query={"view": view, "fleetId": FLEET, **extra},
        raw_body=None, headers={"Authorization": "tok"},
        caller=caller, dynamodb=ddb, environ=ENV, now=NOW,
    )
    assert resp["statusCode"] == 200, resp
    return json.loads(resp["body"])


# ── Cases ─────────────────────────────────────────────────────────────────────

class TestActivityProjectionEquivalence:
    """view=activity (with projection) same answer as view=full on same data."""

    def test_next_cursor_in_activity_response(self, moto_env):
        """NEW: view=activity response must include nextCursor.
        RED on fb32639bc because nextCursor is not yet added to view=activity."""
        body = _call(moto_env, "activity")
        assert "nextCursor" in body, "view=activity missing nextCursor"

    def test_activity_equals_full_activity_list(self, moto_env):
        """view=activity all pages equals view=full activity — whole event body compared.

        RED when agent_version (or any other projected attribute) is dropped from
        _ACTIVITY_PROJ_ATTRS: activity events carry agentVersion=None while full
        events carry the real value, so the comparison fails.
        """
        body_full = _call(moto_env, "full")
        full_events = body_full["activity"]

        # Collect all activity pages
        all_events, cursor = [], None
        for _ in range(50):
            kw = {"limit": 200}
            if cursor:
                kw["cursor"] = cursor
            body = _call(moto_env, "activity", **kw)
            all_events.extend(body["activity"])
            cursor = body.get("nextCursor")
            if not cursor:
                break

        # Compare whole event bodies (all fields, excluding view-level fields that
        # differ by design: view= is not present on individual events).
        assert len(all_events) == len(full_events), (
            f"page-walk length {len(all_events)} ≠ full length {len(full_events)}"
        )
        for i, (pe, fe) in enumerate(zip(all_events, full_events)):
            assert pe == fe, (
                f"event[{i}] differs between paged activity and full:\n"
                f"  paged={pe}\n  full= {fe}"
            )

    def test_activity_total_matches_full_count(self, moto_env):
        body_act = _call(moto_env, "activity")
        body_full = _call(moto_env, "full")
        assert body_act["activityTotal"] == len(body_full["activity"])

    def test_summary_matches(self, moto_env):
        body_act = _call(moto_env, "activity")
        body_full = _call(moto_env, "full")
        assert body_act["summary"] == body_full["summary"]

    def test_items_total_matches(self, moto_env):
        body_act = _call(moto_env, "activity")
        body_full = _call(moto_env, "full")
        assert body_act["itemsTotal"] == body_full["itemsTotal"]

    def test_queue_state_matches(self, moto_env):
        body_act = _call(moto_env, "activity")
        body_full = _call(moto_env, "full")
        assert body_act["queueState"] == body_full["queueState"]

    def test_as_of_matches(self, moto_env):
        body_act = _call(moto_env, "activity")
        body_full = _call(moto_env, "full")
        assert body_act["asOf"] == body_full["asOf"]

    def test_location_filter_activity_equals_full(self, moto_env):
        """view=activity with location=LOC-1 same events as view=full with same filter.

        RED when location is dropped from _ACTIVITY_PROJ_ATTRS: _location_ids(f) returns
        {} on the projected row, so M-F2 is filtered out in view=activity but not in
        view=full → len(all_events) == 0 while len(full_events) == 1.
        """
        body_full = _call(moto_env, "full", location="LOC-1")
        full_events = body_full["activity"]
        assert len(full_events) >= 1, (
            "view=full with location=LOC-1 must return at least M-F2"
        )

        all_events, cursor = [], None
        for _ in range(50):
            kw = {"limit": 200, "location": "LOC-1"}
            if cursor:
                kw["cursor"] = cursor
            body = _call(moto_env, "activity", **kw)
            all_events.extend(body["activity"])
            cursor = body.get("nextCursor")
            if not cursor:
                break

        assert len(all_events) == len(full_events), (
            f"location-filtered activity length {len(all_events)} "
            f"!= full length {len(full_events)}"
        )
        for i, (pe, fe) in enumerate(zip(all_events, full_events)):
            assert pe == fe, (
                f"event[{i}] differs between location-filtered activity and full:\n"
                f"  activity={pe}\n  full=    {fe}"
            )
