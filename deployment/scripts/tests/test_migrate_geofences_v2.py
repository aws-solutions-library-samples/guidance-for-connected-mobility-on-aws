# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""migrate_geofences_v2.py: one-step schema 2 migration of existing fences (spec 2026-12-12-geofencing D10).

Task T2.3 (red), T3.6 (green). Run from ``deployment/``::

    ~/connected-mobility-guidance-on-aws/deployment/.venv/bin/python -m pytest \
        scripts/tests/test_migrate_geofences_v2.py -q

moto, not MagicMock: the table is the real geofences schema (PK geofenceId, GSI vehicleId-index), the
migration's ConditionExpression is evaluated by moto, and ``PAGE_LIMIT = 1`` forces a real multi-page
Scan. The race test changes a row between the script's Scan and its write, so only a real
``attribute_not_exists(schemaVersion)`` condition passes it.

Interface pinned for T3.6 (mirrors ``remove_geofence_ttl.py``):
  - ``PAGE_LIMIT`` module constant (None = DynamoDB default page).
  - ``migrate(client, table, apply, out=print) -> (changed, failed)`` with a low-level DynamoDB client;
    one line per row naming its geofenceId, last line ``"<verb>: N row(s); failed: M"``
    (verb ``changed`` with --apply, ``would change`` without).
  - ``run(argv, session=None) -> int``: ``--stage --region [--apply --account-id] [--report PATH]``;
    dry run by default; ``--apply`` refuses (exit 2) when the STS account differs; ``--report`` writes a
    JSON list with one object per row changed (at least ``geofenceId``, ``scope``, ``active``).

Mutations to run in T3.6 (mutation-record-g3-5.md):
  - drop the ConditionExpression              -> test_row_migrated_between_scan_and_write_is_skipped fails
  - stop following LastEvaluatedKey           -> test_every_page_is_migrated fails
  - keep `ttl`                                -> test_apply_migrates_every_old_row fails
  - skip inactive rows                        -> test_inactive_rows_are_migrated_and_stay_inactive fails
  - dry run writes                            -> test_dry_run_writes_nothing fails
"""
from __future__ import annotations

import json
import os
import sys

import boto3
import pytest
from moto import mock_aws

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(_HERE, "..")))
import readonly_guard  # noqa: E402

REGION = "us-west-2"
STAGE = "staging"
TABLE = f"cms-{STAGE}-storage-geofences"
MOTO_ACCOUNT = "123456789012"

OLD_ROWS = [
    # the two staging rows (spec F9; ttl already removed by T1.5 on staging, kept here to prove REMOVE ttl)
    {"geofenceId": "d4a4202b-1e6", "vehicleId": "MRDN0000001000031", "name": "verify-detail-2",
     "centerLat": "47.61", "centerLng": "-122.33", "radiusKm": "1", "type": "CIRCLE", "action": "ALERT",
     "active": True, "createdAt": "2026-09-26T18:23:57+00:00", "ttl": 1798223037},
    {"geofenceId": "355c9427-590", "vehicleId": "MRDN0000001000031", "name": "verify-2026-09-26",
     "centerLat": "47.62", "centerLng": "-122.34", "radiusKm": "1", "type": "CIRCLE", "action": "ALERT",
     "active": True, "createdAt": "2026-09-26T18:20:00+00:00"},
    {"geofenceId": "old-all-0001", "vehicleId": "ALL", "name": "everywhere",
     "centerLat": "0", "centerLng": "0", "radiusKm": "50", "type": "CIRCLE", "action": "ALERT",
     "active": True, "createdAt": "2026-08-01T00:00:00+00:00", "ttl": 1790000000},
    {"geofenceId": "old-off-0001", "vehicleId": "MRDN0000001000040", "name": "deleted fence",
     "centerLat": "1", "centerLng": "2", "radiusKm": "3", "type": "CIRCLE", "action": "ALERT",
     "active": False, "createdAt": "2026-07-01T00:00:00+00:00", "ttl": 1780000000},
]
# already schema 2: left exactly as it is
V2_ROW = {"geofenceId": "gf-0123456789ab", "schemaVersion": 2, "scope": "fleet", "fleetId": "fleet-a",
          "name": "Depot", "shape": "polygon",
          "polygon": [["47.6", "-122.34"], ["47.6", "-122.33"], ["47.61", "-122.33"]],
          "rules": [{"type": "dwell", "minutes": 30}], "active": True, "version": 5,
          "createdAt": "2026-12-12T00:00:00Z", "createdBy": "sub-1", "updatedAt": "2026-12-12T01:00:00Z"}

MIGRATED_FIELDS = ("schemaVersion", "scope", "shape", "rules", "version")


@pytest.fixture(autouse=True)
def _creds(monkeypatch):
    for k in list(os.environ):
        if k.startswith("AWS_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    yield
    readonly_guard._uninstall_process_guard_for_tests()


def _load(monkeypatch):
    """Imported inside each test so the file collects, and fails per test, while the script does not
    exist yet (red phase). Sets PAGE_LIMIT = 1 to force a multi-page Scan."""
    import importlib
    m = importlib.import_module("migrate_geofences_v2")
    monkeypatch.setattr(m, "PAGE_LIMIT", 1)
    return m


@pytest.fixture
def ddb():
    with mock_aws():
        c = boto3.client("dynamodb", region_name=REGION)
        c.create_table(
            TableName=TABLE, BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "geofenceId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "geofenceId", "AttributeType": "S"},
                                  {"AttributeName": "vehicleId", "AttributeType": "S"}],
            GlobalSecondaryIndexes=[{"IndexName": "vehicleId-index",
                                     "KeySchema": [{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                                     "Projection": {"ProjectionType": "ALL"}}])
        t = boto3.resource("dynamodb", region_name=REGION).Table(TABLE)
        for row in OLD_ROWS + [V2_ROW]:
            t.put_item(Item=row)
        yield c


def _rows() -> dict:
    t = boto3.resource("dynamodb", region_name=REGION).Table(TABLE)
    items, kw = [], {}
    while True:
        resp = t.scan(**kw)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return {i["geofenceId"]: i for i in items}
        kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _key_id(params) -> str | None:
    """geofenceId from UpdateItem/PutItem params, low-level ({"S": ...}) or resource form."""
    key = params.get("Key") or params.get("Item") or {}
    gid = key.get("geofenceId")
    return gid.get("S") if isinstance(gid, dict) else gid


def _old_ids() -> list[str]:
    return [r["geofenceId"] for r in OLD_ROWS]


# ── dry run ───────────────────────────────────────────────────────────────────

def test_dry_run_writes_nothing_and_lists_every_old_row(ddb, monkeypatch):
    mod = _load(monkeypatch)
    before = _rows()
    lines: list[str] = []
    changed, failed = mod.migrate(ddb, TABLE, apply=False, out=lines.append)
    assert (changed, failed) == (4, 0)
    assert _rows() == before
    for gid in _old_ids():
        assert any(gid in ln for ln in lines[:-1]), (gid, lines)
    assert not any(V2_ROW["geofenceId"] in ln for ln in lines)
    assert lines[-1] == "would change: 4 row(s); failed: 0"


def test_run_without_apply_is_a_dry_run(ddb, monkeypatch):
    mod = _load(monkeypatch)
    before = _rows()
    rc = mod.run(["--stage", STAGE, "--region", REGION], session=boto3.Session(region_name=REGION))
    assert rc == 0
    assert _rows() == before


# ── apply ─────────────────────────────────────────────────────────────────────

def test_apply_migrates_every_old_row(ddb, monkeypatch):
    mod = _load(monkeypatch)
    lines: list[str] = []
    assert mod.migrate(ddb, TABLE, apply=True, out=lines.append) == (4, 0)
    assert lines[-1] == "changed: 4 row(s); failed: 0"
    rows = _rows()
    for old in OLD_ROWS:
        row = rows[old["geofenceId"]]
        assert row["schemaVersion"] == 2
        assert row["scope"] == ("all" if old["vehicleId"] == "ALL" else "vehicle")
        assert row["vehicleId"] == old["vehicleId"], "vehicleId kept (GSI and KnownPlaceLookup)"
        assert row["shape"] == "circle"
        assert row["rules"] == [{"type": "exit"}], "today's behaviour: an event when the car leaves the circle"
        assert row["version"] == 1
        assert "ttl" not in row, "a migrated fence no longer expires (F5)"
        for k, v in old.items():  # every other attribute kept
            if k != "ttl":
                assert str(row[k]) == str(v), (old["geofenceId"], k, row[k], v)


def test_inactive_rows_are_migrated_and_stay_inactive(ddb, monkeypatch):
    mod = _load(monkeypatch)
    mod.migrate(ddb, TABLE, apply=True, out=lambda _l: None)
    row = _rows()["old-off-0001"]
    assert row["schemaVersion"] == 2 and row["active"] is False


def test_schema_2_rows_are_left_alone(ddb, monkeypatch):
    mod = _load(monkeypatch)
    before = _rows()[V2_ROW["geofenceId"]]
    mod.migrate(ddb, TABLE, apply=True, out=lambda _l: None)
    assert _rows()[V2_ROW["geofenceId"]] == before


def test_second_apply_changes_nothing(ddb, monkeypatch):
    mod = _load(monkeypatch)
    mod.migrate(ddb, TABLE, apply=True, out=lambda _l: None)
    after_first = _rows()
    lines: list[str] = []
    assert mod.migrate(ddb, TABLE, apply=True, out=lines.append) == (0, 0)
    assert lines == ["changed: 0 row(s); failed: 0"]
    assert _rows() == after_first


def test_every_page_is_migrated(ddb, monkeypatch):
    mod = _load(monkeypatch)
    # PAGE_LIMIT = 1 and 5 rows: a reader that stops after the first page migrates at most one row
    assert mod.migrate(ddb, TABLE, apply=True, out=lambda _l: None) == (4, 0)
    assert all(_rows()[g].get("schemaVersion") == 2 for g in _old_ids())


def test_row_migrated_between_scan_and_write_is_skipped(ddb, monkeypatch):
    mod = _load(monkeypatch)
    """Another writer migrates a row (or T3.5's API rewrites it) after the Scan: the script must not
    overwrite it. Only a real attribute_not_exists(schemaVersion) condition passes this."""
    other = boto3.resource("dynamodb", region_name=REGION).Table(TABLE)
    done = []

    def _race(params, **_):
        if not done and _key_id(params) == "d4a4202b-1e6":
            done.append(True)
            other.update_item(Key={"geofenceId": "d4a4202b-1e6"},
                              UpdateExpression="SET schemaVersion = :two, #sc = :s, version = :v, #n = :n",
                              ExpressionAttributeNames={"#n": "name", "#sc": "scope"},
                              ExpressionAttributeValues={":two": 2, ":s": "vehicle", ":v": 9, ":n": "edited"})

    ddb.meta.events.register("before-parameter-build.dynamodb.UpdateItem", _race)
    ddb.meta.events.register("before-parameter-build.dynamodb.PutItem", _race)
    lines: list[str] = []
    changed, failed = mod.migrate(ddb, TABLE, apply=True, out=lines.append)
    assert done, "the script never wrote d4a4202b-1e6"
    assert (changed, failed) == (3, 0)
    row = _rows()["d4a4202b-1e6"]
    assert row["version"] == 9 and row["name"] == "edited"
    assert any("d4a4202b-1e6" in ln and "skip" in ln.lower() for ln in lines), lines


def test_row_without_vehicle_id_is_never_widened_to_all(ddb, monkeypatch):
    mod = _load(monkeypatch)
    t = boto3.resource("dynamodb", region_name=REGION).Table(TABLE)
    t.put_item(Item={"geofenceId": "old-novid-001", "name": "no vehicle", "centerLat": "1", "centerLng": "1",
                     "radiusKm": "1", "active": True, "createdAt": "2026-06-01T00:00:00+00:00"})
    mod.migrate(ddb, TABLE, apply=True, out=lambda _l: None)
    row = _rows()["old-novid-001"]
    assert row.get("scope") != "all", "a row naming no car must not become a fence on every car"


def test_other_write_error_is_counted_as_failed(ddb, monkeypatch):
    mod = _load(monkeypatch)
    def _deny(params, **_):
        if _key_id(params) == "old-all-0001":
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "UpdateItem")

    ddb.meta.events.register("before-parameter-build.dynamodb.UpdateItem", _deny)
    ddb.meta.events.register("before-parameter-build.dynamodb.PutItem", _deny)
    lines: list[str] = []
    changed, failed = mod.migrate(ddb, TABLE, apply=True, out=lines.append)
    assert (changed, failed) == (3, 1)
    assert lines[-1] == "changed: 3 row(s); failed: 1"
    assert any("old-all-0001" in ln and "AccessDeniedException" in ln for ln in lines), lines


# ── run(): account check and report ───────────────────────────────────────────

def test_apply_needs_account_id(monkeypatch):
    mod = _load(monkeypatch)
    with pytest.raises(SystemExit):
        mod.run(["--stage", STAGE, "--region", REGION, "--apply"])


def test_apply_refuses_a_different_account(ddb, monkeypatch):
    mod = _load(monkeypatch)
    before = _rows()
    rc = mod.run(["--stage", STAGE, "--region", REGION, "--apply", "--account-id", "0" * 12],
                 session=boto3.Session(region_name=REGION))
    assert rc == 2
    assert _rows() == before


def test_apply_writes_a_report_of_every_row_changed(ddb, monkeypatch, tmp_path):
    mod = _load(monkeypatch)
    report = tmp_path / "migration-report.json"
    rc = mod.run(["--stage", STAGE, "--region", REGION, "--apply", "--account-id", MOTO_ACCOUNT,
                  "--report", str(report)], session=boto3.Session(region_name=REGION))
    assert rc == 0
    entries = json.loads(report.read_text(encoding="utf-8"))
    assert sorted(e["geofenceId"] for e in entries) == sorted(_old_ids())
    by_id = {e["geofenceId"]: e for e in entries}
    assert by_id["old-all-0001"]["scope"] == "all"
    assert by_id["old-off-0001"]["active"] is False
    assert all(_rows()[g]["schemaVersion"] == 2 for g in _old_ids())


# ── review g3 cycle 1 suggestion: rows the engine would refuse are listed in the dry run ──────────
# Mutation: return None from engine_refusal -> test_dry_run_lists_rows_the_engine_would_refuse fails.

REFUSED_ROWS = [
    {"geofenceId": "old-bad-name", "vehicleId": "MRDN0000001000050", "name": "<script>depot</script>",
     "centerLat": "1", "centerLng": "2", "radiusKm": "1", "active": True, "createdAt": "2026-07-02T00:00:00+00:00"},
    {"geofenceId": "old-url-name", "vehicleId": "MRDN0000001000051", "name": "see https://x.example",
     "centerLat": "1", "centerLng": "2", "radiusKm": "1", "active": True, "createdAt": "2026-07-02T00:00:00+00:00"},
    {"geofenceId": "old-big-radius", "vehicleId": "MRDN0000001000052", "name": "huge",
     "centerLat": "1", "centerLng": "2", "radiusKm": "250", "active": True, "createdAt": "2026-07-03T00:00:00+00:00"},
    {"geofenceId": "old-tiny-radius", "vehicleId": "MRDN0000001000053", "name": "tiny",
     "centerLat": "1", "centerLng": "2", "radiusKm": "0.01", "active": True, "createdAt": "2026-07-04T00:00:00+00:00"},
]


def test_dry_run_lists_rows_the_engine_would_refuse(ddb, monkeypatch):
    t = boto3.resource("dynamodb", region_name=REGION).Table(TABLE)
    for row in REFUSED_ROWS:
        t.put_item(Item=row)
    mod = _load(monkeypatch)
    before = _rows()
    lines: list[str] = []
    changed, failed = mod.migrate(ddb, TABLE, apply=False, out=lines.append)
    assert (changed, failed) == (8, 0)
    assert _rows() == before
    refused = [ln for ln in lines if ln.startswith("would be refused by the engine: ")]
    assert len(refused) == 4, lines
    by_id = {r["geofenceId"]: [ln for ln in refused if ln.endswith(r["geofenceId"])] for r in REFUSED_ROWS}
    assert all(len(v) == 1 for v in by_id.values()), by_id
    assert "<>{}" in by_id["old-bad-name"][0]
    assert "URL" in by_id["old-url-name"][0]
    assert "0.05 to 100" in by_id["old-big-radius"][0] and "0.05 to 100" in by_id["old-tiny-radius"][0]
    assert lines[-1] == "would change: 8 row(s); failed: 0"


def test_rows_the_engine_accepts_are_not_listed_as_refused(ddb, monkeypatch):
    mod = _load(monkeypatch)
    lines: list[str] = []
    mod.migrate(ddb, TABLE, apply=False, out=lines.append)
    assert not any("would be refused by the engine" in ln for ln in lines), lines
