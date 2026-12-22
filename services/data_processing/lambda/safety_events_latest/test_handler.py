"""Unit tests for the safety-events latest-event updater.

issues/2026-10-01-safety-alerts-operator-scan (section "Fleet scale")

The scoped safety-alerts read trusts one property of the latest-event table: for every
vehicle in `vehicleId-timestamp-index`, `latestTs` is at least that vehicle's newest
`timestamp`. These tests pin how the updater keeps it:

  * INSERT and MODIFY raise `latestTs` with a conditional write that only moves it up;
    a lower or equal value is a no-op, not a failure.
  * REMOVE never lowers it (a value above the newest event only costs one query).
  * A MODIFY that moves an event to another vehicle (re-VIN) raises the new vehicle's.
  * Records the index would not hold (no vehicleId, no numeric timestamp) are skipped.
  * Any other write error reports that vehicle's records for retry.

Run:
    deployment/.venv/bin/python -m pytest services/data_processing/lambda/safety_events_latest/test_handler.py -v
"""
from __future__ import annotations

import importlib.util
import os
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("AWS_REGION", "us-west-2")
# The table name is set per test (fixture below), never in os.environ: a process-wide
# value would leak into main_api tests run in the same pytest process.

# Unique module name: several Lambda packages here are called `handler`.
_spec = importlib.util.spec_from_file_location("safety_events_latest_handler", os.path.join(HERE, "handler.py"))
h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(h)

TABLE = "cms-test-storage-safety-events-latest"


def _image(vehicle_id="VEH-1", ts="1785815660750", **extra):
    img = {"eventId": {"S": "E-1"}}
    if vehicle_id is not None:
        img["vehicleId"] = {"S": vehicle_id}
    if ts is not None:
        img["timestamp"] = {"N": ts}
    img.update(extra)
    return img


def _record(name, new=None, old=None, seq="100"):
    d = {"SequenceNumber": seq}
    if new is not None:
        d["NewImage"] = new
    if old is not None:
        d["OldImage"] = old
    return {"eventName": name, "dynamodb": d}


def _conditional_failed():
    return ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "x"}}, "UpdateItem")


@pytest.fixture
def ddb(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(h, "_ddb", client)
    monkeypatch.setattr(h, "_TABLE", TABLE)
    return client


def _updates(client):
    return {c.kwargs["Key"]["vehicleId"]["S"]: c.kwargs["ExpressionAttributeValues"][":ts"]["N"]
            for c in client.update_item.call_args_list}


def test_insert_raises_latest_with_a_conditional_write(ddb):
    out = h.handler({"Records": [_record("INSERT", new=_image())]}, None)
    assert out == {"batchItemFailures": []}
    kw = ddb.update_item.call_args.kwargs
    assert kw["TableName"] == TABLE
    assert kw["Key"] == {"vehicleId": {"S": "VEH-1"}}
    assert kw["UpdateExpression"] == "SET latestTs = :ts"
    assert kw["ConditionExpression"] == "attribute_not_exists(latestTs) OR latestTs < :ts"
    assert kw["ExpressionAttributeValues"] == {":ts": {"N": "1785815660750"}}


def test_one_write_per_vehicle_with_the_batch_maximum(ddb):
    recs = [
        _record("INSERT", new=_image("VEH-1", "5"), seq="1"),
        _record("INSERT", new=_image("VEH-2", "7"), seq="2"),
        _record("INSERT", new=_image("VEH-1", "9"), seq="3"),
        _record("INSERT", new=_image("VEH-1", "6"), seq="4"),
    ]
    h.handler({"Records": recs}, None)
    assert ddb.update_item.call_count == 2
    assert _updates(ddb) == {"VEH-1": "9", "VEH-2": "7"}


def test_numeric_comparison_not_string(ddb):
    # "10" < "9" as strings; the maximum must be numeric.
    recs = [_record("INSERT", new=_image("VEH-1", "9")), _record("INSERT", new=_image("VEH-1", "10"))]
    h.handler({"Records": recs}, None)
    assert _updates(ddb) == {"VEH-1": "10"}


def test_lower_or_equal_value_is_not_a_failure(ddb):
    ddb.update_item.side_effect = _conditional_failed()
    out = h.handler({"Records": [_record("INSERT", new=_image())]}, None)
    assert out == {"batchItemFailures": []}


def test_remove_never_lowers_latest(ddb):
    out = h.handler({"Records": [_record("REMOVE", old=_image())]}, None)
    assert out == {"batchItemFailures": []}
    ddb.update_item.assert_not_called()


def test_modify_to_another_vehicle_raises_the_new_vehicles(ddb):
    rec = _record("MODIFY", new=_image("VEH-NEW", "8"), old=_image("VEH-OLD", "8"))
    h.handler({"Records": [rec]}, None)
    assert _updates(ddb) == {"VEH-NEW": "8"}


@pytest.mark.parametrize("old", [
    _image(vehicle_id=None),
    {"vehicleId": {"S": "VEH-1"}, "timestamp": {"S": "8"}},
    _image(ts=None),
])
def test_modify_that_brings_an_item_into_the_index_writes(ddb, old):
    # Review cycle 1 W1: the old image is not indexable, the new one is; the item
    # has just entered vehicleId-timestamp-index, so latestTs must cover it.
    rec = _record("MODIFY", new=_image("VEH-1", "8"), old=old)
    h.handler({"Records": [rec]}, None)
    assert _updates(ddb) == {"VEH-1": "8"}


def test_modify_of_other_attributes_writes_nothing(ddb):
    rec = _record("MODIFY", new=_image(severity={"N": "3"}), old=_image(severity={"N": "2"}))
    h.handler({"Records": [rec]}, None)
    ddb.update_item.assert_not_called()


def test_modify_that_raises_the_timestamp_writes(ddb):
    rec = _record("MODIFY", new=_image(ts="12"), old=_image(ts="11"))
    h.handler({"Records": [rec]}, None)
    assert _updates(ddb) == {"VEH-1": "12"}


@pytest.mark.parametrize("new", [
    _image(vehicle_id=None),
    _image(ts=None),
    _image(vehicle_id=""),
    {"vehicleId": {"S": "VEH-1"}, "timestamp": {"S": "1785815660750"}},
    {"vehicleId": {"N": "1"}, "timestamp": {"N": "5"}},
    {"vehicleId": {"S": "VEH-1"}, "timestamp": {"N": "not-a-number"}},
    {"vehicleId": {"S": "VEH-1"}, "timestamp": {"N": "NaN"}},
    {"vehicleId": {"S": "VEH-1"}, "timestamp": {"N": "Infinity"}},
])
def test_records_the_index_would_not_hold_are_skipped(ddb, new):
    out = h.handler({"Records": [_record("INSERT", new=new)]}, None)
    assert out == {"batchItemFailures": []}
    ddb.update_item.assert_not_called()


def test_a_failed_write_reports_that_vehicles_records(ddb):
    def update(**kw):
        if kw["Key"]["vehicleId"]["S"] == "VEH-BAD":
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}},
                              "UpdateItem")
        return {}
    ddb.update_item.side_effect = update
    recs = [
        _record("INSERT", new=_image("VEH-OK", "5"), seq="1"),
        _record("INSERT", new=_image("VEH-BAD", "5"), seq="2"),
        _record("INSERT", new=_image("VEH-BAD", "6"), seq="3"),
    ]
    out = h.handler({"Records": recs}, None)
    assert out == {"batchItemFailures": [{"itemIdentifier": "2"}, {"itemIdentifier": "3"}]}


def test_a_non_aws_error_also_reports_for_retry(ddb):
    ddb.update_item.side_effect = RuntimeError("socket closed")
    out = h.handler({"Records": [_record("INSERT", new=_image(), seq="7")]}, None)
    assert out == {"batchItemFailures": [{"itemIdentifier": "7"}]}


def test_empty_event(ddb):
    assert h.handler({}, None) == {"batchItemFailures": []}
    ddb.update_item.assert_not_called()


def test_no_table_configured_fails_every_record(monkeypatch, ddb):
    # A misconfigured function must not acknowledge records it never wrote.
    monkeypatch.setattr(h, "_TABLE", "")
    out = h.handler({"Records": [_record("INSERT", new=_image(), seq="9")]}, None)
    assert out == {"batchItemFailures": [{"itemIdentifier": "9"}]}
    ddb.update_item.assert_not_called()
