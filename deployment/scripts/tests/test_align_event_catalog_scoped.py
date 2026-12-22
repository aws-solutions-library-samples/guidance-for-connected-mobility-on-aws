# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""align_event_catalog_signals.py --event: an --apply touches only the named rows.

Issue 2026-10-16-event-catalog-ordinary-field-faults. The live catalog has drifted from
DESIRED on ~29 rows (seed_event_catalog.py's unconditional puts reset them after the last
align), so a plain --apply would also switch on rules such as safety.speeding. The
catalog fix reseeds only its own rows with --event.

Rows are the live wire JSON fixture (services/simulation/tests/fixtures/
event_catalog_live_rows_2026-10-16.json) plus one drifted row, in a moto table.

Run from deployment/:  ../.venv/bin/python -m pytest scripts/tests/test_align_event_catalog_scoped.py
"""
from __future__ import annotations

import json
import os
import sys

import boto3
import pytest
from moto import mock_aws

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
import align_event_catalog_signals as align  # noqa: E402

_REPO = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
_FIXTURE = os.path.join(_REPO, "services", "simulation", "tests", "fixtures",
                        "event_catalog_live_rows_2026-10-16.json")
TABLE = "cms-staging-event-catalog"
FIXED = ["maintenance.charge_system_fault", "maintenance.powertrain_malfunction",
         "safety.service_steering", "safety.lighting_system_failure",
         "safety.antilock_brake_fault"]
#: A drifted row as the live table holds it (seeded with no json_fields after the align).
DRIFTED = {"event_id": {"S": "safety.speeding"}, "category": {"S": "safety"},
           "condition_type": {"S": "threshold"}, "threshold_operator": {"S": ">"},
           "threshold_value": {"N": "80"}}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for key in list(os.environ):
        if key.startswith("AWS_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")


@pytest.fixture
def table():
    with mock_aws():
        cli = boto3.client("dynamodb", region_name="us-west-2")
        cli.create_table(TableName=TABLE,
                         KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}],
                         AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"}],
                         BillingMode="PAY_PER_REQUEST")
        for row in json.load(open(_FIXTURE))["rows"] + [DRIFTED]:
            cli.put_item(TableName=TABLE, Item=row)
        yield cli


def _rows(cli) -> dict:
    items = cli.scan(TableName=TABLE, ConsistentRead=True)["Items"]
    return {i["event_id"]["S"]: i for i in items}


def _fields(item) -> list | None:
    jf = item.get("json_fields")
    return None if jf is None else [v["S"] for v in jf["L"]]


def test_apply_with_event_rewrites_only_the_named_rows(table, tmp_path):
    before = _rows(table)
    rc = align.run(table=TABLE, region="us-west-2", profile=None, category="all",
                   dry_run=False, backup_dir=tmp_path, events=FIXED)
    after = _rows(table)
    assert rc == 0
    assert {eid: _fields(after[eid]) for eid in FIXED} == {
        "maintenance.charge_system_fault": ["charge_system_fault"],
        "maintenance.powertrain_malfunction": ["powertrain_malfunction"],
        "safety.service_steering": ["steering_fault"],
        "safety.lighting_system_failure": ["lighting_system_fault"],
        "safety.antilock_brake_fault": ["abs_fault"],
    }
    for eid in before:
        if eid not in FIXED:
            assert after[eid] == before[eid], f"{eid} changed without being named"
    for eid in FIXED:   # everything but json_fields is kept
        assert {k: v for k, v in after[eid].items() if k != "json_fields"} == \
               {k: v for k, v in before[eid].items() if k != "json_fields"}, eid
    (backup,) = list(tmp_path.iterdir())
    assert sorted(e["event_id"] for e in json.load(open(backup))["entries"]) == sorted(FIXED)


def test_apply_without_event_also_rewrites_drifted_rows(table, tmp_path):
    """Control: the scope is what keeps the drifted row out."""
    align.run(table=TABLE, region="us-west-2", profile=None, category="all",
              dry_run=False, backup_dir=tmp_path, events=None)
    assert _fields(_rows(table)["safety.speeding"]) == ["speed"]


def test_dry_run_with_event_writes_nothing(table, tmp_path):
    before = _rows(table)
    rc = align.run(table=TABLE, region="us-west-2", profile=None, category="all",
                   dry_run=True, backup_dir=tmp_path, events=FIXED)
    assert rc == 0
    assert _rows(table) == before
    assert list(tmp_path.iterdir()) == []


def test_an_event_outside_desired_is_refused_before_any_call(tmp_path, monkeypatch):
    monkeypatch.setattr(align.boto3, "Session",
                        lambda **kw: pytest.fail("no AWS session for a refused --event"))
    rc = align.run(table=TABLE, region="us-west-2", profile=None, category="all",
                   dry_run=False, backup_dir=tmp_path, events=["safety.not_a_row"])
    assert rc == 2


def test_a_named_event_missing_from_the_table_fails_the_run(table, tmp_path):
    table.delete_item(TableName=TABLE, Key={"event_id": {"S": "safety.service_steering"}})
    rc = align.run(table=TABLE, region="us-west-2", profile=None, category="all",
                   dry_run=False, backup_dir=tmp_path, events=FIXED)
    assert rc == 1
    assert _fields(_rows(table)["maintenance.charge_system_fault"]) == ["charge_system_fault"]


def test_the_cli_passes_every_event(table, tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(align, "run", lambda **kw: seen.update(kw) or 0)
    monkeypatch.setattr(sys, "argv", ["align", "--event", FIXED[0], "--event", FIXED[1], "--apply"])
    with pytest.raises(SystemExit) as ei:
        align.main()
    assert ei.value.code == 0
    assert seen["events"] == FIXED[:2] and seen["dry_run"] is False



_DOC = os.path.join(_REPO, "docs", "event-signal-contract.md")


def _doc_reseed_commands():
    """The aligner commands in the contract doc's reseed block, as argv lists."""
    import shlex
    text = open(_DOC, encoding="utf-8").read()
    begin, end = "<!-- reseed-2026-10-16:begin -->", "<!-- reseed-2026-10-16:end -->"
    assert text.count(begin) == 1 and text.count(end) == 1, "reseed block markers"
    block = text.split(begin, 1)[1].split(end, 1)[0].replace("\\\n", " ")
    lines = [ln.split("#", 1)[0].strip() for ln in block.splitlines()]
    return [shlex.split(ln) for ln in lines if "align_event_catalog_signals.py" in ln]


def test_the_contract_doc_reseeds_exactly_the_fixed_rows(monkeypatch):
    """The doc is what an operator follows: a dry run, then an --apply, both on all five rows.

    Each command goes through the real CLI parser, so a doc command that names four rows,
    or one the parser would read differently, fails here.
    """
    monkeypatch.setenv("AWS_REGION", "us-east-1")              # review B-S8: the doc's own
    monkeypatch.setenv("EVENT_CATALOG_TABLE", "cms-other-table")  # flags must win over these
    commands = _doc_reseed_commands()
    assert len(commands) == 2
    parsed = []
    for argv in commands:
        seen = {}
        monkeypatch.setattr(align, "run", lambda **kw: seen.update(kw) or 0)
        monkeypatch.setattr(sys, "argv", argv[1:])
        with pytest.raises(SystemExit) as ei:
            align.main()
        assert ei.value.code == 0
        parsed.append(seen)
    assert [p["dry_run"] for p in parsed] == [True, False]
    for p in parsed:
        assert sorted(p["events"]) == sorted(FIXED)
        assert {k: v for k, v in p.items() if k not in ("events", "dry_run", "backup_dir")} == {
            "table": TABLE, "region": "us-west-2", "profile": None, "category": "all"}
