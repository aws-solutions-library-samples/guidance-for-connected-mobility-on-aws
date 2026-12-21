"""§ D4 / § D6 route: GET /api/v1/command-center over the snapshot."""
from __future__ import annotations

import datetime
import json
import os
import re

import pytest

from conftest import CS_TOKEN

from conftest import THRESHOLDS_PATH

# api/refresh load the thresholds at import from the bundled copy, as the Lambda does
# (issue 2026-12-12-command-center-thresholds-env-over-4kb); no env override here.
assert os.path.isfile(THRESHOLDS_PATH)

import api  # noqa: E402
import contract  # noqa: E402
import snapshot  # noqa: E402
from fakes import FakeDynamoResource, FakeTable  # noqa: E402

NOW = datetime.datetime(2026, 12, 12, 1, 0, 0, tzinfo=datetime.timezone.utc)
TABLE = "cms-test-dashboard-metrics-cache"
F1, F2 = "flt-secret-one", "flt-secret-two"
DDB = {"kind": "ddb", "ref": "cms-test-table", "owner": "CMS"}
S3 = {"kind": "s3_cache", "ref": "fi/cache/key.json", "owner": "Fleet Intelligence"}
STAMP = contract.iso(NOW)


# ── figures builders (shared with test_refresh) ──────────────────────────────

def f_safety(opened=0, open_now=0):
    return contract.figures_ok("safety", source=DDB, computed_at=STAMP,
                               counts={"opened_24h": opened, "open_now": open_now,
                                       "notified_24h": opened, "not_notified_24h": 0})


def f_conn(silent=0, active=10):
    return contract.figures_ok("connectivity", source=DDB, computed_at=STAMP,
                               counts={"total": active, "connected": active - silent, "never": 0,
                                       "silent_24h": silent, "active": active})


def f_dc(behind=0, assigned=10):
    return contract.figures_ok("data_collection", source=DDB, computed_at=STAMP,
                               counts={"active_campaigns": 1, "assigned": assigned, "healthy": assigned - behind,
                                       "behind": behind})


def f_quality():
    return contract.figures_ok("quality", source=S3, computed_at=STAMP,
                               rows=[{"rise": 1.0, "affected": 1, "family": "P01"}])


def f_recall():
    return contract.figures_ok("recall", source=S3, computed_at=STAMP,
                               counts={"campaigns_open": 0, "unremedied": 0, "dnd_campaigns": 0, "po_campaigns": 0})


def f_warranty():
    return contract.figures_ok("warranty", source=S3, computed_at=STAMP,
                               counts={"recovered_ytd_usd": 100.5, "candidates_unfiled": 0,
                                       "candidates_expiring_30d": 0, "coverage_expiring_30d_vehicles": 0,
                                       "paid_claims_ytd": 1})


def f_nc(tile):
    return contract.figures_not_connected(tile, f"{tile} integration point")


def all_tiles(**over):
    tiles = {"safety": f_safety(), "ota": f_nc("ota"), "connectivity": f_conn(), "data_collection": f_dc(),
             "quality": f_quality(), "recall": f_recall(), "warranty": f_warranty(),
             "service": f_nc("service"), "build": f_nc("build"), "order": f_nc("order")}
    tiles.update(over)
    return tiles


def fleet_tiles(**over):
    t = all_tiles(**over)
    t.pop("quality")
    return t


# ── harness ──────────────────────────────────────────────────────────────────

@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("DASHBOARD_METRICS_CACHE_TABLE", TABLE)
    monkeypatch.setattr(contract, "utcnow", lambda: NOW)
    table = FakeTable(TABLE, allow_scan=False)
    ddb = FakeDynamoResource({TABLE: table})
    monkeypatch.setattr(api, "_resource", lambda: ddb)
    return table, ddb


def seed(table, scope_items=None, now=NOW):
    if scope_items is None:
        scope_items = {"all": all_tiles(), F1: fleet_tiles(), F2: fleet_tiles()}
    snapshot.publish(table, "G1", scope_items, now)


def event(groups, fleets=None, token=None):
    claims = {"cognito:groups": groups, **(CS_TOKEN if token is None else token)}
    if fleets is not None:
        claims["custom:fleetIds"] = fleets
    return {"httpMethod": "GET", "path": "/api/v1/command-center",
            "requestContext": {"authorizer": {"claims": claims}}}


def call(ev):
    resp = api.handler(ev, None)
    return resp, json.loads(resp["body"])


def by_id(body):
    return {t["id"]: t for t in body["tiles"]}


# ── auth ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("groups", ["", "some-other-group"])
def test_unknown_group_403(env, groups):
    seed(env[0])
    resp, body = call(event(groups, F1))
    assert resp["statusCode"] == 403
    assert body == {"error": "Not authorized for the Command Center"}


def test_no_claims_403(env):
    resp, _ = call({"requestContext": {}})
    assert resp["statusCode"] == 403


# ── happy path / read pattern ────────────────────────────────────────────────

def test_maker_gets_ten_tiles_sorted(env):
    table, ddb = env
    seed(table, {"all": all_tiles(safety=f_safety(opened=2, open_now=1))})
    resp, body = call(event("connected-services"))
    assert resp["statusCode"] == 200
    assert resp["headers"]["Access-Control-Allow-Origin"] == "*"
    assert body["generation_id"] == "G1" and body["snapshot_at"] == STAMP
    assert len(body["tiles"]) == 10 and {t["id"] for t in body["tiles"]} == set(contract.TILE_IDS)
    assert body["tiles"] == contract.sort_tiles(body["tiles"])
    assert body["tiles"][0]["id"] == "safety" and body["tiles"][0]["state"] == "action"
    assert by_id(body)["quality"]["state"] == "ok"
    assert by_id(body)["recall"]["managed_in"] == "Managed in Fleet Intelligence"


def test_one_get_item_one_batch_no_scan(env):
    table, ddb = env
    seed(table)
    table.calls.clear()
    call(event("fleet-operator", f"{F1},{F2}"))
    assert [c[0] for c in table.calls] == ["get_item"]
    assert len(ddb.batch_calls) == 1
    assert not any(c[0] == "scan" for c in table.calls)


def _keys(v):
    if isinstance(v, dict):
        for k, x in v.items():
            yield k
            yield from _keys(x)
    elif isinstance(v, list):
        for x in v:
            yield from _keys(x)


def test_payload_has_no_identifiers(env):
    seed(env[0])
    resp, body = call(event("fleet-operator", f"{F1},{F2}"))
    text = resp["body"]
    assert F1 not in text and F2 not in text
    assert not {k.lower() for k in _keys(body)} & {"vehicleid", "fleetid", "vin", "driver", "dealer"}
    assert not re.search(r"vehicleId|fleetId", text)
    assert not re.search(r"\b[A-HJ-NPR-Z0-9]{17}\b", text)


# ── manifest problems ────────────────────────────────────────────────────────

def _all_unavailable(body):
    return len(body["tiles"]) == 10 and all(t["state"] == "unavailable" for t in body["tiles"])


def test_missing_manifest_ten_unavailable(env):
    resp, body = call(event("platform-admin"))
    assert resp["statusCode"] == 200
    assert _all_unavailable(body)
    assert body["generation_id"] is None and body["snapshot_at"] is None
    assert all(t["headline"]["value"] is None for t in body["tiles"])


def test_stale_manifest_ten_unavailable_with_last_snapshot_at(env, monkeypatch):
    seed(env[0])
    monkeypatch.setattr(contract, "utcnow", lambda: NOW + datetime.timedelta(minutes=31))
    resp, body = call(event("platform-admin"))
    assert resp["statusCode"] == 200 and _all_unavailable(body)
    assert body["generation_id"] is None and body["snapshot_at"] == STAMP


def test_malformed_manifest_ten_unavailable(env):
    table, _ = env
    seed(table)
    table.items["command_center_manifest"]["scopes"] = "all"
    resp, body = call(event("platform-admin"))
    assert resp["statusCode"] == 200 and _all_unavailable(body)
    assert body["generation_id"] is None


# ── scoping (§ D4) ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("fleets", [[], [""], ["all"]])
def test_empty_fleet_list_all_not_in_role_and_no_all_read(env, fleets):
    table, ddb = env
    seed(table)
    table.calls.clear()
    resp, body = call(event("fleet-operator", fleets))
    assert resp["statusCode"] == 200
    assert len(body["tiles"]) == 10
    assert all(t["state"] == "not_in_role" for t in body["tiles"])
    assert ddb.batch_calls == []
    assert not any(c[0] == "get_item" and "#all" in c[1]["Key"]["metricKey"] for c in table.calls)


def test_fleet_caller_quality_not_in_role(env):
    seed(env[0])
    _, body = call(event("dispatcher", F1))
    tiles = by_id(body)
    assert tiles["quality"]["state"] == "not_in_role"
    assert tiles["connectivity"]["state"] == "ok"


def test_fleet_viewer_reads_all_but_quality_not_in_role(env):
    table, ddb = env
    seed(table)
    _, body = call(event("fleet-viewer"))
    keys = [k["metricKey"] for k in ddb.batch_calls[0][TABLE]["Keys"]]
    assert keys == ["command_center#G1#all"]
    assert by_id(body)["quality"]["state"] == "not_in_role"


def test_two_fleets_sum_not_average(env):
    # f1: 0 of 100 silent; f2: 10 of 10 silent. Averaging shares → 50% → action.
    # Summing → 10 / 110 = 9.1% → attention.
    seed(env[0], {"all": all_tiles(), F1: fleet_tiles(connectivity=f_conn(0, 100)),
                  F2: fleet_tiles(connectivity=f_conn(10, 10))})
    _, body = call(event("fleet-operator", f"{F1},{F2}"))
    conn = by_id(body)["connectivity"]
    assert conn["state"] == "attention"
    assert conn["headline"]["value"] == 10


def test_missing_scope_item_is_unavailable_never_zero(env):
    table, _ = env
    seed(table)
    del table.items[f"command_center#G1#{F2}"]
    _, body = call(event("fleet-operator", f"{F1},{F2}"))
    for tid in ("safety", "connectivity", "data_collection", "recall", "warranty"):
        assert by_id(body)[tid]["state"] == "unavailable"
        assert by_id(body)[tid]["headline"]["value"] is None


def test_scope_missing_a_tile_is_unavailable(env):
    f2 = fleet_tiles()
    f2.pop("safety")
    seed(env[0], {"all": all_tiles(), F1: fleet_tiles(), F2: f2})
    _, body = call(event("fleet-operator", f"{F1},{F2}"))
    assert by_id(body)["safety"]["state"] == "unavailable"
    assert by_id(body)["safety"]["headline"]["value"] is None
    assert by_id(body)["connectivity"]["state"] == "ok"


def test_fleet_not_in_manifest_is_unavailable(env):
    """Only unpublished fleets: nothing to combine, so the tile is unavailable, never 0."""
    seed(env[0])
    _, body = call(event("fleet-guest", "flt-unknown"))
    assert by_id(body)["connectivity"]["state"] == "unavailable"
    assert by_id(body)["connectivity"]["headline"]["value"] is None


def test_unpublished_fleet_beside_a_published_one_contributes_nothing(env):
    """A claim naming a fleet with no cars must not blank the caller's tiles (review cycle 1, W5)."""
    seed(env[0])
    _, one = call(event("fleet-guest", F1))
    _, both = call(event("fleet-guest", F1 + ",flt-unknown"))
    assert by_id(both)["connectivity"]["state"] == by_id(one)["connectivity"]["state"]
    assert by_id(both)["connectivity"]["headline"] == by_id(one)["connectivity"]["headline"]


# ── errors ───────────────────────────────────────────────────────────────────

def test_unexpected_exception_500_fixed_message(env, monkeypatch):
    seed(env[0])

    def boom(*a, **k):
        raise RuntimeError("secret flt-secret-one detail")

    monkeypatch.setattr(snapshot, "read_scopes", boom)
    resp = api.handler(event("platform-admin"), None)
    assert resp["statusCode"] == 500
    assert "secret" not in resp["body"] and "RuntimeError" not in resp["body"]
    assert resp["headers"]["Access-Control-Allow-Origin"] == "*"
