# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for vss_convert_critical_rules.py (VSS spec T3.10, critical events' stage-1 rules).

Run:
    cd deployment && .venv/bin/python -m pytest scripts/tests/test_vss_convert_critical_rules.py -q -p no:cacheprovider

No network: DynamoDB and STS are moto.

Mutation proof (each applied with an editor, the suite run, the edit reverted, prompt 185):
  (a) window differences converted with the offset too (``_convert_comparison``: the ``kind == "diff"`` branch
      returning ``number * factor + offset``) -> FAILED test_converted_rows_are_the_tuned_vss_rules,
      test_fahrenheit_difference_converts_by_factor_only (7.2 °F rise became -13.78 °C; PSI has no offset, so the
      pressure differences alone would not catch it).
  (b) re-key skipped in ``clear`` (``_convert_block`` clear condition passed ``{}`` as the retired map) ->
      14 FAILED incl. test_converted_rows_are_the_tuned_vss_rules, test_clear_is_rekeyed and every --apply test
      (the clear refuses: signal 67 not in inputs[] after re-key, the engine's EVENT_RULE_INPUT_UNDECLARED).
  (c) ``ConditionExpression`` dropped from ``put_item`` -> FAILED test_apply_row_changed_meanwhile_fails_that_row
      (the concurrent edit was overwritten and the run exited 0).
  (d) idempotence check removed (``if already_converted(...)`` -> ``if False``) -> FAILED
      test_convert_is_idempotent, test_already_converted_row_is_returned_unchanged,
      test_apply_twice_second_run_writes_nothing (rule_version bumped a second time).

--apply preconditions (security review p185 cycle 1 W1, S1, S2; prompt 191): mutants are listed on each test.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import os
import sys

import boto3
import pytest
from moto import mock_aws

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
import align_event_catalog_signals as aec  # noqa: E402
import seed_critical_events as sce  # noqa: E402
import vss_convert_critical_rules as sut  # noqa: E402

# The structural test's position-by-position comparison, loaded under a private name so pytest doesn't collect
# its tests twice.
_spec = importlib.util.spec_from_file_location("_structural_for_convert",
                                               os.path.join(_HERE, "test_seed_rows_structural.py"))
structural = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(structural)

STAGE, REGION = "staging", "us-west-2"
TABLE = f"cms-{STAGE}-critical-event-rules"
SIGNAL_CATALOG = f"cms-{STAGE}-signal-catalog"
EVENT_CATALOG = f"cms-{STAGE}-event-catalog"
SWITCH = "1800000000000"
NOW = int(SWITCH) + 60_000
_CTX: dict = {}  # per-test --apply context, set by the `table` fixture
_REAL_CHECK_UNITS = aec.check_units  # the `table` fixture stubs it
RETIRED = sut.load_retired()
CONV = sut.load_conversions()
SEED_UNITS = sut.load_seed_units()


def _convert_all(rows):
    return [sut.convert_row(r, RETIRED, CONV, SEED_UNITS) for r in rows]


def _flat_units():
    return {sid: next(iter(us)) for sid, us in SEED_UNITS.items() if len(us) == 1}


def _identity_mismatches(converted, monkeypatch, originals=None):
    """Structural comparison with no re-key and no conversion: converted rows are already VSS.

    Stage 1 (``sce.PRE_VSS_ROWS[:3]``) against ``stage1-rules.vss.json`` (which predates ``alert_group``), stage 2a
    (``sce.PRE_VSS_ROWS[3:]`` minus the geofence family, critical events stage 2) against ``stage2-rules.vss.json``."""
    monkeypatch.setattr(structural, "CONV", {})
    monkeypatch.setattr(structural, "REKEY", {})
    originals = sce.PRE_VSS_ROWS if originals is None else originals
    rows = copy.deepcopy(converted)
    for r, o in zip(rows, originals):
        r["rule_version"] = o["rule_version"]  # the bump is checked separately
    # stage1-rules.vss.json predates alert_group and the seed's rule_version 2 that added it (main 161ce322b), so
    # its rows are compared at the file's own version; the bump is checked against the seed by the callers.
    vss1 = structural._load("stage1-rules.vss.json")
    stage1 = [{**{k: v for k, v in r.items() if k != "alert_group"}, "rule_version": f["rule_version"]}
              for r, f in zip(rows[:3], vss1)]
    # The geofence family's rows (geofencing spec 2026-12-12 T3.6) carry no signal terms and are not in
    # stage2-rules.vss.json; drop them before the stage-2a comparison, as structural._stage2a_condition_rows() does.
    stage2a = [r for r in rows[3:] if r.get("family") != "geofence"]
    # stage2-rules.vss.json also holds stage 2b's rows and car_form (T6.5b), both written in VSS units only (the
    # converter refuses car_form): compare against its 2a rows with car_form removed, as the structural test does.
    vss2a = [{k: v for k, v in r.items() if k != "car_form"} for r in structural._vss_fixture_split()[0]]
    return structural.mismatches(stage1, vss1) + structural.mismatches(stage2a, vss2a)


# Stage 2a rows whose car_form T6.5b added and T7.5d removed (two version bumps; as test_seed_critical_events_vss.py).
_CAR_FORM_REMOVED_2A = {"critical_event.ev_battery_heating_fast", "critical_event.drive_overheat_motor",
                        "critical_event.drive_overheat_transmission", "critical_event.charging_system_failed"}


_MOVED_PRE_CAR_VERSION = 1


def _rows_without_2b_additions():
    """sce.ROWS minus stage 2b's additions (T6.5b), mirroring test_seed_critical_events_vss.py: the 2b rows dropped,
    and on each earlier row carrying car_form, car_form removed and rule_version back by one (the bump car_form
    made); the four 2a rows whose car_form T7.5d removed back by two (added, then removed)."""
    out = []
    for r in sce.ROWS:
        if sce.ROW_STAGES.get(r["event_id"]) == "2b":
            continue
        if "car_form" in r:
            # Geofencing T7.2: vehicle_moved's car trigger brought its inputs (VSS units, ROWS only), and its version
            # jumped above staging's stored 11 (prompt 449), so it goes back to its PRE_VSS_ROWS version (geofence
            # rows pass through the converter unbumped).
            moved = r["event_id"] == "critical_event.vehicle_moved"
            drop = ("car_form", "inputs") if moved else ("car_form",)
            r = {k: v for k, v in r.items() if k not in drop}
            r["rule_version"] = _MOVED_PRE_CAR_VERSION if moved else r["rule_version"] - 1
        elif r["event_id"] in _CAR_FORM_REMOVED_2A:
            r = {**r, "rule_version": r["rule_version"] - 2}
        out.append(r)
    return out


# Rows returned unchanged, no bump: the three whose inputs are all in VSS units already (°C, %, V, rpm, bool),
# plus the geofence family's rows, which have no signal inputs to convert (derived from `family`; the count is
# pinned below so a row losing its family fails).
_GEOFENCE = {r["event_id"] for r in sce.PRE_VSS_ROWS if r.get("family") == "geofence"}
_UNCHANGED = {"critical_event.ev_battery_heating_fast", "critical_event.drive_overheat_motor",
              "critical_event.dead_12v_parked"} | _GEOFENCE


# ── conversion ──────────────────────────────────────────────────────────────────

def test_converted_rows_are_the_tuned_vss_rules(monkeypatch):
    """All 18 rows (stage 1, stage 2a and the six geofence pass-through rows) convert to the tuned VSS files. Mutants: `==` dropped from the comparison
    grammar, OR not split, the window-vs-window comparison refused -> stage 2a rows raise."""
    converted = _convert_all(sce.PRE_VSS_ROWS)
    assert len(converted) == 18
    assert len(_GEOFENCE) == 6
    bad = _identity_mismatches(converted, monkeypatch)
    assert not bad, "\n".join(bad)
    # Review p373 c2 W3: the converter's output is the seeded VSS ROWS once stage 2b's additions are taken out.
    assert converted == _rows_without_2b_additions()
    assert [r["rule_version"] for r in converted] == [
        r["rule_version"] + (0 if r["event_id"] in _UNCHANGED else 1) for r in sce.PRE_VSS_ROWS]
    assert [r["enabled"] for r in converted] == [r["enabled"] for r in sce.PRE_VSS_ROWS]
    for r, o in zip(converted, sce.PRE_VSS_ROWS):
        if o["event_id"] in _UNCHANGED:
            assert r == o
    # Review p243 c1 W2: _identity_mismatches strips alert_group from stage 1 (stage1-rules.vss.json predates it),
    # so pin it here: every converted row keeps its seed row's alert_group (P0 grouping and hand-off).
    assert [r.get("alert_group") for r in converted] == [o.get("alert_group") for o in sce.PRE_VSS_ROWS]
    assert {r["event_id"]: r["alert_group"] for r in converted[:3]} == {
        "critical_event.tire_fast_leak": "tire:{label}", "critical_event.engine_overheat_fast": "engine_temp",
        "critical_event.tire_overheat": "tire:{label}"}


def _bool_row(cond, clear="signal(45) >= 12.4", vmax=1, unit="bool", vmin=0, sid=60):
    return {"event_id": "b", "kind": "event", "rule_version": 1, "alert_code": "X", "severity_hint": "P0",
            "rule_type": "hold", "enabled": False, "hold_ms": 5000, "condition": cond,
            "clear": {"condition": clear, "hold_ms": 1, "max_open_ms": 2},
            "inputs": [{"signal_id": 45, "unit": "V", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 20},
                       {"signal_id": sid, "unit": unit, "max_interval_ms": 32000, "valid_min": vmin,
                        "valid_max": vmax},
                       {"signal_id": 66, "unit": "mph", "max_interval_ms": 32000, "valid_min": 0,
                        "valid_max": 160}]}


def test_boolean_input_equality_is_left_as_written():
    out = sut.convert_row(_bool_row("signal(60) == 1 AND signal(66) > 5", clear="signal(66) > 10 OR signal(60) == 0"),
                          RETIRED, CONV, SEED_UNITS)
    assert out["condition"] == "signal(60) == 1 AND signal(66) > 8.05"
    assert out["clear"]["condition"] == "signal(66) > 16.09 OR signal(60) == 0"
    assert out["inputs"][1] == {"signal_id": 60, "unit": "bool", "max_interval_ms": 32000, "valid_min": 0,
                                "valid_max": 1}


@pytest.mark.parametrize("cond,kw,msg", [
    ("signal(66) == 5", {}, "only as a boolean"),            # == on a numeric input
    ("signal(60) == 2", {}, "only as a boolean"),            # == against a number other than 0/1
    ("signal(60) > 0", {}, "only as a boolean"),             # an inequality on a boolean input
    ("signal(60) == 1", {"vmax": 2}, "does not match"),      # range outside [0, 1]: not a boolean input
    ("signal(60) == 1", {"unit": "Bool"}, "does not match"), # unit not exactly "bool"
    ("signal(60) == 1", {"vmin": -1}, "does not match"),     # range below 0: not a boolean input
    ("signal(56) == 1", {"sid": 56}, "does not match"),      # a catalog-unit signal (rpm, no conversion) as "bool"
    ("signal(9999) == 1", {"sid": 9999}, "does not match"),  # no catalog row at all
    ("signal(271) == 1", {"sid": 271}, "value-mapped"),      # value-mapped at the switch (security p237 c1 S1)
    ("last_window_avg(signal(60), 60000) == 1", {}, "only as a boolean"),  # == on a window (security S2 M1)
    ("prev_last_window_avg(signal(45), 60000) > last_window_avg(signal(66), 60000)", {}, "two different signals"),
    ("prev_last_window_avg(signal(60), 60000) > last_window_avg(signal(60), 60000)", {}, "boolean input"),
])
def test_equality_and_window_comparisons_are_refused_outside_their_shapes(cond, kw, msg):
    """Mutants: the `num in ("0","1")` check dropped; the conv == _BOOL refusal dropped; the [0, 1] range check
    dropped; `== "bool"` loosened to a normalised compare; the same-signal check on window-vs-window dropped; a window of a boolean input allowed."""
    with pytest.raises(sut.ConversionError, match=msg):
        sut.convert_row(_bool_row(cond, **kw), RETIRED, CONV, SEED_UNITS)


@pytest.mark.parametrize("kw", [{"vmin": -1}, {"sid": 56}, {"sid": 9999}, {"vmax": 2}, {"sid": 271}])
def test_already_converted_applies_the_boolean_input_check(kw):
    """already_converted must not wave through an input labelled "bool" that the engine would refuse (review p237
    c1 W1 M4: the check loosened to `unit == "bool"`)."""
    row = _bool_row(f"signal({kw.get('sid', 60)}) == 1 AND signal(45) < 11.8", **kw)
    row["inputs"] = row["inputs"][:2]  # 45 (V) and the "bool" input only: every other input is already VSS
    control = _bool_row("signal(60) == 1 AND signal(45) < 11.8")
    control["inputs"] = control["inputs"][:2]
    assert sut.already_converted(control, RETIRED, SEED_UNITS) is True
    assert sut.already_converted(row, RETIRED, SEED_UNITS) is False


def test_window_vs_window_rekeys_a_retired_id():
    """Security p237 c1 S2 M2: the window-vs-window branch re-keys retired IDs (50 -> 257)."""
    row = _coolant_row("prev_last_window_avg(signal(50), 60000) > last_window_avg(signal(50), 60000)")
    assert sut.convert_row(row, RETIRED, CONV, SEED_UNITS)["condition"] == (
        "prev_last_window_avg(signal(257), 60000) > last_window_avg(signal(257), 60000)")


def test_apply_row_enabled_meanwhile_without_a_version_bump_is_not_reverted(table, monkeypatch, capsys):
    """Security p237 c1 S3: an enable that doesn't bump rule_version, between the scan and the put, fails that row."""
    real_scan = sut.scan_rules

    def scan_then_enable(t):
        items = real_scan(t)
        was = next(i for i in items if i["event_id"] == "critical_event.tire_fast_leak")["enabled"]
        t.update_item(Key={"event_id": "critical_event.tire_fast_leak"}, UpdateExpression="SET enabled = :e",
                      ExpressionAttributeValues={":e": not was})
        return items

    before = {k: v["enabled"] for k, v in _live(table).items()}
    monkeypatch.setattr(sut, "scan_rules", scan_then_enable)
    assert _run(apply=True) == 3
    leak = _live(table)["critical_event.tire_fast_leak"]
    assert leak["enabled"] is (not before["critical_event.tire_fast_leak"])  # the concurrent write survives
    assert "signal(67)" in leak["clear"]["condition"]                         # not overwritten
    assert "changed since it was read" in capsys.readouterr().err


def test_window_vs_window_of_one_signal_is_left_as_written():
    cond = "prev_last_window_avg(signal(45), 60000) > last_window_avg(signal(45), 60000)"
    assert sut.convert_row(_bool_row(f"{cond} AND signal(60) == 1"), RETIRED, CONV, SEED_UNITS)["condition"] == (
        f"{cond} AND signal(60) == 1")


def test_converted_rows_pass_the_catalog_unit_check():
    assert sce.check_units(_convert_all(sce.PRE_VSS_ROWS), _flat_units()) == []


def test_unconverted_rows_fail_the_catalog_unit_check():
    """Control: the check above can fail (today's rows against the VSS catalog)."""
    assert sce.check_units(sce.PRE_VSS_ROWS, _flat_units())


def _coolant_row(cond, clear="signal(50) < 220"):
    return {"event_id": "t", "kind": "event", "rule_version": 4, "alert_code": "X", "severity_hint": "P0",
            "rule_type": "condition", "enabled": True, "condition": cond,
            "clear": {"condition": clear, "hold_ms": 1, "max_open_ms": 2},
            "inputs": [{"signal_id": 50, "unit": "°F", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 302}]}


def test_fahrenheit_difference_converts_by_factor_only():
    row = _coolant_row("last_window_avg(signal(50), 60000) - prev_last_window_avg(signal(50), 60000) >= 7.2")
    out = sut.convert_row(row, RETIRED, CONV, SEED_UNITS)
    assert out["condition"] == ("last_window_avg(signal(257), 60000) - prev_last_window_avg(signal(257), 60000)"
                                " >= 4")


def test_fahrenheit_level_converts_by_factor_and_offset():
    out = sut.convert_row(_coolant_row("last_window_avg(signal(50), 60000) >= 230"), RETIRED, CONV, SEED_UNITS)
    assert out["condition"] == "last_window_avg(signal(257), 60000) >= 110"
    assert out["inputs"][0] == {"signal_id": 257, "unit": "Celsius", "max_interval_ms": 32000,
                                "valid_min": -40, "valid_max": 150}
    assert out["clear"] == {"condition": "signal(257) < 104.44", "hold_ms": 1, "max_open_ms": 2}


@pytest.mark.parametrize("factor", [0, -1.8])
def test_non_positive_factor_is_refused(factor):
    """A zero or negative factor would collapse or flip every inequality (review p185 c1 S3: the guard's mutant
    survived). Mutant: the `factor > 0` check removed -> FAILs."""
    conv = copy.deepcopy(CONV)
    conv[257] = dict(conv[257], factor=factor)
    with pytest.raises(sut.ConversionError, match="not positive"):
        sut.convert_row(_coolant_row("last_window_avg(signal(50), 60000) >= 230"), RETIRED, conv, SEED_UNITS)


def test_clear_is_rekeyed():
    out = sut.convert_row(sce.PRE_VSS_ROWS[0], RETIRED, CONV, SEED_UNITS)
    assert "signal(67)" not in out["clear"]["condition"]
    assert out["clear"]["condition"].startswith("signal(196) >= 193.05")


def test_unconverted_signal_211_is_left_alone():
    row = next(r for r in sce.PRE_VSS_ROWS if r["event_id"] == "critical_event.tire_overheat")
    car = next(f for f in sut.convert_row(row, RETIRED, CONV, SEED_UNITS)["forms"] if f["name"] == "car_wide")
    assert car["clear"]["condition"] == "signal(211) < 140"
    assert car["inputs"][0] == {"signal_id": 211, "unit": "°F", "max_interval_ms": 32000,
                                "valid_min": -40, "valid_max": 300}
    assert ">= 10 AND last_window_avg(signal(211), 60000) >= 160 AND" in car["any_of"][0]["condition"]


def test_convert_is_idempotent():
    once = _convert_all(sce.PRE_VSS_ROWS)
    twice = _convert_all(once)
    assert twice == once
    assert [r["rule_version"] for r in twice] == [
        r["rule_version"] + (0 if r["event_id"] in _UNCHANGED else 1) for r in sce.PRE_VSS_ROWS]


def test_already_converted_row_is_returned_unchanged():
    vss = structural._load("stage1-rules.vss.json")
    assert _convert_all(vss) == vss


@pytest.mark.parametrize("cond", [
    "signal(50) * 2 >= 230",                                          # arithmetic
    "signal(50) >= 230 OR NOT signal(50) < 0",                        # NOT after OR
    "NOT signal(50) >= 230",                                          # NOT
    "(signal(50) >= 230)",                                            # parentheses
    "230 <= signal(50)",                                              # reversed comparison
    "signal(50) == 230",                                              # equality
    "signal(50) - last_window_avg(signal(50), 60000) >= 1",           # raw signal minus a window
    "max_window(signal(50), 60000) >= 230",                           # unknown function
])
def test_refuses_unknown_lhs_shape(cond):
    with pytest.raises(sut.ConversionError):
        sut.convert_row(_coolant_row(cond), RETIRED, CONV, SEED_UNITS)


def test_refuses_difference_of_two_different_signals():
    row = copy.deepcopy(sce.PRE_VSS_ROWS[0])
    row["any_of"][0]["condition"] = ("prev_last_window_avg(signal(67), 60000) - "
                                     "last_window_avg(signal(69), 60000) >= 2.03")
    with pytest.raises(sut.ConversionError, match="two different signals"):
        sut.convert_row(row, RETIRED, CONV, SEED_UNITS)


def test_refuses_id_with_conversion_but_no_catalog_unit():
    units = {k: v for k, v in SEED_UNITS.items() if k != 257}
    with pytest.raises(sut.ConversionError, match="no catalog unit"):
        sut.convert_row(_coolant_row("signal(50) >= 230"), RETIRED, CONV, units)


def test_refuses_signal_not_in_inputs():
    with pytest.raises(sut.ConversionError, match="not in inputs"):
        sut.convert_row(_coolant_row("signal(50) >= 230 AND signal(55) >= 1"), RETIRED, CONV, SEED_UNITS)


def test_refuses_unit_that_is_neither_old_nor_vss():
    row = _coolant_row("signal(50) >= 230")
    row["inputs"][0]["unit"] = "K"
    with pytest.raises(sut.ConversionError, match="neither"):
        sut.convert_row(row, RETIRED, CONV, SEED_UNITS)


def test_negative_level_is_a_literal_the_engine_parses():
    out = sut.convert_row(_coolant_row("signal(50) >= 0"), RETIRED, CONV, SEED_UNITS)
    assert out["condition"] == "signal(257) >= -17.78"


# ── CLI against moto ────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _creds(monkeypatch):
    for k in list(os.environ):
        if k.startswith("AWS_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)


def _write_env(env_dir, stage=STAGE, value=SWITCH):
    env_dir.mkdir(parents=True, exist_ok=True)
    body = "DEPLOYMENT_STAGE=x\n" + (f"VSS_UNITS_SWITCH_MS={value}\n" if value is not None else "")
    (env_dir / f"{stage}.env").write_text(body, encoding="utf-8")


@pytest.fixture
def table(tmp_path, monkeypatch):
    """Rules table (today's rows), a live VSS signal catalog, a recorded past switch, the event-catalog check
    stubbed to pass (its refusal is tested against the real function), and a tmp backup dir."""
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name=REGION)
        t = ddb.create_table(TableName=TABLE, KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}],
                             AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"}],
                             BillingMode="PAY_PER_REQUEST")
        for i, row in enumerate(sce.PRE_VSS_ROWS):
            item = sut._to_ddb(copy.deepcopy(row))
            item["enabled"] = i == 0          # a live enabled row stays enabled
            item["note"] = f"keep-{i}"        # an attribute the converter doesn't know about
            t.put_item(Item=item)
        cat = ddb.create_table(TableName=SIGNAL_CATALOG,
                               KeySchema=[{"AttributeName": "signal_id", "KeyType": "HASH"}],
                               AttributeDefinitions=[{"AttributeName": "signal_id", "AttributeType": "N"}],
                               BillingMode="PAY_PER_REQUEST")
        for sid, unit in _flat_units().items():
            cat.put_item(Item={"signal_id": sid, "unit": unit})
        env_dir = tmp_path / "config"
        _write_env(env_dir)
        calls = []

        def check_units(client, name, expect):
            calls.append((client, name, expect))
            return 0

        monkeypatch.setattr(sut._aec, "check_units", check_units)
        _CTX.clear()
        _CTX.update(env_dir=env_dir, backup_dir=tmp_path / "backups", check_calls=calls, catalog=cat)
        yield t
        _CTX.clear()


def _live(t):
    return {r["event_id"]: sce._to_native(r) for r in sut.scan_rules(t)}


def _run(stage=STAGE, session=None, **kw):
    if kw.get("apply"):
        kw.setdefault("switch_ms", SWITCH)
        kw.setdefault("_env_dir", str(_CTX["env_dir"]))
        kw.setdefault("_now_ms", NOW)
        kw.setdefault("_backup_dir", str(_CTX["backup_dir"]))
    return sut.run(stage, REGION, _session=session or boto3.Session(region_name=REGION), **kw)


def _backups():
    d = _CTX["backup_dir"]
    return sorted(d.iterdir()) if d.exists() else []


def test_dry_run_writes_nothing(table, capsys):
    """main() installs the real process guard: any write in the dry run would raise ReadOnlyViolation."""
    import readonly_guard
    before = _live(table)
    try:
        assert sut.main(["--stage", STAGE, "--region", REGION]) == 0
        assert readonly_guard.process_guard_installed()
    finally:
        readonly_guard._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None  # drop the session-level handler the guard registered
    assert _live(table) == before
    out = capsys.readouterr().out
    assert "DRY RUN: 9 row(s) to convert" in out  # 18 rows: 3 already VSS, 6 geofence pass-through (_UNCHANGED)
    assert any(ln.startswith("+") and '"unit": "kPa"' in ln for ln in out.splitlines())


def test_apply_converts_live_rows_and_keeps_other_attributes(table, monkeypatch):
    assert _run(apply=True) == 0
    live = _live(table)
    want = {r["event_id"]: r for r in _convert_all(sce.PRE_VSS_ROWS)}
    for i, row in enumerate(sce.PRE_VSS_ROWS):
        got = live[row["event_id"]]
        assert got["enabled"] is (i == 0)
        assert got.pop("note") == f"keep-{i}"
        got.pop("enabled")
        w = dict(want[row["event_id"]])
        w.pop("enabled")
        assert got == w


def test_apply_twice_second_run_writes_nothing(table, monkeypatch):
    assert _run(apply=True) == 0
    after_first = _live(table)
    assert _run(apply=True) == 0
    assert _live(table) == after_first
    seeded = {r["event_id"]: r["rule_version"] for r in sce.PRE_VSS_ROWS}
    assert {k: r["rule_version"] for k, r in after_first.items()} == {
        k: seeded[k] + (0 if k in _UNCHANGED else 1) for k in after_first}


def test_apply_row_changed_meanwhile_fails_that_row(table, monkeypatch, capsys):
    real_scan = sut.scan_rules

    def scan_then_concurrent_edit(t):
        items = real_scan(t)
        t.update_item(Key={"event_id": "critical_event.tire_fast_leak"},
                      UpdateExpression="SET rule_version = :v, note = :n",
                      ExpressionAttributeValues={":v": 7, ":n": "concurrent"})
        return items

    monkeypatch.setattr(sut, "scan_rules", scan_then_concurrent_edit)
    assert _run(apply=True) == 3
    live = _live(table)
    leak = live["critical_event.tire_fast_leak"]
    assert leak["rule_version"] == 7 and leak["note"] == "concurrent"
    assert "signal(67)" in leak["clear"]["condition"]            # not overwritten
    seeded = {r["event_id"]: r["rule_version"] for r in sce.PRE_VSS_ROWS}
    assert (live["critical_event.engine_overheat_fast"]["rule_version"]
            == seeded["critical_event.engine_overheat_fast"] + 1)  # the others were written
    assert "changed since it was read" in capsys.readouterr().err


def test_row_without_enabled_is_refused_before_any_write(table, capsys):
    """Security p237 c2 S1: a hand-made row with no `enabled` is refused in the plan phase (nothing written)."""
    table.update_item(Key={"event_id": "critical_event.tire_fast_leak"}, UpdateExpression="REMOVE enabled")
    before = _live(table)
    assert _run(apply=True) == 2
    assert _live(table) == before
    assert "enabled is missing" in capsys.readouterr().out


def test_apply_conversion_failure_writes_nothing(table):
    table.put_item(Item=sut._to_ddb(_coolant_row("signal(50) * 2 >= 230")))
    before = _live(table)
    assert _run(apply=True) == 2
    assert _live(table) == before


def test_row_with_car_form_is_refused_and_the_same_row_without_it_converts():
    """VSS review p243 c1 W4: car_form isn't converted, so a row carrying it is refused. Mutant M3 fails here."""
    row = _coolant_row("last_window_avg(signal(50), 60000) >= 230")
    row["car_form"] = {"condition": "signal(50) > 230"}
    with pytest.raises(sut.ConversionError, match="car_form is not converted; write it in VSS units"):
        sut.convert_row(row, RETIRED, CONV, SEED_UNITS)
    del row["car_form"]
    assert sut.convert_row(row, RETIRED, CONV, SEED_UNITS)["condition"] == "last_window_avg(signal(257), 60000) >= 110"


def test_every_seeded_car_form_row_is_refused():
    """Review p373 c2 W3: the seeded rows carrying car_form (the 2b rows since T7.5d, already in VSS units) are
    refused, not returned as already converted. Mutant: the car_form refusal removed from convert_row -> fails."""
    car_rows = [r for r in sce.ROWS if "car_form" in r]
    assert len(car_rows) == 5  # the 2b rows and vehicle_moved (geofencing T7.2)
    for r in car_rows:
        with pytest.raises(sut.ConversionError, match="car_form is not converted"):
            sut.convert_row(r, RETIRED, CONV, SEED_UNITS)


def test_apply_row_with_car_form_exits_2_and_writes_nothing(table, capsys):
    row = _coolant_row("last_window_avg(signal(50), 60000) >= 230")
    row["car_form"] = {"condition": "signal(50) > 230"}
    table.put_item(Item=sut._to_ddb(row))
    before = _live(table)
    assert _run(apply=True) == 2
    assert _live(table) == before and _backups() == []
    assert "car_form is not converted" in capsys.readouterr().out


def test_apply_read_back_mismatch_exits_3(table, monkeypatch):
    class Tampering:
        """Wraps the Table so get_item returns something other than what was written."""
        def __init__(self, t):
            self._t = t

        def __getattr__(self, name):
            return getattr(self._t, name)

        def get_item(self, **kw):
            resp = self._t.get_item(**kw)
            resp["Item"]["rule_version"] = 99
            return resp

    real_resource = boto3.Session.resource

    def resource(self, *a, **kw):
        res = real_resource(self, *a, **kw)
        real_table = res.Table
        res.Table = lambda name: Tampering(real_table(name))
        return res

    monkeypatch.setattr(boto3.Session, "resource", resource)
    assert _run(apply=True) == 3


def test_check_against_catalog_passes_on_this_branch(table):
    assert _run(check_catalog=sut.DEFAULT_CATALOG_SEED) == 0


def test_check_against_catalog_reports_a_mismatch(table, tmp_path, capsys):
    seed = json.load(open(sut.DEFAULT_CATALOG_SEED, encoding="utf-8"))
    for r in seed:
        if str(r.get("signal_id")) == "257":
            r["unit"] = "°F"
    p = tmp_path / "seed.json"
    p.write_text(json.dumps(seed), encoding="utf-8")
    before = _live(table)
    assert _run(apply=True, check_catalog=str(p)) == 1
    assert _live(table) == before
    assert "signal 257 unit mismatch" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [
    ["--region", REGION], ["--stage", STAGE], ["--stage", "Bad_Stage", "--region", REGION],
    ["--stage", STAGE, "--region", "uswest2"],
])
def test_stage_and_region_required_and_validated(argv):
    assert sut.main(argv) == 2


# ── --apply preconditions (security review p185 cycle 1 W1, S1, S2) ─────────────

def _assert_refused_untouched(t, rc, capsys, msg):
    before_n = len(_backups())
    assert rc == 1
    assert _live(t) == {r["event_id"]: r for r in (sce._to_native(i) for i in _initial_items())}
    assert len(_backups()) == before_n == 0, "refused before the backup"
    assert msg in capsys.readouterr().err


def _initial_items():
    out = []
    for i, row in enumerate(sce.PRE_VSS_ROWS):
        item = copy.deepcopy(row)
        item["enabled"] = i == 0
        item["note"] = f"keep-{i}"
        out.append(item)
    return out


@pytest.mark.parametrize("kw, env, msg", [
    ({"switch_ms": None}, SWITCH, "requires --switch-ms"),
    ({"switch_ms": "18000000000"}, SWITCH, "not a 13-digit"),             # too short
    ({"switch_ms": "0800000000000"}, SWITCH, "not a 13-digit"),           # leading zero
    ({"switch_ms": "1800000000001"}, SWITCH, "!= VSS_UNITS_SWITCH_MS"),   # mismatch
    ({}, None, "has no VSS_UNITS_SWITCH_MS"),                             # key missing from <stage>.env
    ({"_now_ms": int(SWITCH) - 1}, SWITCH, "in the future"),              # switch not yet reached
])
def test_apply_refuses_without_a_recorded_past_switch(table, capsys, kw, env, msg):
    """Mutants: check 1 dropped (`if apply:` -> `if False:` around check_switch_ms) -> FAILs every case;
    the future-time check dropped -> FAILs the "in the future" case."""
    _write_env(_CTX["env_dir"], value=env)
    _assert_refused_untouched(table, _run(apply=True, **kw), capsys, msg)
    assert _CTX["check_calls"] == []  # refused before any AWS read


def test_apply_refuses_when_the_stage_env_file_is_missing(table, capsys, tmp_path):
    _assert_refused_untouched(table, _run(apply=True, _env_dir=str(tmp_path / "nowhere")), capsys, "cannot read")


def test_dry_run_needs_no_switch_ms(table):
    assert _run(_env_dir="/nonexistent") == 0


def test_apply_refuses_when_the_event_catalog_is_not_vss(table, capsys, monkeypatch):
    """The real check_units against an empty event catalog (every converted threshold missing -> 1).
    Mutant: check 2 dropped (`if rc != 0:` -> `if False:`) -> FAILs."""
    monkeypatch.setattr(sut._aec, "check_units", _REAL_CHECK_UNITS)
    boto3.client("dynamodb", region_name=REGION).create_table(
        TableName=EVENT_CATALOG, KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"}], BillingMode="PAY_PER_REQUEST")
    _assert_refused_untouched(table, _run(apply=True), capsys, "is not in VSS units")


def test_apply_refuses_when_the_event_catalog_read_fails(table, capsys, monkeypatch):
    """Security p191 c2 W1 R1: a denied read is a refusal, never a pass.
    Mutant R1: the `except` sets `rc = 0` instead of returning 1 -> FAILs."""
    from botocore.exceptions import ClientError

    def denied(client, name, expect):
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "test"}}, "Scan")

    monkeypatch.setattr(sut._aec, "check_units", denied)
    _assert_refused_untouched(table, _run(apply=True), capsys, "check-units vss")


def test_apply_refuses_when_the_event_catalog_table_is_missing(table, capsys, monkeypatch):
    """The real check_units against no event-catalog table (ResourceNotFoundException). Mutant R1 -> FAILs."""
    monkeypatch.setattr(sut._aec, "check_units", _REAL_CHECK_UNITS)
    _assert_refused_untouched(table, _run(apply=True), capsys, EVENT_CATALOG)


def test_apply_refuses_when_the_live_signal_catalog_read_fails(table, capsys):
    """Security p191 c2 W1 R2: no fallback to the repo seed when the live catalog can't be read.
    Mutant R2: the `except` falls back to `live_units = catalog_units` -> FAILs."""
    boto3.client("dynamodb", region_name=REGION).delete_table(TableName=SIGNAL_CATALOG)
    _assert_refused_untouched(table, _run(apply=True), capsys, SIGNAL_CATALOG)


def test_apply_checks_the_event_catalog_with_the_operator_session(table):
    assert _run(apply=True) == 0
    [(client, name, expect)] = _CTX["check_calls"]
    assert (name, expect) == (EVENT_CATALOG, "vss")
    assert client.meta.service_model.service_name == "dynamodb"


def test_apply_refuses_when_the_live_signal_catalog_disagrees(table, capsys):
    """The repo seed is VSS but the live catalog still says PSI for 196 (catalog not switched).
    Mutant: check 3 dropped (`if problems:` after the live check -> `if False:`) -> FAILs."""
    _CTX["catalog"].put_item(Item={"signal_id": 196, "unit": "PSI"})
    rc = _run(apply=True, check_catalog=sut.DEFAULT_CATALOG_SEED)   # the seed-file check still passes
    _assert_refused_untouched(table, rc, capsys, "against the live")


def test_apply_refuses_when_the_live_signal_catalog_is_missing_an_id(table, capsys):
    _CTX["catalog"].delete_item(Key={"signal_id": 257})
    _assert_refused_untouched(table, _run(apply=True), capsys, "against the live")


def test_apply_writes_a_backup_of_the_scanned_rows_first(table, monkeypatch, capsys):
    """Mutant: backup moved after the write loop -> FAILs (the put sees no backup file)."""
    real_put = sut._merged_item
    seen = []

    def merged(raw, native, converted):
        seen.append(len(_backups()))
        return real_put(raw, native, converted)

    monkeypatch.setattr(sut, "_merged_item", merged)
    assert _run(apply=True) == 0
    assert seen and all(n == 1 for n in seen), "backup exists before the first put"
    [path] = _backups()
    assert path.name == f"critical-event-rules-pre-convert-{STAGE}-{NOW // 1000}.json"
    saved = {r["event_id"]: r for r in json.loads(path.read_text(encoding="utf-8"))}
    assert saved == {r["event_id"]: r for r in _initial_items()}   # the raw rows, pre-convert
    out = capsys.readouterr().out
    assert str(path) in out and "catalog rollback" in out


def test_apply_backup_failure_writes_nothing(table, capsys, tmp_path):
    blocker = tmp_path / "a-file"
    blocker.write_text("x", encoding="utf-8")
    _CTX["backup_dir"] = blocker / "sub"          # mkdir under a file fails
    _assert_refused_untouched(table, _run(apply=True), capsys, "backup failed")


def test_help_says_restore_needs_a_catalog_rollback(capsys):
    with pytest.raises(SystemExit):
        sut.main(["--help"])
    assert "catalog rollback" in capsys.readouterr().out
    assert "catalog rollback" in sut.__doc__


# S1: the prod and seeder-role guards (their mutants survived in review p185 cycle 1).

def test_prod_apply_without_confirm_prod_refuses(table, capsys):
    """Mutant: the `--stage prod --apply` confirm check removed -> FAILs."""
    _write_env(_CTX["env_dir"], stage="prod")
    assert _run(stage="prod", apply=True) == 1
    assert "requires --confirm-prod" in capsys.readouterr().err
    assert _CTX["check_calls"] == []


def test_prod_apply_with_the_wrong_account_refuses(table, capsys):
    """Mutant: the `account != confirm_prod` check removed -> FAILs."""
    _write_env(_CTX["env_dir"], stage="prod")
    assert _run(stage="prod", apply=True, confirm_prod="not-this-account") == 1
    assert "!= caller account" in capsys.readouterr().err
    assert _CTX["check_calls"] == []


class _StsSpy:
    """A Session whose STS client records assume_role and can fail it."""

    def __init__(self, fail=False):
        self._s = boto3.Session(region_name=REGION)
        self.fail, self.assumed = fail, []

    def __getattr__(self, name):
        return getattr(self._s, name)

    def client(self, service, **kw):
        c = self._s.client(service, **kw)
        if service != "sts":
            return c
        spy, real = self, c.assume_role

        def assume_role(**a):
            spy.assumed.append(a["RoleArn"])
            if spy.fail:
                raise RuntimeError("AccessDenied (test)")
            return real(**a)

        c.assume_role = assume_role
        return c


def test_apply_assumes_the_seeder_role(table):
    """Mutant: the seeder-role assumption skipped (writes under the operator session) -> FAILs."""
    spy = _StsSpy()
    assert _run(apply=True, session=spy) == 0
    account = boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]
    assert spy.assumed == [sce.build_seeder_role_arn(account, STAGE, REGION)]


def _record_table_keys(monkeypatch):
    """{table name: access key of the Session that built its Table} for every Table built in the run."""
    seen = {}
    real_resource = boto3.Session.resource

    def resource(self, *a, **kw):
        res = real_resource(self, *a, **kw)
        real_table, key = res.Table, self.get_credentials().access_key

        def table_(name):
            seen.setdefault(name, set()).add(key)
            return real_table(name)

        res.Table = table_
        return res

    monkeypatch.setattr(boto3.Session, "resource", resource)
    return seen


def test_apply_writes_the_rules_with_the_seeder_credentials(table, monkeypatch):
    """Review p191 c1 W4: the writes go out under the assumed role, not the operator session.
    Mutant M1: `ddb_session = session` after the assumed-role session is built -> FAILs."""
    spy = _StsSpy()
    keys = _record_table_keys(monkeypatch)
    real_client = spy.client

    def client(service, **kw):
        c = real_client(service, **kw)
        if service == "sts":
            inner = c.assume_role

            def assume_role(**a):
                resp = inner(**a)
                spy.issued = resp["Credentials"]["AccessKeyId"]
                return resp

            c.assume_role = assume_role
        return c

    spy.client = client
    assert _run(apply=True, session=spy) == 0
    operator = boto3.Session(region_name=REGION).get_credentials().access_key
    assert spy.issued != operator
    assert keys[TABLE] == {spy.issued}
    assert keys[SIGNAL_CATALOG] == {operator}  # the live catalog read stays on the operator session


def test_apply_checks_the_event_catalog_with_operator_credentials(table):
    """Review p191 c1 S1 M2: the event-catalog check runs under the operator session (the seeder role has no
    read on it). Mutant: check_units given a seeder-session client -> FAILs."""
    assert _run(apply=True, session=_StsSpy()) == 0
    [(client, _, _)] = _CTX["check_calls"]
    operator = boto3.Session(region_name=REGION).get_credentials().access_key
    assert client._request_signer._credentials.access_key == operator


def test_apply_live_check_covers_rows_that_need_no_conversion(table, capsys):
    """Review p191 c1 S1 M11: an already-VSS row is checked against the live catalog too.
    Mutant: the live check given only the converted rows -> FAILs."""
    sid, unit = 36, _flat_units()[36]
    row = {"event_id": "critical_event.t_vss", "kind": "event", "rule_version": 1, "alert_code": "X",
           "severity_hint": "P1", "rule_type": "condition", "enabled": False,
           "condition": f"signal({sid}) >= 1", "clear": {"condition": f"signal({sid}) < 1", "hold_ms": 1,
                                                          "max_open_ms": 2},
           "inputs": [{"signal_id": sid, "unit": unit, "max_interval_ms": 32000}]}
    assert sut.convert_row(row, RETIRED, CONV, SEED_UNITS) == row  # needs no conversion
    table.put_item(Item=sut._to_ddb(row))
    _CTX["catalog"].put_item(Item={"signal_id": sid, "unit": "rad"})
    before = _live(table)
    assert _run(apply=True) == 1
    assert _live(table) == before and _backups() == []
    assert "against the live" in capsys.readouterr().err


def test_apply_refuses_several_recorded_switch_values(table, capsys):
    """Review p191 c1 S1 M13. Mutant: the "several values" refusal removed -> FAILs."""
    env = _CTX["env_dir"] / f"{STAGE}.env"
    env.write_text(f"VSS_UNITS_SWITCH_MS={SWITCH}\nVSS_UNITS_SWITCH_MS=1700000000000\n", encoding="utf-8")
    _assert_refused_untouched(table, _run(apply=True), capsys, "several VSS_UNITS_SWITCH_MS")


def test_apply_assume_role_failure_refuses_before_any_scan(table, monkeypatch, capsys):
    scans = []
    monkeypatch.setattr(sut, "scan_rules", lambda t: scans.append(t) or [])
    spy = _StsSpy(fail=True)
    assert _run(apply=True, session=spy) == 1
    assert spy.assumed and scans == [] and _CTX["check_calls"] == []
    assert "seeder role" in capsys.readouterr().err
