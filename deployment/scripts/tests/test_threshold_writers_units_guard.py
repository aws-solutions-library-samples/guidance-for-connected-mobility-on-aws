"""No threshold writer puts VSS-unit thresholds over rules still in pre-switch units; the aligner converts every rule.

Security review g3d4a cycle 2 (spec 2026-12-07-vss-6-1-signal-alignment D7/D11):
  W1  seed_event_catalog.seed() put_items every EVENTS row (create-only since main's prompt 160: every missing
      row). Between D7 step 3 and step 4 that writes VSS thresholds while the readers deliver old units (P0 coolant
      > 125 against ~195 °F fires on every car). seed(--apply) now scans first and refuses (rc 1, nothing written)
      if any converted threshold is OLD.
  W2  seed_vsa_demo_events.py --apply is the same class of writer (maintenance.flat_tire 103.42 kPa): same guard.
      The aligner now carries flat_tire's set, so its --apply alone leaves --check-units vss passing.

Offline: fakes and moto, no AWS. The tables come from test_align_event_catalog_check_units, whose "old" table is
built from test_vss_thresholds_units.PINNED, not from the aligner's pairs.
"""
from __future__ import annotations

import copy
import sys
from decimal import Decimal
from pathlib import Path

import boto3
import pytest
from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import ClientError, EndpointConnectionError
from moto import mock_aws

_TESTS = Path(__file__).resolve().parent
_SCRIPTS = _TESTS.parent
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_TESTS))

import align_event_catalog_signals as align  # noqa: E402
import seed_event_catalog as sec  # noqa: E402
import seed_vsa_demo_events as vsa  # noqa: E402
from test_align_event_catalog_check_units import RULES, FakeDdb, _old_table, _revert_rule, _vss_table  # noqa: E402

TABLE = "cms-staging-event-catalog"
REFUSAL = align.UNITS_SWITCH_FIRST
FLAT = "maintenance.flat_tire"

_deser = TypeDeserializer()


class FakeTable:
    """A boto3 resource Table over deserialized rows: scan (paged by ``page``), put_item applies, any other call is
    recorded."""

    def __init__(self, rows: dict, page: int = 0):
        self.rows = copy.deepcopy(rows)
        self.page = page
        self.calls = []

    def scan(self, **kw):
        self.calls.append("scan")
        items = [copy.deepcopy(r) for r in self.rows.values()]
        if not self.page:
            return {"Items": items}
        start = int(kw.get("ExclusiveStartKey", {}).get("i", 0))
        resp = {"Items": items[start:start + self.page]}
        if start + self.page < len(items):
            resp["LastEvaluatedKey"] = {"i": start + self.page}
        return resp

    def get_item(self, Key, **kw):
        self.calls.append("get_item")
        row = self.rows.get(Key["event_id"])
        return {"Item": copy.deepcopy(row)} if row is not None else {}

    def put_item(self, Item, **kw):
        self.calls.append("put_item")
        self.rows[Item["event_id"]] = copy.deepcopy(Item)
        return {}

    def __getattr__(self, name):
        def call(*a, **kw):
            self.calls.append(name)
            return {}
        return call


def _composite_only_old() -> dict:
    """All VSS, except tailgating's speed floor (conditions[1]) back at 30 mph: top-level threshold_value is VSS."""
    rows = _vss_table()
    rows["safety.tailgating"]["composite_condition"]["conditions"][1]["value"] = Decimal("30")
    assert align._same(rows["safety.tailgating"]["threshold_value"], Decimal("2000"))
    return rows


# ── the shared guard ──────────────────────────────────────────────────────────────────────────────────────────────

def test_guard_lists_every_old_rule_and_nothing_else():
    old = align.old_unit_rules_in(_old_table().values())
    assert {eid for eid, *_ in old} == set(RULES)
    assert align.old_unit_rules_in(_vss_table().values()) == []
    assert align.old_unit_rules_in([]) == []


def test_guard_ignores_other_and_missing():
    rows = _vss_table()
    rows["maintenance.coolant_critical_overheat"]["threshold_value"] = Decimal("126")  # OTHER
    del rows["maintenance.thermal_runaway"]
    rows["safety.tailgating"]["composite_condition"]["conditions"].pop()  # missing condition
    assert align.old_unit_rules_in(rows.values()) == []


def test_guard_sees_a_composite_condition():
    old = align.old_unit_rules_in(_composite_only_old().values())
    assert [(e, f) for e, f, *_ in old] == [("safety.tailgating", "conditions[1].value")]


def test_client_guard_scans_only():
    ddb = FakeDdb(_old_table())
    assert align.old_unit_rules(ddb, TABLE)
    assert {name for name, _ in ddb.calls} == {"scan"}


def test_table_guard_follows_pages():
    rows = _vss_table()
    last = list(rows)[-1]
    rows = {k: v for k, v in rows.items() if k != "maintenance.coolant_critical_overheat"}
    rows["maintenance.coolant_critical_overheat"] = _revert_rule(_vss_table()["maintenance.coolant_critical_overheat"])
    assert last != "maintenance.coolant_critical_overheat"
    t = FakeTable(rows, page=5)
    assert [e for e, *_ in align.old_unit_rules_on_table(t)] == ["maintenance.coolant_critical_overheat"]
    assert t.calls.count("scan") > 1


# ── seed_event_catalog.seed() ─────────────────────────────────────────────────────────────────────────────────────

# Main's create-only seed (seed follow-ons, prompt 160) put only missing rows; the guard runs on --apply before any
# read or write, as seed_vsa_demo_events.seed's (rc 1, nothing written). The dry run writes nothing and is not guarded.

def _seed(rows, dry_run=False):
    t = FakeTable(rows)

    class Resource:
        def Table(self, _name):  # noqa: N802
            return t

    return t, sec.seed("staging", "us-west-2", dry_run=dry_run, _resource=Resource())


@pytest.mark.parametrize("eid", RULES)
def test_seed_refuses_with_one_old_rule_and_writes_nothing(eid, capsys):
    rows = _vss_table()
    rows[eid] = _revert_rule(rows[eid])
    before = copy.deepcopy(rows)
    t, rc = _seed(rows)
    assert rc == 1
    assert t.calls == ["scan"] and t.rows == before
    err = capsys.readouterr().err
    assert REFUSAL in err and f"\n{eid} " in err


def test_seed_refuses_on_composite_condition_only(capsys):
    t, rc = _seed(_composite_only_old())
    assert rc == 1 and t.calls == ["scan"]
    assert "safety.tailgating conditions[1].value 30" in capsys.readouterr().err


def test_seed_refuses_on_all_old_table():
    t, rc = _seed(_old_table())
    assert rc == 1 and t.calls == ["scan"]


@pytest.mark.parametrize("exc", [
    ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Scan"),
    EndpointConnectionError(endpoint_url="https://dynamodb.us-west-2.amazonaws.com"),
])
def test_seed_scan_failure_is_rc3_and_writes_nothing(exc, capsys):
    """review p204 c1 S1: a failed units scan is a read failure (rc 3), not a refusal (rc 1)."""
    rows = _vss_table()
    t = FakeTable(rows)

    def boom(**kw):
        t.calls.append("scan")
        raise exc
    t.scan = boom

    class Resource:
        def Table(self, _name):  # noqa: N802
            return t

    rc = sec.seed("staging", "us-west-2", dry_run=False, _resource=Resource())
    assert rc == 3 and t.calls == ["scan"] and t.rows == rows
    assert "old-units scan" in capsys.readouterr().err


def test_seed_dry_run_is_not_guarded():
    t, rc = _seed(_old_table(), dry_run=True)
    assert rc == 0 and "scan" not in t.calls and "put_item" not in t.calls


def test_seed_creates_missing_rows_on_empty_table():
    t, rc = _seed({})
    assert rc == 0 and t.calls[0] == "scan"
    assert t.calls.count("put_item") == len(sec.EVENTS) + len(sec.OEM1_EVENTS)
    assert t.rows["maintenance.coolant_critical_overheat"]["threshold_value"] == Decimal("125")


def test_seed_on_vss_table_creates_only_the_missing_rows():
    rows = _vss_table()
    t, rc = _seed(rows)
    assert rc == 0 and t.calls[0] == "scan"
    assert t.calls.count("put_item") == len({e["event_id"] for e in sec.EVENTS + sec.OEM1_EVENTS} - set(rows))


def test_seed_proceeds_over_other_values_and_keeps_them():
    """An OTHER value (neither old nor VSS) is not refused; create-only keeps the live value."""
    rows = _vss_table()
    rows["maintenance.coolant_critical_overheat"]["threshold_value"] = Decimal("126")
    t, rc = _seed(rows)
    assert rc == 0
    assert t.rows["maintenance.coolant_critical_overheat"]["threshold_value"] == Decimal("126")


# ── seed_vsa_demo_events --apply ──────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def moto_table(monkeypatch):
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-west-2")
        ddb.create_table(
            TableName="cms-test-event-catalog",
            KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield ddb.Table("cms-test-event-catalog")


def _fill(table, rows):
    for r in rows.values():
        table.put_item(Item=r)


@pytest.mark.parametrize("eid", RULES)
def test_vsa_apply_refuses_with_one_old_rule_and_writes_nothing(eid, capsys):
    rows = _vss_table()
    rows[eid] = _revert_rule(rows[eid])
    t = FakeTable(rows)
    rc = vsa.seed(stage="test", region="us-west-2", dry_run=False, _table=t)
    assert rc == 1
    assert t.calls == ["scan"]
    err = capsys.readouterr().err
    assert REFUSAL in err and f"\n{eid} " in err


def test_vsa_apply_refuses_on_composite_condition_only():
    t = FakeTable(_composite_only_old())
    assert vsa.seed(stage="test", region="us-west-2", dry_run=False, _table=t) == 1
    assert t.calls == ["scan"]


def test_vsa_dry_run_is_not_guarded(moto_table):
    _fill(moto_table, _old_table())
    assert vsa.seed(stage="test", region="us-west-2", dry_run=True, _table=moto_table) == 0
    assert moto_table.get_item(Key={"event_id": FLAT})["Item"]["threshold_value"] == Decimal("15")


def test_vsa_apply_writes_on_all_vss_table(moto_table):
    rows = _vss_table()
    del rows[FLAT]
    _fill(moto_table, rows)
    assert vsa.seed(stage="test", region="us-west-2", dry_run=False, _table=moto_table) == 0
    assert moto_table.get_item(Key={"event_id": FLAT})["Item"]["threshold_value"] == Decimal("103.42")


def test_vsa_apply_writes_on_empty_table(moto_table):
    assert vsa.seed(stage="test", region="us-west-2", dry_run=False, _table=moto_table) == 0
    assert moto_table.scan()["Count"] == len(vsa.EVENTS)


# ── aligner --apply converts every rule, flat_tire included (W2) ──────────────────────────────────────────────────

class ApplyingDdb(FakeDdb):
    """FakeDdb whose put_item replaces the row (wire form)."""

    def put_item(self, TableName, Item, **kw):  # noqa: N803
        self.calls.append(("put_item", {"TableName": TableName}))
        eid = Item["event_id"]["S"]
        self.items = [i for i in self.items if i["event_id"]["S"] != eid] + [Item]
        return {}


def test_flat_tire_is_aligned():
    spec = align.DESIRED[FLAT]
    assert spec["set"] == {"threshold_operator": "<", "threshold_value": Decimal("103.42")}
    assert spec["old_threshold"] == Decimal("15")
    assert not hasattr(align, "UNITS_NOT_ALIGNED")


def test_aligner_apply_on_all_old_table_leaves_check_units_vss_passing(monkeypatch, tmp_path, capsys):
    ddb = ApplyingDdb(_old_table())
    assert align.check_units(ddb, TABLE, "old") == 0

    class Session:
        def __init__(self, **_kw):
            pass

        def client(self, _name):
            return ddb

    monkeypatch.setattr(align.boto3, "Session", Session)
    rc = align.run(table=TABLE, region="us-west-2", profile=None, category="all", dry_run=False,
                   backup_dir=tmp_path)
    assert rc == 0
    capsys.readouterr()
    rc = align.check_units(ddb, TABLE, "vss")
    out = capsys.readouterr().out
    assert rc == 0, out
    flat = next(_deser.deserialize({"M": i}) for i in ddb.items if i["event_id"]["S"] == FLAT)
    assert flat["threshold_value"] == Decimal("103.42") and flat["threshold_operator"] == "<"
    assert align.old_unit_rules_in(_deser.deserialize({"M": i}) for i in ddb.items) == []
