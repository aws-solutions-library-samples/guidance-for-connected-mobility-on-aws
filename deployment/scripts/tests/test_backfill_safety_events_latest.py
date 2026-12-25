"""Tests for deployment/scripts/backfill_safety_events_latest.py.

issues/2026-10-01-safety-alerts-operator-scan (section "Fleet scale")

The scoped safety-alerts read trusts the latest-event table only after the completion
marker exists, so the marker is the claim "every vehicle in the index has latestTs at
or above its newest event". Pinned here:

  * Dry run reads only (a guard refuses any write, and a write queued on the Stubber
    is never reached).
  * The account check runs before any table read.
  * --apply refuses unless the stream updater is attached and enabled: events written
    after the scan would otherwise be missed with the marker already set.
  * Per vehicle, the max numeric timestamp of items the index holds; conditional,
    raise-only writes; a lower value already there is not an error.
  * The marker is written last, only after a re-read shows every vehicle covered.

All clients are built with dummy credentials and an unreachable endpoint, so a call
with nothing queued fails on the Stubber instead of reaching AWS.
"""
from __future__ import annotations

import os
import sys

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import ANY, Stubber

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import backfill_safety_events_latest as bf  # noqa: E402

ACCT = "111111111111"
STAGE = "test"
EVENTS = f"cms-{STAGE}-storage-safety-events"
LATEST = f"{EVENTS}-latest"
STREAM = f"arn:aws:dynamodb:us-west-2:{ACCT}:table/{EVENTS}/stream/2026-05-26T18:44:04.013"
UPDATER = f"arn:aws:lambda:us-west-2:{ACCT}:function:cms-{STAGE}-storage-SafetyEventLatestUpdaterABC-xyz"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for k in list(os.environ):
        if k.startswith("AWS_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:1")


def _clients(apply):
    session = boto3.Session(region_name="us-west-2")
    clients = bf.make_clients(session, apply=apply, latest_table=LATEST)
    stubs = {name: Stubber(c) for name, c in clients.items()}
    for s in stubs.values():
        s.activate()
    return clients, stubs


def _args(apply=False, account=ACCT):
    return bf.parse_args(["--stage", STAGE, "--account-id", account] + (["--apply"] if apply else []))


def _identity(stubs, account=ACCT):
    stubs["sts"].add_response("get_caller_identity", {"Account": account, "Arn": "arn:aws:iam::x:user/op", "UserId": "u"})


def _preflight(stubs, mapping_state="Enabled", function=UPDATER):
    stubs["dynamodb"].add_response("describe_table", {"Table": {"TableName": LATEST, "TableStatus": "ACTIVE"}},
                                   {"TableName": LATEST})
    stubs["dynamodb"].add_response("describe_table", {"Table": {"TableName": EVENTS, "LatestStreamArn": STREAM}},
                                   {"TableName": EVENTS})
    mappings = [] if function is None else [{"FunctionArn": function, "State": mapping_state, "EventSourceArn": STREAM}]
    stubs["lambda"].add_response("list_event_source_mappings", {"EventSourceMappings": mappings},
                                 {"EventSourceArn": STREAM})


def _ev(v, ts):
    item = {}
    if v is not None:
        item["vehicleId"] = {"S": v}
    if ts is not None:
        item["timestamp"] = {"N": str(ts)} if not isinstance(ts, dict) else ts
    return item


EVENT_PAGES = [
    [_ev("VEH-1", 5), _ev("VEH-2", 7), _ev("VEH-1", 10)],
    [_ev("VEH-1", 9), _ev(None, 99), _ev("VEH-3", None), _ev("VEH-4", {"S": "12"}), _ev("", 3)],
]


def _events_scan(stubs, pages=EVENT_PAGES):
    for i, page in enumerate(pages):
        resp = {"Items": page}
        if i < len(pages) - 1:
            resp["LastEvaluatedKey"] = {"eventId": {"S": f"k{i}"}}
        expected = {"TableName": EVENTS, "ProjectionExpression": "#v, #ts",
                    "ExpressionAttributeNames": {"#v": "vehicleId", "#ts": "timestamp"}}
        if i:
            expected["ExclusiveStartKey"] = {"eventId": {"S": f"k{i - 1}"}}
        stubs["dynamodb"].add_response("scan", resp, expected)


def _latest_scan(stubs, rows, consistent=False):
    expected = {"TableName": LATEST, "ConsistentRead": True} if consistent else {"TableName": LATEST}
    stubs["dynamodb"].add_response("scan", {"Items": rows}, expected)


def _update(stubs, v, ts, conditional_failed=False):
    expected = {
        "TableName": LATEST, "Key": {"vehicleId": {"S": v}},
        "UpdateExpression": "SET latestTs = :ts",
        "ConditionExpression": "attribute_not_exists(latestTs) OR latestTs < :ts",
        "ExpressionAttributeValues": {":ts": {"N": str(ts)}},
    }
    if conditional_failed:
        stubs["dynamodb"].add_client_error("update_item", "ConditionalCheckFailedException", expected_params=expected)
    else:
        stubs["dynamodb"].add_response("update_item", {}, expected)


def _marker(stubs):
    stubs["dynamodb"].add_response("put_item", {}, {"TableName": LATEST, "Item": ANY})


def test_max_per_vehicle_skips_what_the_index_would_not_hold():
    clients, stubs = _clients(apply=False)
    _events_scan(stubs)
    best, scanned, skipped = bf.newest_per_vehicle(clients["dynamodb"], EVENTS)
    assert {k: str(v) for k, v in best.items()} == {"VEH-1": "10", "VEH-2": "7"}
    assert (scanned, skipped) == (8, 4)


def test_dry_run_reads_and_never_writes():
    clients, stubs = _clients(apply=False)
    _identity(stubs)
    _preflight(stubs)
    _events_scan(stubs)
    _latest_scan(stubs, [], consistent=True)
    report = bf.run(_args(apply=False), clients)
    assert report["applied"] is False
    assert report["vehicles"] == 2
    for s in stubs.values():
        s.assert_no_pending_responses()


def test_dry_run_guard_refuses_writes_even_if_stubbed():
    clients, stubs = _clients(apply=False)
    stubs["dynamodb"].add_response("put_item", {})
    with pytest.raises(bf.GuardError):
        clients["dynamodb"].put_item(TableName=LATEST, Item={"vehicleId": {"S": "x"}})


def test_apply_guard_allows_writes_only_to_the_latest_table():
    clients, stubs = _clients(apply=True)
    stubs["dynamodb"].add_response("put_item", {})
    with pytest.raises(bf.GuardError):
        clients["dynamodb"].put_item(TableName=EVENTS, Item={"eventId": {"S": "x"}})
    with pytest.raises(bf.GuardError):
        clients["dynamodb"].delete_item(TableName=LATEST, Key={"vehicleId": {"S": "x"}})


def test_account_mismatch_stops_before_any_table_read():
    clients, stubs = _clients(apply=True)
    _identity(stubs, account="2" * 12)
    with pytest.raises(SystemExit) as exc:
        bf.run(_args(apply=True), clients)
    assert exc.value.code == 2
    stubs["dynamodb"].assert_no_pending_responses()


@pytest.mark.parametrize("state,function", [("Disabled", UPDATER), ("Enabled", None),
                                            ("Enabled", f"arn:aws:lambda:us-west-2:{ACCT}:function:other")])
def test_apply_refuses_without_an_enabled_updater(state, function):
    clients, stubs = _clients(apply=True)
    _identity(stubs)
    _preflight(stubs, mapping_state=state, function=function)
    with pytest.raises(SystemExit) as exc:
        bf.run(_args(apply=True), clients)
    assert exc.value.code == 3


def test_apply_raises_each_vehicle_then_verifies_then_writes_the_marker_last():
    clients, stubs = _clients(apply=True)
    _identity(stubs)
    _preflight(stubs)
    _events_scan(stubs)
    _update(stubs, "VEH-1", 10)
    _update(stubs, "VEH-2", 7, conditional_failed=True)  # already higher: fine
    _latest_scan(stubs, [{"vehicleId": {"S": "VEH-1"}, "latestTs": {"N": "10"}},
                         {"vehicleId": {"S": "VEH-2"}, "latestTs": {"N": "8"}}], consistent=True)
    _marker(stubs)
    report = bf.run(_args(apply=True), clients)
    assert report["applied"] is True and report["marker"] is True
    assert (report["raised"], report["already_at_or_above"]) == (1, 1)
    stubs["dynamodb"].assert_no_pending_responses()


def test_marker_item_shape():
    item = bf.marker_item(vehicles=2, events=8, stage=STAGE, now="2026-10-04T00:00:00Z")
    assert item["vehicleId"] == {"S": bf.LATEST_MARKER}
    assert item["completedAt"] == {"S": "2026-10-04T00:00:00Z"}


@pytest.mark.parametrize("latest_rows", [
    [{"vehicleId": {"S": "VEH-1"}, "latestTs": {"N": "10"}}],                                   # VEH-2 missing
    [{"vehicleId": {"S": "VEH-1"}, "latestTs": {"N": "10"}}, {"vehicleId": {"S": "VEH-2"}, "latestTs": {"N": "6"}}],
    [{"vehicleId": {"S": "VEH-1"}, "latestTs": {"N": "10"}}, {"vehicleId": {"S": "VEH-2"}, "latestTs": {"S": "7"}}],
])
def test_no_marker_when_the_reread_does_not_cover_every_vehicle(latest_rows):
    clients, stubs = _clients(apply=True)
    _identity(stubs)
    _preflight(stubs)
    _events_scan(stubs)
    _update(stubs, "VEH-1", 10)
    _update(stubs, "VEH-2", 7)
    _latest_scan(stubs, latest_rows, consistent=True)
    with pytest.raises(SystemExit) as exc:
        bf.run(_args(apply=True), clients)
    assert exc.value.code == 1
    # No put_item was queued: a marker write would fail on the Stubber.


def test_a_failed_update_stops_without_the_marker():
    clients, stubs = _clients(apply=True)
    _identity(stubs)
    _preflight(stubs)
    _events_scan(stubs)
    stubs["dynamodb"].add_client_error("update_item", "ProvisionedThroughputExceededException")
    with pytest.raises(ClientError):
        bf.run(_args(apply=True), clients)


@pytest.mark.parametrize("argv", [
    ["--stage", "Staging", "--account-id", ACCT],
    ["--stage", "staging; rm", "--account-id", ACCT],
    ["--stage", "staging", "--account-id", "12345"],
    ["--stage", "staging"],
])
def test_bad_arguments_are_rejected(argv):
    with pytest.raises(SystemExit):
        bf.parse_args(argv)


@pytest.mark.parametrize("rows,marker,holds", [
    ([{"vehicleId": {"S": "VEH-1"}, "latestTs": {"N": "10"}}, {"vehicleId": {"S": "VEH-2"}, "latestTs": {"N": "7"}}], True, True),
    ([{"vehicleId": {"S": "VEH-1"}, "latestTs": {"N": "9"}}, {"vehicleId": {"S": "VEH-2"}, "latestTs": {"N": "7"}}], True, False),
    ([{"vehicleId": {"S": "VEH-1"}, "latestTs": {"N": "10"}}], True, False),
    ([], False, True),
])
def test_dry_run_audits_the_property_main_api_relies_on(rows, marker, holds):
    # Review cycle 1 W4: with the marker set, a vehicle below its newest event means
    # the updater fell behind; the dry run reports it and exits 4.
    clients, stubs = _clients(apply=False)
    _identity(stubs)
    _preflight(stubs)
    _events_scan(stubs)
    _latest_scan(stubs, rows + ([{"vehicleId": {"S": bf.LATEST_MARKER}}] if marker else []), consistent=True)
    report = bf.run(_args(apply=False), clients)
    assert report["invariant_holds"] is holds
    assert bf.exit_code(report) == (0 if holds else 4)


def test_apply_report_never_exits_4():
    assert bf.exit_code({"applied": True, "invariant_holds": False}) == 0


@pytest.mark.parametrize("report,code", [
    ({"applied": False, "invariant_holds": False, "would_raise": 3}, 4),
    ({"applied": False, "invariant_holds": True, "would_raise": 0}, 0),
])
def test_main_returns_the_audit_exit_code(monkeypatch, capsys, report, code):
    # Review cycle 2 W: the runbook's `echo "exit $?"` relies on main() returning it.
    monkeypatch.setattr(bf.boto3, "Session", lambda **_: object())
    monkeypatch.setattr(bf, "make_clients", lambda session, apply, latest_table: {})
    monkeypatch.setattr(bf, "run", lambda args, clients: dict(report))
    assert bf.main(["--stage", STAGE, "--account-id", ACCT]) == code
    err = capsys.readouterr().err
    assert ("AUDIT FAILED" in err) is (code == 4)


def test_guard_allows_table_reads_only_on_the_two_tables():
    # Security review cycle 1 suggestion 2.
    clients, stubs = _clients(apply=True)
    stubs["dynamodb"].add_response("scan", {"Items": []})
    with pytest.raises(bf.GuardError):
        clients["dynamodb"].scan(TableName="cms-test-storage-vehicles")
    stubs["dynamodb"].add_response("describe_table", {"Table": {}})
    with pytest.raises(bf.GuardError):
        clients["dynamodb"].describe_table(TableName="cms-test-storage-drivers")
