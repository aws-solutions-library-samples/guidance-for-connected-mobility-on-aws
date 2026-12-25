"""T3.4 rows (today's IDs, PSI/°F) against the tuned VSS rules, position by position.

Review g5 cycle 2 C1 (prompt 125): pooled "the value appears somewhere" checks let a changed threshold, wheel
pairing, comparator direction or timing through. This test re-keys each seeded row the way the VSS 6.1 migration
will (67→196, 69→199, 72→202, 74→205, 50→257), converts every number with `vss-conversions.json` (window
differences by the factor only, levels and valid ranges affinely) and compares it with `stage1-rules.vss.json` in
order: row, form, label, conjunct, operands, window, operator; values within 0.5 (valid ranges within 2.0: 80 PSI is
551.6 kPa against 550); timings, `max_interval_ms`, units after conversion and `requires_engine` exactly. Ported from
the cycle 2 reviewer's `structural_check.py`.
"""
import hashlib
import json
import os
import re
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
import seed_critical_events as sut  # noqa: E402

# The seeded VSS rows, captured before the fixture below swaps ROWS for PRE_VSS_ROWS (stage 2b checks, T6.5b).
_VSS_ROWS = sut.ROWS


@pytest.fixture(autouse=True)
def _pre_vss_rows(monkeypatch):
    """This file pins the v0.5.x rows (PRE_VSS_ROWS) and runs them against a pre-VSS catalog. The seeded VSS rows
    (ROWS) are pinned in test_seed_critical_events_vss.py (VSS spec T3.10, prompt 286)."""
    monkeypatch.setattr(sut, "ROWS", sut.PRE_VSS_ROWS)

_RULES = os.path.abspath(os.path.join(_HERE, "..", "..", "..", "modules", "flink", "src", "test", "resources",
                                      "critical-events", "rules"))
REKEY = {67: 196, 69: 199, 72: 202, 74: 205, 50: 257}
UNIT_AFTER = {"PSI": "kPa", "°F": "Celsius", "mph": "km/h"}
TOL, RANGE_TOL = 0.5, 2.0
TERM = re.compile(r"(?:(prev_last_window_avg|last_window_avg)\(signal\((\d+)\), (\d+)\) - "
                  r"(prev_last_window_avg|last_window_avg)\(signal\((\d+)\), (\d+)\)|"
                  r"(last_window_avg)\(signal\((\d+)\), (\d+)\)|signal\((\d+)\)) (>=|<=|==|<|>) ([\d.]+)$")
# Two windows of one signal compared with each other (charging_system_failed: "below the previous 60 s avg").
PAIR = re.compile(r"(prev_last_window_avg|last_window_avg)\(signal\((\d+)\), (\d+)\) (>=|<=|<|>) "
                  r"(prev_last_window_avg|last_window_avg)\(signal\((\d+)\), (\d+)\)$")


def _load(name):
    with open(os.path.join(_RULES, name), encoding="utf-8") as fh:
        return json.load(fh)


CONV = {int(k): v for k, v in _load("vss-conversions.json").items() if k != "source"}


def _conv(sid):
    return CONV.get(sid, {"factor": 1.0, "offset": 0.0})


def _parse(cond, bad):
    """Conjuncts in order; an ("or",) marker between OR groups so AND/OR placement is compared too."""
    out = []
    for gi, group in enumerate(cond.split(" OR ")):
        if gi:
            out.append(("or",))
        out.extend(_parse_and(group, bad))
    return out


def _parse_and(cond, bad):
    out = []
    for part in cond.split(" AND "):
        p = PAIR.match(part.strip())
        if p:
            out.append(("pair", p.group(1), int(p.group(2)), p.group(3), p.group(4), p.group(5), int(p.group(6)),
                        p.group(7), 0.0))
            continue
        m = TERM.match(part.strip())
        if not m:
            bad.append(f"unparsed: {part}")
            continue
        g = m.groups()
        if g[0]:
            out.append(("diff", g[0], int(g[1]), g[2], g[3], int(g[4]), g[5], g[10], float(g[11])))
        elif g[6]:
            out.append(("avg", g[6], int(g[7]), g[8], g[10], float(g[11])))
        else:
            out.append(("sig", int(g[9]), g[10], float(g[11])))
    return out


def _to_vss(t):
    if t[0] in ("or", "pair"):
        return t if t[0] == "or" else t[:2] + (REKEY.get(t[2], t[2]),) + t[3:6] + (REKEY.get(t[6], t[6]),) + t[7:]
    if t[0] == "diff":
        a, b = REKEY.get(t[2], t[2]), REKEY.get(t[5], t[5])
        return ("diff", t[1], a, t[3], t[4], b, t[6], t[7], t[8] * _conv(a)["factor"])
    if t[0] == "avg":
        s = REKEY.get(t[2], t[2])
        return ("avg", t[1], s, t[3], t[4], t[5] * _conv(s)["factor"] + _conv(s)["offset"])
    s = REKEY.get(t[1], t[1])
    return ("sig", s, t[2], t[3] * _conv(s)["factor"] + _conv(s)["offset"])


def _cmp_cond(where, c_cms, c_vss, bad):
    a = [_to_vss(t) for t in _parse(c_cms, bad)]
    b = _parse(c_vss, bad)
    if len(a) != len(b):
        bad.append(f"{where}: conjunct count {len(a)} vs {len(b)}")
        return
    for i, (x, y) in enumerate(zip(a, b)):
        if x[0] == "or" or y[0] == "or":
            if x != y:
                bad.append(f"{where}[{i}]: {x} vs {y}")
            continue
        if x[:-1] != y[:-1] or abs(x[-1] - y[-1]) > TOL:
            bad.append(f"{where}[{i}]: {x} vs {y}")


def _cmp_block(where, c, v, bad):
    if "condition" in c or "condition" in v:
        _cmp_cond(where + ".condition", c.get("condition", ""), v.get("condition", ""), bad)
    ca, va = c.get("any_of", []), v.get("any_of", [])
    if len(ca) != len(va):
        bad.append(f"{where}.any_of length {len(ca)} vs {len(va)}")
    for x, y in zip(ca, va):
        if x["label"] != y["label"]:
            bad.append(f"{where}: label {x['label']} vs {y['label']}")
        _cmp_cond(f"{where}.{x['label']}", x["condition"], y["condition"], bad)
    if c.get("hold_ms") != v.get("hold_ms"):
        bad.append(f"{where}.hold_ms: {c.get('hold_ms')} vs {v.get('hold_ms')}")
    cc, vc = c.get("clear", {}), v.get("clear", {})
    _cmp_cond(where + ".clear", cc.get("condition", ""), vc.get("condition", ""), bad)
    for k in ("hold_ms", "max_open_ms"):
        if cc.get(k) != vc.get(k):
            bad.append(f"{where}.clear.{k}: {cc.get(k)} vs {vc.get(k)}")
    ci, vi = c.get("inputs", []), v.get("inputs", [])
    if len(ci) != len(vi):
        bad.append(f"{where}.inputs length {len(ci)} vs {len(vi)}")
    for x, y in zip(ci, vi):
        s = REKEY.get(x["signal_id"], x["signal_id"])
        if s != y["signal_id"]:
            bad.append(f"{where}.input {x['signal_id']}->{s} vs {y['signal_id']}")
        if x["max_interval_ms"] != y["max_interval_ms"]:
            bad.append(f"{where}.input {x['signal_id']} max_interval_ms {x['max_interval_ms']} vs {y['max_interval_ms']}")
        unit = UNIT_AFTER.get(x["unit"], x["unit"]) if s in CONV else x["unit"]
        if "bool" in (x["unit"], y["unit"]) and x["unit"] != y["unit"]:
            bad.append(f"{where}.input {x['signal_id']} unit {x['unit']} vs {y['unit']} (bool must match exactly)")
        if sut.unit_normalise(unit) != sut.unit_normalise(y["unit"]):
            bad.append(f"{where}.input {x['signal_id']} unit {x['unit']} -> {unit} vs {y['unit']}")
        for k in ("valid_min", "valid_max"):
            val = x[k] * _conv(s)["factor"] + _conv(s)["offset"]
            if abs(val - y[k]) > RANGE_TOL:
                bad.append(f"{where}.input {x['signal_id']} {k} {x[k]} -> {val:.2f} vs {y[k]}")


def mismatches(cms_rows, vss_rows):
    bad = []
    if len(cms_rows) != len(vss_rows):
        bad.append(f"row count {len(cms_rows)} vs {len(vss_rows)}")
    for c, v in zip(cms_rows, vss_rows):
        w = c["event_id"]
        for k in ("event_id", "alert_code", "rule_version", "rule_type", "kind", "requires_engine", "severity_hint",
                  "powertrains", "alert_group", "outside_known_places"):
            if c.get(k) != v.get(k):
                bad.append(f"{w}.{k}: {c.get(k)} vs {v.get(k)}")
        if "forms" in c or "forms" in v:
            fcs, fvs = c.get("forms", []), v.get("forms", [])
            if len(fcs) != len(fvs):
                bad.append(f"{w}: form count {len(fcs)} vs {len(fvs)}")
            for fc, fv in zip(fcs, fvs):
                if fc["name"] != fv["name"]:
                    bad.append(f"{w}: form {fc['name']} vs {fv['name']}")
                _cmp_block(f"{w}.{fc['name']}", fc, fv, bad)
        else:
            _cmp_block(w, c, v, bad)
        if set(c) ^ set(v):
            bad.append(f"{w}: key sets differ {sorted(set(c) ^ set(v))}")
    return bad


def test_seeded_rows_are_the_tuned_vss_rows_after_rekey_and_conversion():
    """Mutants that must fail (review g5 cycle 2): per_wheel FL pressure drop 0.87 → 2.03; per_wheel FL term reading
    the FR pressure; fast-leak FL firing on a rise (operands swapped); 67's max_interval_ms 45000; a unit kPa on 67."""
    # alert_group and rule_version 2 are seed-only (prompt 240); the VSS fixture keeps rule_version 1, and
    # test_stage1_rows_differ_from_main_only_by_alert_group_and_version pins the version.
    stage1 = [{**{k: v for k, v in r.items() if k != "alert_group"}, "rule_version": 1} for r in sut.ROWS[:3]]
    bad = mismatches(stage1, _load("stage1-rules.vss.json"))
    assert not bad, "\n".join(bad)


def _stage2a_condition_rows():
    """Stage 2a's condition/hold rows: ROWS after stage 1's three, without the geofence family's six rows (geofencing
    spec 2026-12-12 T3.6; they carry no signal terms, are pinned by test_seed_critical_events.py, and sit last)."""
    rows = sut.ROWS[3:]
    gf = [r for r in rows if r.get("family") == "geofence"]
    assert rows[len(rows) - len(gf):] == gf, "geofence rows must come after every 2a condition row"
    return rows[:len(rows) - len(gf)]


def _vss_fixture_split():
    """stage2-rules.vss.json as (2a rows, 2b rows): 2a first, then the 2b rows (T6.5b), by ROW_STAGES."""
    rows = _load("stage2-rules.vss.json")
    stages = [sut.ROW_STAGES.get(r["event_id"]) for r in rows]
    n2a = stages.count("2a")
    assert stages == ["2a"] * n2a + ["2b"] * (len(rows) - n2a), stages
    return rows[:n2a], rows[n2a:]


def test_stage2a_rows_are_the_vss_rows_after_conversion():
    """Stage 2a rows (CMS units) against stage2-rules.vss.json, position by position, as stage 1. car_form (T6.5b)
    exists only in VSS units (the converter refuses it), so it is compared in the next test, not here."""
    vss_2a = [{k: v for k, v in r.items() if k != "car_form"} for r in _vss_fixture_split()[0]]
    bad = mismatches(_stage2a_condition_rows(), vss_2a)
    assert not bad, "\n".join(bad)


def test_stage2a_car_forms_match_the_seeded_vss_rows():
    """car_form on the 2a rows: the fixture and the seeded VSS ROWS carry the same one (or none) per row. T7.5d removed
    the four 2a car_forms (they could never confirm within the compiler's post-trigger limit): none carries one."""
    seeded = {r["event_id"]: r.get("car_form") for r in _VSS_ROWS}
    got = {r["event_id"]: r.get("car_form") for r in _vss_fixture_split()[0]}
    assert got == {e: seeded[e] for e in got}
    assert sorted(e for e, c in got.items() if c) == []


def test_stage2b_rows_are_the_seeded_vss_rows():
    """Stage 2b rows are VSS-only (no PRE_VSS_ROWS form): the fixture's 2b rows equal the seeded ROWS' 2b rows, in
    order, apart from `enabled` (the fixture runs enabled in replay; the seed ships them disabled). Mutant M3:
    tire_blowout without alert_group in the seed -> fails."""
    seeded = [{k: v for k, v in r.items() if k != "enabled"} for r in _VSS_ROWS
              if sut.ROW_STAGES.get(r["event_id"]) == "2b"]
    fixture = [{k: v for k, v in r.items() if k != "enabled"} for r in _vss_fixture_split()[1]]
    assert fixture == json.loads(json.dumps(seeded, ensure_ascii=False))
    assert len(fixture) == 5


# sha256 of json.dumps(rows, sort_keys=True, ensure_ascii=False) over main's seed-rows.json (stage 1, 3 rows,
# `git show main:modules/flink/src/test/resources/critical-events/rules/seed-rows.json`, 2026-12-12).
_MAIN_STAGE1_SHA256 = "2ab5c4f8164e9a057036d13c77be344d420d6221ea5362fc40043ccdeabd4df7"


def test_stage1_rows_differ_from_main_only_by_alert_group_and_version():
    # Prompt 240: stage 1's rows also moved to rule_version 2, so the seed writes their alert_group (same rule).
    assert [r["rule_version"] for r in sut.ROWS[:3]] == [2, 2, 2]
    stripped = [{**{k: v for k, v in r.items() if k != "alert_group"}, "rule_version": 1} for r in sut.ROWS[:3]]
    digest = hashlib.sha256(json.dumps(stripped, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    assert digest == _MAIN_STAGE1_SHA256
    assert [r.get("alert_group") for r in sut.ROWS[:3]] == ["tire:{label}", "engine_temp", "tire:{label}"]
    assert sut.ROWS[1]["requires_engine"] is True and "powertrains" not in sut.ROWS[1]


_RISE = ("last_window_avg(signal({s}), 60000) - prev_last_window_avg(signal({s}), 60000) >= {d}"
         " AND last_window_avg(signal({s}), 60000) >= {f}")

# Literal pins (CMS units). Per row: event_id, alert_code, severity_hint, rule_type, powertrains, alert_group,
# row hold_ms, row condition, row clear; then forms as (name, condition, clear (cond, hold, max_open), input IDs).
_STAGE2A = [
    ("critical_event.oil_pressure_lost", "EVT_OIL_PRESSURE_LOST", "P0", "hold", ["ICE", "HYBRID"], "engine_oil",
     5000, "signal(55) < 7.25 AND signal(56) > 500", ("signal(55) >= 14.5", 60000, 43200000), [55, 56], None),
    ("critical_event.ev_battery_heating_fast", "EVT_BATTERY_HEATING_FAST", "P0", "condition", ["EV", "HYBRID"],
     "battery_thermal", None, None, None, None,
     [("max", _RISE.format(s=279, d=3, f=55), ("signal(279) < 50", 300000, 43200000), [279]),
      ("average", _RISE.format(s=278, d=3, f=55), ("signal(278) < 50", 300000, 43200000), [278])]),
    ("critical_event.drive_overheat_motor", "EVT_DRIVE_OVERHEAT", "P0", "condition", ["EV", "HYBRID"], None,
     None, None, None, None,
     [("motor", _RISE.format(s=255, d=4, f=110), ("signal(255) < 104.4", 300000, 43200000), [255])]),
    ("critical_event.drive_overheat_transmission", "EVT_DRIVE_OVERHEAT", "P0", "condition", ["ICE", "HYBRID"], None,
     None, None, None, None,
     [("transmission", _RISE.format(s=64, d=7.2, f=230), ("signal(64) < 220", 300000, 43200000), [64])]),
    ("critical_event.running_dry_fuel", "EVT_RUNNING_DRY", "NOTICE", "condition", ["ICE", "HYBRID"], None,
     None, None, None, None,
     [("fuel", "signal(59) <= 3 AND signal(66) > 5", ("signal(59) >= 10", 60000, 86400000), [59, 66])]),
    ("critical_event.running_dry_soc", "EVT_RUNNING_DRY", "NOTICE", "condition", ["EV", "HYBRID"], None,
     None, None, None, None,
     [("soc", "signal(276) <= 3 AND signal(66) > 5", ("signal(276) >= 10", 60000, 86400000), [276, 66])]),
    # Boolean-input rows (prompt 199): ignition 60 and hazards 139 compared with == 1 / == 0.
    ("critical_event.charging_system_failed", "EVT_CHARGING_FAILED", "P0", "condition", None, None, None,
     "signal(60) == 1 AND signal(66) > 5 AND last_window_avg(signal(45), 60000) < 12.0"
     " AND prev_last_window_avg(signal(45), 60000) > last_window_avg(signal(45), 60000)",
     ("signal(45) >= 12.6", 120000, 43200000), [45, 60, 66], None),
    ("critical_event.stranded", "EVT_STRANDED", "NOTICE", "hold", None, None, 180000,
     "signal(66) < 1 AND signal(139) == 1", ("signal(66) > 10 OR signal(139) == 0", 60000, 86400000), [66, 139],
     None),
    ("critical_event.dead_12v_parked", "EVT_12V_LOW_PARKED", "NOTICE", "hold", None, None, 1800000,
     "signal(60) == 0 AND signal(45) < 11.8", ("signal(45) >= 12.4", 300000, 86400000), [45, 60], None),
]
_UNITS = {55: "PSI", 56: "rpm", 59: "%", 64: "°F", 66: "mph", 255: "°C", 276: "%", 278: "°C", 279: "°C",
          45: "V", 60: "bool", 139: "bool"}
# Bool inputs: valid range exactly 0..1 (EventRuleValidator step 7 refuses anything wider).
_BOOL_IDS = {60, 139}
# max_interval_ms per (event, input) where it isn't 32000: a parked car sends 12 V / ignition far less often
# than the 15 s driving feed (simulator: nothing after the ignition-off frame), 15 min tolerated.
_INTERVAL = {("critical_event.dead_12v_parked", 45): 900000, ("critical_event.dead_12v_parked", 60): 900000}
_OUTSIDE_KNOWN_PLACES = {"critical_event.stranded"}


def _pin_block(where, block, cond, clear, ids):
    assert block["condition"] == cond, where
    assert (block["clear"]["condition"], block["clear"]["hold_ms"], block["clear"]["max_open_ms"]) == clear, where
    assert [i["signal_id"] for i in block["inputs"]] == ids, where
    eid = where.split(".")[0] + "." + where.split(".")[1]
    for i in block["inputs"]:
        sid = i["signal_id"]
        assert (i["unit"], i["max_interval_ms"]) == (_UNITS[sid], _INTERVAL.get((eid, sid), 32000)), f"{where} {sid}"
        assert i["valid_min"] <= i["valid_max"], where
        if sid in _BOOL_IDS:
            assert (i["valid_min"], i["valid_max"]) == (0, 1), f"{where} {sid}"


def test_stage2a_rows_pinned_position_by_position():
    """Mutants: battery row given EVT_DRIVE_OVERHEAT (a pullover_stop_engine code, Q-D swap); running_dry_soc form
    renamed default; HYBRID dropped from oil_pressure_lost; any threshold, code, form order or input changed;
    stranded hold_ms 18000; stranded outside_known_places dropped; dead_12v ignition flipped to == 1."""
    rows = _stage2a_condition_rows()
    assert [r["event_id"] for r in rows] == [p[0] for p in _STAGE2A]
    for r, (eid, code, sev, rtype, pts, group, hold, cond, clear, ids, forms) in zip(rows, _STAGE2A):
        assert (r["alert_code"], r["severity_hint"], r["rule_type"]) == (code, sev, rtype), eid
        assert (r["kind"], r["rule_version"], r["enabled"]) == ("event", 1, False), eid
        assert r.get("powertrains") == pts, eid
        assert r.get("alert_group") == group, eid
        assert r.get("hold_ms") == hold, eid
        assert "requires_engine" not in r, eid
        if eid in _OUTSIDE_KNOWN_PLACES:
            assert r["outside_known_places"] is True, eid
        else:
            assert "outside_known_places" not in r, eid
        if forms is None:
            assert "forms" not in r, eid
            _pin_block(eid, r, cond, clear, ids)
        else:
            assert "condition" not in r and "inputs" not in r, eid
            assert [f["name"] for f in r["forms"]] == [f[0] for f in forms], eid
            for f, (name, fcond, fclear, fids) in zip(r["forms"], forms):
                assert "hold_ms" not in f, eid
                _pin_block(f"{eid}.{name}", f, fcond, fclear, fids)


def test_committed_export_is_the_same_rows():
    assert _load("seed-rows.pre-vss.json") == json.loads(json.dumps(sut.ROWS, ensure_ascii=False))


@pytest.mark.parametrize("event_id,form,ids", [
    ("critical_event.tire_fast_leak", None, {67, 69, 72, 74}),
    ("critical_event.engine_overheat_fast", None, {50}),
    ("critical_event.tire_overheat", "per_wheel", {197, 200, 203, 206, 196, 199, 202, 205}),
    ("critical_event.tire_overheat", "car_wide", {211, 67, 69, 72, 74}),
    ("critical_event.charging_system_failed", None, {45, 60, 66}),
    ("critical_event.stranded", None, {66, 139}),
    ("critical_event.dead_12v_parked", None, {45, 60}),
])
def test_input_ids_per_form(event_id, form, ids):
    """Each row/form reads exactly the fields its car path sends today: FWE cars 67-74, 50, 211; MQTT cars 196-206."""
    row = next(r for r in sut.ROWS if r["event_id"] == event_id)
    block = row if form is None else next(f for f in row["forms"] if f["name"] == form)
    assert {i["signal_id"] for i in block["inputs"]} == ids
    assert set(int(x) for x in re.findall(r"signal\((\d+)\)", json.dumps(block))) == ids


def _crash_rows(rows):
    """The crash rows, selected by what makes a row a crash alert, not by name (review p373 c2 S2)."""
    return [r for r in rows if r.get("alert_code") == "EVT_CRASH_STOPPED" or r.get("alert_group") == "crash"]


def test_crash_rows_never_read_airbag_or_diag_signals():
    """Review g6a S1 (structural part): the crash rows read the crash signal 1407, never airbag warning 285 or the
    D10 diagnostics block's 300, anywhere in the row: condition, forms, clear, inputs, car_form (mutant: 285 in
    crash_stopped's car_form -> fails). Review p373 c2 S2: the rows are selected by alert_code/alert_group and the
    selection is exactly crash_stopped and crash_silent (mutant: a third alert_group crash row reading 285 -> fails)."""
    rows = _crash_rows(_VSS_ROWS)
    assert sorted(r["event_id"] for r in rows) == ["critical_event.crash_silent", "critical_event.crash_stopped"]
    for row in rows:
        event_id = row["event_id"]
        text = json.dumps(row)
        read = {int(x) for x in re.findall(r"signal\((\d+)\)", text)} | {i["signal_id"] for i in row["inputs"]}
        read |= {i["signal_id"] for f in row.get("forms", []) for i in f.get("inputs", [])}
        assert 1407 in read, event_id
        assert not read & {285, 300}, (event_id, sorted(read & {285, 300}))
        assert not re.search(r"\b(285|300)\b", text), event_id
