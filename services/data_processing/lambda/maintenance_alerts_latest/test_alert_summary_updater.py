"""Unit tests for the maintenance-alert summary updater (exactly-once counters).

issues/2026-10-05-maintenance-alerts-fleet-scale

main_api serves alert totals and /stats from the summary table's counters, and orders a
scoped list by its `latestTs`. These tests pin the two properties that makes safe:

  * every alert the per-vehicle index holds is counted exactly once, under its current
    (severity, status), however often a record is replayed and whatever order the
    backfill and the stream reach it in;
  * `latestTs` only goes up, so it stays at or above the vehicle's newest alert.

DynamoDB is moto (real request serialization, transactions and conditions), not a
hand-written fake: the transaction's conditions are the property under test.

Run:
    deployment/.venv/bin/python -m pytest services/data_processing/lambda/maintenance_alerts_latest/test_alert_summary_updater.py -v
"""
from __future__ import annotations

import importlib.util
import os
from unittest.mock import patch

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

HERE = os.path.dirname(os.path.abspath(__file__))

# Unique module name: several Lambda packages here are called `handler`.
_spec = importlib.util.spec_from_file_location("maintenance_alerts_latest_handler",
                                               os.path.join(HERE, "handler.py"))
h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(h)

SUMMARY = "cms-test-storage-maintenance-alerts-latest"
COUNTED = "cms-test-storage-maintenance-alerts-counted"
REGION = "us-west-2"


@pytest.fixture
def ddb(monkeypatch):
    # Dummy credentials and no endpoint: nothing here can reach a real account.
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                 "AWS_SESSION_TOKEN": "testing", "AWS_DEFAULT_REGION": REGION}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        client = boto3.client("dynamodb", region_name=REGION)
        for name, key in ((SUMMARY, "vehicleId"), (COUNTED, "alertId")):
            client.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                                AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}],
                                KeySchema=[{"AttributeName": key, "KeyType": "HASH"}])
        monkeypatch.setattr(h, "_SUMMARY_TABLE", SUMMARY)
        monkeypatch.setattr(h, "_COUNTED_TABLE", COUNTED)
        monkeypatch.setattr(h, "_client", lambda: client)
        monkeypatch.setattr(h, "_backoff", lambda attempt: None)
        yield client


def img(alert="A-1", vid="VEH-1", ts="1785815660750", sev="MEDIUM", status="OPEN", **extra):
    out = {"alertId": {"S": alert}}
    if vid is not None:
        out["vehicleId"] = {"S": vid}
    if ts is not None:
        out["timestamp"] = {"N": ts}
    if sev is not None:
        out["severity"] = {"S": sev}
    if status is not None:
        out["status"] = {"S": status}
    out.update(extra)
    return out


def rec(name, new=None, old=None, seq="1", alert=None):
    alert = alert or (new or old or {}).get("alertId", {}).get("S", "A-1")
    d = {"SequenceNumber": seq, "Keys": {"alertId": {"S": alert}}}
    if new is not None:
        d["NewImage"] = new
    if old is not None:
        d["OldImage"] = old
    return {"eventName": name, "dynamodb": d}


def run(*records):
    return h.handler({"Records": list(records)}, None)


def counters(client):
    """{vehicleId: {counter: n}} with zero counters dropped."""
    out = {}
    for it in client.scan(TableName=SUMMARY)["Items"]:
        c = {k: int(v["N"]) for k, v in it.items() if k.startswith("c#") and int(v["N"])}
        if c:
            out[it["vehicleId"]["S"]] = c
    return out


def latest(client, vid):
    it = client.get_item(TableName=SUMMARY, Key={"vehicleId": {"S": vid}}).get("Item") or {}
    return int(it["latestTs"]["N"]) if "latestTs" in it else None


def markers(client):
    return {it["alertId"]["S"]: (it["vehicleId"]["S"], it["ck"]["S"])
            for it in client.scan(TableName=COUNTED)["Items"]}


# ── counting ────────────────────────────────────────────────────────────────

def test_insert_counts_once_and_a_replay_counts_nothing(ddb):
    r = rec("INSERT", img())
    assert run(r) == {"batchItemFailures": []}
    assert run(r, r) == {"batchItemFailures": []}
    assert counters(ddb) == {"VEH-1": {"c#MEDIUM#OPEN": 1}}
    assert markers(ddb) == {"A-1": ("VEH-1", "c#MEDIUM#OPEN")}


def test_a_status_change_moves_exactly_one_count_and_replays_are_harmless(ddb):
    run(rec("INSERT", img()), rec("INSERT", img("A-2")))
    change = rec("MODIFY", img(status="SCHEDULED"), img(), seq="2")
    run(change)
    run(change)
    assert counters(ddb) == {"VEH-1": {"c#MEDIUM#OPEN": 1, "c#MEDIUM#SCHEDULED": 1}}


def test_replaying_a_whole_history_ends_at_the_last_state(ddb):
    history = [rec("INSERT", img(), seq="1"),
               rec("MODIFY", img(status="SCHEDULED"), img(), seq="2"),
               rec("MODIFY", img(status="RESOLVED"), img(status="SCHEDULED"), seq="3")]
    run(*history)
    run(*history)  # Lambda retried the whole batch
    run(*history[1:])  # and then from the second record
    assert counters(ddb) == {"VEH-1": {"c#MEDIUM#RESOLVED": 1}}


def test_a_modify_that_keeps_the_state_writes_no_count(ddb):
    run(rec("INSERT", img()))
    with patch.object(ddb, "transact_write_items", wraps=ddb.transact_write_items) as tx:
        run(rec("MODIFY", img(updatedAt={"S": "x"}), img(), seq="2"))
    tx.assert_not_called()
    assert counters(ddb) == {"VEH-1": {"c#MEDIUM#OPEN": 1}}


def test_remove_uncounts_once_and_a_never_counted_remove_is_a_noop(ddb):
    run(rec("INSERT", img()), rec("INSERT", img("A-2")))
    gone = rec("REMOVE", old=img(), seq="3")
    run(gone)
    run(gone)
    run(rec("REMOVE", old=img("NEVER"), seq="4"))
    assert counters(ddb) == {"VEH-1": {"c#MEDIUM#OPEN": 1}}
    assert set(markers(ddb)) == {"A-2"}


def test_a_revin_moves_the_count_between_vehicles(ddb):
    run(rec("INSERT", img()))
    run(rec("MODIFY", img(vid="VEH-NEW"), img(), seq="2"))
    assert counters(ddb) == {"VEH-NEW": {"c#MEDIUM#OPEN": 1}}


@pytest.mark.parametrize("image", [
    img(ts=None), img(ts="NaN"), img(vid=None), img(vid="#backfill"),
    {"alertId": {"S": "A-1"}, "vehicleId": {"N": "5"}, "timestamp": {"N": "1"}},
    img(ts=None, epoch={"N": "1"}),
], ids=["no-timestamp", "nan", "no-vehicle", "marker-id", "numeric-vehicle", "other-ts-name"])
def test_alerts_the_index_would_not_hold_are_not_counted(ddb, image):
    run(rec("INSERT", image))
    assert counters(ddb) == {}
    assert markers(ddb) == {}


def test_an_alert_losing_its_timestamp_is_uncounted(ddb):
    run(rec("INSERT", img()))
    run(rec("MODIFY", img(ts=None), img(), seq="2"))
    assert counters(ddb) == {}


@pytest.mark.parametrize("sev,status,name", [
    ("MEDIUM", "OPEN", "c#MEDIUM#OPEN"),
    ("medium", "due_soon", "c#medium#due_soon"),
    (None, "OPEN", "c#~#OPEN"),
    ("HIGH", None, "c#HIGH#~"),
    ("HIGH", "", "c#HIGH#~"),
    ("HIGH", "has space", "c#HIGH#~"),
    ("HIGH", "a#b", "c#HIGH#~"),
    ("X" * 33, "OPEN", "c#~#OPEN"),
])
def test_counter_names(ddb, sev, status, name):
    run(rec("INSERT", img(sev=sev, status=status)))
    assert counters(ddb) == {"VEH-1": {name: 1}}


# ── latestTs ────────────────────────────────────────────────────────────────

def test_latest_only_goes_up_and_remove_leaves_it(ddb):
    run(rec("INSERT", img("A-1", ts="2000")))
    run(rec("INSERT", img("A-2", ts="1000"), seq="2"))
    assert latest(ddb, "VEH-1") == 2000
    run(rec("REMOVE", old=img("A-1", ts="2000"), seq="3"))
    assert latest(ddb, "VEH-1") == 2000
    run(rec("INSERT", img("A-3", ts="3000"), seq="4"))
    assert latest(ddb, "VEH-1") == 3000


# ── races and failures ──────────────────────────────────────────────────────

def test_a_marker_changed_between_read_and_write_is_reread(ddb):
    """The backfill (or a replay) moves the marker after this run read it: the
    transaction's condition fails, the run reads again and ends correct."""
    run(rec("INSERT", img()))
    real_get = ddb.get_item
    raced = {"done": False}

    def racing_get(**kw):
        out = real_get(**kw)
        if not raced["done"] and kw.get("TableName") == COUNTED:
            raced["done"] = True
            h.reconcile(ddb, COUNTED, SUMMARY, "A-1", h.State("VEH-1", "c#MEDIUM#SCHEDULED"))
        return out

    with patch.object(ddb, "get_item", side_effect=racing_get):
        assert h.reconcile(ddb, COUNTED, SUMMARY, "A-1",
                           h.State("VEH-1", "c#MEDIUM#RESOLVED")) == "moved"
    assert counters(ddb) == {"VEH-1": {"c#MEDIUM#RESOLVED": 1}}


def test_create_only_never_moves_an_existing_marker(ddb):
    run(rec("INSERT", img(status="SCHEDULED")))
    assert h.reconcile(ddb, COUNTED, SUMMARY, "A-1", h.State("VEH-1", "c#MEDIUM#OPEN"),
                       create_only=True) == "held"
    assert h.reconcile(ddb, COUNTED, SUMMARY, "A-2", h.State("VEH-1", "c#MEDIUM#OPEN"),
                       create_only=True) == "created"
    assert counters(ddb) == {"VEH-1": {"c#MEDIUM#SCHEDULED": 1, "c#MEDIUM#OPEN": 1}}


def test_a_failure_reports_that_record_and_the_alerts_later_records(ddb):
    real_tx = ddb.transact_write_items
    calls = {"n": 0}

    def flaky(**kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}},
                              "TransactWriteItems")
        return real_tx(**kw)

    with patch.object(ddb, "transact_write_items", side_effect=flaky):
        out = run(rec("INSERT", img("A-1"), seq="1"),
                  rec("INSERT", img("A-2"), seq="2"),
                  rec("MODIFY", img("A-1", status="SCHEDULED"), img("A-1"), seq="3"))
    assert out == {"batchItemFailures": [{"itemIdentifier": "1"}, {"itemIdentifier": "3"}]}
    assert markers(ddb) == {"A-2": ("VEH-1", "c#MEDIUM#OPEN")}


def test_missing_table_names_report_every_record(ddb, monkeypatch):
    monkeypatch.setattr(h, "_COUNTED_TABLE", "")
    out = run(rec("INSERT", img(), seq="7"), rec("INSERT", img("A-2"), seq="8"))
    assert out == {"batchItemFailures": [{"itemIdentifier": "7"}, {"itemIdentifier": "8"}]}
    assert counters(ddb) == {}


def test_the_transaction_conditions_are_what_makes_it_exactly_once(ddb):
    """Mutation guard: without the marker condition, a replayed INSERT double counts."""
    real = h._transaction

    def no_condition(*a, **k):
        items = real(*a, **k)
        for op in items[0].values():
            op.pop("ConditionExpression", None)
            op.pop("ExpressionAttributeValues", None)
        return items

    r = rec("INSERT", img())
    run(r)
    # A replay that skips the read (stale cur=None) is what the condition must stop.
    with patch.object(h, "_current", return_value=None):
        with pytest.raises(RuntimeError):
            h.reconcile(ddb, COUNTED, SUMMARY, "A-1", h.State("VEH-1", "c#MEDIUM#OPEN"))
        with patch.object(h, "_transaction", side_effect=no_condition):
            h.reconcile(ddb, COUNTED, SUMMARY, "A-1", h.State("VEH-1", "c#MEDIUM#OPEN"))
    assert counters(ddb) == {"VEH-1": {"c#MEDIUM#OPEN": 2}}  # the double count it prevents


def test_a_modify_with_a_newer_timestamp_raises_latest(ddb):
    run(rec("INSERT", img(ts="1000")))
    run(rec("MODIFY", img(ts="5000"), img(ts="1000"), seq="2"))
    assert latest(ddb, "VEH-1") == 5000


def _conflict(op):
    return ClientError({"Error": {"Code": "TransactionConflictException"}}, op)


def test_write_conflicts_are_retried(ddb):
    """A plain write and a transaction on the same summary row conflict (W1, review
    cycle 1); botocore doesn't retry that, so the updater does."""
    real_tx, real_update = ddb.transact_write_items, ddb.update_item
    fails = {"tx": 2, "update": 2}

    def flaky_tx(**kw):
        if fails["tx"]:
            fails["tx"] -= 1
            raise _conflict("TransactWriteItems")
        return real_tx(**kw)

    def flaky_update(**kw):
        if fails["update"]:
            fails["update"] -= 1
            raise _conflict("UpdateItem")
        return real_update(**kw)

    with patch.object(ddb, "transact_write_items", side_effect=flaky_tx), \
            patch.object(ddb, "update_item", side_effect=flaky_update):
        assert run(rec("INSERT", img())) == {"batchItemFailures": []}
    assert counters(ddb) == {"VEH-1": {"c#MEDIUM#OPEN": 1}}
    assert latest(ddb, "VEH-1") == 1785815660750
    assert fails == {"tx": 0, "update": 0}
