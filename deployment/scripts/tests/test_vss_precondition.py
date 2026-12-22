# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for _lib/vss_precondition.py — decoder-manifest/catalog preconditions.

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment/spec.md § D8, D4
Task: T3.1d
"""
from __future__ import annotations

import os
import sys

import pytest

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

from _lib.vss_precondition import (  # noqa: E402
    ALWAYS_IN_SCOPE,
    Finding,
    Report,
    Scope,
    catalog_map,
    catalog_state,
    check_bases,
    check_snapshots,
    partition_name,
    run_all,
    scope,
)


from _lib.vss_paths import load_renames_by_id  # noqa: E402

# Old (pre-rename) names come from the renames tables, not literals (spec D5). By ID, since two old paths (50's and
# 257's) now rename to the coolant canonical (D10).
_BY_ID = load_renames_by_id()
NEW_COOLANT = "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature"
NEW_CMS_UPLOAD = "Vehicle.CMS.StoredDataUploadRequest"
OLD_COOLANT = _BY_ID["257"]["old"]
OLD_RETIRED_COOLANT = _BY_ID["50"]["old"]
OLD_CMS_UPLOAD = _BY_ID["1350"]["old"]
assert (_BY_ID["257"]["new"], _BY_ID["50"]["new"], _BY_ID["1350"]["new"]) == (NEW_COOLANT, NEW_COOLANT, NEW_CMS_UPLOAD)


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

# Signal IDs (from brief):
# 66  — Vehicle.Speed                                   (unchanged, not in by_id)
# 50  — CoolantTemp → CombustionEngine..Temperature     (retired_to 257)
# 257 — CoolantTemperature → CombustionEngine..Temperature
# 1350— Cms.StoredDataUploadRequest → CMS.StoredDataUploadRequest

BY_ID: dict = {
    "50": {
        "old": OLD_RETIRED_COOLANT,
        "new": "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature",
        "retired_to": "257",
    },
    "257": {
        "old": OLD_COOLANT,
        "new": "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature",
    },
    "1350": {
        "old": OLD_CMS_UPLOAD,
        "new": "Vehicle.CMS.StoredDataUploadRequest",
    },
}

CATALOG_PRE_ROWS = [
    {"signal_id": 66,   "vss_path": "Vehicle.Speed",                                                   "signal_group": "g", "signal_name": "Speed"},
    {"signal_id": 50,   "vss_path": OLD_RETIRED_COOLANT,                                                "signal_group": "g", "signal_name": "CoolantTemp"},
    {"signal_id": 257,  "vss_path": OLD_COOLANT,                     "signal_group": "g", "signal_name": "CoolantTemperature"},
    {"signal_id": 1350, "vss_path": OLD_CMS_UPLOAD,                              "signal_group": "g", "signal_name": "StoredDataUploadRequest"},
]

CATALOG_POST_ROWS = [
    {"signal_id": 66,   "vss_path": "Vehicle.Speed",                                                        "signal_group": "g", "signal_name": "Speed"},
    # 50 retired — absent
    {"signal_id": 257,  "vss_path": "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature",        "signal_group": "g", "signal_name": "Temperature"},
    {"signal_id": 1350, "vss_path": "Vehicle.CMS.StoredDataUploadRequest",                                  "signal_group": "g", "signal_name": "StoredDataUploadRequest"},
]


def _base_items_pre(base: str = "cms-fleet-v3") -> list[dict]:
    pk = f"DECODER#{base}#1"
    return [
        {"pk": pk, "sk": "CURRENT_BUILD", "syncId": "aaaaaaaaaaaa"},
        {"pk": pk, "sk": "SIGNAL_DECODER#Vehicle.Speed",
         "signalId": 66, "fullyQualifiedName": "Vehicle.Speed"},
        {"pk": pk, "sk": "SIGNAL_DECODER#" + OLD_RETIRED_COOLANT,
         "signalId": 50, "fullyQualifiedName": OLD_RETIRED_COOLANT},
        {"pk": pk, "sk": "SIGNAL_DECODER#" + OLD_COOLANT,
         "signalId": 257, "fullyQualifiedName": OLD_COOLANT},
        {"pk": pk, "sk": "SIGNAL_DECODER#" + OLD_CMS_UPLOAD,
         "signalId": 1350, "fullyQualifiedName": OLD_CMS_UPLOAD},
    ]


def _base_items_post(base: str = "cms-fleet-v3") -> list[dict]:
    pk = f"DECODER#{base}#1"
    return [
        {"pk": pk, "sk": "CURRENT_BUILD", "syncId": "aaaaaaaaaaaa"},
        {"pk": pk, "sk": "SIGNAL_DECODER#Vehicle.Speed",
         "signalId": 66, "fullyQualifiedName": "Vehicle.Speed"},
        {"pk": pk, "sk": "SIGNAL_DECODER#Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature",
         "signalId": 257, "fullyQualifiedName": "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature"},
        {"pk": pk, "sk": "SIGNAL_DECODER#Vehicle.CMS.StoredDataUploadRequest",
         "signalId": 1350, "fullyQualifiedName": "Vehicle.CMS.StoredDataUploadRequest"},
    ]


def _snap_items_old(base: str = "cms-fleet-v3", sync_id: str = "abc123def456") -> list[dict]:
    snap = f"{base}@{sync_id}"
    pk = f"DECODER#{snap}#1"
    return [
        {"pk": pk, "sk": "MANIFEST"},
        {"pk": pk, "sk": "SIGNAL_NAME#00066", "signalId": 66,   "fullyQualifiedName": "Vehicle.Speed"},
        {"pk": pk, "sk": "SIGNAL_NAME#00050", "signalId": 50,   "fullyQualifiedName": OLD_RETIRED_COOLANT},
        {"pk": pk, "sk": "SIGNAL_NAME#00257", "signalId": 257,  "fullyQualifiedName": OLD_COOLANT},
        {"pk": pk, "sk": "SIGNAL_NAME#01350", "signalId": 1350, "fullyQualifiedName": OLD_CMS_UPLOAD},
    ]


# ---------------------------------------------------------------------------
# Test 1 — pre-rename world: no findings; state pre-rename
# ---------------------------------------------------------------------------

def test_1_pre_rename_world():
    items = _base_items_pre() + _snap_items_old()
    report = run_all(items, [], [], CATALOG_PRE_ROWS, BY_ID)
    assert report.findings == [], report.findings
    assert report.state == "pre-rename"
    assert report.ok


# ---------------------------------------------------------------------------
# Test 2 — post-rename world: no findings; state post-rename
# ---------------------------------------------------------------------------

def test_2_post_rename_world():
    items = _base_items_post() + _snap_items_old()  # old snapshot stays
    report = run_all(items, [], [], CATALOG_POST_ROWS, BY_ID)
    assert report.findings == [], report.findings
    assert report.state == "post-rename"
    assert report.ok


# ---------------------------------------------------------------------------
# Test 3 — old snapshot with one changed ID under its new name → mixed snapshot
# ---------------------------------------------------------------------------

def test_3_mixed_snapshot():
    # Build an "old" snapshot but swap id 1350 to its new name
    snap = "cms-fleet-v3@abc123def456"
    pk = f"DECODER#{snap}#1"
    items = _base_items_pre() + [
        {"pk": pk, "sk": "MANIFEST"},
        {"pk": pk, "sk": "SIGNAL_NAME#00066", "signalId": 66,   "fullyQualifiedName": "Vehicle.Speed"},
        {"pk": pk, "sk": "SIGNAL_NAME#00257", "signalId": 257,  "fullyQualifiedName": OLD_COOLANT},  # OLD
        {"pk": pk, "sk": "SIGNAL_NAME#01350", "signalId": 1350, "fullyQualifiedName": "Vehicle.CMS.StoredDataUploadRequest"},  # NEW
    ]
    cat, _ = catalog_map(CATALOG_PRE_ROWS)
    sc = scope(items, [], [])
    findings = check_snapshots(items, sc, cat, BY_ID)
    mixed = [f for f in findings if "mixed snapshot" in f.reason]
    assert len(mixed) == 1, findings
    assert "OLD" in mixed[0].reason
    assert "NEW" in mixed[0].reason


# ---------------------------------------------------------------------------
# Test 4 — base check: three distinct finding kinds
# ---------------------------------------------------------------------------

def test_4_base_check_findings():
    pk = "DECODER#cms-fleet-v3#1"
    # catalog: 66→Speed, 999→OtherPath
    cat = {66: "Vehicle.Speed", 999: "Vehicle.OtherPath"}
    sc_items = [
        # Item A: signalId maps to a different catalog path
        {"pk": pk, "sk": "SIGNAL_DECODER#Vehicle.Speed",
         "signalId": 999, "fullyQualifiedName": "Vehicle.Speed"},
        # Item B: sk FQN disagrees with fullyQualifiedName; catalog[66]=Speed==fqn
        {"pk": pk, "sk": "SIGNAL_DECODER#Vehicle.Foo.Bar",
         "signalId": 66, "fullyQualifiedName": "Vehicle.Speed"},
        # Item C: signalId absent
        {"pk": pk, "sk": "SIGNAL_DECODER#Vehicle.Speed",
         "fullyQualifiedName": "Vehicle.Speed"},
    ]
    sc = scope(sc_items, [], [])
    findings = check_bases(sc_items, sc, cat)

    reasons = [f.reason for f in findings]
    assert any("catalog names" in r for r in reasons), reasons
    assert any("disagrees" in r for r in reasons), reasons
    assert any("signalId missing" in r for r in reasons), reasons


# ---------------------------------------------------------------------------
# Test 5 — ALWAYS_IN_SCOPE: cms-fleet-v4 always in scope; other base out of scope
# ---------------------------------------------------------------------------

def test_5_always_in_scope():
    cat = {999: "Vehicle.OtherPath"}
    # bad item in cms-fleet-v4 (ALWAYS_IN_SCOPE, no CURRENT_BUILD)
    # bad item in some-other-base (out of scope)
    items = [
        {"pk": "DECODER#cms-fleet-v4#1",
         "sk": "SIGNAL_DECODER#Vehicle.Speed",
         "signalId": 999, "fullyQualifiedName": "Vehicle.Speed"},
        {"pk": "DECODER#some-other-base#1",
         "sk": "SIGNAL_DECODER#Vehicle.Speed",
         "signalId": 999, "fullyQualifiedName": "Vehicle.Speed"},
    ]
    sc = scope(items, [], [])
    assert "cms-fleet-v4" in sc.bases_in_scope
    assert "some-other-base" in sc.bases_out_of_scope

    findings = check_bases(items, sc, cat)
    partitions = {f.partition for f in findings}
    assert "cms-fleet-v4" in partitions
    assert "some-other-base" not in partitions


# ---------------------------------------------------------------------------
# Test 6 — vehicle naming a base with no partition → named_missing; ok True
# ---------------------------------------------------------------------------

def test_6_named_missing():
    items = [{"pk": "DECODER#cms-fleet-v3#1", "sk": "CURRENT_BUILD", "syncId": "x"}]
    vehicle_rows = [{"decoderManifestRef": "cms-custom-v9"}]
    report = run_all(items, [], vehicle_rows, CATALOG_PRE_ROWS, BY_ID)
    assert "cms-custom-v9" in report.scope.named_missing
    assert report.ok


# ---------------------------------------------------------------------------
# Test 7 — new snapshot carrying retired id 50 under its new path → finding
# ---------------------------------------------------------------------------

def test_7_retired_id_in_new_snapshot():
    snap = "cms-fleet-v3@newsnap0abc"
    pk = f"DECODER#{snap}#1"
    items = _base_items_post() + [
        {"pk": pk, "sk": "MANIFEST"},
        {"pk": pk, "sk": "SIGNAL_NAME#00066",  "signalId": 66,   "fullyQualifiedName": "Vehicle.Speed"},
        # id 50 (retired) under its NEW path — forbidden
        {"pk": pk, "sk": "SIGNAL_NAME#00050",  "signalId": 50,
         "fullyQualifiedName": "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature"},
        {"pk": pk, "sk": "SIGNAL_NAME#00257",  "signalId": 257,
         "fullyQualifiedName": "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature"},
        {"pk": pk, "sk": "SIGNAL_NAME#01350",  "signalId": 1350,
         "fullyQualifiedName": "Vehicle.CMS.StoredDataUploadRequest"},
    ]
    cat, _ = catalog_map(CATALOG_POST_ROWS)
    sc = scope(items, [], [])
    findings = check_snapshots(items, sc, cat, BY_ID)
    retired = [f for f in findings if "retired ID" in f.reason]
    assert len(retired) == 1, findings
    assert retired[0].partition == snap


# ---------------------------------------------------------------------------
# Test 8 — catalog half renamed → state mixed and a finding
# ---------------------------------------------------------------------------

def test_8_mixed_catalog_state():
    # 257 on new path, 1350 still on old path
    catalog_mixed_rows = [
        {"signal_id": 66,   "vss_path": "Vehicle.Speed",                                                     "signal_group": "g", "signal_name": "Speed"},
        {"signal_id": 257,  "vss_path": "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature",     "signal_group": "g", "signal_name": "Temperature"},
        {"signal_id": 1350, "vss_path": OLD_CMS_UPLOAD,                               "signal_group": "g", "signal_name": "StoredDataUploadRequest"},
    ]
    report = run_all([], [], [], catalog_mixed_rows, BY_ID)
    assert report.state == "mixed"
    assert len(report.findings) >= 1
    assert not report.ok


# ---------------------------------------------------------------------------
# Test 9 — signalId normalisation: "66" and 66 both work
# ---------------------------------------------------------------------------

def test_9_signal_id_normalisation():
    pk = "DECODER#cms-fleet-v3#1"
    cat = {66: "Vehicle.Speed"}
    items_str = [{"pk": pk, "sk": "SIGNAL_DECODER#Vehicle.Speed",
                  "signalId": "66", "fullyQualifiedName": "Vehicle.Speed"}]
    items_int = [{"pk": pk, "sk": "SIGNAL_DECODER#Vehicle.Speed",
                  "signalId": 66,  "fullyQualifiedName": "Vehicle.Speed"}]
    sc_str = scope(items_str, [], [])
    sc_int = scope(items_int, [], [])
    assert check_bases(items_str, sc_str, cat) == []
    assert check_bases(items_int, sc_int, cat) == []


# ---------------------------------------------------------------------------
# Architect additions (prompt 124): snapshot item signalId vs sort key; empty catalog path
# ---------------------------------------------------------------------------

def test_10_snapshot_item_signal_id_must_match_sort_key():
    snap = "cms-fleet-v3@abc123def456"
    pk = f"DECODER#{snap}#1"
    items = _base_items_pre() + [
        {"pk": pk, "sk": "SIGNAL_NAME#00066", "signalId": 67, "fullyQualifiedName": "Vehicle.Speed"},
        {"pk": pk, "sk": "SIGNAL_NAME#00257", "fullyQualifiedName": OLD_COOLANT},
    ]
    cat, _ = catalog_map(CATALOG_PRE_ROWS)
    findings = check_snapshots(items, scope(items, [], []), cat, BY_ID)
    assert sum("disagrees with the sort key" in f.reason for f in findings) == 2, findings


def test_11_catalog_row_with_empty_path_is_skipped():
    cat, findings = catalog_map([
        {"signal_id": 66, "vss_path": "Vehicle.Speed"},
        {"signal_id": 66, "vss_path": ""},
        {"signal_id": None, "vss_path": "Vehicle.X"},
    ])
    assert cat == {66: "Vehicle.Speed"} and findings == []


# ---------------------------------------------------------------------------
# Review g3a cycle 1 (C2): each D8 scope rule brings a base into scope on its own
# ---------------------------------------------------------------------------

def _bad_base(base):
    # One SIGNAL_DECODER item whose signalId names another path: a finding whenever the base is in scope.
    return {"pk": f"DECODER#{base}#1", "sk": "SIGNAL_DECODER#Vehicle.Speed",
            "signalId": 1350, "fullyQualifiedName": "Vehicle.Speed"}


CAT_SCOPE = {66: "Vehicle.Speed", 1350: OLD_CMS_UPLOAD}


@pytest.mark.parametrize("rule", ["model", "vehicle", "current_build", "snapshot_base"])
def test_12_each_scope_rule_alone(rule):
    base = "meridian-test-v1"
    items = [_bad_base(base), _bad_base("control-base-v1")]
    models, vehicles = [{"decoderManifestRef": "other"}], [{"decoderManifestRef": ""}]
    if rule == "model":
        models.append({"decoderManifestRef": base})
    elif rule == "vehicle":
        vehicles.append({"decoderManifestRef": base})
    elif rule == "current_build":
        items.append({"pk": f"DECODER#{base}#1", "sk": "CURRENT_BUILD", "syncId": f"{base}@snap"})
    else:
        items.append({"pk": f"DECODER#{base}@snapone#1", "sk": "MANIFEST"})
    sc = scope(items, models, vehicles)
    assert base in sc.bases_in_scope
    assert "control-base-v1" in sc.bases_out_of_scope
    parts = {f.partition for f in check_bases(items, sc, CAT_SCOPE)}
    assert parts == {base}, parts


def test_13_always_in_scope_base_absent_is_listed_not_read():
    sc = scope([], [], [])
    assert sc.bases_in_scope == set()
    assert set(sc.named_missing) == set(ALWAYS_IN_SCOPE)


# ---------------------------------------------------------------------------
# Review g3a cycle 1 (W1): branches of the base and snapshot checks
# ---------------------------------------------------------------------------

SNAP = "cms-fleet-v3@abc123def456"
SNAP_PK = f"DECODER#{SNAP}#1"


def _snap(*rows):
    return [{"pk": SNAP_PK, "sk": f"SIGNAL_NAME#{sid:05d}", "signalId": sid, "fullyQualifiedName": n} for sid, n in rows]


def test_14_unchanged_id_must_equal_catalog():
    cat, _ = catalog_map(CATALOG_PRE_ROWS)
    items = _snap((66, "Vehicle.SpeedOld"))
    f = check_snapshots(items, scope(items, [], []), cat, BY_ID)
    assert [(x.partition, x.reason) for x in f] == [(SNAP, "catalog names 'Vehicle.Speed'")]


def test_15_unchanged_id_not_in_catalog():
    cat, _ = catalog_map(CATALOG_PRE_ROWS)
    items = _snap((4242, "Vehicle.Nope"))
    f = check_snapshots(items, scope(items, [], []), cat, BY_ID)
    assert [(x.partition, x.reason) for x in f] == [(SNAP, "ID 4242 not in catalog")]


def test_16_changed_id_under_neither_path():
    cat, _ = catalog_map(CATALOG_PRE_ROWS)
    items = _snap((1350, "Vehicle.Elsewhere.Upload"))
    f = check_snapshots(items, scope(items, [], []), cat, BY_ID)
    assert [(x.partition, x.reason) for x in f] == [(SNAP, "neither old nor new path")]


def test_17_retired_id_under_old_path_in_new_snapshot_is_mixed():
    cat, _ = catalog_map(CATALOG_POST_ROWS)
    items = _snap((257, "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature"),
                  (50, OLD_RETIRED_COOLANT))
    f = check_snapshots(items, scope(items, [], []), cat, BY_ID)
    assert len(f) == 1 and f[0].partition == SNAP and "mixed snapshot" in f[0].reason, f


def test_18_base_item_id_not_in_catalog():
    items = [{"pk": "DECODER#cms-fleet-v3#1", "sk": "SIGNAL_DECODER#Vehicle.New.Thing",
              "signalId": 4242, "fullyQualifiedName": "Vehicle.New.Thing"}]
    f = check_bases(items, scope(items, [], []), CAT_SCOPE)
    assert [(x.partition, x.reason) for x in f] == [("cms-fleet-v3", "ID 4242 not in catalog")]


def test_19_catalog_id_with_two_paths():
    _cat, f = catalog_map([{"signal_id": 66, "vss_path": "Vehicle.Speed"}, {"signal_id": "66", "vss_path": "Vehicle.X"}])
    assert len(f) == 1 and "66" in f[0].reason, f


# ---------------------------------------------------------------------------
# Review g3a cycle 1 (W2): a changing ID on a third path is a finding
# ---------------------------------------------------------------------------

def test_20_changing_id_on_third_path():
    rows = [dict(r) for r in CATALOG_PRE_ROWS]
    for r in rows:
        if r["signal_id"] == 1350:
            r["vss_path"] = "Vehicle.Operator.Moved"
    report = run_all([], [], [], rows, BY_ID)
    assert report.counts["other"] == 1
    assert any("neither the old" in f.reason and f.sk == "signal_id=1350" for f in report.findings)
    assert not report.ok
