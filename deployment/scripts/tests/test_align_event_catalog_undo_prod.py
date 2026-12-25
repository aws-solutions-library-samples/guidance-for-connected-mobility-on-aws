# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""align_event_catalog_signals.py on a prod stage, the v2 backup and --undo (prompt 286, pre-tag items 3 and 7).

A customer prod stage runs the VSS 6.1 upgrade's aligner steps: read-only modes work on prod with no flag, an
--apply needs --confirm-prod equal to the caller account. --apply writes a type-exact (wire) backup that --undo
restores, row by row, only where the aligned value is still there.

Offline: moto for DynamoDB/STS (conditional puts, account 123456789012) and recording fakes for the gate tests.

Run from deployment/:  .venv/bin/python -m pytest -q scripts/tests/test_align_event_catalog_undo_prod.py
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
import align_event_catalog_signals as align  # noqa: E402

STAGING = "cms-staging-event-catalog"
PROD = "cms-prod-event-catalog"
MOTO_ACCOUNT = "123456789012"
#: Two drifted rows the aligner rewrites, and one it leaves alone.
ROWS = [
    {"event_id": {"S": "safety.speeding"}, "category": {"S": "safety"},
     "condition_type": {"S": "threshold"}, "threshold_operator": {"S": ">"},
     "threshold_value": {"N": "80"}, "severity": {"S": "high"}},
    {"event_id": {"S": "safety.harsh_braking"}, "category": {"S": "safety"},
     "condition_type": {"S": "simple"}, "threshold_operator": {"S": "<"},
     "threshold_value": {"N": "-0.4"}, "json_fields": {"L": [{"S": "harsh_brk"}]},
     "enabled": {"BOOL": True}},
    {"event_id": {"S": "custom.other"}, "category": {"S": "safety"},
     "threshold_value": {"N": "7"}},
]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for key in list(os.environ):
        if key.startswith("AWS_") or key == "EVENT_CATALOG_TABLE":
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")


def _make(cli, name):
    cli.create_table(TableName=name, KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}],
                     AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"}],
                     BillingMode="PAY_PER_REQUEST")
    for row in ROWS:
        cli.put_item(TableName=name, Item=row)


@pytest.fixture
def ddb():
    with mock_aws():
        cli = boto3.client("dynamodb", region_name="us-west-2")
        _make(cli, STAGING)
        _make(cli, PROD)
        yield cli


def _rows(cli, name=STAGING) -> dict:
    return {i["event_id"]["S"]: i for i in cli.scan(TableName=name, ConsistentRead=True)["Items"]}


def _apply(table=STAGING, backup_dir=None, **kw):
    return align.run(table=table, region="us-west-2", profile=None, category="all", dry_run=False,
                     backup_dir=backup_dir, events=None, **kw)


def _undo(path, sha, backup_dir, dry_run=False, table=STAGING, **kw):
    return align.undo(table=table, region="us-west-2", profile=None, backup_path=path, expect_sha256=sha,
                      dry_run=dry_run, backup_dir=backup_dir, **kw)


def _backup(out: str) -> tuple[str, str]:
    """(path, sha256) of the last backup the run printed."""
    path = re.findall(r"Backup saved: (\S+)", out)[-1]
    sha = re.findall(r"Backup sha256: ([0-9a-f]{64})", out)[-1]
    return path, sha


# ---------------------------------------------------------------------------
# Fakes for the gate tests (every call recorded)
# ---------------------------------------------------------------------------

class FakeDdb:
    def __init__(self, items=(), put_error=None):
        self.items = list(items)
        self.calls = []
        self.put_error = put_error

    def scan(self, **kw):
        self.calls.append(("scan", kw))
        return {"Items": list(self.items)}

    def put_item(self, **kw):
        self.calls.append(("put_item", kw))
        if self.put_error:
            raise ClientError({"Error": {"Code": self.put_error, "Message": "x"}}, "PutItem")
        return {}

    def update_item(self, **kw):
        self.calls.append(("update_item", kw))
        if self.put_error:
            raise ClientError({"Error": {"Code": self.put_error, "Message": "x"}}, "UpdateItem")
        return {}

    def __getattr__(self, name):
        def call(*_a, **kw):
            self.calls.append((name, kw))
            return {}
        return call


class FakeSts:
    def __init__(self, account):
        self.account = account
        self.calls = 0

    def get_caller_identity(self):
        self.calls += 1
        return {"Account": self.account}


class FakeSession:
    def __init__(self, ddb, account="123456789012"):
        self.ddb = ddb
        self.sts = FakeSts(account)

    def client(self, name):
        return {"dynamodb": self.ddb, "sts": self.sts}[name]


def _patch_session(monkeypatch, fake):
    monkeypatch.setattr(align.boto3, "Session", lambda **_kw: fake)


def _main(monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", ["align", *argv])
    with pytest.raises(SystemExit) as ei:
        align.main()
    return ei.value.code


# ---------------------------------------------------------------------------
# MUST 1: stage / table resolution
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("table, stage, env, want", [
    (None, None, None, (STAGING, "staging", False)),
    (None, "prod", None, (PROD, "prod", True)),
    (None, "acme-eu1", None, ("cms-acme-eu1-event-catalog", "acme-eu1", False)),
    (PROD, None, None, (PROD, "prod", True)),
    (PROD, "prod", None, (PROD, "prod", True)),
    ("cms-dev-event-catalog", None, None, ("cms-dev-event-catalog", "dev", False)),
    ("some-test-table", None, None, ("some-test-table", None, False)),
    (None, None, "cms-qa-event-catalog", ("cms-qa-event-catalog", "qa", False)),
    ("x-table", None, "cms-qa-event-catalog", ("x-table", None, False)),
    (None, "preprod", None, ("cms-preprod-event-catalog", "preprod", True)),
])
def test_resolve_target(table, stage, env, want):
    assert align.resolve_target(table, stage, env) == want


@pytest.mark.parametrize("table, stage, env", [
    ("cms-staging-event-catalog", "prod", None),     # M6
    (PROD, "staging", None),
    ("some-test-table", "staging", None),
    ("prod-catalog-copy", None, None),               # contains prod, no --stage prod
    ("prod-catalog-copy", "prod", None),
    (None, "staging", "cms-prod-event-catalog"),     # env table is the explicit table
    (None, "Prod", None),
    ("cms--x-event-catalog", None, None),
])
def test_resolve_target_refuses(table, stage, env):
    with pytest.raises(align.Refused):
        align.resolve_target(table, stage, env)


def test_cli_table_stage_mismatch_exits_2_before_any_call(monkeypatch):
    """M6: --table cms-staging-event-catalog --stage prod is refused."""
    monkeypatch.setattr(align.boto3, "Session", lambda **_kw: pytest.fail("session created"))
    assert _main(monkeypatch, ["--table", STAGING, "--stage", "prod"]) == 2
    assert _main(monkeypatch, ["--table", STAGING, "--stage", "prod", "--check-units", "old"]) == 2


@pytest.mark.parametrize("stage", ["Prod", "-x", "a" * 33, "a_b"])
def test_cli_bad_stage_exits_2(monkeypatch, stage):
    monkeypatch.setattr(align.boto3, "Session", lambda **_kw: pytest.fail("session created"))
    assert _main(monkeypatch, ["--stage", stage]) == 2


def test_cli_stage_names_the_table(monkeypatch):
    seen = {}
    monkeypatch.setattr(align, "run", lambda **kw: seen.update(kw) or 0)
    assert _main(monkeypatch, ["--stage", "acme"]) == 0
    assert seen["table"] == "cms-acme-event-catalog" and "prod" not in seen


# ---------------------------------------------------------------------------
# MUST 2: prod read-only works; prod --apply needs --confirm-prod == caller account
# ---------------------------------------------------------------------------

def test_prod_check_units_runs_read_only(monkeypatch, capsys):
    """M5: --check-units on prod is not refused and makes no write or sts call."""
    fake = FakeSession(FakeDdb())
    _patch_session(monkeypatch, fake)
    assert _main(monkeypatch, ["--stage", "prod", "--check-units", "old"]) == 1   # empty table: fails, not refused
    assert f"table={PROD}" in capsys.readouterr().out
    assert {n for n, _ in fake.ddb.calls} == {"scan"} and fake.sts.calls == 0
    assert _main(monkeypatch, ["--table", PROD, "--check-units", "vss"]) == 1


def test_prod_dry_run_needs_no_flag(monkeypatch):
    fake = FakeSession(FakeDdb(ROWS))
    _patch_session(monkeypatch, fake)
    assert _main(monkeypatch, ["--table", PROD]) == 0
    assert {n for n, _ in fake.ddb.calls} == {"scan"} and fake.sts.calls == 0


@pytest.mark.parametrize("confirm", [None, "1111", "11112222333a", "987654321098"])
def test_prod_apply_without_the_caller_account_exits_2_before_any_scan(monkeypatch, confirm):
    """M1: a missing, malformed or other account refuses the apply before any DynamoDB call."""
    fake = FakeSession(FakeDdb(ROWS), account="123456789012")
    _patch_session(monkeypatch, fake)
    argv = ["--stage", "prod", "--apply"] + ([] if confirm is None else ["--confirm-prod", confirm])
    assert _main(monkeypatch, argv) == 2
    assert fake.ddb.calls == []


def test_prod_undo_apply_without_the_caller_account_exits_2(monkeypatch, tmp_path):
    path, sha = _v2_file(tmp_path, PROD)
    fake = FakeSession(FakeDdb(ROWS), account="123456789012")
    _patch_session(monkeypatch, fake)
    argv = ["--stage", "prod", "--undo", str(path), "--expect-sha256", sha, "--apply"]
    assert _main(monkeypatch, argv + ["--confirm-prod", "987654321098"]) == 2
    assert _main(monkeypatch, argv) == 2
    assert fake.ddb.calls == []
    # read-only undo (the plan) works on prod with no flag
    assert _main(monkeypatch, argv[:-1]) == 0
    assert {n for n, _ in fake.ddb.calls} == {"scan"}


def test_prod_apply_with_the_caller_account_writes(ddb, tmp_path, capsys):
    assert _apply(PROD, tmp_path, prod=True, confirm_prod="987654321098") == 2
    assert _rows(ddb, PROD)["safety.speeding"]["threshold_value"] == {"N": "80"}
    assert _apply(PROD, tmp_path, prod=True, confirm_prod=MOTO_ACCOUNT) == 0
    assert _rows(ddb, PROD)["safety.speeding"]["json_fields"] == {"L": [{"S": "speed"}]}
    assert f"account {MOTO_ACCOUNT} confirmed" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# MUST 3: the v2 backup is type-exact
# ---------------------------------------------------------------------------

def test_apply_writes_a_type_exact_v2_backup(ddb, tmp_path, capsys):
    """M4: before/after are wire items (a number is {"N": ...}, not a string), with the changed attributes."""
    before = _rows(ddb)
    assert _apply(backup_dir=tmp_path) == 0
    after = _rows(ddb)
    path, sha = _backup(capsys.readouterr().out)
    data = open(path, "rb").read()
    assert hashlib.sha256(data).hexdigest() == sha
    doc = json.loads(data)
    assert doc["format"] == "event-catalog-align-backup-v2"
    assert doc["table"] == STAGING and doc["region"] == "us-west-2" and doc["written_at"]
    entries = {e["event_id"]: e for e in doc["entries"]}
    assert set(entries) == {"safety.speeding", "safety.harsh_braking"}
    for eid, e in entries.items():
        assert e["before"] == before[eid], eid
        assert e["after"] == after[eid], eid
    assert entries["safety.speeding"]["before"]["threshold_value"] == {"N": "80"}
    assert entries["safety.harsh_braking"]["before"]["enabled"] == {"BOOL": True}
    assert set(entries["safety.speeding"]["changed"]) == {"json_fields", "threshold_value"} | (
        {"condition_type"} if after["safety.speeding"]["condition_type"] != before["safety.speeding"][
            "condition_type"] else set())


def test_a_failed_backup_write_writes_nothing(ddb, tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    before = _rows(ddb)
    assert _apply(backup_dir=blocker) == 1
    assert _rows(ddb) == before


# ---------------------------------------------------------------------------
# MUST 4: --undo
# ---------------------------------------------------------------------------

def _aligned(ddb, tmp_path, capsys):
    """(pre-align rows, backup path, sha) after one --apply."""
    before = _rows(ddb)
    assert _apply(backup_dir=tmp_path / "a") == 0
    path, sha = _backup(capsys.readouterr().out)
    return before, path, sha


def _v2_file(tmp_path, table):
    entry = {"event_id": "safety.speeding", "before": ROWS[0], "after": ROWS[0], "changed": ["threshold_value"]}
    path, sha = align._write_backup([entry], tmp_path / "v2", table, "us-west-2", "pre-align")
    return path, sha


def test_undo_restores_type_exact_and_backs_up_first(ddb, tmp_path, capsys):
    before, path, sha = _aligned(ddb, tmp_path, capsys)
    aligned = _rows(ddb)
    assert _undo(path, sha, tmp_path / "u", dry_run=True) == 0
    out = capsys.readouterr().out
    assert "restore [safety.speeding]" in out and "[DRY-RUN]" in out
    assert _rows(ddb) == aligned and not (tmp_path / "u").exists()

    assert _undo(path, sha, tmp_path / "u") == 0
    out = capsys.readouterr().out
    assert _rows(ddb) == before
    assert "next: --check-units old" in out
    upath, usha = _backup(out)
    assert hashlib.sha256(open(upath, "rb").read()).hexdigest() == usha
    # the undo is itself undoable
    assert _undo(upath, usha, tmp_path / "u2") == 0
    assert _rows(ddb) == aligned


def test_undo_refuses_a_sha256_mismatch(ddb, tmp_path, capsys):
    """M2."""
    _before, path, sha = _aligned(ddb, tmp_path, capsys)
    aligned = _rows(ddb)
    wrong = ("0" if sha[0] != "0" else "1") + sha[1:]
    assert _undo(path, wrong, tmp_path / "u") == 2
    assert "sha256" in capsys.readouterr().err
    assert _rows(ddb) == aligned and not (tmp_path / "u").exists()


def test_undo_refuses_missing_sha_legacy_other_table(ddb, tmp_path, capsys):
    _before, path, sha = _aligned(ddb, tmp_path, capsys)
    aligned = _rows(ddb)
    assert _undo(path, None, tmp_path / "u") == 2
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps([{"event_id": "safety.speeding", "threshold_value": "80"}]))
    lsha = hashlib.sha256(legacy.read_bytes()).hexdigest()
    capsys.readouterr()
    assert _undo(legacy, lsha, tmp_path / "u") == 2
    assert "legacy backup, restore by hand" in capsys.readouterr().err
    assert _undo(path, sha, tmp_path / "u", table=PROD, prod=True, confirm_prod=MOTO_ACCOUNT) == 2
    assert _rows(ddb) == aligned and _rows(ddb, PROD) == {r["event_id"]["S"]: r for r in ROWS}
    assert not (tmp_path / "u").exists()


def test_cli_undo_with_check_units_exits_2(monkeypatch, tmp_path):
    path, sha = _v2_file(tmp_path, STAGING)
    monkeypatch.setattr(align.boto3, "Session", lambda **_kw: pytest.fail("session created"))
    assert _main(monkeypatch, ["--undo", str(path), "--expect-sha256", sha, "--check-units", "old"]) == 2


def test_undo_skips_a_row_changed_since_the_align(ddb, tmp_path, capsys):
    """M3: a row edited after the align keeps the edit; the others are restored; exit 1."""
    before, path, sha = _aligned(ddb, tmp_path, capsys)
    edited = dict(_rows(ddb)["safety.speeding"], json_fields={"L": [{"S": "vehicle_speed"}]})
    ddb.put_item(TableName=STAGING, Item=edited)
    assert _undo(path, sha, tmp_path / "u") == 1
    out = capsys.readouterr().out
    assert "safety.speeding: changed since the align; skipped" in out
    assert "next: --check-units old" not in out
    rows = _rows(ddb)
    assert rows["safety.speeding"] == edited
    assert rows["safety.harsh_braking"] == before["safety.harsh_braking"]


def test_restore_condition_uses_attribute_not_exists_where_after_lacks_it():
    entry = {"event_id": "e", "before": {"event_id": {"S": "e"}, "json_fields": {"L": []}},
             "after": {"event_id": {"S": "e"}, "threshold_value": {"N": "1"}},
             "changed": ["json_fields", "threshold_value"]}
    kw = align.restore_condition(entry)
    assert kw["ConditionExpression"] == "attribute_exists(#k) AND attribute_not_exists(#a0) AND #a1 = :v1"
    assert kw["ExpressionAttributeNames"] == {"#k": "event_id", "#a0": "json_fields", "#a1": "threshold_value"}
    assert kw["ExpressionAttributeValues"] == {":v1": {"N": "1"}, ":b0": {"L": []}}
    # Only the changed attributes are written back (review p286 c1 W1): SET what before has, REMOVE what it lacks.
    assert kw["UpdateExpression"] == "SET #a0 = :b0 REMOVE #a1"
    assert kw["Key"] == {"event_id": {"S": "e"}}


def test_undo_other_write_error_exits_3(monkeypatch, tmp_path):
    path, sha = _v2_file(tmp_path, STAGING)
    fake = FakeSession(FakeDdb(ROWS, put_error="AccessDeniedException"))
    _patch_session(monkeypatch, fake)
    assert _undo(path, sha, tmp_path / "u") == 3
    puts = [kw for n, kw in fake.ddb.calls if n == "update_item"]
    assert puts and puts[0]["ConditionExpression"].startswith("attribute_exists(#k)")


# ---------------------------------------------------------------------------
# Review p286 cycle 1 fixes
# ---------------------------------------------------------------------------

def test_undo_keeps_a_later_edit_to_an_attribute_the_align_did_not_change(ddb, tmp_path, capsys):
    """W1: an operator turns the rule off after the align; the undo restores the aligned attributes and leaves
    enabled=false (a whole-item put brought enabled=True back)."""
    before, path, sha = _aligned(ddb, tmp_path, capsys)
    off = dict(_rows(ddb)["safety.harsh_braking"], enabled={"BOOL": False})
    ddb.put_item(TableName=STAGING, Item=off)
    assert _undo(path, sha, tmp_path / "u") == 0
    row = _rows(ddb)["safety.harsh_braking"]
    assert row["enabled"] == {"BOOL": False}
    assert row == dict(before["safety.harsh_braking"], enabled={"BOOL": False})


def test_undo_refuses_a_backup_of_another_region(ddb, tmp_path, capsys):
    """W2: same stage in a second region has the same table name; the backup's region must match."""
    _before, path, sha = _aligned(ddb, tmp_path, capsys)
    aligned = _rows(ddb)
    rc = align.undo(table=STAGING, region="ap-northeast-1", profile=None, backup_path=path, expect_sha256=sha,
                    dry_run=False, backup_dir=tmp_path / "u")
    assert rc == 2
    assert "region us-west-2, not ap-northeast-1" in capsys.readouterr().err
    assert _rows(ddb) == aligned and not (tmp_path / "u").exists()


@pytest.mark.parametrize("extra", [["--event", "safety.speeding"], ["--category", "safety"]])
def test_cli_undo_with_event_or_category_exits_2(monkeypatch, tmp_path, extra):
    """S3: --undo restores the whole backup; a scope flag is refused, not ignored."""
    path, sha = _v2_file(tmp_path, STAGING)
    monkeypatch.setattr(align.boto3, "Session", lambda **_kw: pytest.fail("session created"))
    assert _main(monkeypatch, ["--undo", str(path), "--expect-sha256", sha, *extra]) == 2


@pytest.mark.parametrize("table, stage", [(None, "prd"), ("cms-prd-event-catalog", None)])
def test_prd_counts_as_prod(table, stage):
    """S4."""
    assert align.resolve_target(table, stage, None)[2] is True


def test_undo_scan_error_exits_2(monkeypatch, tmp_path):
    """S2: a failed read is a refusal (exit 2, nothing written), not a traceback."""
    path, sha = _v2_file(tmp_path, STAGING)

    class ScanFails(FakeDdb):
        def scan(self, **kw):
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "x"}}, "Scan")

    fake = FakeSession(ScanFails(ROWS))
    _patch_session(monkeypatch, fake)
    assert _undo(path, sha, tmp_path / "u") == 2
    assert not [c for c in fake.ddb.calls if c[0] in ("put_item", "update_item")]
