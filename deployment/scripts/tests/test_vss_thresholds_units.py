"""VSS 6.1 3D.4 U4a (spec 2026-12-07-vss-6-1-signal-alignment D11): catalog units and rule thresholds in VSS units.

Pinned, offline (reads static data only: no AWS, no network):

1. Every signal_catalog_seed.json row of the 24 conversion IDs (``conversions-6.1.json``) carries ``to_unit`` and a
   range converted from the pre-switch range (``_vss_units.converted_row``; pre-switch ranges pinned below).
2. Every rule condition on a field a conversion ID emits, in all three seeders and the aligner, is the converted value
   of its pinned pre-switch number (within 0.01, rounded outward for its operator so the condition at the converted
   old threshold evaluates as it did: review g3d4a W4), and that field's catalog rows carry the conversion's ``to_unit``: a
   magnitude can't move without its unit, nor a unit without its magnitude. A converted condition with no pin fails.
   The aligner writes ("set" / a composite patch "value") every converted threshold of a rule it covers, since "val"
   only fills a missing value and a live row left in the old unit would read the new unit and not fire.
3. seed_signal_catalog.EVENTS (whole-row puts) agree with seed_event_catalog.py, the source, on operator and value.
4. maintenance.high_engine_temp is on ID 57 (not converted, °F) at 230 °F, which is what its first 110 meant (°C).
5. FWE coverage (security g3d2c S1): every P0/P1 maintenance and safety rule lists a field emitted by an ID in the FWE
   default campaign (cms-fleet-telemetry-30s: every DBC signal ``seed_decoder_and_campaign._SIGNAL_FQN`` decodes), or
   carries a named, dated exemption below.
"""
from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parent
_SCRIPTS = _TESTS.parent
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_TESTS))

import _vss_units  # noqa: E402
import align_event_catalog_signals as align  # noqa: E402
import seed_event_catalog  # noqa: E402
import seed_signal_catalog  # noqa: E402
import seed_vsa_demo_events  # noqa: E402
from _lib import decoder_rows  # noqa: E402

SEED = _SCRIPTS / "signal_catalog_seed.json"
CONV = _vss_units.conversions()

# Pre-switch (VSS 6.1 3D.3) unit and range of each conversion ID's rows: the inputs of the conversion. Pinned (the
# shipped seed is the converted one), so a row converted twice, or edited by hand, fails.
PRE_SWITCH = {
    "55": ("PSI", "0", "102"), "64": ("°F", "-20", "300"), "66": ("mph", "0", "655"), "108": ("mph", "0", "120"),
    "115": ("cm", "0", "500"), "117": ("cm", "0", "500"), "175": ("°F", "-20", "168"), "182": ("°F", "60", "85"),
    "183": ("°F", "60", "85"), "196": ("PSI", "0", "102.3"), "197": ("°F", "-20", "200"),
    "199": ("PSI", "0", "102.3"), "200": ("°F", "-20", "200"), "202": ("PSI", "0", "102.3"),
    "203": ("°F", "-20", "200"), "205": ("PSI", "0", "102.3"), "206": ("°F", "-20", "200"),
    "223": ("°F", "-40", "130"), "243": ("miles", "0", "2668768"), "257": ("°F", "-40", "370"),
    "267": ("kW", "0", "350"), "272": ("min", "0", "1440"), "275": ("mi", "0", "400"), "1406": ("seconds", "0", "10"),
}

# Ranges VSS 6.1 widens beyond the converted pre-switch one: {ID: {key: value}}. 267 is VSS CurrentPower, the battery's
# signed power (negative while driving, D11 "267's meaning", U5), not CMS's charging-only rate: the minimum is the
# maximum's negative (review g3d4a S3).
RANGE_OVERRIDES = {"267": {"min_value": "-350000"}}

# Producer keys that carry a conversion ID's quantity but are no catalog json_field (units-3d4.md § 0); rules list
# them by name. CoolantTemp is thermal_runaway's second field (the signal name).
EXTRA_FIELDS = {
    "tire_fl": "196", "tire_fr": "199", "tire_rl": "202", "tire_rr": "205", "oil_press": "55", "CoolantTemp": "257",
}

_TIRE = ("196", "199", "202", "205")
# (event_id, conversion ID) -> the threshold before the switch, in from_unit. Pinned from units-3d4.md § 1.
PINNED = {
    ("safety.speeding", "66"): 65,
    ("safety.drowsy_driving", "66"): 60,
    ("safety.phone_usage", "66"): 5,
    ("safety.seatbelt_unfastened", "66"): 5,
    ("safety.tailgating", "1406"): 2,
    ("safety.tailgating", "66"): 30,
    ("safety.unsafe_lane_change", "66"): 40,
    ("maintenance.coolant_critical_overheat", "257"): 257,
    ("maintenance.thermal_runaway", "257"): 280,
    ("maintenance.low_oil_pressure", "55"): 20,
    # 25 PSI since the 2026-12-10 user decision (main 0ec826556); units-3d4.md § 1 pinned 28.
    **{("maintenance.tire_pressure", t): 25 for t in _TIRE},
    **{("maintenance.flat_tire", t): 15 for t in _TIRE},
}

# seed_signal_catalog.EVENTS name a trigger_signal, no json_fields: the conversion ID each one reads.
SSC_TRIGGER_ID = {"VehicleSpeed": "66", "FollowingDistance": "1406", "OilPressure": "55", "TirePressureFL": "196"}

# P0/P1 rules with no field any default-campaign ID emits: (reason, date). Nothing else may be added without one.
FWE_EXEMPT = {
    "safety.collision_detected": ("held closed (GATE_HELD_CLOSED): no crash signal; its old fields named a "
                                  "forward-collision warning, which is not a collision", "2026-12-11"),
}


def _rows():
    return json.loads(SEED.read_text())


def _field_ids(rows=None) -> dict:
    """{field: conversion ID} for every json_field / emit_json_field of a conversion ID's rows, plus EXTRA_FIELDS."""
    out = {}
    for r in rows if rows is not None else _rows():
        sid = str(r.get("signal_id"))
        if sid in CONV:
            for k in ("json_field", "emit_json_field"):
                if r.get(k):
                    out[r[k]] = sid
    out.update(EXTRA_FIELDS)
    return out


def _seed_rules():
    """(producer, rule) for every seeder dict rule."""
    for name, rules in (("seed_event_catalog.EVENTS", seed_event_catalog.EVENTS),
                        ("seed_event_catalog.OEM1_EVENTS", seed_event_catalog.OEM1_EVENTS),
                        ("seed_vsa_demo_events.EVENTS", seed_vsa_demo_events.EVENTS)):
        for r in rules:
            yield name, r


def _seed_condition_ops() -> dict:
    """{(event_id, idx): operator} of seed_event_catalog's composite conditions (the aligner's patches carry no
    operator unless they change it, so a patch value is evaluated under the seed row's operator)."""
    out = {}
    for r in seed_event_catalog.EVENTS + seed_event_catalog.OEM1_EVENTS:
        for i, c in enumerate(r.get("composite_condition", {}).get("conditions", [])):
            out[(r["event_id"], i)] = c.get("operator")
    return out


def _conditions():
    """(where, event_id, json_fields, value, operator) for every rule condition in the three seeders and the
    aligner. operator is None where no producer states one."""
    out = []
    for producer, r in _seed_rules():
        eid = r["event_id"]
        if r.get("condition_type") == "composite":
            conds = r.get("composite_condition", {}).get("conditions", [])
            for i, c in enumerate(conds):
                out.append((f"{producer}:{eid}[{i}]", eid, c.get("json_fields") or [], c.get("value"),
                            c.get("operator")))
            if conds:  # the top-level threshold is conditions[0]'s (trigger_signal)
                out.append((f"{producer}:{eid}.threshold_value", eid, conds[0].get("json_fields") or [],
                            r.get("threshold_value"), r.get("threshold_operator")))
        else:
            fields = r.get("json_fields") or (align.DESIRED.get(eid, {}).get("simple") or [])
            out.append((f"{producer}:{eid}", eid, fields, r.get("threshold_value"), r.get("threshold_operator")))
    seed_ops = _seed_condition_ops()
    for eid, spec in align.DESIRED.items():
        value = (spec.get("set") or {}).get("threshold_value", spec.get("val"))
        op = (spec.get("set") or {}).get("threshold_operator", spec.get("op"))
        patches = spec.get("composite") or []
        if "simple" in spec and value is not None:
            out.append((f"align:{eid}", eid, spec["simple"], value, op))
        for p in patches:
            if p.get("value") is not None:
                out.append((f"align:{eid}[{p['idx']}]", eid, p["json_fields"], p["value"],
                            p.get("operator", seed_ops.get((eid, p["idx"])))))
        if patches and value is not None and "simple" not in spec:
            p0 = [p for p in patches if p["idx"] == 0]
            out.append((f"align:{eid}.threshold_value", eid, p0[0]["json_fields"] if p0 else [], value, op))
    for eid, _cat, _sev, _desc, sig, op, val, _dtc in seed_signal_catalog.EVENTS:
        if sig in SSC_TRIGGER_ID:
            out.append((f"seed_signal_catalog:{eid}", eid, [f"<{sig}>"], val, op))
    return out


# SafetyProcessor.evalOp's ordering operators: the ones a converted threshold's rounding can move.
_ORDER_OPS = {
    ">": lambda x, v: x > v, ">=": lambda x, v: x >= v, "<": lambda x, v: x < v, "<=": lambda x, v: x <= v,
    "abs>": lambda x, v: abs(x) > v,
}


def _converted_ids(fields, field_ids, where=""):
    ids = set()
    for f in fields:
        if f.startswith("<"):  # a seed_signal_catalog trigger_signal
            ids.add(SSC_TRIGGER_ID[f[1:-1]])
        elif f in field_ids:
            ids.add(field_ids[f])
    return ids


# ── 1. catalog ─────────────────────────────────────────────────────────────────────────────────────────────────────

def test_every_conversion_id_has_catalog_rows():
    ids = {str(r.get("signal_id")) for r in _rows()}
    assert len(CONV) == 24 and set(CONV) == set(PRE_SWITCH)
    assert not set(CONV) - ids, sorted(set(CONV) - ids)


def test_conversion_rows_carry_to_unit_and_converted_range():
    """Each row equals the pre-switch row put through _vss_units.converted_row (to_unit, a·x + b rounded outward)."""
    bad = []
    for r in _rows():
        sid = str(r.get("signal_id"))
        if sid not in CONV:
            continue
        unit, lo, hi = PRE_SWITCH[sid]
        want = dict(_vss_units.converted_row(dict(r, unit=unit, min_value=lo, max_value=hi)),
                    **RANGE_OVERRIDES.get(sid, {}))
        got = {k: r.get(k) for k in ("unit", "min_value", "max_value")}
        exp = {k: want.get(k) for k in ("unit", "min_value", "max_value")}
        if got != exp:
            bad.append((sid, r["signal_name"], got, exp))
    assert not bad, bad


def test_to_unit_is_the_vss_csv_spelling():
    types = {}
    import csv
    with _vss_units.vss_csv_path().open() as fh:
        for row in csv.DictReader(fh):
            types[row["Signal"]] = row["Unit"]
    assert {sid: c["to_unit"] for sid, c in CONV.items() if types.get(c["new_path"]) != c["to_unit"]} == {}


def test_battery_power_267_is_signed_and_symmetric():
    rows = [r for r in _rows() if str(r.get("signal_id")) == "267"]
    assert rows and all((r["unit"], r["min_value"], r["max_value"]) == ("W", "-350000", "350000") for r in rows), rows


def test_odometer_max_fits_uint32_metres():
    for r in _rows():
        if str(r.get("signal_id")) == "243":
            assert int(r["max_value"]) <= 2**32 - 1


# ── 2. thresholds ──────────────────────────────────────────────────────────────────────────────────────────────────

def test_every_converted_condition_is_pinned_and_converted():
    field_ids = _field_ids()
    bad, seen = [], set()
    for where, eid, fields, value, op in _conditions():
        for sid in sorted(_converted_ids(fields, field_ids)):
            key = (eid, sid)
            if key not in PINNED:
                bad.append((where, sid, "converted condition with no PINNED pre-switch value"))
                continue
            seen.add(key)
            want = _vss_units.convert(sid, PINNED[key])
            if value is None or abs(float(value) - want) > 0.01:
                bad.append((where, sid, f"threshold {value}, want {want:.4f} ({PINNED[key]} {CONV[sid]['from_unit']})"))
                continue
            # Review g3d4a W4: the rounded threshold mustn't move the boundary. At exactly the old threshold (a CAN
            # decode is quantised, so 60.00 mph is a real reading) the condition evaluates as it did before the
            # switch: `>` rounds up, `<` rounds down.
            if op not in _ORDER_OPS:
                bad.append((where, sid, f"operator {op!r} on a converted threshold: no boundary check"))
                continue
            before = _ORDER_OPS[op](PINNED[key], PINNED[key])
            after = _ORDER_OPS[op](want, float(value))
            if before != after:
                bad.append((where, sid, f"{op} {value} at {want:.5f} is {after}; at the old {PINNED[key]} it was "
                                        f"{before}: round outward for the operator"))
    assert not bad, bad
    assert set(PINNED) <= seen, sorted(set(PINNED) - seen)


def test_converted_fields_catalog_unit_is_to_unit():
    """Ties magnitude to unit: a threshold restated in to_unit needs the field's catalog rows in to_unit."""
    rows = _rows()
    field_ids = _field_ids(rows)
    used = set()
    for _where, _eid, fields, _v, _op in _conditions():
        used |= _converted_ids(fields, field_ids)
    bad = [(str(r["signal_id"]), r["signal_name"], r.get("unit")) for r in rows
           if str(r.get("signal_id")) in used and r.get("unit") != CONV[str(r["signal_id"])]["to_unit"]]
    assert used >= {"66", "1406", "257", "55", "196"}, used
    assert not bad, bad


def test_aligner_writes_every_converted_threshold_of_a_rule_it_covers():
    """A rule in DESIRED whose seed row has a converted condition gets that value from "set" or a patch "value"."""
    field_ids = _field_ids()
    bad = []
    for _producer, r in _seed_rules():
        eid = r["event_id"]
        spec = align.DESIRED.get(eid)
        if spec is None:
            continue
        if (spec.get("set") or {}).get("condition_type") == "simple":
            r = dict(r, condition_type="simple", threshold_value=r.get("threshold_value"))
            r.pop("json_fields", None)  # the aligner's own list and value apply (phone_usage: phone_use = 1)
        if r.get("condition_type") == "composite":
            patches = {p["idx"]: p for p in spec.get("composite") or []}
            for i, c in enumerate(r.get("composite_condition", {}).get("conditions", [])):
                if _converted_ids(c.get("json_fields") or [], field_ids):
                    p = patches.get(i)
                    if p is None or p.get("value") is None or Decimal(str(p["value"])) != c["value"]:
                        bad.append((eid, i, "aligner patch value", p and p.get("value"), c["value"]))
        else:
            fields = r.get("json_fields") or spec.get("simple") or []
            if _converted_ids(fields, field_ids):
                v = (spec.get("set") or {}).get("threshold_value")
                if v is None or v != r["threshold_value"]:
                    bad.append((eid, "aligner set threshold_value", v, r["threshold_value"]))
    assert not bad, bad


def test_seeders_agree_on_shared_rules():
    """seed_event_catalog.py and seed_vsa_demo_events.py write the same event_ids; last seeder wins."""
    a = {r["event_id"]: r for r in seed_event_catalog.EVENTS + seed_event_catalog.OEM1_EVENTS}
    bad = [(r["event_id"], r.get("threshold_value"), a[r["event_id"]].get("threshold_value"))
           for r in seed_vsa_demo_events.EVENTS if r["event_id"] in a
           and (r.get("threshold_value"), r.get("threshold_operator"))
           != (a[r["event_id"]].get("threshold_value"), a[r["event_id"]].get("threshold_operator"))]
    assert not bad, bad


# ── 3. seed_signal_catalog's whole-row puts ────────────────────────────────────────────────────────────────────────

def test_seed_signal_catalog_events_agree_with_seed_event_catalog():
    src = {r["event_id"]: r for r in seed_event_catalog.EVENTS + seed_event_catalog.OEM1_EVENTS}
    bad = []
    for eid, _cat, _sev, _desc, _sig, op, val, _dtc in seed_signal_catalog.EVENTS:
        s = src.get(eid)
        if s is None:
            bad.append((eid, "not in seed_event_catalog"))
        elif (op, Decimal(str(val))) != (s["threshold_operator"], s["threshold_value"]):
            bad.append((eid, (op, val), (s["threshold_operator"], s["threshold_value"])))
    assert not bad, bad


# ── 4. high_engine_temp ────────────────────────────────────────────────────────────────────────────────────────────

def test_high_engine_temp_is_230_fahrenheit_on_unconverted_57():
    rows = _rows()
    fields = align.DESIRED["maintenance.high_engine_temp"]["simple"]
    ids = {str(r["signal_id"]) for r in rows if r.get("json_field") in fields}
    assert ids == {"57"} and "57" not in CONV
    assert {r.get("unit") for r in rows if str(r.get("signal_id")) == "57"} == {"°F"}
    seed = [r for r in seed_event_catalog.EVENTS if r["event_id"] == "maintenance.high_engine_temp"]
    ssc = [t for t in seed_signal_catalog.EVENTS if t[0] == "maintenance.high_engine_temp"]
    assert seed[0]["threshold_value"] == Decimal("230")
    assert align.DESIRED["maintenance.high_engine_temp"]["set"]["threshold_value"] == Decimal("230")
    assert ssc[0][6] == 230


# ── 5. FWE default-campaign coverage ───────────────────────────────────────────────────────────────────────────────

def _campaign_fields(rows) -> set:
    """Fields emitted by an ID the default campaign collects: its FQNs are _SIGNAL_FQN's values; an ID emits its
    emit_json_field when one is set, else each of its rows' json_field (the alias-pair rule)."""
    fqns = set(decoder_rows.dbc_signal_fqn().values())
    ids = {str(r["signal_id"]) for r in rows if r.get("vss_path") in fqns and r.get("signal_id") is not None}
    by_id = {}
    for r in rows:
        sid = str(r.get("signal_id"))
        if sid in ids:
            by_id.setdefault(sid, []).append(r)
    fields = set()
    for sid, rs in by_id.items():
        emit = [r["emit_json_field"] for r in rs if r.get("emit_json_field")]
        fields |= set(emit) if emit else {r["json_field"] for r in rs if r.get("json_field")}
    return fields


def _rule_fields(r) -> set:
    """The seed row's fields (top level and composite conditions) and the aligner's for the same row (units-3d4.md
    § 5: ev_battery_thermal_event reaches 279's ev_battery_temp_max through the aligner only)."""
    eid = r["event_id"]
    fields = set(r.get("json_fields") or [])
    for c in r.get("composite_condition", {}).get("conditions", []):
        fields |= set(c.get("json_fields") or [])
    spec = align.DESIRED.get(eid, {})
    fields |= set(spec.get("simple") or [])
    for p in spec.get("composite") or []:
        fields |= set(p["json_fields"])
    return fields


def _p0_p1_rules():
    return [(producer, r) for producer, r in _seed_rules()
            if r.get("severity_hint") in ("P0", "P1") and r["event_id"].split(".")[0] in ("maintenance", "safety")]


def test_every_p0_p1_rule_reads_a_default_campaign_field():
    campaign = _campaign_fields(_rows())
    assert {"speed", "coolant_temp", "tire_pressure_fl", "following_distance"} <= campaign
    rules = _p0_p1_rules()
    assert {"maintenance.coolant_critical_overheat", "maintenance.flat_tire", "safety.collision_detected"} \
        <= {r["event_id"] for _, r in rules}
    bad = [(p, r["event_id"], sorted(_rule_fields(r))) for p, r in rules
           if not _rule_fields(r) & campaign and r["event_id"] not in FWE_EXEMPT]
    assert not bad, bad


def test_fwe_exemptions_are_named_dated_and_still_needed():
    campaign = _campaign_fields(_rows())
    rules = {r["event_id"]: r for _, r in _p0_p1_rules()}
    for eid, (reason, date) in FWE_EXEMPT.items():
        assert reason and len(date) == 10 and date[4] == "-" and date[7] == "-", eid
        assert eid in rules, f"{eid}: exempt but no longer a P0/P1 rule"
        assert not _rule_fields(rules[eid]) & campaign, f"{eid}: now covered; drop the exemption"


@pytest.mark.parametrize("sid", sorted(CONV, key=int))
def test_convert_is_affine(sid):
    c = CONV[sid]
    assert _vss_units.convert(sid, 0) == pytest.approx(c["offset"])
    assert _vss_units.convert(sid, 1) == pytest.approx(c["factor"] + c["offset"])
