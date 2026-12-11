"""Opt-in live reads for the 5.3 plan-time inputs (spec-workflow § Live-Verification Gate).

Skipped unless LIVE_TESTS=1. Read-only: every client gets a before-call hook that
refuses any operation that isn't a List/Describe/Get/Query/Scan/BatchGet call, so a
mistake here can't write to staging. Run from services/:

    LIVE_TESTS=1 AWS_REGION=us-west-2 DEPLOYMENT_STAGE=staging \
        ../.venv/bin/python -m pytest simulation/live_tier/tests/test_live_reads_live.py -v -s

LIVE_SNAPSHOT_VEHICLE_ID names a roster car to read from the snapshot table
(default: the first live roster car in the plan table).
"""
from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("LIVE_TESTS") != "1",
                                reason="live reads: set LIVE_TESTS=1")

_READ_PREFIXES = ("List", "Describe", "Get", "Query", "Scan", "BatchGet")


def _guard(params, model, **kw):
    if not model.name.startswith(_READ_PREFIXES):
        raise RuntimeError(f"live test refused a non-read call: {model.name}")


def _session():
    import boto3
    s = boto3.Session(region_name=os.environ.get("AWS_REGION", "us-west-2"))
    s.events.register("before-call.*.*", _guard)
    return s


_STAGE = os.environ.get("DEPLOYMENT_STAGE", "staging")


def test_guard_refuses_a_write():
    ddb = _session().client("dynamodb")
    with pytest.raises(RuntimeError, match="refused a non-read call: PutItem"):
        ddb.put_item(TableName=f"cms-{_STAGE}-storage-live-plan",
                     Item={"planDate": {"S": "x"}, "sk": {"S": "x"}})


def test_plan_time_ecs_count_reads_the_real_cluster():
    from simulation.live_tier.planner_run import _make_count_non_live_tier
    events: list = []
    n = _make_count_non_live_tier(_STAGE, _session().client("ecs"), events.append)()
    print(f"non-live-tier FWE agents running: {n}; events: {events}")
    assert isinstance(n, int) and 0 <= n <= 10, n


def test_snapshot_adapter_reads_a_roster_car():
    from boto3.dynamodb.conditions import Key
    from simulation.live_tier.planner_run import _make_snapshot_fn
    ddb = _session().resource("dynamodb")
    vid = os.environ.get("LIVE_SNAPSHOT_VEHICLE_ID")
    if not vid:
        rows = ddb.Table(f"cms-{_STAGE}-storage-live-plan").query(
            KeyConditionExpression=Key("planDate").eq("roster"))["Items"]
        vid = sorted(r["sk"] for r in rows if not r["sk"].startswith("#"))[0]
    events: list = []
    snap = _make_snapshot_fn(ddb, _STAGE, emit=events.append)(vid)
    print(f"{vid}: {snap}; events: {events}")
    assert snap is None or set(snap) >= {"startOdometer", "startSoc"}, snap
