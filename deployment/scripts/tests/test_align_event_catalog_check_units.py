"""align_event_catalog_signals.py --check-units: read-only units preflight of the rule table.

Security review g3d4a cycle 1 W1 (c), spec 2026-12-07-vss-6-1-signal-alignment D11: before the converting readers
deploy, an executable check that the live rules' thresholds are in the units the readers will deliver.

Offline: a fake DynamoDB client built from the seeders' rows; no AWS. The old/new pairs live in the aligner
(DESIRED's "old*" keys, flat_tire included since review g3d4a cycle 2 W2); these tests pin them against the seeders and against the pre-switch
values test_vss_thresholds_units.PINNED already holds, and build the "one rule left old" tables from those pins, not
from the aligner's pairs, so a pair dropped from the aligner is caught.
"""
from __future__ import annotations

import copy
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from boto3.dynamodb.types import TypeSerializer

_TESTS = Path(__file__).resolve().parent
_SCRIPTS = _TESTS.parent
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_TESTS))

import _vss_units  # noqa: E402
import align_event_catalog_signals as align  # noqa: E402
import seed_event_catalog  # noqa: E402
import seed_vsa_demo_events  # noqa: E402
from test_vss_thresholds_units import PINNED  # noqa: E402

TABLE = "cms-staging-event-catalog"
_ser = TypeSerializer()

# phone_usage: the aligner writes it simple (phone_use = 1), so its seed composite's speed floor is never evaluated.
NOT_CHECKED = {"safety.phone_usage"}
# Operator changes 3D.4 makes alongside the unit switch (U4c): {(event_id, idx): (old, new)}.
OPERATOR_SWITCH = {("safety.unsafe_lane_change", 0): (">", "abs>")}

#: Rules with a converted threshold, from the thresholds test's pins (independent of the aligner's pairs).
RULES = sorted({eid for eid, _sid in PINNED} - NOT_CHECKED)


def _seed_rows() -> dict:
    """The VSS-unit table: every seeded row, last seeder wins (as the Makefile runs them)."""
    rows = {}
    for r in seed_event_catalog.EVENTS + seed_event_catalog.OEM1_EVENTS + seed_vsa_demo_events.EVENTS:
        rows[r["event_id"]] = copy.deepcopy(r)
    return rows


def _revert_rule(row: dict) -> dict:
    """``row`` with its converted values put back to PINNED's pre-switch values: each threshold within 0.01 of a pin's
    converted value becomes that pin's old value; OPERATOR_SWITCH operators go back too."""
    eid = row["event_id"]
    pins = [(sid, old) for (e, sid), old in PINNED.items() if e == eid]

    def back(v):
        for sid, old in pins:
            if v is not None and abs(float(v) - _vss_units.convert(sid, old)) <= 0.01:
                return Decimal(str(old))
        return v

    row = copy.deepcopy(row)
    row["threshold_value"] = back(row.get("threshold_value"))
    for i, c in enumerate((row.get("composite_condition") or {}).get("conditions") or []):
        c["value"] = back(c.get("value"))
        if (eid, i) in OPERATOR_SWITCH:
            c["operator"] = OPERATOR_SWITCH[(eid, i)][0]
    return row


class FakeDdb:
    """scan over wire items; every other attribute is a recorded write attempt."""

    def __init__(self, rows: dict):
        self.items = [{k: _ser.serialize(v) for k, v in r.items()} for r in rows.values()]
        self.calls = []

    def scan(self, **kwargs):
        self.calls.append(("scan", kwargs))
        return {"Items": list(self.items)}

    def __getattr__(self, name):
        def call(*a, **kw):
            self.calls.append((name, kw))
            return {}
        return call


def _vss_table() -> dict:
    return _seed_rows()


def _old_table() -> dict:
    rows = _seed_rows()
    return {eid: (_revert_rule(r) if eid in RULES else r) for eid, r in rows.items()}


def _run(rows, expect, capsys):
    ddb = FakeDdb(rows)
    rc = align.check_units(ddb, TABLE, expect)
    return rc, capsys.readouterr().out, ddb


# ── pairs agree with the seeders and the pins ──────────────────────────────────────────────────────────────────────

def test_pairs_new_values_equal_the_seeders():
    rows = _seed_rows()
    bad = []
    for eid, field, _old, new in align.unit_switch_pairs():
        found = align._read_field(rows[eid], field)
        if not align._same(found, new):
            bad.append((eid, field, found, new))
    assert not bad, bad


def test_pairs_old_values_equal_the_reverted_seeders():
    """Each pair's old value is what PINNED says the threshold was (the reverted seed row), so old and new can't
    drift from the thresholds test."""
    rows = _seed_rows()
    bad = []
    for eid, field, old, _new in align.unit_switch_pairs():
        found = align._read_field(_revert_rule(rows[eid]), field)
        if not align._same(found, old):
            bad.append((eid, field, found, old))
    assert not bad, bad


def test_pairs_cover_every_converted_rule():
    assert {p[0] for p in align.unit_switch_pairs()} == set(RULES)
    ops = {(p[0], p[1]) for p in align.unit_switch_pairs() if p[1].endswith(".operator")}
    assert ops == {(eid, f"conditions[{i}].operator") for eid, i in OPERATOR_SWITCH}


def test_every_converted_seed_value_has_a_pair():
    """A converted value in a rule row (it changes when the row is reverted) is a pair's field."""
    pairs = {(p[0], p[1]) for p in align.unit_switch_pairs()}
    rows = _seed_rows()
    missing = []
    for eid in RULES:
        new, old = rows[eid], _revert_rule(rows[eid])
        fields = ["threshold_value"] + [f"conditions[{i}].{k}"
                                        for i in range(len((new.get("composite_condition") or {}).get("conditions")
                                                           or []))
                                        for k in ("value", "operator")]
        for f in fields:
            if align._read_field(new, f) != align._read_field(old, f) and (eid, f) not in pairs:
                missing.append((eid, f))
    assert not missing, missing


# ── classification ────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("found,state", [
    (Decimal("65"), "OLD"), ("65", "OLD"), (65, "OLD"), (Decimal("104.61"), "VSS"), ("104.610", "VSS"),
    (Decimal("66"), "OTHER"), (Decimal("104.6"), "OTHER"), (Decimal("103.61"), "OTHER"), (None, "OTHER"),
    ("fast", "OTHER"), (align._MISSING, "OTHER"),
])
def test_classify_is_exact(found, state):
    assert align.classify(found, Decimal("65"), Decimal("104.61")) == state


def test_classify_operator():
    assert align.classify(">", ">", "abs>") == "OLD"
    assert align.classify("abs>", ">", "abs>") == "VSS"
    assert align.classify(">=", ">", "abs>") == "OTHER"


# ── check_units over a fake table ─────────────────────────────────────────────────────────────────────────────────

def test_all_old_passes_old_fails_vss(capsys):
    rc, out, _ = _run(_old_table(), "old", capsys)
    assert rc == 0, out
    rc, out, _ = _run(_old_table(), "vss", capsys)
    assert rc == 1
    assert "event_id field found expected" in out
    for eid in RULES:
        assert f"\n{eid} " in out, eid


def test_all_converted_passes_vss_fails_old(capsys):
    rc, out, _ = _run(_vss_table(), "vss", capsys)
    assert rc == 0, out
    rc, out, _ = _run(_vss_table(), "old", capsys)
    assert rc == 1


@pytest.mark.parametrize("eid", RULES)
def test_one_rule_left_old_fails_vss_naming_it(eid, capsys):
    rows = _vss_table()
    rows[eid] = _revert_rule(rows[eid])
    rc, out, _ = _run(rows, "vss", capsys)
    assert rc == 1, out
    listed = {line.split()[0] for line in out.splitlines()[2:-1]}
    assert listed == {eid}, out


def test_operator_edited_value_fails_with_value_shown(capsys):
    rows = _vss_table()
    rows["maintenance.coolant_critical_overheat"]["threshold_value"] = Decimal("126")
    rc, out, _ = _run(rows, "vss", capsys)
    assert rc == 1
    assert "maintenance.coolant_critical_overheat threshold_value 126 125" in out
    rows = _old_table()
    rows["maintenance.coolant_critical_overheat"]["threshold_value"] = Decimal("256")
    rc, out, _ = _run(rows, "old", capsys)
    assert rc == 1
    assert "maintenance.coolant_critical_overheat threshold_value 256 257" in out


def test_missing_condition_fails(capsys):
    rows = _vss_table()
    assert rows["safety.tailgating"]["condition_type"] == "composite"
    rows["safety.tailgating"]["composite_condition"]["conditions"].pop()
    rc, out, _ = _run(rows, "vss", capsys)
    assert rc == 1
    assert "safety.tailgating conditions[1].value <missing> 48.29" in out


def test_composite_row_without_condition_type_still_fails(capsys):
    """Only a row that says it isn't composite skips its conditions; deleting the conditions alone doesn't."""
    rows = _old_table()
    del rows["safety.tailgating"]["composite_condition"]
    rc, out, _ = _run(rows, "old", capsys)
    assert rc == 1
    assert "safety.tailgating conditions[0].value <missing> 2" in out


@pytest.mark.parametrize("ctype", [None, "simple", "threshold"])
def test_non_composite_row_conditions_are_na(ctype, capsys):
    """Staging 2026-12-12: tailgating and seatbelt_unfastened are rows with no condition_type and no
    composite_condition. No evaluator reads conditions there and the aligner doesn't write them: n/a, not a failure.
    The row's threshold_value pair is still checked."""
    for expect, table in (("old", _old_table()), ("vss", _vss_table())):
        rows = copy.deepcopy(table)
        for eid in ("safety.tailgating", "safety.seatbelt_unfastened"):
            rows[eid].pop("composite_condition", None)
            if ctype is None:
                rows[eid].pop("condition_type", None)
            else:
                rows[eid]["condition_type"] = ctype
        rc, out, _ = _run(rows, expect, capsys)
        assert rc == 0, (expect, out)
        assert "n/a (row not composite): safety.tailgating conditions[0].value" in out
        assert "n/a (row not composite): safety.seatbelt_unfastened conditions[1].value" in out
        rows["safety.tailgating"]["threshold_value"] = Decimal("999")
        rc, out, _ = _run(rows, expect, capsys)
        assert rc == 1, expect
        assert "safety.tailgating threshold_value 999" in out


def test_missing_row_fails(capsys):
    rows = _vss_table()
    del rows["maintenance.thermal_runaway"]
    rc, out, _ = _run(rows, "vss", capsys)
    assert rc == 1
    assert "maintenance.thermal_runaway threshold_value <no row> 137.78" in out


def test_empty_table_fails_both(capsys):
    optional = [p for p in align.unit_switch_pairs() if align.optional_row(p[0])]
    assert {p[0] for p in optional} == {"maintenance.flat_tire"}
    for expect in ("old", "vss"):
        rc, out, _ = _run({}, expect, capsys)
        assert rc == 1, expect
        assert out.count("<no row>") == len(align.unit_switch_pairs()) - len(optional)


# ── v0.5.x tables (v0.6.0 upgrade rehearsal, prompt 358) ──────────────────────────────────────────────────────────
# A v0.5.1 `make deploy-all` table: tire_pressure at 28 PSI (the value v0.5.x seeded; 25 since 0ec826556) and no
# flat_tire row (seed_vsa_demo_events.py seeds it; deploy-all doesn't). Upgrade step 1 and 4.1 require
# `--check-units old` exit 0 on that table, and the other writers' guard must still see it as old units.

def _v05x_table() -> dict:
    rows = _old_table()
    rows["maintenance.tire_pressure"]["threshold_value"] = Decimal("28")
    del rows["maintenance.flat_tire"]
    return rows


def test_v05x_table_passes_old_and_fails_vss(capsys):
    rc, out, _ = _run(_v05x_table(), "old", capsys)
    assert rc == 0, out
    assert ("n/a (no row; seeded only by seed_vsa_demo_events.py, nothing to convert): maintenance.flat_tire "
            "threshold_value") in out
    rc, out, _ = _run(_v05x_table(), "vss", capsys)
    assert rc == 1
    assert "maintenance.tire_pressure threshold_value 28 172.36" in out


def test_v05x_tire_threshold_is_old_for_the_writers_guard():
    """seed_event_catalog.py and seed_vsa_demo_events.py refuse while a rule is OLD; 28 PSI must count."""
    old = align.old_unit_rules_in(list(_v05x_table().values()))
    assert ("maintenance.tire_pressure", "threshold_value", Decimal("28"), Decimal("172.36")) in old


def test_released_old_value_is_only_tire_pressure_threshold():
    assert align.also_old("maintenance.tire_pressure", "threshold_value") == (Decimal("28"),)
    assert align.also_old("maintenance.tire_pressure", "conditions[0].value") == ()
    assert align.also_old("maintenance.flat_tire", "threshold_value") == ()
    assert align.classify(Decimal("28"), Decimal("25"), Decimal("172.36")) == "OTHER"  # not without also_old
    assert align.classify(Decimal("28"), Decimal("25"), Decimal("172.36"), (Decimal("28"),)) == "OLD"
    assert align.classify(Decimal("27"), Decimal("25"), Decimal("172.36"), (Decimal("28"),)) == "OTHER"


def test_optional_row_absent_is_na_but_present_is_checked(capsys):
    rows = _vss_table()
    del rows["maintenance.flat_tire"]
    rc, out, _ = _run(rows, "vss", capsys)
    assert rc == 0, out
    rows = _vss_table()
    rows["maintenance.flat_tire"]["threshold_value"] = Decimal("15")  # present, left old
    rc, out, _ = _run(rows, "vss", capsys)
    assert rc == 1
    assert "maintenance.flat_tire threshold_value 15 103.42" in out


def test_only_flat_tire_is_optional():
    assert {eid for eid in align.DESIRED if align.optional_row(eid)} == {"maintenance.flat_tire"}


def test_no_write_call_is_made(capsys):
    for rows, expect in ((_old_table(), "vss"), (_vss_table(), "vss"), ({}, "old")):
        _rc, _out, ddb = _run(rows, expect, capsys)
        assert ddb.calls and {name for name, _ in ddb.calls} == {"scan"}, ddb.calls


def test_read_only_wrapper_refuses_writes():
    ro = align._ReadOnlyDdb(FakeDdb({}))
    for name in ("put_item", "update_item", "delete_item", "batch_write_item", "transact_write_items"):
        with pytest.raises(PermissionError):
            getattr(ro, name)


def test_cli_check_units_routes_to_check_and_not_run(monkeypatch, capsys):
    fake = FakeDdb(_vss_table())

    class Session:
        def __init__(self, **_kw):
            pass

        def client(self, _name):
            return fake

    monkeypatch.setattr(align.boto3, "Session", Session)
    monkeypatch.setattr(align, "run", lambda **_kw: pytest.fail("run() called in --check-units mode"))
    monkeypatch.setattr(sys, "argv", ["align", "--check-units", "vss", "--table", TABLE])
    with pytest.raises(SystemExit) as exc:
        align.main()
    assert exc.value.code == 0
    assert {name for name, _ in fake.calls} == {"scan"}


def test_cli_check_units_excludes_apply(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["align", "--check-units", "vss", "--apply"])
    with pytest.raises(SystemExit) as exc:
        align.main()
    assert exc.value.code == 2
