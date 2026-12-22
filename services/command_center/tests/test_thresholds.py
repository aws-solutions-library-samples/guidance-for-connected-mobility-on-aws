"""thresholds.load / evaluate against figures.md § States and § Supporting."""
from __future__ import annotations

import copy
import datetime
import json

import pytest

import contract
import thresholds
from conftest import THRESHOLDS_PATH

NOW = datetime.datetime(2026, 12, 12, 1, 0, tzinfo=datetime.timezone.utc)
SRC = {"kind": "ddb", "ref": "cms-test-table", "owner": "CMS"}


@pytest.fixture
def rules(thresholds_doc):
    return thresholds.load(thresholds_doc)["tiles"]


def ok(tile_id, counts=None, groups=None, rows=None):
    return contract.figures_ok(tile_id, source=SRC, computed_at=contract.iso(NOW),
                               counts=counts, groups=groups, rows=rows)


def state(rules, tile_id, **kw):
    return thresholds.evaluate(tile_id, ok(tile_id, **kw), rules[tile_id], NOW)["state"]


def days_ago(n):
    return (NOW - datetime.timedelta(days=n)).date().isoformat()


# ── load ──────────────────────────────────────────────────────────────────────

def test_real_file_loads(thresholds_doc):
    doc = thresholds.load(thresholds_doc)
    assert set(doc["tiles"]) == set(contract.TILE_IDS)
    conn = doc["tiles"]["connectivity"]
    assert "{" not in conn["hover"] and "5%" in conn["hover"] and "15%" in conn["hover"]
    # 2.0 renders without a trailing .0
    assert "2x" in doc["tiles"]["quality"]["attention_text"]
    assert "2.0x" not in doc["tiles"]["quality"]["attention_text"]


def test_load_reads_env(monkeypatch, thresholds_doc):
    monkeypatch.setenv("COMMAND_CENTER_THRESHOLDS_JSON", json.dumps(thresholds_doc))
    assert set(thresholds.load()["tiles"]) == set(contract.TILE_IDS)


def test_load_without_env_reads_the_bundled_file(monkeypatch, thresholds_doc):
    """The Lambdas get no env var (4 KB cap); they read the copy shipped beside thresholds.py."""
    monkeypatch.delenv("COMMAND_CENTER_THRESHOLDS_JSON", raising=False)
    assert thresholds.load() == thresholds.load(thresholds_doc)
    with open(thresholds.BUNDLED_FILE, "rb") as a, open(THRESHOLDS_PATH, "rb") as b:
        assert a.read() == b.read(), "bundled copy differs from deployment/config"


def test_load_env_missing_and_no_file_or_bad_json_raises(monkeypatch, tmp_path):
    monkeypatch.delenv("COMMAND_CENTER_THRESHOLDS_JSON", raising=False)
    monkeypatch.setattr(thresholds, "BUNDLED_FILE", str(tmp_path / "absent.json"))
    with pytest.raises(ValueError):
        thresholds.load()
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    monkeypatch.setattr(thresholds, "BUNDLED_FILE", str(bad))
    with pytest.raises(ValueError):
        thresholds.load()
    monkeypatch.setenv("COMMAND_CENTER_THRESHOLDS_JSON", "{not json")
    with pytest.raises(ValueError):
        thresholds.load()


def test_hover_changes_with_doc_value(thresholds_doc):
    before = thresholds.load(thresholds_doc)["tiles"]["connectivity"]["hover"]
    doc = copy.deepcopy(thresholds_doc)
    doc["tiles"]["connectivity"]["attention"]["silent_share_pct"] = 7
    after = thresholds.load(doc)["tiles"]["connectivity"]["hover"]
    assert before != after and "7%" in after


def _mutated(doc, fn):
    d = copy.deepcopy(doc)
    fn(d)
    return d


@pytest.mark.parametrize("name,fn", [
    ("missing_tile", lambda d: d["tiles"].pop("order")),
    ("extra_tile", lambda d: d["tiles"].__setitem__("extra", copy.deepcopy(d["tiles"]["order"]))),
    ("bool_threshold", lambda d: d["tiles"]["safety"]["action"].__setitem__("min_open_now", True)),
    ("negative_refresh", lambda d: d["tiles"]["safety"].__setitem__("expected_refresh_s", -5)),
    ("bad_version", lambda d: d.__setitem__("version", 2)),
    ("string_threshold", lambda d: d["tiles"]["quality"]["attention"].__setitem__("min_rise_ratio", "2")),
    ("missing_silent_after", lambda d: d["tiles"]["connectivity"].pop("silent_after_s")),
    ("missing_pending_grace", lambda d: d["tiles"]["data_collection"].pop("pending_grace_s")),
    ("bad_max_age", lambda d: d["tiles"]["quality"].__setitem__("source_max_age_s", 0)),
    ("missing_hover", lambda d: d["tiles"]["safety"].pop("hover")),
])
def test_invalid_document_raises(thresholds_doc, name, fn):
    with pytest.raises(ValueError):
        thresholds.load(_mutated(thresholds_doc, fn))


def test_unknown_placeholder_raises(thresholds_doc):
    doc = _mutated(thresholds_doc, lambda d: d["tiles"]["safety"].__setitem__(
        "hover", "Opened {attention.no_such_key} events"))
    with pytest.raises(ValueError):
        thresholds.load(doc)


# ── safety ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("opened,open_now,expected", [
    (0, 0, "ok"), (1, 0, "attention"), (0, 1, "action"), (3, 1, "action"),
])
def test_safety_states(rules, opened, open_now, expected):
    assert state(rules, "safety", counts={"opened_24h": opened, "open_now": open_now,
                                          "notified_24h": 0, "not_notified_24h": opened}) == expected


# ── connectivity ──────────────────────────────────────────────────────────────

def conn(silent, active=1000):
    return {"total": active + 10, "connected": active - silent, "never": 10,
            "silent_24h": silent, "active": active}


@pytest.mark.parametrize("silent,expected", [
    (49, "ok"),          # 4.9 %
    (50, "attention"),   # 5.0 %
    (51, "attention"),
    (149, "attention"),  # 14.9 %
    (150, "action"),     # 15.0 %
    (151, "action"),
])
def test_connectivity_boundaries(rules, silent, expected):
    assert state(rules, "connectivity", counts=conn(silent)) == expected


def test_connectivity_shares_that_float_division_gets_wrong(rules):
    # 29/100 * 100 == 28.999999999999996 in floats; integer comparison is exact at the boundary.
    rule = copy.deepcopy(rules["connectivity"])
    rule["attention"]["silent_share_pct"] = 29
    rule["action"]["silent_share_pct"] = 50
    fig = ok("connectivity", counts=conn(29, active=100))
    assert thresholds.evaluate("connectivity", fig, rule, NOW)["state"] == "attention"


def test_connectivity_zero_active_no_division(rules):
    assert state(rules, "connectivity", counts=conn(0, active=0)) == "ok"
    assert state(rules, "connectivity", counts={"total": 5, "connected": 0, "never": 5,
                                                "silent_24h": 3, "active": 0}) == "ok"


def test_connectivity_zero_is_a_read_value(rules):
    out = thresholds.evaluate("connectivity", ok("connectivity", counts=conn(0)), rules["connectivity"], NOW)
    assert out["headline"]["value"] == 0 and out["state"] == "ok"
    assert out["headline"]["text"] == "0 cars silent for over 24 hours"


# ── data collection ───────────────────────────────────────────────────────────

def dc(behind, assigned=1000, groups=None):
    return {"counts": {"active_campaigns": 2, "assigned": assigned, "healthy": assigned - behind,
                       "behind": behind}, "groups": groups or {}}


@pytest.mark.parametrize("behind,expected", [
    (49, "ok"), (50, "attention"), (199, "attention"), (200, "action"),
])
def test_data_collection_boundaries(rules, behind, expected):
    assert state(rules, "data_collection", **dc(behind)) == expected


@pytest.mark.parametrize("assigned,expected", [(10, "action"), (9, "ok"), (11, "action")])
def test_data_collection_campaign_none_healthy(rules, assigned, expected):
    groups = {"c1": {"counts": {"assigned": assigned, "healthy": 0, "behind": assigned}, "attrs": {}}}
    # overall share stays at 1 % so only the campaign rule can act
    assert state(rules, "data_collection", **dc(10, groups=groups)) == expected


def test_data_collection_campaign_with_healthy_car_no_action(rules):
    groups = {"c1": {"counts": {"assigned": 50, "healthy": 1, "behind": 49}, "attrs": {}}}
    assert state(rules, "data_collection", **dc(10, groups=groups)) == "ok"


def test_data_collection_supporting_has_no_manifest_fallback_figure(rules):
    """v0.6.0 removed the manifest fallback, so its figure is retired (prompt 370). A cached figures doc written
    before the change still carries `fallback`; it renders without it."""
    groups = {"c1": {"counts": {"assigned": 4, "healthy": 4, "behind": 0}, "attrs": {}}}
    for counts_extra in ({}, {"fallback": 3}):
        f = dc(0, assigned=4, groups=groups)
        f["counts"].update(counts_extra)
        out = thresholds.evaluate("data_collection", ok("data_collection", **f), rules["data_collection"], NOW)
        assert [(s["label"], s["value"]) for s in out["supporting"]] == [("Active campaigns", 1),
                                                                          ("Cars healthy", 4)]


def test_data_collection_zero_assigned_no_division(rules):
    groups = {"c1": {"counts": {"assigned": 0, "healthy": 0, "behind": 0}, "attrs": {}}}
    assert state(rules, "data_collection", **dc(0, assigned=0, groups=groups)) == "ok"


# ── quality ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("rise,affected,expected", [
    (1.9, 100, "ok"), (2.0, 9, "ok"), (2.0, 10, "attention"), (2.9, 24, "attention"),
    (3.0, 24, "attention"), (2.9, 25, "attention"), (3.0, 25, "action"), (5.0, 300, "action"),
])
def test_quality_pairs(rules, rise, affected, expected):
    rows = [{"rise": rise, "affected": affected, "family": "P04"}]
    assert state(rules, "quality", rows=rows) == expected


def test_quality_headline_and_supporting(rules):
    rows = [{"rise": 4.0, "affected": 30, "family": "P04"},
            {"rise": 2.5, "affected": 12, "family": "U01"},
            {"rise": 1.1, "affected": 500, "family": "B00"}]
    out = thresholds.evaluate("quality", ok("quality", rows=rows), rules["quality"], NOW)
    assert out["headline"]["value"] == 2
    sup = {s["label"]: s["value"] for s in out["supporting"]}
    assert sup == {"Signals above attention": 2, "Top code family": "P04", "Vehicles affected": 42}


def test_quality_no_rows_ok(rules):
    out = thresholds.evaluate("quality", ok("quality", rows=[]), rules["quality"], NOW)
    assert out["state"] == "ok" and out["headline"]["value"] == 0


# ── recall ────────────────────────────────────────────────────────────────────

def recall(groups):
    return {"counts": {"campaigns_open": len(groups), "unremedied": 10, "dnd_campaigns": 0,
                       "po_campaigns": 0}, "groups": groups}


def rgroup(total, remedied, days, dnd=False, po=False):
    return {"counts": {"total": total, "remedied": remedied},
            "attrs": {"remedy_available_from": days_ago(days) if days is not None else None,
                      "do_not_drive": dnd, "park_outside": po}}


@pytest.mark.parametrize("days,remedied,expected", [
    (59, 0, "ok"), (60, 0, "attention"), (61, 0, "attention"),
    (90, 79, "attention"), (90, 80, "ok"), (90, 81, "ok"),
])
def test_recall_attention(rules, days, remedied, expected):
    assert state(rules, "recall", **recall({"r1": rgroup(100, remedied, days)})) == expected


def test_recall_action_needs_dnd_or_po(rules):
    assert state(rules, "recall", **recall({"r1": rgroup(100, 90, 31)})) == "ok"
    assert state(rules, "recall", **recall({"r1": rgroup(100, 90, 31, dnd=True)})) == "action"
    assert state(rules, "recall", **recall({"r1": rgroup(100, 90, 31, po=True)})) == "action"
    assert state(rules, "recall", **recall({"r1": rgroup(100, 90, 29, dnd=True)})) == "ok"
    assert state(rules, "recall", **recall({"r1": rgroup(100, 100, 90, dnd=True)})) == "ok"
    assert state(rules, "recall", **recall({"r1": rgroup(100, 99, 30, po=True)})) == "action"


def test_recall_no_remedy_date_or_zero_total_never_triggers(rules):
    assert state(rules, "recall", **recall({"r1": rgroup(100, 0, None, dnd=True)})) == "ok"
    assert state(rules, "recall", **recall({"r1": rgroup(0, 0, 400, dnd=True)})) == "ok"


# ── warranty ──────────────────────────────────────────────────────────────────

def warranty(unfiled, expiring):
    return {"recovered_ytd_usd": 18400.0, "candidates_unfiled": unfiled,
            "candidates_expiring_30d": expiring, "coverage_expiring_30d_vehicles": 3,
            "paid_claims_ytd": 7}


@pytest.mark.parametrize("unfiled,expiring,expected", [
    (0, 0, "ok"), (1, 0, "attention"), (0, 1, "action"), (2, 1, "action"),
])
def test_warranty_states(rules, unfiled, expiring, expected):
    assert state(rules, "warranty", counts=warranty(unfiled, expiring)) == expected


def test_warranty_headline_text(rules):
    out = thresholds.evaluate("warranty", ok("warranty", counts=warranty(0, 0)), rules["warranty"], NOW)
    assert out["headline"]["text"] == "USD 18,400 recovered this year"
    assert out["headline"]["value"] == 18400.0


# ── supporting ────────────────────────────────────────────────────────────────

def test_at_most_three_supporting(rules):
    cases = {
        "safety": {"counts": {"opened_24h": 2, "open_now": 0, "notified_24h": 1, "not_notified_24h": 1}},
        "connectivity": {"counts": conn(10)},
        "data_collection": dc(5),
        "quality": {"rows": [{"rise": 2.0, "affected": 10, "family": "P04"}]},
        "recall": recall({"r1": rgroup(10, 5, 10)}),
        "warranty": {"counts": warranty(1, 0)},
    }
    for tid, kw in cases.items():
        out = thresholds.evaluate(tid, ok(tid, **kw), rules[tid], NOW)
        assert 1 <= len(out["supporting"]) <= contract.MAX_SUPPORTING, tid
        for s in out["supporting"]:
            assert set(s) == {"label", "value", "unit"}


def test_safety_headline_text(rules):
    fig = ok("safety", counts={"opened_24h": 2, "open_now": 0, "notified_24h": 1, "not_notified_24h": 1})
    out = thresholds.evaluate("safety", fig, rules["safety"], NOW)
    assert out["headline"] == {"value": 2, "unit": "events",
                               "text": "2 critical events opened in the last 24 hours"}
    assert [s["label"] for s in out["supporting"]] == [
        "Open now", "Alerted (sent to the driver's assistant)", "Geofence"]  # geofencing D12: replaces History only (MAX_SUPPORTING 3)



# ── review cycle 1 fixes ──────────────────────────────────────────────────────

def _ok(tile_id, **kw):
    return contract.figures_ok(tile_id, source={"kind": "ddb", "ref": "t"},
                               computed_at=contract.iso(contract.utcnow()), **kw)


def test_quality_skips_signals_with_no_rise_or_affected(thresholds_doc):
    """One signal with no baseline must not blank the tile (review cycle 1, C2)."""
    rule = thresholds.load(thresholds_doc)["tiles"]["quality"]
    rows = [{"rise": 4.0, "affected": 30, "family": "P04"},
            {"rise": None, "affected": 3, "family": "U01"},
            {"rise": 5.0, "affected": None, "family": "B02"}]
    tile = thresholds.render("quality", _ok("quality", rows=rows), rule, None,
                             contract.utcnow(), None)
    assert tile["state"] == "action"
    assert tile["headline"]["value"] == 1
    sup = {s["label"]: s["value"] for s in tile["supporting"]}
    assert sup["Top code family"] == "P04"


def test_recall_campaign_in_two_fleets_counts_once(thresholds_doc):
    """Distinct campaigns come from merged groups, not summed counts (review cycle 1, W4)."""
    rule = thresholds.load(thresholds_doc)["tiles"]["recall"]
    attrs = {"remedy_available_from": "2026-01-01", "do_not_drive": True, "park_outside": False}

    def fleet(total, remedied):
        return _ok("recall", counts={"campaigns_open": 1, "unremedied": total - remedied,
                                     "dnd_campaigns": 1, "po_campaigns": 0},
                   groups={"RC-1": {"counts": {"total": total, "remedied": remedied}, "attrs": attrs}})

    combined = contract.combine([fleet(10, 2), fleet(5, 1)])
    tile = thresholds.render("recall", combined, rule, None, contract.utcnow(), None)
    assert tile["headline"]["value"] == 1
    sup = {s["label"]: s["value"] for s in tile["supporting"]}
    assert sup["Do-not-drive campaigns"] == 1
    assert sup["Unremedied cars"] == 12


def test_data_collection_active_campaigns_distinct_across_fleets(thresholds_doc):
    rule = thresholds.load(thresholds_doc)["tiles"]["data_collection"]

    def fleet():
        return _ok("data_collection",
                   counts={"active_campaigns": 1, "assigned": 4, "healthy": 4, "behind": 0},
                   groups={"C-1": {"counts": {"assigned": 4, "healthy": 4, "behind": 0}}})

    tile = thresholds.render("data_collection", contract.combine([fleet(), fleet()]), rule, None,
                             contract.utcnow(), None)
    sup = {s["label"]: s["value"] for s in tile["supporting"]}
    assert sup["Active campaigns"] == 1
    assert sup["Cars healthy"] == 8
