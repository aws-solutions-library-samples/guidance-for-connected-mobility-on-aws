"""seed_event_catalog.py is live-safe: no client at import, explicit --stage/--region, dry run by
default behind the read-only guard, and EVENTS / OEM1_EVENTS rows are create-only.

Offline: an in-memory fake table (get_item / put_item honouring attribute_not_exists) stands in
for DynamoDB; boto3.Session is patched so no real client is built.
"""
from __future__ import annotations

import ast
import copy
import importlib
import os
import subprocess
import sys

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_DEPLOYMENT = os.path.dirname(_SCRIPTS)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import readonly_guard  # noqa: E402
import seed_event_catalog as sec  # noqa: E402

_SRC = os.path.join(_SCRIPTS, "seed_event_catalog.py")
_COND = "attribute_not_exists(event_id)"


class FakeTable:
    def __init__(self, rows=None, fail_get=(), fail_put=()):
        self.rows = {r["event_id"]: copy.deepcopy(r) for r in (rows or [])}
        self.calls = []
        self.fail_get, self.fail_put = set(fail_get), set(fail_put)

    def get_item(self, *, Key, ConsistentRead=False):
        self.calls.append(("get", Key["event_id"]))
        if Key["event_id"] in self.fail_get:
            raise EndpointConnectionError(endpoint_url="https://fake")
        row = self.rows.get(Key["event_id"])
        return {"Item": copy.deepcopy(row)} if row is not None else {}

    def scan(self, **_kw):
        self.calls.append(("scan", None))
        return {"Items": [copy.deepcopy(r) for r in self.rows.values()]}

    def put_item(self, *, Item, ConditionExpression=None, **_kw):
        eid = Item["event_id"]
        self.calls.append(("put", eid, ConditionExpression))
        if eid in self.fail_put:
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}}, "PutItem")
        if ConditionExpression == _COND and eid in self.rows:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "exists"}}, "PutItem")
        self.rows[eid] = copy.deepcopy(Item)
        return {}

    def update_item(self, **kw):
        self.calls.append(("update", kw["Key"]["event_id"]))
        return {}

    def puts(self):
        return [c for c in self.calls if c[0] in ("put", "update")]


class FakeResource:
    def __init__(self, table):
        self.table, self.names = table, []

    def Table(self, name):  # noqa: N802
        self.names.append(name)
        return self.table


@pytest.fixture
def fake_aws(monkeypatch):
    """Patch boto3.Session; record its kwargs and the order of guard install vs. session creation."""
    order, sessions = [], []
    table = FakeTable()
    resource = FakeResource(table)

    class FakeSession:
        def __init__(self, **kw):
            order.append("session")
            sessions.append(kw)

        def resource(self, name):
            assert name == "dynamodb"
            return resource

        def client(self, *_a, **_k):
            raise AssertionError("no client expected")

    monkeypatch.setattr(boto3, "Session", FakeSession)
    monkeypatch.setattr(readonly_guard, "install_process_guard", lambda: order.append("guard"))
    for var in ("DEPLOYMENT_STAGE", "AWS_REGION", "AWS_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    return {"order": order, "sessions": sessions, "table": table, "resource": resource}


def _all_rows():
    return list(sec.EVENTS) + list(sec.OEM1_EVENTS)


# MUST 1 ---------------------------------------------------------------------------------------

def test_import_builds_no_session_or_client(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("boto3 session/client built at import")

    monkeypatch.setattr(boto3, "Session", boom)
    monkeypatch.setattr(boto3, "client", boom)
    monkeypatch.setattr(boto3, "resource", boom)
    for var in ("DEPLOYMENT_STAGE", "AWS_REGION", "AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(var, raising=False)
    importlib.reload(sec)


# MUST 2 ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [["--region", "us-west-2"], ["--stage", "staging"], []])
def test_missing_stage_or_region_exits_2_without_client(fake_aws, monkeypatch, argv):
    monkeypatch.setenv("DEPLOYMENT_STAGE", "prod")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    assert sec.main(argv + ["--apply"]) == 2
    assert fake_aws["sessions"] == []
    assert fake_aws["table"].calls == []


def test_env_stage_and_region_are_ignored(fake_aws, monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_STAGE", "prod")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    assert sec.main(["--stage", "staging", "--region", "us-west-2"]) == 0
    assert fake_aws["resource"].names == ["cms-staging-event-catalog"]
    assert fake_aws["sessions"] == [{"profile_name": None, "region_name": "us-west-2"}]


def test_profile_defaults_to_aws_profile_env(fake_aws, monkeypatch):
    monkeypatch.setenv("AWS_PROFILE", "myprof")
    assert sec.main(["--stage", "staging", "--region", "us-west-2"]) == 0
    assert fake_aws["sessions"][0]["profile_name"] == "myprof"
    assert sec.main(["--stage", "staging", "--region", "us-west-2", "--profile", "other"]) == 0
    assert fake_aws["sessions"][1]["profile_name"] == "other"


# MUST 3 ---------------------------------------------------------------------------------------

def test_dry_run_installs_guard_first_and_writes_nothing(fake_aws, capsys):
    rows = _all_rows()
    existing = copy.deepcopy(rows[0])
    changed_key = next(k for k in existing if k != "event_id")
    existing[changed_key] = "LIVE-EDIT"
    fake_aws["table"].rows[existing["event_id"]] = existing

    assert sec.main(["--stage", "staging", "--region", "us-west-2"]) == 0
    assert fake_aws["order"][:2] == ["guard", "session"]
    assert fake_aws["table"].puts() == []
    assert fake_aws["table"].rows[existing["event_id"]][changed_key] == "LIVE-EDIT"
    out = capsys.readouterr().out
    assert f"exists {existing['event_id']}" in out
    assert f"differs {changed_key} (live kept)" in out
    for r in rows[1:]:
        assert f"would create {r['event_id']}" in out


def test_apply_does_not_install_guard(fake_aws):
    assert sec.main(["--stage", "staging", "--region", "us-west-2", "--apply"]) == 0
    assert "guard" not in fake_aws["order"]


# MUST 4 ---------------------------------------------------------------------------------------

def test_apply_creates_missing_rows_with_condition(fake_aws):
    assert sec.main(["--stage", "staging", "--region", "us-west-2", "--apply"]) == 0
    puts = fake_aws["table"].puts()
    ids = {r["event_id"] for r in _all_rows()}
    assert {p[1] for p in puts} == ids
    assert all(p[0] == "put" and p[2] == _COND for p in puts)
    for oem in sec.OEM1_EVENTS:
        assert fake_aws["table"].rows[oem["event_id"]] == oem


def test_apply_never_changes_existing_rows(fake_aws):
    """Existing EVENTS and OEM1_EVENTS rows keep every live value, including live-only keys."""
    table = fake_aws["table"]
    for src in (sec.EVENTS, sec.OEM1_EVENTS):
        live = copy.deepcopy(src[0])
        live["threshold_value"] = "LIVE"
        live["json_fields"] = ["live_only"]
        table.rows[live["event_id"]] = live
    snapshot = copy.deepcopy(table.rows)
    assert sec.main(["--stage", "staging", "--region", "us-west-2", "--apply"]) == 0
    for eid, row in snapshot.items():
        assert table.rows[eid] == row
    assert not any(c[0] == "update" for c in table.calls)


def test_apply_race_conditional_failure_is_skipped(fake_aws, capsys):
    """Row created by someone else after our read: the conditional put refuses, counted as skipped."""
    table = fake_aws["table"]
    racer = copy.deepcopy(sec.EVENTS[0])
    racer["threshold_value"] = "RACER"
    real_get = table.get_item

    def get_then_race(**kw):
        resp = real_get(**kw)
        if kw["Key"]["event_id"] == racer["event_id"]:
            table.rows[racer["event_id"]] = copy.deepcopy(racer)
        return resp

    table.get_item = get_then_race
    assert sec.main(["--stage", "staging", "--region", "us-west-2", "--apply"]) == 0
    assert table.rows[racer["event_id"]]["threshold_value"] == "RACER"
    assert "skipped" in capsys.readouterr().out


def test_every_put_item_in_file_carries_the_condition():
    tree = ast.parse(open(_SRC).read())
    puts = [n for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "put_item"]
    assert puts, "expected a put_item call"
    for call in puts:
        cond = [k for k in call.keywords if k.arg == "ConditionExpression"]
        assert cond and isinstance(cond[0].value, ast.Constant) and cond[0].value.value == _COND
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr in ("update_item", "batch_writer")]


# MUST 5 ---------------------------------------------------------------------------------------

def test_read_failure_exits_3(fake_aws, capsys):
    eid = sec.EVENTS[1]["event_id"]
    fake_aws["table"].fail_get.add(eid)
    assert sec.main(["--stage", "staging", "--region", "us-west-2", "--apply"]) == 3
    assert f"FAILED {eid}" in capsys.readouterr().err


def test_put_error_exits_3(fake_aws, capsys):
    eid = sec.OEM1_EVENTS[0]["event_id"]
    fake_aws["table"].fail_put.add(eid)
    assert sec.main(["--stage", "staging", "--region", "us-west-2", "--apply"]) == 3
    assert f"FAILED {eid}" in capsys.readouterr().err


# MUST 6 ---------------------------------------------------------------------------------------

def test_makefile_target_passes_explicit_args():
    env = {k: v for k, v in os.environ.items() if k not in ("DEPLOYMENT_STAGE", "AWS_REGION", "AWS_PROFILE")}
    out = subprocess.run(
        ["make", "-n", "seed-event-catalog", "DEPLOYMENT_STAGE=staging", "AWS_REGION=us-west-2", "AWS_PROFILE=p"],
        cwd=_DEPLOYMENT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    line = next(l for l in out.stdout.splitlines() if "seed_event_catalog.py" in l)
    assert "--stage staging --region us-west-2 --profile p --apply" in line
    assert "DEPLOYMENT_STAGE=" not in line and "AWS_REGION=" not in line
