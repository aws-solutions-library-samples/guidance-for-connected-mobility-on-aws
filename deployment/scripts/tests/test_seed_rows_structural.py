"""T3.4 rows (today's IDs, PSI/°F) against the tuned VSS rules, position by position.

Review g5 cycle 2 C1 (prompt 125): pooled "the value appears somewhere" checks let a changed threshold, wheel
pairing, comparator direction or timing through. This test re-keys each seeded row the way the VSS 6.1 migration
will (67→196, 69→199, 72→202, 74→205, 50→257), converts every number with `vss-conversions.json` (window
differences by the factor only, levels and valid ranges affinely) and compares it with `stage1-rules.vss.json` in
order: row, form, label, conjunct, operands, window, operator; values within 0.5 (valid ranges within 2.0: 80 PSI is
551.6 kPa against 550); timings, `max_interval_ms`, units after conversion and `requires_engine` exactly. Ported from
the cycle 2 reviewer's `structural_check.py`.
"""
import json
import os
import re
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
import seed_critical_events as sut  # noqa: E402

_RULES = os.path.abspath(os.path.join(_HERE, "..", "..", "..", "modules", "flink", "src", "test", "resources",
                                      "critical-events", "rules"))
REKEY = {67: 196, 69: 199, 72: 202, 74: 205, 50: 257}
UNIT_AFTER = {"PSI": "kPa", "°F": "Celsius"}
TOL, RANGE_TOL = 0.5, 2.0
TERM = re.compile(r"(?:(prev_last_window_avg|last_window_avg)\(signal\((\d+)\), (\d+)\) - "
                  r"(prev_last_window_avg|last_window_avg)\(signal\((\d+)\), (\d+)\)|"
                  r"(last_window_avg)\(signal\((\d+)\), (\d+)\)|signal\((\d+)\)) (>=|<|>|<=) ([\d.]+)$")


def _load(name):
    with open(os.path.join(_RULES, name), encoding="utf-8") as fh:
        return json.load(fh)


CONV = {int(k): v for k, v in _load("vss-conversions.json").items() if k != "source"}


def _conv(sid):
    return CONV.get(sid, {"factor": 1.0, "offset": 0.0})


def _parse(cond, bad):
    out = []
    for part in cond.split(" AND "):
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
        if unit != y["unit"]:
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
        for k in ("event_id", "alert_code", "rule_version", "rule_type", "kind", "requires_engine", "severity_hint"):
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
    bad = mismatches(sut.ROWS, _load("stage1-rules.vss.json"))
    assert not bad, "\n".join(bad)


def test_committed_export_is_the_same_rows():
    assert _load("seed-rows.json") == json.loads(json.dumps(sut.ROWS, ensure_ascii=False))


@pytest.mark.parametrize("event_id,form,ids", [
    ("critical_event.tire_fast_leak", None, {67, 69, 72, 74}),
    ("critical_event.engine_overheat_fast", None, {50}),
    ("critical_event.tire_overheat", "per_wheel", {197, 200, 203, 206, 196, 199, 202, 205}),
    ("critical_event.tire_overheat", "car_wide", {211, 67, 69, 72, 74}),
])
def test_input_ids_per_form(event_id, form, ids):
    """Each row/form reads exactly the fields its car path sends today: FWE cars 67-74, 50, 211; MQTT cars 196-206."""
    row = next(r for r in sut.ROWS if r["event_id"] == event_id)
    block = row if form is None else next(f for f in row["forms"] if f["name"] == form)
    assert {i["signal_id"] for i in block["inputs"]} == ids
    assert set(int(x) for x in re.findall(r"signal\((\d+)\)", json.dumps(block))) == ids
