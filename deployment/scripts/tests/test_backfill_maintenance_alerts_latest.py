"""Tests for the maintenance-alert summary backfill.

issues/2026-10-05-maintenance-alerts-fleet-scale

Pinned:
  * the account check runs before any table read;
  * the dry run's clients refuse every write; --apply's clients refuse writes outside the
    summary and marker tables (real clients, unreachable endpoint, no Stubber);
  * --apply refuses unless the updater's mapping is Enabled;
  * --apply counts each alert exactly once, repairs stale and orphaned markers, and writes
    the marker row last and only after a fresh read verifies the tables; a re-run changes
    nothing;
  * no marker when verification keeps failing.

DynamoDB is moto; the Lambda listing is a fake.

Run (from deployment/):
    .venv/bin/python -m pytest scripts/tests/test_backfill_maintenance_alerts_latest.py -v
"""
from __future__ import annotations

import importlib.util
import pathlib
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "backfill_maintenance_alerts_latest.py"
_spec = importlib.util.spec_from_file_location("backfill_maintenance_alerts_latest", _SCRIPT)
bf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bf)

ACCOUNT = "123456789012"  # moto's account; AWS documentation placeholder
REGION = "us-west-2"
STAGE = "test"
NAMES = bf.table_names(STAGE)
ARGS = ["--stage", STAGE, "--account-id", ACCOUNT, "--region", REGION]


@pytest.fixture
def aws(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                 "AWS_SESSION_TOKEN": "testing", "AWS_DEFAULT_REGION": REGION}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name=REGION)
        ddb.create_table(TableName=NAMES["alerts"], BillingMode="PAY_PER_REQUEST",
                         AttributeDefinitions=[{"AttributeName": "alertId", "AttributeType": "S"}],
                         KeySchema=[{"AttributeName": "alertId", "KeyType": "HASH"}],
                         StreamSpecification={"StreamEnabled": True, "StreamViewType": "NEW_AND_OLD_IMAGES"})
        for name, key in ((NAMES["summary"], "vehicleId"), (NAMES["counted"], "alertId")):
            ddb.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                             AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}],
                             KeySchema=[{"AttributeName": key, "KeyType": "HASH"}])
        yield {"sts": boto3.client("sts", region_name=REGION), "dynamodb": ddb, "lambda": _lambda()}


def _lambda(state="Enabled"):
    fake = MagicMock()
    fake.list_event_source_mappings.return_value = {"EventSourceMappings": [
        {"FunctionArn": f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:cms-test-storage-{bf.UPDATER_NAME_PART}-x",
         "State": state}]}
    return fake


def put_alert(ddb, aid, vid="VEH-1", ts=1000, sev="MEDIUM", status="OPEN"):
    item = {"alertId": {"S": aid}}
    if vid is not None:
        item["vehicleId"] = {"S": vid}
    if ts is not None:
        item["timestamp"] = {"N": str(ts)}
    item["severity"] = {"S": sev}
    item["status"] = {"S": status}
    ddb.put_item(TableName=NAMES["alerts"], Item=item)


def counters(ddb):
    out = {}
    for it in ddb.scan(TableName=NAMES["summary"])["Items"]:
        vid = it["vehicleId"]["S"]
        c = {k: int(v["N"]) for k, v in it.items() if k.startswith("c#") and int(v["N"])}
        if c:
            out[vid] = c
    return out


def marker_row(ddb):
    return ddb.get_item(TableName=NAMES["summary"], Key={"vehicleId": {"S": "#backfill"}}).get("Item")


def test_wrong_account_stops_before_any_table_read(aws):
    clients = dict(aws, dynamodb=MagicMock())
    assert bf.main(ARGS[:3] + ["1" * 12] + ARGS[4:], clients=clients) == 2
    assert clients["dynamodb"].method_calls == []


def test_apply_refuses_without_an_enabled_updater(aws):
    put_alert(aws["dynamodb"], "A-1")
    assert bf.main(ARGS + ["--apply"], clients=dict(aws, **{"lambda": _lambda("Disabled")})) == 3
    assert counters(aws["dynamodb"]) == {}
    assert marker_row(aws["dynamodb"]) is None


def test_apply_counts_repairs_and_writes_the_marker_last(aws):
    ddb = aws["dynamodb"]
    put_alert(ddb, "A-1", ts=1000)
    put_alert(ddb, "A-2", ts=3000, status="SCHEDULED")
    put_alert(ddb, "A-3", vid="VEH-2", ts=2000, sev="HIGH")
    put_alert(ddb, "X-NOTS", ts=None)  # not in the index: not counted
    # Left by an earlier run or a lost record: a stale marker and an orphan.
    bf.updater.reconcile(ddb, NAMES["counted"], NAMES["summary"], "A-2", bf.updater.State("VEH-1", "c#MEDIUM#OPEN"))
    bf.updater.reconcile(ddb, NAMES["counted"], NAMES["summary"], "GONE", bf.updater.State("VEH-9", "c#LOW#OPEN"))
    assert bf.main(ARGS + ["--apply"], clients=aws, sleep=lambda s: None) == 0
    assert counters(ddb) == {"VEH-1": {"c#MEDIUM#OPEN": 1, "c#MEDIUM#SCHEDULED": 1},
                             "VEH-2": {"c#HIGH#OPEN": 1}}
    assert marker_row(ddb) is not None
    assert bf.compare(ddb, NAMES) == []
    latest = ddb.get_item(TableName=NAMES["summary"], Key={"vehicleId": {"S": "VEH-1"}})["Item"]["latestTs"]["N"]
    assert latest == "3000"
    # A re-run changes nothing.
    with patch.object(ddb, "transact_write_items", wraps=ddb.transact_write_items) as tx:
        assert bf.main(ARGS + ["--apply"], clients=aws, sleep=lambda s: None) == 0
    tx.assert_not_called()
    assert counters(ddb) == {"VEH-1": {"c#MEDIUM#OPEN": 1, "c#MEDIUM#SCHEDULED": 1},
                             "VEH-2": {"c#HIGH#OPEN": 1}}


def test_no_marker_when_verification_keeps_failing(aws):
    put_alert(aws["dynamodb"], "A-1")
    slept = []
    with patch.object(bf, "compare", return_value=["vehicle counters differ from its markers"]):
        assert bf.main(ARGS + ["--apply"], clients=aws, sleep=slept.append) == 1
    assert marker_row(aws["dynamodb"]) is None
    assert len(slept) == bf.VERIFY_ATTEMPTS - 1


def test_the_marker_is_written_after_verification(aws):
    order = []
    real_compare, real_put = bf.compare, aws["dynamodb"].put_item
    put_alert(aws["dynamodb"], "A-1")

    def spy_compare(*a, **k):
        order.append("verify")
        return real_compare(*a, **k)

    def spy_put(**kw):
        if kw.get("TableName") == NAMES["summary"]:
            order.append("marker")
        return real_put(**kw)

    with patch.object(bf, "compare", side_effect=spy_compare), \
            patch.object(aws["dynamodb"], "put_item", side_effect=spy_put):
        assert bf.main(ARGS + ["--apply"], clients=aws, sleep=lambda s: None) == 0
    assert order[-2:] == ["verify", "marker"]


def test_dry_run_reports_and_flags_a_marker_over_wrong_counts(aws, capsys):
    ddb = aws["dynamodb"]
    put_alert(ddb, "A-1")
    assert bf.main(ARGS, clients=aws) == 0
    assert "countable=1 marker=absent" in capsys.readouterr().out
    ddb.put_item(TableName=NAMES["summary"], Item={"vehicleId": {"S": "#backfill"}})
    assert bf.main(ARGS, clients=aws) == 4
    assert counters(ddb) == {}


# ── the guard, with real clients and nowhere to send a request ──────────────

@pytest.fixture
def offline(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_SESSION_TOKEN": "x",
                 "AWS_ENDPOINT_URL": "http://127.0.0.1:1", "AWS_MAX_ATTEMPTS": "1",
                 "AWS_RETRY_MODE": "standard"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def _main_clients(apply):
    """The clients main() itself builds (stopped right after it builds them)."""
    captured = {}
    real_make = bf.make_clients

    def capture(session, apply_, names):
        captured.update(real_make(session, apply_, names))
        raise SystemExit("stop")

    with patch.object(bf, "make_clients", side_effect=capture):
        with pytest.raises(SystemExit):
            bf.main(ARGS + (["--apply"] if apply else []), session=boto3.Session(region_name=REGION))
    return captured


def _put(table):
    return {"Put": {"TableName": table, "Item": {"k": {"S": "v"}}}}


@pytest.mark.parametrize("apply", [False, True], ids=["dry-run", "apply"])
def test_main_clients_refuse_writes_outside_the_summary_tables(offline, apply):
    ddb = _main_clients(apply)["dynamodb"]
    forbidden = [
        lambda: ddb.put_item(TableName=NAMES["alerts"], Item={"alertId": {"S": "x"}}),
        lambda: ddb.delete_item(TableName=NAMES["alerts"], Key={"alertId": {"S": "x"}}),
        lambda: ddb.update_item(TableName=NAMES["counted"], Key={"alertId": {"S": "x"}}),
        lambda: ddb.transact_write_items(TransactItems=[_put(NAMES["counted"]), _put(NAMES["alerts"])]),
        lambda: ddb.scan(TableName="cms-test-storage-vehicles"),
        lambda: ddb.batch_write_item(RequestItems={NAMES["summary"]: []}),
    ]
    if not apply:
        forbidden += [
            lambda: ddb.update_item(TableName=NAMES["summary"], Key={"vehicleId": {"S": "x"}}),
            lambda: ddb.put_item(TableName=NAMES["summary"], Item={"vehicleId": {"S": "#backfill"}}),
            lambda: ddb.transact_write_items(TransactItems=[_put(NAMES["counted"])]),
        ]
    for call in forbidden:
        with pytest.raises(bf.GuardError):
            call()


def test_apply_clients_admit_the_updaters_writes(offline):
    ddb = _main_clients(True)["dynamodb"]
    from botocore.exceptions import EndpointConnectionError
    for call in (lambda: ddb.update_item(TableName=NAMES["summary"], Key={"vehicleId": {"S": "x"}}),
                 lambda: ddb.transact_write_items(TransactItems=[_put(NAMES["counted"]), _put(NAMES["summary"])]),
                 lambda: ddb.scan(TableName=NAMES["alerts"])):
        with pytest.raises(EndpointConnectionError):  # admitted, then nowhere to go
            call()



# ── review cycle 1: W1 (write conflicts) and S1 (pass 1 never moves a marker) ──

def _conflict(op):
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": "TransactionConflictException"}}, op)


def test_apply_survives_write_conflicts_with_the_live_updater(aws, monkeypatch):
    """botocore doesn't retry TransactionConflictException; the run must not stop on one."""
    ddb = aws["dynamodb"]
    monkeypatch.setattr(bf.updater, "_backoff", lambda attempt: None)
    for i in range(6):
        put_alert(ddb, f"A-{i}", vid=f"VEH-{i % 2}", ts=1000 + i)
    real_tx, real_update = ddb.transact_write_items, ddb.update_item
    budget = {"tx": 3, "update": 3}

    def flaky_tx(**kw):
        if budget["tx"]:
            budget["tx"] -= 1
            raise _conflict("TransactWriteItems")
        return real_tx(**kw)

    def flaky_update(**kw):
        if budget["update"]:
            budget["update"] -= 1
            raise _conflict("UpdateItem")
        return real_update(**kw)

    with patch.object(ddb, "transact_write_items", side_effect=flaky_tx), \
            patch.object(ddb, "update_item", side_effect=flaky_update):
        assert bf.main(ARGS + ["--apply"], clients=aws, sleep=lambda s: None) == 0
    assert counters(ddb) == {"VEH-0": {"c#MEDIUM#OPEN": 3}, "VEH-1": {"c#MEDIUM#OPEN": 3}}
    assert marker_row(ddb) is not None


def test_an_alert_pass_1_could_not_count_is_counted_by_pass_2(aws, monkeypatch):
    ddb = aws["dynamodb"]
    put_alert(ddb, "A-1")
    put_alert(ddb, "A-2")
    real_one = bf._one
    failed = {"done": False}

    def flaky_one(ddb_, names, aid):
        if aid == "A-1" and not failed["done"]:
            failed["done"] = True
            raise RuntimeError("throttled")
        return real_one(ddb_, names, aid)

    monkeypatch.setattr(bf, "_one", flaky_one)
    assert bf.main(ARGS + ["--apply"], clients=aws, sleep=lambda s: None) == 0
    assert counters(ddb) == {"VEH-1": {"c#MEDIUM#OPEN": 2}}


def test_pass_1_never_moves_an_existing_marker(aws):
    """Only the updater moves a marker (S1): pass 1 reads the alert, but a marker that
    already exists may be newer than that read, so pass 1 leaves it."""
    ddb = aws["dynamodb"]
    put_alert(ddb, "A-1", status="OPEN")
    bf.updater.reconcile(ddb, NAMES["counted"], NAMES["summary"], "A-1", bf.updater.State("VEH-1", "c#MEDIUM#SCHEDULED"))
    assert bf._one(ddb, NAMES, "A-1") == "held"
    assert counters(ddb) == {"VEH-1": {"c#MEDIUM#SCHEDULED": 1}}


def test_a_guard_refusal_is_not_swallowed(offline):
    with pytest.raises(bf.GuardError):
        bf._guarded(lambda: (_ for _ in ()).throw(bf.GuardError("x")))
    assert bf._guarded(lambda: 1 / 0) == "error:ZeroDivisionError"
