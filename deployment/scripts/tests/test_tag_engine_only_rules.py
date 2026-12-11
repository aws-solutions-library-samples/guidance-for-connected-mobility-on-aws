"""tag_engine_only_rules.py (CMS issue 2026-11-11-flink-engine-rules-on-electric-cars, prompt 426).

Offline: a keyword-only fake DynamoDB client (a positional call fails, as it does on boto3) that
applies the update's condition the way DynamoDB would.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import seed_event_catalog as seed_events  # noqa: E402
import seed_signal_catalog as seed_signals  # noqa: E402
import seed_vsa_demo_events as seed_vsa  # noqa: E402
import tag_engine_only_rules as tagger  # noqa: E402

TABLE = "cms-test-event-catalog"


class FakeDdb:
    def __init__(self, rows):
        self.rows = {k: dict(v) for k, v in rows.items()}
        self.calls = []
        self.backup_polls = 0

    def get_item(self, *, TableName, Key, ConsistentRead):
        assert TableName == TABLE and ConsistentRead is True
        self.calls.append(("get", Key["event_id"]["S"]))
        item = self.rows.get(Key["event_id"]["S"])
        return {"Item": dict(item)} if item is not None else {}

    def create_backup(self, *, TableName, BackupName):
        assert TableName == TABLE
        self.calls.append(("backup", BackupName))
        return {"BackupDetails": {"BackupArn": f"arn:aws:dynamodb:r:1:table/{TABLE}/backup/0001", "BackupName": BackupName}}

    def describe_backup(self, *, BackupArn):
        self.backup_polls += 1
        status = "AVAILABLE" if self.backup_polls >= 2 else "CREATING"
        return {"BackupDescription": {"BackupDetails": {"BackupStatus": status}}}

    def update_item(self, *, TableName, Key, UpdateExpression, ConditionExpression, ExpressionAttributeValues):
        assert TableName == TABLE
        eid = Key["event_id"]["S"]
        self.calls.append(("update", eid))
        assert UpdateExpression == "SET requires_engine = :t"
        assert ConditionExpression == "attribute_exists(event_id) AND category = :m"
        item = self.rows.get(eid)
        if item is None or item.get("category") != ExpressionAttributeValues[":m"]:
            raise RuntimeError("ConditionalCheckFailedException")
        item["requires_engine"] = ExpressionAttributeValues[":t"]


def live_like_rows(**overrides):
    rows = {eid: {"event_id": {"S": eid}, "category": {"S": "maintenance"}, "description": {"S": eid}}
            for eid in tagger.ENGINE_ONLY_EVENT_IDS}
    rows["maintenance.thermal_runaway"] = {"event_id": {"S": "maintenance.thermal_runaway"},
                                           "category": {"S": "maintenance"}}
    rows.update(overrides)
    return rows


def run(ddb, apply, tmp_path):
    lines = []
    rc = tagger.run(ddb, "test", apply, str(tmp_path), "20261111T000000Z", sleep=lambda s: None, log=lines.append)
    return rc, lines


def test_dry_run_reads_and_writes_nothing(tmp_path):
    ddb = FakeDdb(live_like_rows())
    rc, lines = run(ddb, False, tmp_path)
    assert rc == 0
    assert {c[0] for c in ddb.calls} == {"get"}
    assert lines[-1] == f"DRY RUN: 13 of 13 rows would be tagged in {TABLE}"
    assert not any("requires_engine" in r for r in ddb.rows.values())


def test_apply_backs_up_first_then_tags_exactly_the_list(tmp_path):
    ddb = FakeDdb(live_like_rows())
    rc, lines = run(ddb, True, tmp_path)
    assert rc == 0, lines
    kinds = [c[0] for c in ddb.calls]
    first_update = kinds.index("update")
    assert "backup" in kinds[:first_update], "the backup is taken before the first write"
    assert ddb.backup_polls >= 2, "waits until the backup is AVAILABLE"
    tagged = {eid for eid, r in ddb.rows.items() if r.get("requires_engine") == {"BOOL": True}}
    assert tagged == set(tagger.ENGINE_ONLY_EVENT_IDS)
    assert "requires_engine" not in ddb.rows["maintenance.thermal_runaway"]
    assert (tmp_path / "before-20261111T000000Z.json").exists()
    assert (tmp_path / "after-20261111T000000Z.json").exists()


def test_already_tagged_rows_are_not_rewritten_and_no_backup_when_nothing_to_do(tmp_path):
    rows = live_like_rows()
    for r in rows.values():
        r["requires_engine"] = {"BOOL": True}
    ddb = FakeDdb(rows)
    rc, _ = run(ddb, True, tmp_path)
    assert rc == 0
    assert not [c for c in ddb.calls if c[0] in ("update", "backup")]


@pytest.mark.parametrize("override", [
    {"maintenance.turbo_underboost": None},
    {"maintenance.low_fuel": {"event_id": {"S": "maintenance.low_fuel"}, "category": {"S": "safety"}}},
])
def test_refuses_and_writes_nothing_when_a_row_is_missing_or_not_maintenance(tmp_path, override):
    rows = live_like_rows()
    for k, v in override.items():
        if v is None:
            rows.pop(k)
        else:
            rows[k] = v
    ddb = FakeDdb(rows)
    rc, lines = run(ddb, True, tmp_path)
    assert rc == 2
    assert any(line.startswith("REFUSE ") for line in lines)
    assert not [c for c in ddb.calls if c[0] in ("update", "backup")]


def test_a_read_back_without_the_tag_fails(tmp_path, monkeypatch):
    ddb = FakeDdb(live_like_rows())
    monkeypatch.setattr(tagger, "tag", lambda d, t, eid: None if eid == "maintenance.low_fuel" else tagger_tag(d, t, eid))
    rc, lines = run(ddb, True, tmp_path)
    assert rc == 3
    assert "READ-BACK FAILED maintenance.low_fuel" in lines


tagger_tag = tagger.tag


def test_a_failed_write_is_logged_the_rest_are_tagged_and_the_exit_is_3(tmp_path):
    ddb = FakeDdb(live_like_rows())
    real = ddb.update_item

    def flaky(**kw):
        if kw["Key"]["event_id"]["S"] == "maintenance.def_level_low":
            raise RuntimeError("ProvisionedThroughputExceededException")
        return real(**kw)

    ddb.update_item = flaky
    rc, lines = run(ddb, True, tmp_path)
    assert rc == 3
    assert any(line.startswith("WRITE FAILED maintenance.def_level_low") for line in lines)
    tagged = {eid for eid, r in ddb.rows.items() if r.get("requires_engine") == {"BOOL": True}}
    assert tagged == set(tagger.ENGINE_ONLY_EVENT_IDS) - {"maintenance.def_level_low"}
    assert (tmp_path / "after-20261111T000000Z.json").exists()


def test_no_write_without_an_available_backup(tmp_path):
    ddb = FakeDdb(live_like_rows())
    ddb.describe_backup = lambda **kw: {"BackupDescription": {"BackupDetails": {"BackupStatus": "CREATING"}}}
    with pytest.raises(RuntimeError, match="still CREATING"):
        run(ddb, True, tmp_path)
    assert not [c for c in ddb.calls if c[0] == "update"]


def _seed_rows():
    """Every module-level list-of-dict collection in the seeder (EVENTS, OEM1_EVENTS, ...)."""
    rows = []
    for val in vars(seed_events).values():
        if isinstance(val, list) and val and isinstance(val[0], dict) and "event_id" in val[0]:
            rows.extend(val)
    return rows


def test_the_vsa_and_signal_seeders_tag_the_engine_only_rules_they_write():
    """Review c1 W1: a seeder that puts a whole row without the tag turns the scope off. The
    whole-row writers are these two and seed_event_catalog (tested above); review c2 swept the
    tree for others."""
    engine = set(tagger.ENGINE_ONLY_EVENT_IDS)
    vsa_hits = [e for e in seed_vsa.EVENTS if e["event_id"] in engine]
    assert len(vsa_hits) == 5, "seed_vsa_demo_events writes 5 of the rules"
    assert all(e.get("requires_engine") is True for e in vsa_hits)
    assert not any(e.get("requires_engine") for e in seed_vsa.EVENTS if e["event_id"] not in engine)

    sig_ids = {t[0] for t in seed_signals.EVENTS}
    assert seed_signals.ENGINE_ONLY_EVENT_IDS == sig_ids & engine
    assert len(seed_signals.ENGINE_ONLY_EVENT_IDS) == 5


def test_seed_signal_catalog_writes_the_tag():
    """The rows seed_signal_catalog.py creates on a fresh table carry the tag (it never changes an
    existing event row: tests/test_seed_signal_catalog_live_safe.py)."""
    by_id = {i["event_id"]: i for i in seed_signals.event_items()}
    for eid in seed_signals.ENGINE_ONLY_EVENT_IDS:
        assert by_id[eid]["requires_engine"] is True
    assert "requires_engine" not in by_id["maintenance.low_battery"]


def test_the_seed_tags_exactly_the_same_rules():
    rows = _seed_rows()
    assert len(rows) > 40, "seed collections discovered"
    seeded = {e["event_id"] for e in rows if e.get("requires_engine") is True}
    assert seeded == set(tagger.ENGINE_ONLY_EVENT_IDS)
    cats = {e["event_id"]: e.get("category") for e in rows}
    assert all(cats[eid] == "maintenance" for eid in tagger.ENGINE_ONLY_EVENT_IDS)
    assert not any("requires_engine" in e and e["requires_engine"] is not True for e in rows)


def test_rules_that_must_keep_firing_on_electric_cars_are_not_tagged():
    """Coolant overheat and thermal runaway apply to an EV's coolant loop; the EV battery and the
    12 V battery rules are not engine rules."""
    for eid in ("maintenance.coolant_critical_overheat", "maintenance.thermal_runaway",
                "maintenance.ev_battery_thermal_event", "maintenance.system_voltage_low_minor",
                "maintenance.brake_system_fault", "maintenance.check_engine_light"):
        assert eid not in tagger.ENGINE_ONLY_EVENT_IDS
