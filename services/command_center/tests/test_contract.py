"""Tile rendering (§ D1), combine (§ D4) and sort (§ D2)."""
from __future__ import annotations

import datetime
import json

import pytest

import contract
import thresholds

NOW = datetime.datetime(2026, 12, 12, 1, 0, tzinfo=datetime.timezone.utc)
SNAP = "2026-12-12T01:00:05Z"
SRC = {"kind": "ddb", "ref": "cms-test-vehicles", "owner": "CMS"}
LINK = {"path": "/vehicles?connection=silent_24h", "app": "cs"}
FORBIDDEN_KEYS = {"vehicleId", "fleetId", "vin", "driver", "dealer"}


@pytest.fixture
def rules(thresholds_doc):
    return thresholds.load(thresholds_doc)["tiles"]


def conn_ok(silent=0, active=1000, at=NOW):
    return contract.figures_ok("connectivity", source=SRC, computed_at=contract.iso(at), counts={
        "total": active, "connected": active - silent, "never": 0, "silent_24h": silent, "active": active})


def render_conn(rules, figures, now=NOW, link=LINK):
    return thresholds.render("connectivity", figures, rules["connectivity"], link, now, SNAP)


def _keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _keys(v)


# ── render per status ─────────────────────────────────────────────────────────

def test_render_ok(rules):
    t = render_conn(rules, conn_ok(silent=60))
    assert t["state"] == "attention" and t["stale"] is False
    assert t["headline"]["value"] == 60 and t["headline"]["unit"] == "cars"
    assert t["label"] == "Connectivity" and t["link"] == LINK
    assert t["source"] == SRC and t["snapshot_at"] == SNAP
    assert t["computed_at"] == contract.iso(NOW)
    assert t["rule"]["id"] == "connectivity.v1" and "{" not in t["rule"]["hover"]
    assert t["integration_point"] is None


def test_zero_only_after_successful_read(rules):
    t = render_conn(rules, conn_ok(silent=0))
    assert t["headline"]["value"] == 0 and t["state"] == "ok"


def test_render_not_connected(rules):
    fig = contract.figures_not_connected("build", "Factory build record")
    t = thresholds.render("build", fig, rules["build"], None, NOW, SNAP)
    assert t["state"] == "not_connected" and t["integration_point"] == "Factory build record"
    assert t["headline"]["value"] is None
    assert t["link"] == {"path": "", "app": "none"}


def test_render_failed_without_last_good(rules):
    fig = contract.figures_failed("connectivity", source=SRC, error="ClientError")
    t = render_conn(rules, fig)
    assert t["state"] == "unavailable" and t["headline"]["value"] is None
    assert t["headline"]["text"] == "unavailable" and t["supporting"] == []


def test_render_failed_with_last_good(rules):
    good_at = NOW - datetime.timedelta(minutes=20)
    fig = dict(contract.figures_failed("connectivity", source=SRC, error="ClientError"),
               last_good=conn_ok(silent=0, at=good_at))
    t = render_conn(rules, fig)
    assert t["state"] == "unavailable"
    assert t["headline"]["value"] is None
    assert t["headline"]["text"] == f"unavailable since {contract.iso(good_at)}"
    assert t["supporting"] == [] and t["computed_at"] == contract.iso(good_at)


def test_render_failed_truncated(rules):
    fig = contract.figures_failed("safety", source=SRC, error="truncated")
    t = thresholds.render("safety", fig, rules["safety"], None, NOW, SNAP)
    assert t["state"] == "unavailable" and t["headline"]["value"] is None
    assert t["headline"]["text"] == "too many episodes to count in one pass"


def test_render_missing_scope_item(rules):
    t = render_conn(rules, None)
    assert t["state"] == "unavailable" and t["headline"]["value"] is None
    assert t["headline"]["text"] == "unavailable"


def test_render_not_in_role(rules):
    link = {"path": "/diagnostics/quality-signals?minRise=2", "app": "cs"}
    t = thresholds.render_not_in_role("quality", rules["quality"], link)
    assert t["state"] == "not_in_role" and t["headline"]["value"] is None
    assert t["headline"]["text"] == "Not available for your role" and t["supporting"] == []


def test_managed_in_from_link(rules):
    fig = contract.figures_ok("recall", source={"kind": "s3_cache", "ref": "k", "owner": "CMS"},
                              computed_at=contract.iso(NOW),
                              counts={"campaigns_open": 0, "unremedied": 0, "dnd_campaigns": 0,
                                      "po_campaigns": 0})
    link = {"path": "", "app": "none", "managed_in": "Managed in Fleet Intelligence"}
    t = thresholds.render("recall", fig, rules["recall"], link, NOW, SNAP)
    assert t["managed_in"] == "Managed in Fleet Intelligence"
    assert t["link"] == {"path": "", "app": "none"}


# ── stale ─────────────────────────────────────────────────────────────────────

def test_stale_boundary_uses_twice_refresh(rules):
    # connectivity: 2 × 300 s, no source max age
    fresh = render_conn(rules, conn_ok(at=NOW - datetime.timedelta(seconds=600)))
    assert fresh["stale"] is False and fresh["state"] == "ok"
    old_at = NOW - datetime.timedelta(seconds=601)
    stale = render_conn(rules, conn_ok(at=old_at))
    assert stale["stale"] is True
    assert stale["state"] != "ok"
    assert stale["state"] == "unavailable"
    assert stale["headline"]["text"] == f"as of {contract.iso(old_at)}"


def test_stale_uses_source_max_age_when_smaller(rules):
    rule = dict(rules["quality"], expected_refresh_s=86400, source_max_age_s=93600)
    at = NOW - datetime.timedelta(seconds=93601)
    fig = contract.figures_ok("quality", source={"kind": "s3_cache", "ref": "k", "owner": "CMS"},
                              computed_at=contract.iso(at), rows=[])
    t = thresholds.render("quality", fig, rule, None, NOW, SNAP)
    assert t["stale"] is True and t["state"] != "ok"


def test_stale_non_ok_keeps_state(rules):
    t = render_conn(rules, conn_ok(silent=200, at=NOW - datetime.timedelta(hours=1)))
    assert t["stale"] is True and t["state"] == "action"


# ── combine ───────────────────────────────────────────────────────────────────

def test_combine_sums_counts_and_groups():
    a = contract.figures_ok("data_collection", source=SRC, computed_at=contract.iso(NOW),
                            counts={"assigned": 10, "behind": 1},
                            groups={"c1": {"counts": {"assigned": 10, "healthy": 9}, "attrs": {"x": 1}}})
    b = contract.figures_ok("data_collection", source=SRC,
                            computed_at=contract.iso(NOW - datetime.timedelta(minutes=3)),
                            counts={"assigned": 1000, "behind": 0},
                            groups={"c1": {"counts": {"assigned": 4, "healthy": 4}, "attrs": {}}})
    c = contract.combine([a, b])
    assert c["counts"] == {"assigned": 1010, "behind": 1}
    assert c["groups"]["c1"]["counts"] == {"assigned": 14, "healthy": 13}
    assert c["computed_at"] == contract.iso(NOW - datetime.timedelta(minutes=3))


def test_combine_failed_input_fails():
    a = conn_ok(silent=1, active=10)
    b = contract.figures_failed("connectivity", source=SRC, error="ClientError")
    assert contract.combine([a, b])["status"] == "failed"


def test_combine_sum_vs_average_gives_different_state(rules):
    fleet_a = conn_ok(silent=1, active=10)      # 10 %
    fleet_b = conn_ok(silent=0, active=1000)    # 0 %
    combined = contract.combine([fleet_a, fleet_b])
    assert combined["counts"]["silent_24h"] == 1 and combined["counts"]["active"] == 1010
    summed = thresholds.evaluate("connectivity", combined, rules["connectivity"], NOW)["state"]
    assert summed == "ok"                       # 0.1 %
    averaged_pct = (1 / 10 * 100 + 0 / 1000 * 100) / 2   # 5 %
    averaged = conn_ok(silent=int(averaged_pct), active=100)
    assert thresholds.evaluate("connectivity", averaged, rules["connectivity"], NOW)["state"] == "attention"


# ── identifiers, sort ─────────────────────────────────────────────────────────

def test_no_identifier_keys_in_tile_json(rules):
    tiles = [
        render_conn(rules, conn_ok(silent=60)),
        render_conn(rules, None),
        thresholds.render_not_in_role("quality", rules["quality"], None),
        thresholds.render("build", contract.figures_not_connected("build", "x"), rules["build"], None, NOW, SNAP),
    ]
    for t in tiles:
        keys = set(_keys(json.loads(json.dumps(t))))
        assert not keys & FORBIDDEN_KEYS


def test_sort_tiles_state_then_d2_order():
    tiles = [
        {"id": "order", "state": "not_connected"},
        {"id": "warranty", "state": "ok"},
        {"id": "safety", "state": "ok"},
        {"id": "quality", "state": "unavailable"},
        {"id": "recall", "state": "attention"},
        {"id": "connectivity", "state": "attention"},
        {"id": "data_collection", "state": "action"},
    ]
    out = [(t["state"], t["id"]) for t in contract.sort_tiles(tiles)]
    assert out == [
        ("action", "data_collection"),
        ("attention", "connectivity"), ("attention", "recall"),
        ("unavailable", "quality"),
        ("ok", "safety"), ("ok", "warranty"),
        ("not_connected", "order"),
    ]
