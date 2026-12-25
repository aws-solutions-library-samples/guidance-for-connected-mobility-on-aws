"""Spec 2026-12-07-vss-6-1-signal-alignment D4/D10 invariants on the shipped catalog seed (Groups 3C C1.2, 3D.2a D2.1).

The seed is the post-cleanup catalog (spec D10, ``cleanup-6.1.json``): the 68 retired IDs' rows and the two
``alias_new`` rows are alias rows of their canonical; the 7 rows without an ID have theirs; units, unit fixes and
ranges are applied; every renames old path has moved; ``emit_json_field`` sits on each merged canonical and the two ``alias_new`` canonicals.

- Every kept ID's row carries its new path; no row carries any renames old path.
- Against the pre-rename seed (``PRE_RENAME_REF``, the integration merge; skipped where that commit isn't in the repo,
  e.g. an archive copy): rows keyed ``(signal_group, signal_name)`` are the same set plus the default OBD block's,
  and each row equals its pre-rename row except the attributes D10/D9 change, each equal to what the overlay, the
  renames and the retired IDs say (computed here, not by the spec folder's generator).
- Every renames value is a seed path; no renames key is.
- Location routing doesn't move: the IDs under a location prefix (old and new forms) are the same before and after,
  and equal ``fwe_lake.yaml``'s ``location_signal_ids``.
- ``seed_signal_catalog.EVENT_CONTRACT_SIGNALS`` agrees with the seed's row per name (``vss_path``, ``signal_id``).
- No row's ``signal_id`` is retired; every ``json_field`` and ``alternate_json_fields`` entry names one signal ID;
  ``emit_json_field`` is set exactly on the 56 merged canonicals and 305/263 (``alias_new``, review g3d2 C1), with
  the overlay's value; an ID with more than one ``json_field`` carries one, and 305 emits ``misfire_count``.
- Group 3D.1 D1.2 (spec D9): the seed's ``fwe-obd`` rows are the default OBD block's catalog rows; against the
  pre-rename seed exactly the block's new rows are added, and stage 4's ten gain only the block's range.
- Group 3D.4 U3b (spec D11): the rows of the ``value-maps-6.1.json`` IDs store the mapped VSS value (140/271 string,
  no range; 181/189/192/194 percent over the map's images); their ``actuator`` blocks keep the CMS command range.
"""
from __future__ import annotations

import ast
import csv
import functools
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

_SCRIPTS = Path(__file__).resolve().parents[1]
_REPO = _SCRIPTS.parents[1]
sys.path.insert(0, str(_SCRIPTS))

from _lib import obd_block, vss_paths  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _vss_units  # noqa: E402

SEED = _SCRIPTS / "signal_catalog_seed.json"
SEED_REL = "deployment/scripts/signal_catalog_seed.json"
PRE_RENAME_REF = "433542e55bc953fc5c334f4c2d554006f30b2512"  # wip/vss-retire-integration merge, before C1.1
LOCATION_PREFIXES_OLD = ("Vehicle.CurrentLocation.", "Vehicle.Fleet.Geofence.Center.")
# Pinned, not derived from the renames file under test: a rename out of a location prefix must fail (review g3c1 S1).
LOCATION_PREFIXES_NEW = ("Vehicle.CMS.Fleet.Geofence.Center.",)
OVERLAY = _SCRIPTS.parent / "config" / "vss" / "cleanup-6.1.json"
# cleanup.md "IDs for the rows without one" (approved at T2.2): the new rows' paths. Pinned: no config file carries them.
NEW_ID_PATHS = {
    "1400": "Vehicle.CMS.Chassis.SuspensionTravel",
    "1401": "Vehicle.CMS.Chassis.WheelVibration",
    "1402": "Vehicle.CMS.EV.BatteryCoolantTemp",
    "1403": "Vehicle.Powertrain.CombustionEngine.DieselExhaustFluid.Level",
    "1404": "Vehicle.CMS.Engine.StarterMotorStatus",
    "1405": "Vehicle.CMS.HVAC.ACPressure",
    "1406": "Vehicle.ADAS.ObstacleDetection.Front.Center.TimeGap",
}
# alternate_json_fields that resolved to two IDs (cleanup.md "Also worth a look"): each stays only on rows of the ID
# that owns the field (its json_field row and emit_json_field: 193 seatbeltStatus via 12's bodySeatbeltStatus row,
# 287 seatbelt).
ALT_OWNER = {"bodySeatbeltStatus": "193", "seatbeltStatus": "193", "seatbelt": "287"}
CANON_COLS = ("data_type", "unit", "min_value", "max_value")


def _key(row):
    return (row.get("signal_group"), row.get("signal_name"))


def _sid(row):
    v = row.get("signal_id")
    return None if v is None else str(v)


@pytest.fixture(scope="module")
def seed():
    return json.loads(SEED.read_text())


@pytest.fixture(scope="module")
def tables():
    renames = vss_paths.load_renames()
    retired = vss_paths.load_retired_ids()
    by_id = vss_paths.load_renames_by_id(renames=renames, retired=retired)
    # Since T3.9 every rename applies (kept_renames() is gone): each ID in by_id carries its new path.
    return renames, retired, by_id, renames


@pytest.fixture(scope="module")
def overlay():
    return json.loads(OVERLAY.read_text())


@pytest.fixture(scope="module")
def pre_rename():
    r = subprocess.run(["git", "-C", str(_REPO), "show", f"{PRE_RENAME_REF}:{SEED_REL}"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip(f"{PRE_RENAME_REF[:9]} not in this repository (archive copy?)")
    return json.loads(r.stdout)


def test_kept_ids_carry_new_paths(seed, tables):
    _, retired, by_id, kept = tables
    bad = []
    for row in seed:
        sid = _sid(row)
        if sid in by_id and by_id[sid]["old"] in kept and row.get("vss_path") != by_id[sid]["new"]:
            # alias rows (alias_of_signal_id set) carry their primary's path, which is the same ID's new path
            bad.append((sid, row.get("signal_name"), row.get("vss_path"), by_id[sid]["new"]))
    assert not bad, bad[:5]


def test_no_renames_old_path_in_seed(seed, tables):
    """Kept and retired IDs' old paths alike (D2.1 moved the retired ones and kept 175's held one)."""
    renames = tables[0]
    left = sorted({row["vss_path"] for row in seed if row.get("vss_path") in renames})
    assert not left, left[:5]


_RANGE = ("min_value", "max_value")


def _block_catalog_rows():
    """{(signal_group, signal_name): row} for the default OBD block, as classify.obd_block_row (spec folder)."""
    out = {}
    for s in obd_block.load_block()["signals"]:
        r = {"data_type": s["dataType"], "signal_group": "OBD", "signal_id": str(s["signalId"]),
             "signal_name": s["fullyQualifiedName"][len("Vehicle."):], "source": "fwe-obd", "status": "active",
             "unit": s["unit"], "vss_path": s["fullyQualifiedName"], "min_value": s["min"], "max_value": s["max"]}
        out[_key(r)] = r
    return out


def _bound(x):
    """A range bound in the seed's representation: a JSON string, without a float's trailing .0 (item 8 of D2.1)."""
    x = float(x)
    return str(int(x)) if x.is_integer() else repr(x)


def _expected_post_cleanup(pre_rows, overlay, renames, retired):
    """{key: row} the seed must hold for each pre-rename row, from the overlay, the renames and the retired IDs."""
    units, fixes, ranges = overlay["units"], overlay["unit_fixes"], overlay["ranges"]
    emit = {str(k): v for k, v in overlay["emit_json_field"].items()}
    alias_new = {k: str(v) for k, v in overlay["alias_new"].items()}
    new_ids = {k: str(v) for k, v in overlay["new_ids"].items()}
    primary = {_sid(r): r for r in pre_rows if _sid(r) and not r.get("alias_of_signal_id")}

    def path(r):
        p = r.get("vss_path")
        return renames.get(p, p)

    def kstr(r):
        return f"{r['signal_group']}|{r['signal_name']}"

    def canon(cid):
        c = primary[cid]
        a = {col: c.get(col) for col in CANON_COLS}
        a["unit"] = fixes.get(kstr(c), a["unit"]) or units.get(kstr(c), a["unit"])
        if kstr(c) in ranges:
            a["min_value"], a["max_value"] = (_bound(v) for v in ranges[kstr(c)])
        a["vss_path"] = path(c)
        return a

    out = {}
    for b in pre_rows:
        e, sid, ks = dict(b), _sid(b), kstr(b)
        cid = retired.get(sid) if sid and not b.get("alias_of_signal_id") else alias_new.get(ks)
        if cid:                                        # merged or alias_new: one signal with the canonical
            e["signal_id"] = e["alias_of_signal_id"] = cid
            for col, v in canon(cid).items():
                if v is None:
                    e.pop(col, None)
                else:
                    e[col] = v
        elif ks in new_ids:
            e["signal_id"], e["vss_path"] = new_ids[ks], NEW_ID_PATHS[new_ids[ks]]
        elif b.get("alias_of_signal_id"):              # one of the 7 JSON alias rows: follows its primary's range
            pk = kstr(primary[str(b["alias_of_signal_id"])])
            if pk in ranges:
                e["min_value"], e["max_value"] = (_bound(v) for v in ranges[pk])
            e["vss_path"] = path(b)
        else:
            e["unit"] = fixes.get(ks, e.get("unit"))
            if ks in ranges:
                e["min_value"], e["max_value"] = (_bound(v) for v in ranges[ks])
            if e.get("vss_path"):
                e["vss_path"] = path(b)
            if sid in emit:
                e["emit_json_field"] = emit[sid]
            if e["unit"] is None:
                e.pop("unit")
        if ks in units and not e.get("unit") and not cid:
            e["unit"] = units[ks]
        if e.get("alternate_json_fields"):
            alts = [a for a in e["alternate_json_fields"] if ALT_OWNER.get(a, _sid(e)) == _sid(e)]
            if alts:
                e["alternate_json_fields"] = alts
            else:
                e.pop("alternate_json_fields")
        out[(b.get("signal_group"), b.get("signal_name"))] = e
    return out


def test_rows_equal_pre_rename_except_cleanup(seed, pre_rename, tables, overlay):
    """Rows equal their pre-rename row except what D10 (overlay, renames, retired IDs) changes. D1.2 adds exactly
    the OBD block's rows that weren't there, and on stage 4's ten (already there) only the block's min/max_value."""
    renames, retired = tables[0], tables[1]
    block = _block_catalog_rows()
    before = {_key(r): r for r in pre_rename}
    after = {_key(r): r for r in seed}
    assert len(before) == len(pre_rename) and len(after) == len(seed), "keys must be unique"
    added = set(after) - set(before) - set(_LATER_ADDED)
    assert set(before) <= set(after), sorted(set(before) - set(after))[:5]
    assert added == set(block) - set(before), sorted(added ^ (set(block) - set(before)))[:5]
    for k in added:
        assert after[k] == block[k], k
    for k, row in _LATER_ADDED.items():
        assert k not in before and after.get(k) == row, (k, after.get(k))
    ranged = set(block) & set(before)
    assert {int(before[k]["signal_id"]) for k in ranged} == set(obd_block.STAGE4_ROWS)
    want = _expected_post_cleanup(pre_rename, overlay, renames, retired)
    diffs = []
    for k in before:
        w = _with_later_edits(k, want[k])
        if k in ranged:
            if any(f in before[k] for f in _RANGE):
                diffs.append((k, "stage-4 row had a range before the block's"))
            w.update({f: block[k][f] for f in _RANGE})
        if after[k] != w:
            diffs.append((k, {c: (after[k].get(c), w.get(c)) for c in set(after[k]) | set(w)
                              if after[k].get(c) != w.get(c)}))
    assert not diffs, diffs[:5]


# Edits made after D10 on purpose, review g3d3a cycle 1 (VSS 6.1 3D.3a): W2 gives 1406 the DBC-decoded row shape of a
# collected ID (frame 321 FollowingTimeGap, 0x141, 100 ms); S5 moves safety.tailgating's event_ref from 112's alias row
# to 1406, adds the two lateral rules to 127, and restates 1406's description as the headway gap. 3D.4 U7 moves 112's
# primary row to the frame it decodes (446 ADASFollowingDistance, 0x1BE). A value of None removes the attribute.
# Nothing else is forgiven.
_LATER_EDITS = {
    ("ADAS", "FollowingDistance"): {
        "status": "active", "source": "dbc", "can_id": "0x141", "cycle_ms": "100",
        "event_refs": ["safety.tailgating"],
        "description": "Headway time gap to the vehicle ahead from forward radar (the two-second rule)",
    },
    ("safety", "LateralG"): {
        "event_refs": ["safety.lane_departure", "safety.drowsy_driving", "safety.unsafe_lane_change"],
    },
    ("safety", "Safety_FollowingDistance"): {"event_refs": None},
    ("safety", "FollowingDistance"): {"can_id": "0x1BE"},
    # Critical events stage 2 fix group B2: wheel vibration 1401 is decoded from frame 460 WheelVibration (0x1CC, 100 ms).
    ("Chassis", "WheelVibration"): {"can_id": "0x1CC", "cycle_ms": "100", "source": "dbc", "status": "active"},
}

# Rows added after D10 on purpose, each pinned whole. Critical events stage 2 D10 (T6.1): crash input 1407, decoded
# from frame 459 CrashStatus (0x1CB, 100 ms). Nothing else may be added outside the OBD block.
_LATER_ADDED = {
    ("Safety", "CrashDetected"): {
        "can_id": "0x1CB", "cycle_ms": "100", "data_type": "boolean",
        "description": "Crash detected by the restraint controller; latched until the car clears it",
        "json_field": "crash_detected", "max_value": "1", "min_value": "0", "signal_group": "Safety",
        "signal_id": "1407", "signal_name": "CrashDetected", "source": "dbc", "status": "active", "unit": "bool",
        "vss_path": "Vehicle.CMS.Safety.CrashDetected",
    },
}


# Edits after 3D.4's value conversion, in the converted unit: 267 is VSS CurrentPower, the battery's signed power
# (negative while driving, D11 "267's meaning", U5), so its minimum is the maximum's negative (review g3d4a S3).
_POST_CONVERSION_EDITS = {
    ("ev_charging", "ChargeRate"): {"min_value": "-350000"},
}


def _with_later_edits(key, row: dict) -> dict:
    """``row`` with _LATER_EDITS applied, then 3D.4 U4a's value conversion (spec D11): a row of a conversions-6.1.json
    ID carries ``to_unit`` and its converted range (_vss_units.converted_row; test_vss_thresholds_units.py), then
    _POST_CONVERSION_EDITS."""
    out = dict(row)
    for col, v in _LATER_EDITS.get(key, {}).items():
        if v is None:
            out.pop(col, None)
        else:
            out[col] = v
    if str(out.get("signal_id")) in _CONVERSIONS:
        out = _vss_units.converted_row(out)
    if str(out.get("signal_id")) in _VALUE_MAPS:
        out = _value_mapped_row(out)
    out.update(_POST_CONVERSION_EDITS.get(key, {}))
    return out


_CONVERSIONS = _vss_units.conversions()
VALUE_MAPS_PATH = _SCRIPTS.parent / "config" / "vss" / "value-maps-6.1.json"
_VALUE_MAPS = {k: v for k, v in json.loads(VALUE_MAPS_PATH.read_text()).items() if isinstance(v, dict)}


@functools.lru_cache(maxsize=None)
def _vss_csv_rows() -> dict:
    """Read on first use, not at import: offline with no cache only these tests fail, not collection (review p415 S2)."""
    with _vss_units.vss_csv_path().open() as fh:
        return {r["Signal"]: r for r in csv.DictReader(fh)}




def _value_mapped_row(row: dict) -> dict:
    """3D.4 U3b (spec D11): a row of a value-maps-6.1.json ID stores the mapped VSS value, so it carries the VSS type.
    An all-string map: ``data_type`` string, no range, unit kept. A numeric map: unit from the VSS 6.1 CSV, range the
    map's images (min..max of the mapped values). The ``actuator`` block is untouched: commands carry CMS integers."""
    vm = _VALUE_MAPS[str(row["signal_id"])]
    images = list(vm["map"].values())
    out = dict(row)
    if all(isinstance(v, str) for v in images):
        out["data_type"] = "string"
        out.pop("min_value", None)
        out.pop("max_value", None)
    else:
        assert all(isinstance(v, int) for v in images), vm
        out["unit"] = _vss_csv_rows()[vm["vss_path"]]["Unit"]
        out["min_value"], out["max_value"] = _bound(min(images)), _bound(max(images))
    return out


def test_cleanup_counts(seed, pre_rename, tables, overlay):
    """68 retired rows + 2 alias_new become alias rows (77 with the 7 JSON pairs); 7 new IDs."""
    retired = tables[1]
    assert {str(k): str(v) for k, v in overlay["merges"].items()} == retired
    assert len(retired) == 68 and len(overlay["alias_new"]) == 2 and len(overlay["new_ids"]) == 7
    pre_alias = sum(1 for r in pre_rename if r.get("alias_of_signal_id"))
    assert sum(1 for r in seed if r.get("alias_of_signal_id")) == pre_alias + 68 + 2
    assert {_sid(r) for r in seed} >= set(NEW_ID_PATHS)


def test_no_row_has_a_retired_id(seed, tables):
    retired = tables[1]
    assert not [(_key(r), _sid(r)) for r in seed if _sid(r) in retired]


def test_emit_json_field_exactly_on_the_canonicals(seed, overlay):
    emit = {str(k): v for k, v in overlay["emit_json_field"].items()}
    assert len(emit) == 58
    assert {str(v) for v in overlay["alias_new"].values()} == {"305", "263"} <= set(emit)
    assert emit["305"] == "misfire_count" and emit["263"] == "fuel_pressure"
    got = {}
    for r in seed:
        if "emit_json_field" in r:
            assert not r.get("alias_of_signal_id"), _key(r)
            assert isinstance(r["emit_json_field"], str), _key(r)
            assert _sid(r) not in got, ("two rows carry emit_json_field", _sid(r))
            got[_sid(r)] = r["emit_json_field"]
    assert got == emit
    fields = {}
    for r in seed:
        if r.get("json_field"):
            fields.setdefault(_sid(r), set()).add(r["json_field"])
    assert not {i: f for i, f in got.items() if f not in fields.get(i, ())}
    # review g3d2 C1: an ID whose rows carry two fields emits one by emit_json_field, not by its alias row; the
    # six pre-D10 `_JsonAlias` pairs are the exemption, and they are exactly these
    by_id = {}
    for r in seed:
        by_id.setdefault(_sid(r), []).append(r)
    two = sorted((i for i, f in fields.items() if len(f) > 1 and i not in got), key=int)
    assert two == ["130", "156", "158", "162", "166", "170"]
    for i in two:
        prim = [r for r in by_id[i] if not r.get("alias_of_signal_id")]
        alias = [r for r in by_id[i] if r.get("alias_of_signal_id")]
        assert len(prim) == 1 and [r["signal_name"] for r in alias] == [prim[0]["signal_name"] + "_JsonAlias"], i


def test_renames_values_are_seed_paths_and_keys_are_not(seed, tables):
    renames = tables[0]
    paths = {r.get("vss_path") for r in seed}
    assert not [v for v in renames.values() if v not in paths]
    assert not [k for k in renames if k in paths]


def _location_ids(rows, prefixes):
    return {_sid(r) for r in rows if _sid(r) and isinstance(r.get("vss_path"), str)
            and r["vss_path"].startswith(prefixes)}


def test_location_ids_unchanged_and_match_lake_writer(seed, tables):
    prefixes = LOCATION_PREFIXES_OLD + LOCATION_PREFIXES_NEW
    lake = yaml.safe_load((_REPO / "deployment/config/fwe_lake.yaml").read_text())
    want = {str(i) for i in lake["location_signal_ids"]}
    assert _location_ids(seed, prefixes) == want
    # The lake writer's prefix list covers each form (spec D8: old or new prefix).
    assert set(prefixes) <= set(lake["location_signal_prefixes"])


def test_location_ids_unchanged_against_pre_rename(seed, pre_rename, tables):
    assert _location_ids(pre_rename, LOCATION_PREFIXES_OLD) == _location_ids(seed, LOCATION_PREFIXES_OLD + LOCATION_PREFIXES_NEW)


def _event_contract_signals():
    tree = ast.parse((_SCRIPTS / "seed_signal_catalog.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "EVENT_CONTRACT_SIGNALS" for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError("EVENT_CONTRACT_SIGNALS not found")


def test_event_contract_signals_agree_with_seed(seed):
    by_name = {}
    for r in seed:
        by_name.setdefault(r.get("signal_name"), []).append(r)
    bad = []
    for name, sid, _g, _d, _jf, _dt, _u, vss in _event_contract_signals():
        rows = by_name.get(name, [])
        if not any(r.get("vss_path") == vss and _sid(r) == str(sid) for r in rows):
            bad.append((name, sid, vss, [(r.get("vss_path"), _sid(r)) for r in rows]))
    assert not bad, bad[:5]


def test_each_json_field_names_one_signal_id(seed):
    """Each json_field and alternate_json_fields entry maps to one signal ID (review T1.5 C1; D2.1 item 7)."""
    ids = {}
    for r in seed:
        sid = _sid(r)
        if not sid:
            continue
        for jf in [r.get("json_field")] + list(r.get("alternate_json_fields") or []):
            if jf:
                ids.setdefault(jf, set()).add(sid)
    assert not {jf: s for jf, s in ids.items() if len(s) > 1}


def test_fwe_obd_rows_equal_the_obd_block(seed):
    """By signal_id, the seed's source == "fwe-obd" rows are the block's catalog rows (path, unit, range, data
    type, and the rest of classify.obd_block_row), one each, and no other row has a block ID."""
    block = {r["signal_id"]: r for r in _block_catalog_rows().values()}
    obd = [r for r in seed if r.get("source") == "fwe-obd"]
    by_id = {_sid(r): r for r in obd}
    assert len(by_id) == len(obd), "one fwe-obd row per signal_id"
    assert set(by_id) == set(block), sorted(set(by_id) ^ set(block))[:5]
    for i, want in block.items():
        assert by_id[i] == want, (i, by_id[i], want)
        assert "json_field" not in by_id[i]
    others = {_sid(r) for r in seed if r.get("source") != "fwe-obd"} & set(block)
    assert not others, sorted(others)[:5]


# ── Review g3d3a cycle 1 W2 / S5: decoded IDs are collectable; tailgating's refs follow 1406 ────────────────────

#: Decoded paths whose catalog row may lack status == active, with a dated reason. Empty: every one is active.
DECODED_NOT_ACTIVE_EXEMPT: dict = {}


def _decoded_paths() -> dict:
    """seed_decoder_and_campaign._SIGNAL_FQN, read with ast (importing the module calls STS)."""
    tree = ast.parse((_SCRIPTS / "seed_decoder_and_campaign.py").read_text())
    node = next(n for n in tree.body if isinstance(n, ast.Assign)
                and any(getattr(t, "id", None) == "_SIGNAL_FQN" for t in n.targets))
    return ast.literal_eval(node.value)


def test_every_decoded_path_has_an_active_catalog_row(seed):
    """A DBC-decoded ID whose primary catalog row isn't ``status: active`` is left out of seed_campaigns_table's
    default signalsToCollect, so FWE cars never upload it (review g3d3a W2, 1406). Mutant: 1406 without status ->
    caught."""
    by_path: dict = {}
    for r in seed:
        if not r.get("alias_of_signal_id"):
            by_path.setdefault(r.get("vss_path"), []).append(r)
    fqn = _decoded_paths()
    assert len(fqn) >= 200
    bad = sorted((name, path, [(_sid(r), r.get("status")) for r in by_path.get(path, [])])
                 for name, path in fqn.items()
                 if name not in DECODED_NOT_ACTIVE_EXEMPT
                 and (not by_path.get(path) or any(r.get("status") != "active" for r in by_path[path])))
    assert not bad, bad


def test_1406_row_is_shaped_like_a_decoded_row(seed):
    """1406 decodes frame 321 (0x141) FollowingTimeGap every 100 ms, like 112's primary row's collection fields."""
    (row,) = [r for r in seed if _sid(r) == "1406"]
    assert {k: row.get(k) for k in ("status", "source", "can_id", "cycle_ms", "json_field")} == {
        "status": "active", "source": "dbc", "can_id": "0x141", "cycle_ms": "100", "json_field": "following_distance"}
    assert "time gap" in row["description"].lower() and "collision" not in row["description"].lower()


def test_event_refs_follow_the_rules(seed):
    """S5: safety.tailgating reads 1406 (not 112); the two lateral rules read 127."""
    refs = {}
    for r in seed:
        for e in r.get("event_refs") or []:
            refs.setdefault(e, set()).add(_sid(r))
    assert refs["safety.tailgating"] == {"1406"}
    assert {"127"} <= refs["safety.drowsy_driving"] and {"127"} <= refs["safety.unsafe_lane_change"]


# ── 3D.4 U3b (spec D11): the value-map IDs' rows carry the stored VSS type; commands stay CMS integers ─────────────

def test_value_map_rows_carry_the_vss_type(seed):
    """Every row (primary and alias) of a value-maps-6.1.json ID stores what the processor writes: 140/271 strings with
    no range, 181/189/192/194 percent over the map's images. Each ``actuator`` keeps the CMS command range: its
    min/max are the map's keys (271's boolean has none). Mutants: one row left integer -> caught; an actuator range
    0-100 -> caught."""
    assert set(_VALUE_MAPS) == {"140", "181", "189", "192", "194", "271"}
    by_id: dict = {}
    for r in seed:
        by_id.setdefault(_sid(r), []).append(r)
    bad = []
    for sid, vm in _VALUE_MAPS.items():
        rows = by_id.get(sid, [])
        assert rows, sid
        images, keys = list(vm["map"].values()), sorted(int(k) for k in vm["map"])
        string = all(isinstance(v, str) for v in images)
        for r in rows:
            if string:
                if r.get("data_type") != "string" or "min_value" in r or "max_value" in r:
                    bad.append((sid, r["signal_name"], r.get("data_type"), r.get("min_value"), r.get("max_value")))
            elif (r.get("data_type") != "integer" or r.get("unit") != _vss_csv_rows()[vm["vss_path"]]["Unit"]
                  or (r.get("min_value"), r.get("max_value")) != (_bound(min(images)), _bound(max(images)))):
                bad.append((sid, r["signal_name"], r.get("data_type"), r.get("unit"), r.get("min_value"),
                            r.get("max_value")))
            a = r.get("actuator")
            if a is None:
                continue
            if a.get("valueType") == "boolean":
                if keys != [0, 1] or "min" in a or "max" in a:
                    bad.append((sid, r["signal_name"], "actuator", a))
            elif (a.get("valueType"), a.get("min"), a.get("max")) != ("integer", str(keys[0]), str(keys[-1])):
                bad.append((sid, r["signal_name"], "actuator", a))
    assert not bad, bad
