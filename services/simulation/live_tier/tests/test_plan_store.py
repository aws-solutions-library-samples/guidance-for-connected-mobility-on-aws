# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for plan_store.py and coverage_reader.py — task 6.2/6.3.

Mutation log (recorded in /tmp/2026-10-04-cms-adp-convergence-stage2-g6-b1mut/mutants.md):
  M1 drop claim condition        → test_claim_exclusive_one_winner
  M2 write_plan_items overwrites → test_idempotent_rewrite_leaves_started_item_untouched
  M3 untilDate made inclusive    → test_open_live_interval_until_exclusive
"""
from __future__ import annotations

import os
import sys

import boto3
import pytest
from moto import mock_aws

# ── path setup ────────────────────────────────────────────────────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))
_LIVE_TIER = os.path.dirname(_HERE)
sys.path.insert(0, os.path.dirname(os.path.dirname(_LIVE_TIER)))  # services/

import importlib
plan_store = importlib.import_module("simulation.live_tier.plan_store")
coverage_reader = importlib.import_module("simulation.live_tier.coverage_reader")


# ── fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def fake_aws_creds(monkeypatch):
    """Prevent any real AWS call; moto needs these to be set."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SECURITY_TOKEN", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


@pytest.fixture()
def plan_table():
    """Live-plan DynamoDB table (moto mock)."""
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        table = ddb.create_table(
            TableName="cms-test-storage-live-plan",
            KeySchema=[
                {"AttributeName": "planDate", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "planDate", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        table.meta.client.get_waiter("table_exists").wait(TableName="cms-test-storage-live-plan")
        yield table


@pytest.fixture()
def coverage_table():
    """Record-coverage DynamoDB table (moto mock)."""
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        table = ddb.create_table(
            TableName="cms-test-storage-record-coverage",
            KeySchema=[
                {"AttributeName": "vehicleId", "KeyType": "HASH"},
                {"AttributeName": "coverageKey", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId", "AttributeType": "S"},
                {"AttributeName": "coverageKey", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        table.meta.client.get_waiter("table_exists").wait(
            TableName="cms-test-storage-record-coverage"
        )
        yield table


def _make_item(plan_date="2026-10-09", vehicle_id="VEH-001", seq=0, plan_hash="abc123"):
    return {
        "planDate": plan_date,
        "sk": f"{vehicle_id}#{seq:03d}",
        "vehicleId": vehicle_id,
        "kind": "drive",
        "planVersion": "live-plan-v1",
        "planHash": plan_hash,
        "status": "PENDING",
    }


# ── write_plan_items tests ────────────────────────────────────────────────────

@mock_aws
def test_idempotent_rewrite_leaves_started_item_untouched(plan_table):
    """A re-write of an already-STARTED item leaves status and attemptId unchanged.

    Mutation caught: if write_plan_items overwrites unconditionally (drops the
    attribute_not_exists condition), the STARTED item gets overwritten and the
    status reverts to PENDING, causing this test to fail.
    """
    item = _make_item()
    result = plan_store.write_plan_items(plan_table, [item])
    assert result["written"] == 1

    # Simulate the dispatcher claiming it.
    plan_store.claim(
        plan_table, item, attempt_id="attempt-1", now_iso="2026-10-09T10:00:00Z"
    )
    started = plan_table.get_item(Key={"planDate": item["planDate"], "sk": item["sk"]})["Item"]
    assert started["status"] == "STARTED"
    assert started["attemptId"] == "attempt-1"

    # Re-write the same item (same planHash → idempotent path, not overwrite).
    result2 = plan_store.write_plan_items(plan_table, [item])
    assert result2["written"] == 0
    assert result2["unchanged"] == 1
    assert result2["drift"] == []

    # STARTED item must be untouched.
    after = plan_table.get_item(Key={"planDate": item["planDate"], "sk": item["sk"]})["Item"]
    assert after["status"] == "STARTED", "dispatcher's status must not be overwritten"
    assert after["attemptId"] == "attempt-1", "dispatcher's attemptId must not be overwritten"


@mock_aws
def test_changed_plan_reported_as_drift_not_overwritten(plan_table):
    """A changed planHash for an existing item is reported as drift; the row is not overwritten.

    Mutation caught: if the code overwrites on conditional failure instead of
    reporting drift, the PENDING item's planHash changes and the assertion on
    the stored hash fails.
    """
    item = _make_item(plan_hash="hash-v1")
    plan_store.write_plan_items(plan_table, [item])

    new_item = dict(item, planHash="hash-v2")
    result = plan_store.write_plan_items(plan_table, [new_item])
    assert result["drift"] == [item["sk"]]
    assert result["written"] == 0
    assert result["unchanged"] == 0

    # Original row must still have the old planHash.
    stored = plan_table.get_item(Key={"planDate": item["planDate"], "sk": item["sk"]})["Item"]
    assert stored["planHash"] == "hash-v1", "existing item must not be overwritten on drift"


@mock_aws
def test_write_plan_items_rejects_roster_plandate(plan_table):
    """write_plan_items raises ValueError for planDate == 'roster'."""
    bad_item = _make_item(plan_date="roster")
    # The guard's own message: the TTL date parse also refuses 'roster', and a loose
    # match let that second check hide the guard's removal (security review c1, SEC-P2a).
    with pytest.raises(ValueError, match="reserved for the roster"):
        plan_store.write_plan_items(plan_table, [bad_item])


# ── claim / finish tests ──────────────────────────────────────────────────────

@mock_aws
def test_claim_exclusive_one_winner(plan_table):
    """Two concurrent claims of the same item: exactly one returns True.

    Mutation caught: if the claim condition is dropped (unconditional update),
    both calls succeed and the test fails on assert sum([r1, r2]) == 1.
    """
    item = _make_item()
    plan_store.write_plan_items(plan_table, [item])

    r1 = plan_store.claim(plan_table, item, attempt_id="worker-A", now_iso="2026-10-09T10:00:00Z")
    r2 = plan_store.claim(plan_table, item, attempt_id="worker-B", now_iso="2026-10-09T10:00:01Z")
    assert sum([r1, r2]) == 1, "exactly one claim must succeed"


@mock_aws
def test_finish_wrong_attempt_id_is_refused(plan_table):
    """finish() returns False when the attemptId does not match.

    Confirms the condition ``status = STARTED AND attemptId = :a`` is enforced.
    """
    item = _make_item()
    plan_store.write_plan_items(plan_table, [item])
    plan_store.claim(plan_table, item, attempt_id="worker-A", now_iso="2026-10-09T10:00:00Z")

    ok = plan_store.finish(
        plan_table, item,
        attempt_id="wrong-id",
        status="DONE",
        now_iso="2026-10-09T10:30:00Z",
    )
    assert ok is False

    # Status must still be STARTED (not DONE).
    stored = plan_table.get_item(Key={"planDate": item["planDate"], "sk": item["sk"]})["Item"]
    assert stored["status"] == "STARTED"


@mock_aws
def test_mark_from_pending_on_started_item_is_refused(plan_table):
    """mark_from_pending returns False if the item is STARTED (not PENDING).

    Confirms the condition ``status = PENDING`` is enforced.
    """
    item = _make_item()
    plan_store.write_plan_items(plan_table, [item])
    plan_store.claim(plan_table, item, attempt_id="worker-A", now_iso="2026-10-09T10:00:00Z")

    ok = plan_store.mark_from_pending(
        plan_table, item, to_status="MISSED", now_iso="2026-10-09T10:05:00Z", reason="expired"
    )
    assert ok is False

    stored = plan_table.get_item(Key={"planDate": item["planDate"], "sk": item["sk"]})["Item"]
    assert stored["status"] == "STARTED"


# ── query_items paging test ───────────────────────────────────────────────────

@mock_aws
def test_query_paging_returns_all_items(plan_table, monkeypatch):
    """query_items follows ExclusiveStartKey and returns all items across pages.

    We write 300 items (enough to span multiple 1-MB DDB pages with moto).
    After writing, query_items must return all 300.
    """
    plan_date = "2026-10-10"
    items = [
        {
            "planDate": plan_date,
            "sk": f"VEH-PAGING#{i:03d}",
            "vehicleId": "VEH-PAGING",
            "kind": "drive",
            "planVersion": "live-plan-v1",
            "planHash": f"hash-{i}",
            "status": "PENDING",
            # pad with a field so each item is large enough to force paging
            "padding": "x" * 512,
        }
        for i in range(300)
    ]
    with plan_table.batch_writer() as bw:
        for it in items:
            bw.put_item(Item=it)

    result = plan_store.query_items(plan_table, plan_date)
    assert len(result) == 300


# ── coverage_reader tests ─────────────────────────────────────────────────────

@mock_aws
def test_open_live_interval_returns_open_interval(coverage_table):
    """A live interval with no untilDate is open and matches any day >= fromDate."""
    coverage_table.put_item(Item={
        "vehicleId": "VEH-CV1",
        "coverageKey": "live#2026-10-01",
        "fromDate": "2026-10-01",
        "writer": "test",
    })
    result = coverage_reader.open_live_interval(coverage_table, "VEH-CV1", "2026-10-09")
    assert result is not None
    assert result["fromDate"] == "2026-10-01"


@mock_aws
def test_open_live_interval_closed_before_day_returns_none(coverage_table):
    """An interval closed before ``day`` (untilDate <= day) returns None."""
    coverage_table.put_item(Item={
        "vehicleId": "VEH-CV2",
        "coverageKey": "live#2026-09-01",
        "fromDate": "2026-09-01",
        "untilDate": "2026-10-01",   # closed before day 2026-10-09
        "writer": "test",
    })
    result = coverage_reader.open_live_interval(coverage_table, "VEH-CV2", "2026-10-09")
    assert result is None


@mock_aws
def test_open_live_interval_until_exclusive(coverage_table):
    """untilDate is exclusive: day == untilDate must NOT match.

    Mutation caught: if the comparison is changed to ``day <= untilDate``
    (inclusive), this test fails because the interval with untilDate=2026-10-09
    would incorrectly match day=2026-10-09.
    """
    coverage_table.put_item(Item={
        "vehicleId": "VEH-CV3",
        "coverageKey": "live#2026-10-01",
        "fromDate": "2026-10-01",
        "untilDate": "2026-10-09",   # exclusive upper bound
        "writer": "test",
    })
    # day == untilDate must NOT match (exclusive)
    result = coverage_reader.open_live_interval(coverage_table, "VEH-CV3", "2026-10-09")
    assert result is None

    # day == untilDate - 1 MUST match
    result_before = coverage_reader.open_live_interval(coverage_table, "VEH-CV3", "2026-10-08")
    assert result_before is not None


@mock_aws
def test_open_live_interval_ignores_backfill_rows(coverage_table):
    """Only 'live#' coverageKey rows are considered; 'backfill#' rows are ignored."""
    coverage_table.put_item(Item={
        "vehicleId": "VEH-CV4",
        "coverageKey": "backfill#2026-10-01",
        "fromDate": "2026-10-01",
        "writer": "test",
    })
    result = coverage_reader.open_live_interval(coverage_table, "VEH-CV4", "2026-10-09")
    assert result is None


@mock_aws
def test_open_live_interval_ignores_agent_rows(coverage_table):
    """S5: 'agent#' coverageKey rows are also invisible to open_live_interval.
    The planner and dispatcher read only live# intervals by design (begins_with key
    condition); an agent# row must not be surfaced even when it is open and overlaps
    the queried day."""
    coverage_table.put_item(Item={
        "vehicleId": "VEH-CV4A",
        "coverageKey": "agent#2026-10-01",
        "fromDate": "2026-10-01",
        "writer": "test",
    })
    result = coverage_reader.open_live_interval(coverage_table, "VEH-CV4A", "2026-10-09")
    assert result is None


@mock_aws
def test_open_live_interval_returns_none_when_day_before_fromdate(coverage_table):
    """An interval does not match days before fromDate."""
    coverage_table.put_item(Item={
        "vehicleId": "VEH-CV5",
        "coverageKey": "live#2026-10-10",
        "fromDate": "2026-10-10",
        "writer": "test",
    })
    result = coverage_reader.open_live_interval(coverage_table, "VEH-CV5", "2026-10-09")
    assert result is None



# ── C1 serializer-level: no unused ExpressionAttributeValues in any writer ────

def _collect_update_params(fn, *args, **kwargs):
    """Call *fn* via a real boto3 table pointed at an unreachable endpoint.

    Registers a ``before-call.dynamodb.*`` event handler that captures the
    serialized request body and raises a sentinel so no real network call is
    attempted.  Returns the parsed JSON body dict.
    """
    import json as _json
    import re as _re

    captured: list[dict] = []

    class _Stop(Exception):
        pass

    def _grab(params, **_kw):
        captured.append(params)
        raise _Stop()

    sess = __import__("boto3").session.Session(
        aws_access_key_id="x",
        aws_secret_access_key="x",
        region_name="us-west-2",
    )
    ddb = sess.resource("dynamodb", endpoint_url="http://127.0.0.1:1")
    tbl = ddb.Table("t")
    tbl.meta.client.meta.events.register("before-call.dynamodb.*", _grab)

    try:
        fn(tbl, *args, **kwargs)
    except _Stop:
        pass

    body = captured[0]["body"]
    if isinstance(body, bytes):
        body = body.decode()
    req = _json.loads(body)

    exprs = " ".join(req.get(k, "") for k in ("UpdateExpression", "ConditionExpression"))
    for placeholder, value in req.get("ExpressionAttributeValues", {}).items():
        used = _re.search(_re.escape(placeholder) + r"(?![A-Za-z0-9_])", exprs)
        assert used, (
            f"[C1] {fn.__qualname__ if hasattr(fn, '__qualname__') else fn}: "
            f"{placeholder!r} is in ExpressionAttributeValues but not used in "
            f"any expression; DynamoDB rejects this."
        )
    return req


def test_c1_all_writers_have_no_unused_expression_values():
    """Every plan_store / dispatcher writer must send zero unused EAV keys.

    C1 fix test: before the fix, plan_store.finish() sent ':a' (attempt_id) in
    ExpressionAttributeValues even though Attr() built its own placeholder.
    DynamoDB rejects the call with ValidationException; moto silently accepts it.
    This test catches the regression at the serialiser level without any real
    endpoint.
    """
    item = {"planDate": "2026-10-12", "sk": "VEH-1#001", "planHash": "h"}

    # plan_store.claim
    _collect_update_params(
        plan_store.claim, item,
        attempt_id="a1", now_iso="2026-10-12T10:00:00Z",
    )

    # plan_store.finish DONE (with extra fields)
    _collect_update_params(
        plan_store.finish, item,
        attempt_id="a1", status="DONE",
        now_iso="2026-10-12T10:30:00Z",
        fields={"taskArn": "arn:aws:ecs:us-west-2:1:task/t/x"},
    )

    # plan_store.finish FAILED
    _collect_update_params(
        plan_store.finish, item,
        attempt_id="a1", status="FAILED",
        now_iso="2026-10-12T10:30:00Z",
        fields={"failureReason": "ecs error"},
    )

    # plan_store.mark_from_pending
    _collect_update_params(
        plan_store.mark_from_pending, item,
        to_status="MISSED", now_iso="2026-10-12T10:30:00Z", reason="expired",
    )

    # dispatcher._release — import via module to avoid circular import path issues
    import importlib
    disp = importlib.import_module("simulation.live_tier.dispatcher")
    _collect_update_params(disp._release, item, attempt_id="a1")

    # dispatcher._update_started_fields
    _collect_update_params(
        disp._update_started_fields, item,
        attempt_id="a1", simulation_id="sim-001",
        task_arn="arn:aws:ecs:us-west-2:1:task/t/y",
    )
