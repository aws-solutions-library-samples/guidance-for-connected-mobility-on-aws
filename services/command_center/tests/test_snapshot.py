"""§ D3 snapshot: write order, manifest checks, generation isolation, chunked batch reads."""
from __future__ import annotations

import datetime

import pytest

import contract
import snapshot
from fakes import FakeDynamoResource, FakeTable

NOW = datetime.datetime(2026, 12, 12, 1, 0, 0, tzinfo=datetime.timezone.utc)
TABLE = "cms-test-dashboard-metrics-cache"
SRC = {"kind": "ddb", "ref": "cms-test-vehicles", "owner": "CMS"}


def conn(silent=1, active=10, share=0.5):
    return contract.figures_ok("connectivity", source=SRC, computed_at=contract.iso(NOW),
                               counts={"total": active, "connected": 3, "never": 0,
                                       "silent_24h": silent, "active": active, "share": share})


def setup(unprocessed_once=False):
    table = FakeTable(TABLE, allow_scan=False)
    ddb = FakeDynamoResource({TABLE: table}, unprocessed_once=unprocessed_once)
    return table, ddb


def publish(table, scopes=("all", "f1"), gen="G1", now=NOW):
    snapshot.publish(table, gen, {s: {"connectivity": conn()} for s in scopes}, now)


# ── publish ──────────────────────────────────────────────────────────────────

def test_items_written_before_manifest():
    table, _ = setup()
    publish(table)
    assert table.put_order == ["command_center#G1#all", "command_center#G1#f1", "command_center_manifest"]


def test_scope_item_shape_and_manifest_shape():
    table, _ = setup()
    publish(table)
    item = table.items["command_center#G1#f1"]
    assert item["generationId"] == "G1" and item["scope"] == "f1"
    assert item["snapshotAt"] == "2026-12-12T01:00:00Z"
    assert item["ttl"] == int(NOW.timestamp()) + 6 * 3600
    assert set(item["tiles"]) == {"connectivity"}
    man = table.items["command_center_manifest"]
    assert man["generationId"] == "G1" and man["scopes"] == ["all", "f1"]
    assert man["snapshotAt"] == "2026-12-12T01:00:00Z"
    assert man["refreshedAt"] == int(NOW.timestamp())


def test_floats_converted():
    table, _ = setup()
    publish(table)  # FakeTable rejects floats; share=0.5 must arrive as Decimal
    assert table.items["command_center#G1#all"]["tiles"]["connectivity"]["counts"]["share"] == contract.to_ddb(0.5)


def test_put_error_propagates_and_no_manifest():
    table, _ = setup()
    table.fail = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        publish(table)
    assert "command_center_manifest" not in table.items


def test_no_delete_item_in_module():
    import inspect
    assert "delete_item" not in inspect.getsource(snapshot)


# ── read_manifest ────────────────────────────────────────────────────────────

def test_manifest_missing_is_none():
    table, _ = setup()
    assert snapshot.read_manifest(table, NOW) is None


def test_manifest_fresh_read():
    table, _ = setup()
    publish(table)
    assert snapshot.read_manifest(table, NOW + datetime.timedelta(minutes=29))["generationId"] == "G1"


def test_manifest_stale_is_none():
    table, _ = setup()
    publish(table)
    assert snapshot.read_manifest(table, NOW + datetime.timedelta(minutes=31)) is None


def test_manifest_future_is_none():
    table, _ = setup()
    publish(table, now=NOW + datetime.timedelta(minutes=6))
    assert snapshot.read_manifest(table, NOW) is None


@pytest.mark.parametrize("patch", [{"generationId": ""}, {"generationId": 3}, {"snapshotAt": "nope"},
                                   {"snapshotAt": None}, {"scopes": "all"}, {"scopes": ["all", 1]}])
def test_manifest_malformed_is_none(patch):
    table, _ = setup()
    publish(table)
    table.items["command_center_manifest"].update(patch)
    assert snapshot.read_manifest(table, NOW) is None


# ── read_scopes ──────────────────────────────────────────────────────────────

def test_read_scopes_returns_items():
    table, ddb = setup()
    publish(table)
    man = snapshot.read_manifest(table, NOW)
    got = snapshot.read_scopes(ddb, TABLE, man, ["f1"])
    assert got["f1"]["tiles"]["connectivity"]["counts"]["share"] == 0.5
    assert isinstance(got["f1"]["tiles"]["connectivity"]["counts"]["silent_24h"], int)


def test_reader_never_mixes_generations():
    table, ddb = setup()
    publish(table, gen="G1")
    publish(table, gen="G2")
    # An item under G2's key that carries another generation's id is rejected.
    table.items["command_center#G2#f1"]["generationId"] = "G1"
    man = snapshot.read_manifest(table, NOW)
    got = snapshot.read_scopes(ddb, TABLE, man, ["all", "f1"])
    assert got["all"]["generationId"] == "G2"
    assert got["f1"] is None


def test_scope_not_in_manifest_is_none_and_not_requested():
    table, ddb = setup()
    publish(table)
    man = snapshot.read_manifest(table, NOW)
    got = snapshot.read_scopes(ddb, TABLE, man, ["f9"])
    assert got == {"f9": None}
    assert ddb.batch_calls == []


def test_missing_item_is_none_never_zero():
    table, ddb = setup()
    publish(table)
    del table.items["command_center#G1#f1"]
    man = snapshot.read_manifest(table, NOW)
    assert snapshot.read_scopes(ddb, TABLE, man, ["f1"]) == {"f1": None}


def _many(n):
    return ["all", *[f"f{i:03d}" for i in range(n)]]


def test_150_scopes_two_batch_calls_of_at_most_100():
    table, ddb = setup()
    scopes = _many(149)
    publish(table, scopes=scopes)
    man = snapshot.read_manifest(table, NOW)
    got = snapshot.read_scopes(ddb, TABLE, man, scopes)
    assert len(ddb.batch_calls) == 2
    assert all(len(c[TABLE]["Keys"]) <= 100 for c in ddb.batch_calls)
    assert all(got[s] is not None for s in scopes)


def test_unprocessed_keys_retried():
    table, ddb = setup(unprocessed_once=True)
    scopes = _many(149)
    publish(table, scopes=scopes)
    man = snapshot.read_manifest(table, NOW)
    got = snapshot.read_scopes(ddb, TABLE, man, scopes)
    assert all(got[s] is not None for s in scopes)
    assert len(ddb.batch_calls) == 3


def test_unprocessed_forever_gives_none_after_five_rounds():
    table, ddb = setup()
    publish(table, scopes=["all", "f1"])

    class Stuck(FakeDynamoResource):
        def batch_get_item(self, *, RequestItems, **kw):
            self.batch_calls.append(RequestItems)
            return {"Responses": {TABLE: []}, "UnprocessedKeys": RequestItems}

    stuck = Stuck({TABLE: table})
    man = snapshot.read_manifest(table, NOW)
    assert snapshot.read_scopes(stuck, TABLE, man, ["all", "f1"]) == {"all": None, "f1": None}
    assert len(stuck.batch_calls) == 5


# ── read_previous ────────────────────────────────────────────────────────────

def test_read_previous():
    table, ddb = setup()
    assert snapshot.read_previous(ddb, TABLE, table, NOW) == {}
    publish(table)
    prev = snapshot.read_previous(ddb, TABLE, table, NOW)
    assert set(prev) == {"all", "f1"}
    assert prev["f1"]["connectivity"]["status"] == "ok"
