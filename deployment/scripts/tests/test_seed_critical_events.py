# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for seed_critical_events.py (spec T3.4).

Run:
    cd deployment && \
    ~/connected-mobility-guidance-on-aws/deployment/.venv/bin/python \
    -m pytest scripts/tests/test_seed_critical_events.py -q

No network; all AWS calls are intercepted by moto.

Mutations and their catching tests:
    --apply without --stage proceeds           → test_apply_requires_stage
    prod confirm skipped                       → test_prod_requires_confirm
    unit check skipped                         → test_unit_mismatch_refuses
    a row enabled: True                        → test_rows_enabled_false
    dry run writes                             → test_dry_run_no_write
"""
from __future__ import annotations

import json
import os
import sys

import boto3
import pytest
from moto import mock_aws

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
import seed_critical_events as sut  # noqa: E402


@pytest.fixture(autouse=True)
def _pre_vss_rows(monkeypatch):
    """This file pins the v0.5.x rows (PRE_VSS_ROWS) and runs them against a pre-VSS catalog. The seeded VSS rows
    (ROWS) are pinned in test_seed_critical_events_vss.py (VSS spec T3.10, prompt 286)."""
    monkeypatch.setattr(sut, "ROWS", sut.PRE_VSS_ROWS)

_REPO = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))

# Frozen export of PRE_VSS_ROWS (SeedRowsCmsUnitsTest.java, EventRuleSourceTest.java); seed-rows.json is now ROWS
_SEED_ROWS_JSON = os.path.join(
    _REPO, "modules", "flink", "src", "test", "resources",
    "critical-events", "rules", "seed-rows.pre-vss.json"
)

STAGE = "staging"
REGION = "us-west-2"
# moto's default account id for GetCallerIdentity
MOTO_ACCOUNT = "123456789012"
RULES_TABLE = f"cms-{STAGE}-critical-event-rules"
CATALOG_TABLE = f"cms-{STAGE}-signal-catalog"

# Signal catalog entries required by the three rows (today's staging IDs, prompt 125)
# Pressures: 67/69/72/74 (FL/FR/RL/RR), Coolant: 50, Tire temps: 197/200/203/206, Car-wide: 211
_CATALOG_SIGNALS = [
    (67, "PSI"), (197, "°F"), (69, "PSI"), (200, "°F"),
    (72, "PSI"), (203, "°F"), (74, "PSI"), (206, "°F"),
    (211, "°F"), (50, "°F"),
    (196, "PSI"), (199, "PSI"), (202, "PSI"), (205, "PSI"),
    # Stage 2a inputs, today's staging units (VSS 6.1 spec classification of the staging catalog)
    (55, "PSI"), (56, "rpm"), (59, "%"), (64, "°F"), (66, "mph"),
    (255, "°C"), (276, "%"), (278, "°C"), (279, "°C"),
    # Boolean-input rows (prompt 199): 12 V, ignition ("bool"), hazards ("" in the staging catalog)
    (45, "V"), (60, "bool"), (139, ""),
]


@pytest.fixture(autouse=True)
def _creds(monkeypatch):
    for k in list(os.environ):
        if k.startswith("AWS_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)


def _make_tables(ddb_client):
    for name, key_type in [(RULES_TABLE, "S"), (CATALOG_TABLE, "N")]:
        pk = "event_id" if key_type == "S" else "signal_id"
        ddb_client.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": pk, "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": pk, "AttributeType": key_type}],
            BillingMode="PAY_PER_REQUEST",
        )


def _seed_catalog(ddb_client, signals=_CATALOG_SIGNALS):
    for sid, unit in signals:
        ddb_client.put_item(
            TableName=CATALOG_TABLE,
            Item={
                "signal_id": {"N": str(sid)},
                "unit": {"S": unit},
            },
        )


# ── 1. Row content ──────────────────────────────────────────────────────────

def test_rows_match_stage1_except_enabled():
    """ROWS has exactly 3 stage-1 rows with expected event IDs, alert codes, and enabled=False.
    Updated 2026-12-09 (prompt 125): stage1-rules.test.json uses pre-migration IDs; direct
    structural checks replace the file comparison to reflect today's staging IDs."""
    expected = [
        ("critical_event.tire_fast_leak",      "EVT_TIRE_FAST_LEAK"),
        ("critical_event.engine_overheat_fast", "EVT_ENGINE_OVERHEAT_FAST"),
        ("critical_event.tire_overheat",        "EVT_TIRE_OVERHEAT"),
    ]
    assert len(sut.ROWS) == 18, f"Expected 18 rows (3 stage 1 + 9 stage 2a + 6 geofence, stage 3), got {len(sut.ROWS)}"
    for row, (eid, code) in zip(sut.ROWS[:3], expected):
        assert row["event_id"] == eid, f"event_id mismatch: {row['event_id']!r} != {eid!r}"
        assert row["alert_code"] == code, f"{eid}: alert_code {row['alert_code']!r} != {code!r}"
        assert row["enabled"] is False, f"{eid}: enabled must be False"
        assert row["kind"] == "event"
        assert row["rule_version"] == 2, f"{eid}: stage 1 rows are at version 2 (alert_group, prompt 240)"
        assert row["rule_type"] == "condition"


def test_rows_enabled_false():
    """Every row in ROWS has enabled=False.  Mutation: set one to True → fails here."""
    for row in sut.ROWS:
        assert row["enabled"] is False, f"{row['event_id']}: enabled must be False"


def test_provisional_flag():
    """PROVISIONAL_PENDING_T2_6 is False since ROWS moved to VSS 6.1 (T3.10, prompt 286); the header still prints it."""
    assert sut.PROVISIONAL_PENDING_T2_6 is False


def test_three_rows_with_kind_event():
    assert len(sut.ROWS) == 18
    for i, row in enumerate(sut.ROWS):
        assert row["kind"] == "event"
        assert row["rule_version"] == (2 if i < 3 else 1)
    for row in sut.ROWS[:3]:
        assert row["rule_type"] == "condition"


def test_all_rows_pass_unit_check_against_staging_catalog():
    """Every row (stage 1 + 2a) passes check_units (the Java validator's unit rules) against today's staging
    catalog units (pre-VSS, PRE_VSS_ROWS via this file's fixture). The Java validator runs on seed-rows.pre-vss.json
    (SeedRowsCmsUnitsTest) and, for the VSS ROWS, seed-rows.json (SeedRowsParityTest).
    Mutation: unit "kPa" on oil 55 → mismatch error → fails here."""
    catalog = {sid: unit for sid, unit in _CATALOG_SIGNALS}
    assert sut.check_units(sut.ROWS, catalog) == []


def test_check_units_accepts_bool_input_as_java_does():
    """EventRuleValidator step 7 (prompt 199): a no-unit catalog signal is accepted as an input only when the row
    writes unit "bool" exactly and valid range is within [0, 1]. Mutation: a bool input valid_max 2 → refused."""
    catalog = {60: "bool", 139: ""}
    ok = [{"event_id": "t.ok", "inputs": [{"signal_id": 60, "unit": "bool", "valid_min": 0, "valid_max": 1},
                                          {"signal_id": 139, "unit": "bool", "valid_min": 0, "valid_max": 1}]}]
    assert sut.check_units(ok, catalog) == []
    wide = [{"event_id": "t.wide", "inputs": [{"signal_id": 60, "unit": "bool", "valid_min": 0, "valid_max": 2}]}]
    assert any("60" in e for e in sut.check_units(wide, catalog))
    neg = [{"event_id": "t.neg", "inputs": [{"signal_id": 60, "unit": "bool", "valid_min": -1, "valid_max": 1}]}]
    assert any("60" in e for e in sut.check_units(neg, catalog))
    blank = [{"event_id": "t.blank", "inputs": [{"signal_id": 139, "unit": "", "valid_min": 0, "valid_max": 1}]}]
    assert any("139" in e for e in sut.check_units(blank, catalog))
    # A numeric catalog unit can't be bypassed by writing "bool"
    assert any("45" in e for e in sut.check_units(
        [{"event_id": "t.v", "inputs": [{"signal_id": 45, "unit": "bool", "valid_min": 0, "valid_max": 1}]}],
        {45: "V"}))


def test_bool_inputs_in_rows_are_unit_bool_range_0_1():
    """Every seeded input on ignition 60 / hazards 139 is unit "bool", 0..1 (the only form the validator takes)."""
    seen = set()
    for r in sut.ROWS:
        for i in sut._all_inputs(r):
            if i["signal_id"] in (60, 139):
                seen.add(i["signal_id"])
                assert (i["unit"], i["valid_min"], i["valid_max"]) == ("bool", 0, 1), r["event_id"]
    assert seen == {60, 139}


# ── 2. Dry run ───────────────────────────────────────────────────────────────

@mock_aws()
def test_dry_run_no_write():
    """Dry run prints diff but writes nothing.
    Mutation: dry-run guard disabled → code reaches PutItem; items non-empty.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)  # unit check passes so the write path is reachable
    session = boto3.Session(region_name=REGION)
    rc = sut.run(stage=STAGE, region=REGION, apply=False, base_session=session)
    assert rc == 0
    items = ddb.scan(TableName=RULES_TABLE)["Items"]
    assert items == [], f"dry run must write nothing; got {len(items)} item(s)"


# ── 3. --apply guards ────────────────────────────────────────────────────────

def test_apply_requires_stage(capsys):
    """--apply without --stage exits non-zero with the specific guard message.
    Mutation: guard disabled → stderr won't contain '--apply requires --stage'.
    """
    rc = sut.run(stage=None, apply=True)
    assert rc != 0
    assert "--apply requires --stage" in capsys.readouterr().err


def test_prod_requires_confirm(capsys):
    """--stage prod without --confirm-prod exits non-zero with the guard message.
    Mutation: guard skipped → reaches GetCallerIdentity, different error message.
    """
    rc = sut.run(stage="prod", apply=True, confirm_prod=None)
    assert rc != 0
    assert "--confirm-prod" in capsys.readouterr().err


@mock_aws()
def test_prod_wrong_account():
    """--confirm-prod with wrong account exits non-zero before any write.
    Mutation: skip account check → rc would be 0 and writes would proceed.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    rc = sut.run(
        stage="prod",
        region=REGION,
        apply=True,
        confirm_prod="000000000000",  # wrong account; moto returns 123456789012
        base_session=session,
    )
    assert rc != 0
    items = ddb.scan(TableName=RULES_TABLE)["Items"]
    assert items == [], "no rows should be written when account doesn't match"


# ── 4. AssumeRole ARN ────────────────────────────────────────────────────────

def test_build_seeder_role_arn():
    """ARN format: arn:aws:iam::{account}:role/cms-{stage}-critical-event-rules-seeder-{region}.
    Mutation: wrong format → build_seeder_role_arn returns something unexpected.
    """
    arn = sut.build_seeder_role_arn("123456789012", "staging", "us-west-2")
    assert arn == (
        "arn:aws:iam::123456789012:role/"
        "cms-staging-critical-event-rules-seeder-us-west-2"
    )


@mock_aws()
def test_apply_uses_assumed_session():
    """run() with --apply calls AssumeRole and writes via the assumed session."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    rc = sut.run(stage=STAGE, region=REGION, apply=True, base_session=session)
    assert rc == 0, "apply with correct catalog should succeed"
    items = ddb.scan(TableName=RULES_TABLE)["Items"]
    assert len(items) == 18, "all 18 rows must be written"


# ── 5. Unit check ────────────────────────────────────────────────────────────

@mock_aws()
def test_unit_mismatch_refuses():
    """A catalog unit mismatch refuses the whole run without writing any row.
    Mutation: skip unit check → rows get written despite the mismatch.
    """
    # Seed catalog with signal 67 having wrong unit
    bad_catalog = [(sid, "kPa" if sid == 67 else unit)
                   for sid, unit in _CATALOG_SIGNALS]
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb, bad_catalog)
    session = boto3.Session(region_name=REGION)
    rc = sut.run(stage=STAGE, region=REGION, apply=True, base_session=session)
    assert rc != 0
    items = ddb.scan(TableName=RULES_TABLE)["Items"]
    assert items == [], "no rows written on unit mismatch"


@mock_aws()
def test_unit_missing_refuses():
    """A signal missing from the catalog refuses the run.
    Mutation: missing check treated as OK → rc would be 0.
    """
    # Omit signal 50 (coolant) from catalog
    partial = [(sid, unit) for sid, unit in _CATALOG_SIGNALS if sid != 50]
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb, partial)
    session = boto3.Session(region_name=REGION)
    rc = sut.run(stage=STAGE, region=REGION, apply=True, base_session=session)
    assert rc != 0
    items = ddb.scan(TableName=RULES_TABLE)["Items"]
    assert items == [], "no rows written when catalog entry is missing"


def test_check_units_ok():
    catalog = {sid: unit for sid, unit in _CATALOG_SIGNALS}
    errors = sut.check_units(sut.ROWS, catalog)
    assert errors == []


def test_check_units_mismatch():
    catalog = {sid: unit for sid, unit in _CATALOG_SIGNALS}
    catalog[67] = "kPa"
    errors = sut.check_units(sut.ROWS, catalog)
    assert any("67" in e for e in errors)
    assert any("mismatch" in e for e in errors)


# ── 6. --export ──────────────────────────────────────────────────────────────

def test_export_roundtrip(tmp_path):
    """export_rows writes valid JSON that round-trips back to ROWS."""
    out = tmp_path / "rows.json"
    sut.export_rows(str(out))
    loaded = json.loads(out.read_text(encoding="utf-8"))
    assert loaded == sut.ROWS


def test_export_sorted_keys(tmp_path):
    """Exported JSON has sorted keys and indent 2."""
    out = tmp_path / "rows.json"
    sut.export_rows(str(out))
    text = out.read_text(encoding="utf-8")
    # First key in first object must be alert_code (alphabetically first among top-level fields)
    first_key_line = next(l for l in text.splitlines() if ":" in l and "\"" in l)
    assert '"alert_code"' in first_key_line


def test_seed_rows_json_matches_export(tmp_path):
    """The committed seed-rows.json equals what --export produces.
    Mutation: a row's field changed in ROWS without regenerating the file → fails.
    """
    out = tmp_path / "fresh.json"
    sut.export_rows(str(out))
    fresh = json.loads(out.read_text(encoding="utf-8"))
    assert os.path.isfile(_SEED_ROWS_JSON), (
        f"seed-rows.json not found at {_SEED_ROWS_JSON}; "
        "run: python3 seed_critical_events.py --export <path>"
    )
    committed = json.loads(open(_SEED_ROWS_JSON, encoding="utf-8").read())
    assert fresh == committed, (
        "seed-rows.pre-vss.json differs from PRE_VSS_ROWS; it is a frozen export of the v0.5.x rows"
    )


# ── 7. PutItem condition: don't overwrite a newer row ─────────────────────

@mock_aws()
def test_newer_rule_version_not_overwritten():
    """PutItem condition refuses to overwrite a row with a higher rule_version.
    Mutation: unconditional put → newer row gets overwritten; table count still 3
    but the existing row is clobbered (we check rule_version on the item).
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    # Pre-seed one row with rule_version=2 (newer than the seed row's version 1)
    ddb.put_item(
        TableName=RULES_TABLE,
        Item={
            "event_id": {"S": "critical_event.tire_fast_leak"},
            "rule_version": {"N": "2"},
            "enabled": {"BOOL": True},
            "kind": {"S": "event"},
        },
    )
    session = boto3.Session(region_name=REGION)
    # run should succeed but skip the newer row
    rc = sut.run(stage=STAGE, region=REGION, apply=True, base_session=session)
    assert rc == 0
    item = ddb.get_item(
        TableName=RULES_TABLE,
        Key={"event_id": {"S": "critical_event.tire_fast_leak"}},
    )["Item"]
    assert item["rule_version"]["N"] == "2", "newer rule_version must NOT be overwritten"


# ── 8. unit_normalise (S10) ──────────────────────────────────────────────────

def test_unit_normalise_exact_match():
    """Units not in the table compare as exact text: psi ≠ PSI."""
    assert sut.unit_normalise("psi") == "psi"
    assert sut.unit_normalise("PSI") == "PSI"
    assert sut.unit_normalise("psi") != sut.unit_normalise("PSI"), \
        "psi and PSI are different units (not in the normalise table)"


def test_unit_normalise_table_aliases():
    """Table aliases normalise to the same token: % == percent, °C == Celsius."""
    assert sut.unit_normalise("%") == sut.unit_normalise("percent"), \
        "% and percent must normalise to the same token"
    assert sut.unit_normalise("°C") == sut.unit_normalise("Celsius"), \
        "°C and Celsius must normalise to the same token"
    assert sut.unit_normalise("seconds") == sut.unit_normalise("s"), \
        "seconds and s must normalise to the same token"


def test_unit_normalise_no_unit_tokens():
    """bool, enum, count, level normalise to None."""
    for tok in ("bool", "enum", "count", "level"):
        assert sut.unit_normalise(tok) is None, f"{tok!r} should normalise to None"


def test_unit_normalise_none_and_empty():
    assert sut.unit_normalise(None) is None
    assert sut.unit_normalise("") is None
    assert sut.unit_normalise("   ") is None


def test_check_units_uses_normalise_so_alias_matches():
    """check_units must accept catalog=percent when rule='%' (via unit_normalise)."""
    # Fake catalog: signal 67 stored as "percent" in the catalog
    catalog = {sid: ("percent" if sid == 67 else unit)
               for sid, unit in _CATALOG_SIGNALS}
    # Row uses "%"; without normalise this would fail; with normalise it passes
    rows_pct = [{
        "event_id": "test.pct",
        "inputs": [{"signal_id": 67, "unit": "%"}],
    }]
    errors = sut.check_units(rows_pct, catalog)
    assert errors == [], f"'%' and 'percent' should match via unit_normalise: {errors}"


def test_check_units_psi_vs_PSI_still_mismatch():
    """PSI ≠ psi even after normalise (neither is in the alias table)."""
    catalog = {67: "PSI"}
    rows_lower = [{"event_id": "test.psi", "inputs": [{"signal_id": 67, "unit": "psi"}]}]
    errors = sut.check_units(rows_lower, catalog)
    assert any("67" in e and "mismatch" in e for e in errors), \
        "psi vs PSI should be a mismatch: " + str(errors)


def test_check_units_no_unit_refused_as_java_does():
    """Java EventRuleValidator refuses a catalog unit that normalises to "no unit" (bool/enum/count/level), even when
    the row carries the same text; the seeder must agree (prompt 97)."""
    catalog = {67: "bool"}
    rows = [{"event_id": "test.bool", "inputs": [{"signal_id": 67, "unit": "bool"}]}]
    errors = sut.check_units(rows, catalog)
    assert any("67" in e and "no measurable unit" in e for e in errors), errors
    rows_blank = [{"event_id": "test.blank", "inputs": [{"signal_id": 67, "unit": ""}]}]
    assert any("mismatch" in e for e in sut.check_units(rows_blank, {67: "PSI"}))


# ── 9. changed: row version guard (S10) ────────────────────────────────────────

@mock_aws()
def test_same_version_changed_row_not_overwritten():
    """A content-changed row with same rule_version must NOT overwrite the stored row.
    Mutation: lte → lt reversed (back to lte) → stored row would be overwritten; we check
    the stored 'enabled' field which the seed row has as False but stored is True.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    # Pre-seed at the seed row's rule_version (2) with enabled=True (seed row has enabled=False)
    ddb.put_item(
        TableName=RULES_TABLE,
        Item={
            "event_id": {"S": "critical_event.tire_fast_leak"},
            "rule_version": {"N": "2"},
            "enabled": {"BOOL": True},
            "kind": {"S": "event"},
        },
    )
    session = boto3.Session(region_name=REGION)
    # run with rule_version=2 (same as stored); must NOT overwrite
    rc = sut.run(stage=STAGE, region=REGION, apply=True, base_session=session)
    assert rc == 0
    item = ddb.get_item(
        TableName=RULES_TABLE,
        Key={"event_id": {"S": "critical_event.tire_fast_leak"}},
    )["Item"]
    # enabled must still be True (the stored value), not False (the seed value)
    assert item["enabled"]["BOOL"] is True, \
        "same-version row must NOT overwrite stored row (lt guard)"


@mock_aws()
def test_plan_annotates_changed_same_version(capsys):
    """Dry-run plan must label a changed same-version row with SKIP annotation."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    # Pre-seed at the seed row's rule_version (2) with a different field value
    ddb.put_item(
        TableName=RULES_TABLE,
        Item={
            "event_id": {"S": "critical_event.tire_fast_leak"},
            "rule_version": {"N": "2"},
            "enabled": {"BOOL": True},
            "kind": {"S": "event"},
        },
    )
    session = boto3.Session(region_name=REGION)
    rc = sut.run(stage=STAGE, region=REGION, apply=False, base_session=session)
    assert rc == 0
    out = capsys.readouterr().out
    assert "SKIP" in out and "rule_version" in out, \
        f"plan must annotate same-version changed row with SKIP; got:\n{out}"


# ── 10. Today's IDs and threshold values (prompt 125) ──────────────────────

_TODAY_INPUT_IDS = frozenset({67, 69, 72, 74, 50, 196, 199, 202, 205, 197, 200, 203, 206, 211,
                              55, 56, 59, 64, 66, 255, 276, 278, 279,  # stage 2a
                              45, 60, 139})  # stage 2a boolean-input rows


def test_input_ids_are_today_set():
    """Every input signal_id across all ROWS is in today's staging ID set.
    Mutation: coolant input left at 257 → 257 not in set → fails.
    Mutation: pressure input left at 196 → 196 not in set → fails.
    """
    seen = set()
    for row in sut.ROWS:
        for inp in sut._all_inputs(row):
            seen.add(inp["signal_id"])
    extra = seen - _TODAY_INPUT_IDS
    assert not extra, f"Unexpected signal IDs (pre-migration?): {sorted(extra)}"
    # Also assert expected IDs are all present (guards against accidental deletion)
    assert seen == _TODAY_INPUT_IDS, (
        f"Expected exactly {sorted(_TODAY_INPUT_IDS)}, got {sorted(seen)}"
    )


import re as _re

def _extract_thresholds_from_condition(cond: str) -> list:
    """Return list of (signal_id: int, is_diff: bool, op: str, value: float) from a condition."""
    results = []
    # Split compound condition on ' AND '
    parts = cond.split(" AND ")
    for part in parts:
        part = part.strip()
        # Window difference: (prev_last_window_avg|last_window_avg)(signal(S), W) - ... >= T
        m_diff = _re.match(
            r"(?:prev_last_window_avg|last_window_avg)\(signal\((\d+)\),\s*\d+\)"
            r"\s*-\s*(?:last_window_avg|prev_last_window_avg)\(signal\(\d+\),\s*\d+\)"
            r"\s*>=\s*([\d.]+)",
            part,
        )
        if m_diff:
            results.append((int(m_diff.group(1)), True, ">=", float(m_diff.group(2))))
            continue
        # Level avg: last_window_avg(signal(S), W) >= T
        m_avg = _re.match(
            r"last_window_avg\(signal\((\d+)\),\s*\d+\)\s*>=\s*([\d.]+)", part
        )
        if m_avg:
            results.append((int(m_avg.group(1)), False, ">=", float(m_avg.group(2))))
            continue
        # Level signal: signal(S) >= T  or  signal(S) < T
        m_sig_ge = _re.match(r"signal\((\d+)\)\s*>=\s*([\d.]+)", part)
        if m_sig_ge:
            results.append((int(m_sig_ge.group(1)), False, ">=", float(m_sig_ge.group(2))))
            continue
        m_sig_lt = _re.match(r"signal\((\d+)\)\s*<\s*([\d.]+)", part)
        if m_sig_lt:
            results.append((int(m_sig_lt.group(1)), False, "<", float(m_sig_lt.group(2))))
    return results


def _collect_all_thresholds(rows):
    """Walk all condition/any_of/clear strings and collect threshold tuples."""
    result = []
    for row in rows:
        def walk_form(form_node):
            for cond_field in ("condition",):
                if cond_field in form_node:
                    result.extend(_extract_thresholds_from_condition(form_node[cond_field]))
            for term in form_node.get("any_of", []):
                result.extend(_extract_thresholds_from_condition(term.get("condition", "")))
            if "clear" in form_node:
                result.extend(_extract_thresholds_from_condition(
                    form_node["clear"].get("condition", "")))

        if "forms" in row:
            for form in row["forms"]:
                walk_form(form)
        else:
            walk_form(row)
    return result


# Expected threshold values (signal_id, is_diff, op, value) from the brief (prompt 125).
# Each tuple also carries a human label for assertion messages.
_EXPECTED_THRESHOLDS = [
    # tire_fast_leak: drop 2.03 PSI (window diff on each pressure signal)
    (67,  True,  ">=", 2.03,  "fast_leak drop FL"),
    (69,  True,  ">=", 2.03,  "fast_leak drop FR"),
    (72,  True,  ">=", 2.03,  "fast_leak drop RL"),
    (74,  True,  ">=", 2.03,  "fast_leak drop RR"),
    # tire_fast_leak: clear ≥ 28 PSI (level on each pressure signal)
    (67,  False, ">=", 28.0,  "fast_leak clear FL"),
    (69,  False, ">=", 28.0,  "fast_leak clear FR"),
    (72,  False, ">=", 28.0,  "fast_leak clear RL"),
    (74,  False, ">=", 28.0,  "fast_leak clear RR"),
    # engine_overheat_fast: rise 7.2 °F (diff), floor 230 °F (level)
    (50,  True,  ">=", 7.2,   "coolant rise"),
    (50,  False, ">=", 230.0, "coolant floor"),
    # engine_overheat_fast: clear < 220 °F
    (50,  False, "<",  220.0, "coolant clear"),
    # tire_overheat per_wheel: temp rise 9.9 °F, floor 160 °F
    (197, True,  ">=", 9.9,   "per_wheel temp rise FL"),
    (200, True,  ">=", 9.9,   "per_wheel temp rise FR"),
    (203, True,  ">=", 9.9,   "per_wheel temp rise RL"),
    (206, True,  ">=", 9.9,   "per_wheel temp rise RR"),
    (197, False, ">=", 160.0, "per_wheel temp floor FL"),
    (200, False, ">=", 160.0, "per_wheel temp floor FR"),
    (203, False, ">=", 160.0, "per_wheel temp floor RL"),
    (206, False, ">=", 160.0, "per_wheel temp floor RR"),
    # tire_overheat per_wheel: pressure drop 0.87 PSI (diff)
    (67,  True,  ">=", 0.87,  "per_wheel press drop FL"),
    (69,  True,  ">=", 0.87,  "per_wheel press drop FR"),
    (72,  True,  ">=", 0.87,  "per_wheel press drop RL"),
    (74,  True,  ">=", 0.87,  "per_wheel press drop RR"),
    # tire_overheat per_wheel: temp clear < 140 °F
    (197, False, "<",  140.0, "per_wheel clear FL"),
    (200, False, "<",  140.0, "per_wheel clear FR"),
    (203, False, "<",  140.0, "per_wheel clear RL"),
    (206, False, "<",  140.0, "per_wheel clear RR"),
    # tire_overheat car_wide: temp_max rise 10 °F, floor 160 °F, clear < 140 °F
    (211, True,  ">=", 10.0,  "car_wide rise"),
    (211, False, ">=", 160.0, "car_wide floor"),
    (211, False, "<",  140.0, "car_wide clear"),
    # car_wide pressure drop 0.87 PSI (diff)
    (67,  True,  ">=", 0.87,  "car_wide press drop FL"),
    (69,  True,  ">=", 0.87,  "car_wide press drop FR"),
    (72,  True,  ">=", 0.87,  "car_wide press drop RL"),
    (74,  True,  ">=", 0.87,  "car_wide press drop RR"),
]


@pytest.mark.parametrize("sid,is_diff,op,expected_val,label", _EXPECTED_THRESHOLDS)
def test_threshold_values(sid, is_diff, op, expected_val, label):
    """Every threshold in ROWS equals the brief's expected value.
    Mutation: fast_leak drop left at 3 → 3 ≠ 2.03 → fails.
    Mutation: coolant input left at 257 → no thresholds on 50 → fails.
    """
    all_thresh = _collect_all_thresholds(sut.ROWS)
    matching = [
        v for (s, d, o, v) in all_thresh
        if s == sid and d == is_diff and o == op
    ]
    assert matching, (
        f"{label}: no threshold found for signal={sid} is_diff={is_diff} op={op!r}; "
        f"all extracted: {all_thresh}"
    )
    assert expected_val in matching, (
        f"{label}: expected {expected_val} for signal={sid} is_diff={is_diff} op={op!r}, "
        f"found {matching}"
    )


# ── 11. --enable / --enable-all ────────────────────────────────────────────

_STAGE_1_IDS = frozenset({
    "critical_event.tire_fast_leak",
    "critical_event.engine_overheat_fast",
    "critical_event.tire_overheat",
})


def _enabled_ids(ddb):
    return frozenset(
        i["event_id"]["S"] for i in ddb.scan(TableName=RULES_TABLE)["Items"]
        if i["enabled"]["BOOL"] is True
    )


def test_row_stages_cover_rows_exactly():
    """Every seeded row has a stage tag, and no tag names a row that does not exist.
    Mutant: a stage 2a row tagged "1" → stage-1 set grows → fails.
    """
    # Stage 2b rows (T6.5b) are VSS-only: in ROW_STAGES and the VSS ROWS, not in PRE_VSS_ROWS (this file's ROWS).
    stage2b = {e for e, s in sut.ROW_STAGES.items() if s == "2b"}
    assert set(sut.ROW_STAGES) == {r["event_id"] for r in sut.ROWS} | stage2b
    assert not stage2b & {r["event_id"] for r in sut.ROWS}
    assert set(sut.ROW_STAGES.values()) <= {"1", "2a", "2b"}
    assert sut.enable_all_ids(sut.ROWS) == _STAGE_1_IDS


@mock_aws()
def test_enable_all_enables_exactly_stage_1():
    """--enable-all enables exactly the 3 stage 1 rows; the 9 stage 2a rows stay disabled.
    Mutant (security cycle 1 W1): target_ids = all known ids → 12 enabled → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    rc = sut.run(stage=STAGE, region=REGION, apply=True,
                 enable_all=True, base_session=session)
    assert rc == 0
    assert len(ddb.scan(TableName=RULES_TABLE)["Items"]) == 18
    assert _enabled_ids(ddb) == _STAGE_1_IDS


@mock_aws()
def test_enable_all_plus_explicit_2a_id():
    """A stage 2a row is enabled only when named: --enable-all plus --enable stranded → 4 rows."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    rc = sut.run(stage=STAGE, region=REGION, apply=True, enable_all=True,
                 enable_ids=frozenset({"critical_event.stranded"}), base_session=session)
    assert rc == 0
    assert _enabled_ids(ddb) == _STAGE_1_IDS | {"critical_event.stranded"}


@mock_aws()
def test_enable_all_first_write():
    """--enable-all on a first write puts three rows with enabled=True.
    Mutant: flag ignored → all rows written with enabled=False → fails here.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    rc = sut.run(stage=STAGE, region=REGION, apply=True,
                 enable_all=True, base_session=session)
    assert rc == 0
    items = {i["event_id"]["S"]: i for i in ddb.scan(TableName=RULES_TABLE)["Items"]}
    assert len(items) == 18
    for eid in ["critical_event.tire_fast_leak", "critical_event.engine_overheat_fast",
                "critical_event.tire_overheat"]:
        assert items[eid]["enabled"]["BOOL"] is True, f"{eid} must have enabled=True"


@mock_aws()
def test_enable_one_row_only():
    """--enable tire_fast_leak enables only that row; the others stay False.
    Mutant: all rows enabled when one is named → engine/tire_overheat have True → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    rc = sut.run(stage=STAGE, region=REGION, apply=True,
                 enable_ids=frozenset({"critical_event.tire_fast_leak"}),
                 base_session=session)
    assert rc == 0
    items = {i["event_id"]["S"]: i for i in ddb.scan(TableName=RULES_TABLE)["Items"]}
    assert len(items) == 18
    assert items["critical_event.tire_fast_leak"]["enabled"]["BOOL"] is True
    assert items["critical_event.engine_overheat_fast"]["enabled"]["BOOL"] is False
    assert items["critical_event.tire_overheat"]["enabled"]["BOOL"] is False


@mock_aws()
def test_no_enable_flag_all_false():
    """Without --enable or --enable-all, all rows written with enabled=False (parity pinned).
    Mutant: always enable → rows have enabled=True → fails here.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    rc = sut.run(stage=STAGE, region=REGION, apply=True, base_session=session)
    assert rc == 0
    items = {i["event_id"]["S"]: i for i in ddb.scan(TableName=RULES_TABLE)["Items"]}
    assert len(items) == 18
    for eid in ["critical_event.tire_fast_leak", "critical_event.engine_overheat_fast",
                "critical_event.tire_overheat"]:
        assert items[eid]["enabled"]["BOOL"] is False, \
            f"{eid} must have enabled=False without --enable"


@mock_aws()
def test_enable_stored_identical_bumps_version():
    """Stored copy identical to seed row (only enabled differs) → version bumped to stored+1.
    Mutant: version not bumped → rule_version stays 2; condition 2<2 fails; row skipped → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    # First write: seed all rows with enabled=False, rule_version=2 (stage 1)
    rc1 = sut.run(stage=STAGE, region=REGION, apply=True, base_session=session)
    assert rc1 == 0
    # Second write: enable tire_fast_leak only
    rc2 = sut.run(stage=STAGE, region=REGION, apply=True,
                  enable_ids=frozenset({"critical_event.tire_fast_leak"}),
                  base_session=session)
    assert rc2 == 0
    item = ddb.get_item(
        TableName=RULES_TABLE,
        Key={"event_id": {"S": "critical_event.tire_fast_leak"}},
    )["Item"]
    assert item["rule_version"]["N"] == "3", "version must be bumped to stored+1"
    assert item["enabled"]["BOOL"] is True, "enabled must be True after enable"


@mock_aws()
def test_enable_stored_differs_elsewhere_refused():
    """Stored row differing in a field other than enabled keeps S10 refusal (not overwritten).
    Mutant: condition dropped → write proceeds; alert_code becomes EVT_TIRE_FAST_LEAK → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    # Pre-seed at the seed row's rule_version (2), differing from the seed row (alert_code is different)
    ddb.put_item(
        TableName=RULES_TABLE,
        Item={
            "event_id": {"S": "critical_event.tire_fast_leak"},
            "rule_version": {"N": "2"},
            "enabled": {"BOOL": False},
            "alert_code": {"S": "DIFFERENT_CODE"},
            "kind": {"S": "event"},
        },
    )
    session = boto3.Session(region_name=REGION)
    rc = sut.run(stage=STAGE, region=REGION, apply=True,
                 enable_ids=frozenset({"critical_event.tire_fast_leak"}),
                 base_session=session)
    assert rc == 0
    item = ddb.get_item(
        TableName=RULES_TABLE,
        Key={"event_id": {"S": "critical_event.tire_fast_leak"}},
    )["Item"]
    assert item["alert_code"]["S"] == "DIFFERENT_CODE", \
        "row differing elsewhere must NOT be overwritten"
    assert item["enabled"]["BOOL"] is False, "enabled must stay False"


def test_enable_unknown_id_exits_1(capsys):
    """Unknown event_id passed to --enable exits 1 before any AWS call.
    Mutant: validation skipped → code proceeds to scan and fails differently → fails here.
    """
    rc = sut.run(stage=STAGE, region=REGION, apply=False,
                 enable_ids=frozenset({"critical_event.does_not_exist"}))
    assert rc == 1
    err = capsys.readouterr().err
    assert "unknown event_id" in err
    assert "critical_event.does_not_exist" in err


@mock_aws()
def test_enable_dry_run_annotation(capsys):
    """Dry run with --enable-all prints 'enabled false->true' and rule_version for enabled rows."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    rc = sut.run(stage=STAGE, region=REGION, apply=False,
                 enable_all=True, base_session=session)
    assert rc == 0
    out = capsys.readouterr().out
    assert "enabled false->true" in out
    for eid in sorted(_STAGE_1_IDS):
        assert f"{eid}  enabled false->true  rule_version=2" in out, out


@mock_aws()
def test_enable_condition_still_guards_newer_stored():
    """When enabling, the conditional put still refuses to overwrite a newer stored version.
    Mutant: condition dropped → put_item overwrites; rule_version becomes 2 → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    # Pre-seed with rule_version=3, minimal row (not identical to seed row → no bump)
    ddb.put_item(
        TableName=RULES_TABLE,
        Item={
            "event_id": {"S": "critical_event.tire_fast_leak"},
            "rule_version": {"N": "3"},
            "enabled": {"BOOL": True},
            "kind": {"S": "event"},
        },
    )
    session = boto3.Session(region_name=REGION)
    # _only_enabled_differs → False (stored is minimal, missing many fields)
    # → no version bump → write_row rule_version=2; condition 3<2 is False → skipped
    rc = sut.run(stage=STAGE, region=REGION, apply=True,
                 enable_ids=frozenset({"critical_event.tire_fast_leak"}),
                 base_session=session)
    assert rc == 0
    item = ddb.get_item(
        TableName=RULES_TABLE,
        Key={"event_id": {"S": "critical_event.tire_fast_leak"}},
    )["Item"]
    assert item["rule_version"]["N"] == "3", "higher stored version must NOT be overwritten"
    assert item["enabled"]["BOOL"] is True, "stored enabled must NOT change"


# ── 11-cont. main() CLI tests (C1) and idempotency / isolation tests (W1-W3) ──

@mock_aws()
def test_main_enable_one(monkeypatch):
    """main([..., '--enable', 'X']) enables only X; others stay False.
    Catches R3 (enable_all=True when any --enable given): all three would be True → fails.
    Catches R4 (--enable arg dropped): tire_fast_leak stays False → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    rc = sut.main([
        "--apply", "--stage", STAGE,
        "--enable", "critical_event.tire_fast_leak",
    ])
    assert rc == 0
    items = {i["event_id"]["S"]: i for i in ddb.scan(TableName=RULES_TABLE)["Items"]}
    assert len(items) == 18
    assert items["critical_event.tire_fast_leak"]["enabled"]["BOOL"] is True
    assert items["critical_event.engine_overheat_fast"]["enabled"]["BOOL"] is False
    assert items["critical_event.tire_overheat"]["enabled"]["BOOL"] is False


@mock_aws()
def test_main_enable_repeated(monkeypatch):
    """main([..., '--enable', 'X', '--enable', 'Y']) enables exactly X and Y.
    Catches R4: if --enable dropped, neither row would be enabled → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    rc = sut.main([
        "--apply", "--stage", STAGE,
        "--enable", "critical_event.tire_fast_leak",
        "--enable", "critical_event.engine_overheat_fast",
    ])
    assert rc == 0
    items = {i["event_id"]["S"]: i for i in ddb.scan(TableName=RULES_TABLE)["Items"]}
    assert items["critical_event.tire_fast_leak"]["enabled"]["BOOL"] is True
    assert items["critical_event.engine_overheat_fast"]["enabled"]["BOOL"] is True
    assert items["critical_event.tire_overheat"]["enabled"]["BOOL"] is False


@mock_aws()
def test_main_enable_all_via_cli(monkeypatch):
    """main([..., '--enable-all']) enables exactly the three stage 1 rows.
    Catches R3 implicitly: a one-id --enable enabling all three is undesirable;
    test_main_enable_one above is the direct R3 killer.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    rc = sut.main(["--apply", "--stage", STAGE, "--enable-all"])
    assert rc == 0
    items = {i["event_id"]["S"]: i for i in ddb.scan(TableName=RULES_TABLE)["Items"]}
    assert len(items) == 18
    assert _enabled_ids(ddb) == _STAGE_1_IDS
    for eid in [
        "critical_event.tire_fast_leak",
        "critical_event.engine_overheat_fast",
        "critical_event.tire_overheat",
    ]:
        assert items[eid]["enabled"]["BOOL"] is True, f"{eid} must be enabled"


@mock_aws()
def test_reenable_idempotent_no_version_bump(capsys):
    """Running --enable on an already-enabled identical row is a no-op.
    Version stays at 3 on the second enable; dry run prints no 'false->true'.
    Catches W1: if re-enable bumps version, stored version would be 4 → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    # Seed all rows first (stage 1 at rule_version=2, enabled=False)
    sut.run(stage=STAGE, region=REGION, apply=True, base_session=session)
    capsys.readouterr()  # discard output so far

    # First enable: v2 → v3
    rc1 = sut.run(
        stage=STAGE, region=REGION, apply=True,
        enable_ids=frozenset({"critical_event.tire_fast_leak"}),
        base_session=session,
    )
    assert rc1 == 0
    item = ddb.get_item(
        TableName=RULES_TABLE,
        Key={"event_id": {"S": "critical_event.tire_fast_leak"}},
    )["Item"]
    assert item["rule_version"]["N"] == "3"
    assert item["enabled"]["BOOL"] is True
    capsys.readouterr()  # clear first-enable output

    # Second enable — dry run: must NOT print false->true
    rc2 = sut.run(
        stage=STAGE, region=REGION, apply=False,
        enable_ids=frozenset({"critical_event.tire_fast_leak"}),
        base_session=session,
    )
    assert rc2 == 0
    out2 = capsys.readouterr().out
    assert "false->true" not in out2, (
        f"re-enable must not print false->true; got:\n{out2}"
    )

    # Second enable — apply: version must stay at 3
    rc3 = sut.run(
        stage=STAGE, region=REGION, apply=True,
        enable_ids=frozenset({"critical_event.tire_fast_leak"}),
        base_session=session,
    )
    assert rc3 == 0
    item2 = ddb.get_item(
        TableName=RULES_TABLE,
        Key={"event_id": {"S": "critical_event.tire_fast_leak"}},
    )["Item"]
    assert item2["rule_version"]["N"] == "3", "re-enable must not bump version"
    assert item2["enabled"]["BOOL"] is True


@mock_aws()
def test_unnamed_row_not_touched():
    """Enabling row A, then re-running (no flags) or naming B leaves A at v3 enabled.
    Catches R1: if bump is applied to unnamed rows, A's version would increase or
    enabled would be overwritten with False → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)

    # Seed all rows first (stage 1 at v2, enabled=False)
    sut.run(stage=STAGE, region=REGION, apply=True, base_session=session)

    # Enable tire_fast_leak → v3, enabled=True
    rc1 = sut.run(
        stage=STAGE, region=REGION, apply=True,
        enable_ids=frozenset({"critical_event.tire_fast_leak"}),
        base_session=session,
    )
    assert rc1 == 0

    # Re-run with no --enable flag: tire_fast_leak must stay v3 enabled
    rc2 = sut.run(stage=STAGE, region=REGION, apply=True, base_session=session)
    assert rc2 == 0
    item = ddb.get_item(
        TableName=RULES_TABLE,
        Key={"event_id": {"S": "critical_event.tire_fast_leak"}},
    )["Item"]
    assert item["rule_version"]["N"] == "3", "unnamed row must not be bumped (no-flag run)"
    assert item["enabled"]["BOOL"] is True, "unnamed row's enabled must stay True (no-flag run)"

    # Re-run naming a different id: tire_fast_leak still stays v3 enabled
    rc3 = sut.run(
        stage=STAGE, region=REGION, apply=True,
        enable_ids=frozenset({"critical_event.engine_overheat_fast"}),
        base_session=session,
    )
    assert rc3 == 0
    item2 = ddb.get_item(
        TableName=RULES_TABLE,
        Key={"event_id": {"S": "critical_event.tire_fast_leak"}},
    )["Item"]
    assert item2["rule_version"]["N"] == "3", "unnamed row must not be bumped (other-id run)"
    assert item2["enabled"]["BOOL"] is True, "unnamed row must still be enabled"


@mock_aws()
def test_extra_stored_attribute_preserved():
    """A stored row carrying an extra attribute (operator_note) is skipped by --enable,
    preserving the attribute and leaving enabled=False.
    Catches R2: deleting the second loop of _only_enabled_differs makes it return True
    for extra-attribute rows, so the row is overwritten and operator_note is lost → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)

    # Pre-seed tire_fast_leak with all seed fields plus operator_note
    seed_row = next(r for r in sut.ROWS if r["event_id"] == "critical_event.tire_fast_leak")
    resource = boto3.resource("dynamodb", region_name=REGION)
    table = resource.Table(RULES_TABLE)
    table.put_item(Item={**seed_row, "operator_note": "seeder-test"})

    session = boto3.Session(region_name=REGION)
    rc = sut.run(
        stage=STAGE, region=REGION, apply=True,
        enable_ids=frozenset({"critical_event.tire_fast_leak"}),
        base_session=session,
    )
    assert rc == 0

    item = ddb.get_item(
        TableName=RULES_TABLE,
        Key={"event_id": {"S": "critical_event.tire_fast_leak"}},
    )["Item"]
    assert "operator_note" in item, (
        "operator_note must be preserved — extra stored attribute must not be dropped"
    )
    assert item["enabled"]["BOOL"] is False, (
        "enabled must still be False — row with extra attribute must be skipped"
    )


# ── alert_code vs the CMS evt_codes.json copy (T4.3) ────────────────────────


def test_shipped_rows_alert_codes_are_in_cms_evt_codes_copy():
    """Every shipped row's alert_code is in the CMS evt_codes.json copy."""
    assert sut.check_alert_codes(sut.ROWS, sut.load_evt_codes()) == []


def test_check_alert_codes_flags_unknown_and_missing():
    codes = frozenset({"EVT_TIRE_FAST_LEAK"})
    rows = [
        {"event_id": "a", "alert_code": "EVT_TIRE_FAST_LEAK"},
        {"event_id": "b", "alert_code": "EVT_NOT_SHIPPED"},
        {"event_id": "c"},
    ]
    errors = sut.check_alert_codes(rows, codes)
    assert len(errors) == 2
    assert errors[0].startswith("b: alert_code 'EVT_NOT_SHIPPED'")
    assert errors[1].startswith("c: alert_code None")


@mock_aws
def test_row_with_unshipped_alert_code_refused_before_any_write(capsys):
    """T4.3 M3: a row with alert_code EVT_NOT_SHIPPED → run() returns 1 and writes nothing.

    Mutation: the alert_code check removed from run() → rc 0 and rows are written → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    bad = dict(sut.ROWS[0], event_id="critical_event.not_shipped", alert_code="EVT_NOT_SHIPPED")
    rc = sut.run(
        stage=STAGE, region=REGION, apply=True,
        rows=list(sut.ROWS) + [bad],
        base_session=boto3.Session(region_name=REGION),
    )
    assert rc == 1
    assert "EVT_NOT_SHIPPED" in capsys.readouterr().err
    assert ddb.scan(TableName=RULES_TABLE)["Items"] == []


def test_missing_evt_codes_file_refuses(monkeypatch, tmp_path, capsys):
    """No CMS evt_codes.json → run() refuses (fail closed), never seeds unchecked."""
    monkeypatch.setattr(sut, "EVT_CODES_PATH", str(tmp_path / "absent.json"))
    rc = sut.run(stage=STAGE, region=REGION, apply=False)
    assert rc == 1
    assert "evt_codes.json" in capsys.readouterr().err


# ── --disable (stage 2 T5.4: turn a 2a row back off after a failed live check) ──
#
# Mutations and their catching tests:
#   (a) disable version not bumped (stored+1 → stored)  → test_disable_enabled_row_bumps_version
#   (b) --disable ignored (dropped in main / run)        → test_main_disable_cli_writes_disabled
#   (c) enable/disable conflict check removed            → test_disable_and_enable_same_id_exits_1

_2A_ID = "critical_event.stranded"


def _get(ddb, eid):
    return ddb.get_item(TableName=RULES_TABLE, Key={"event_id": {"S": eid}})["Item"]


def _seed_then_enable(ddb, session, eid=_2A_ID):
    assert sut.run(stage=STAGE, region=REGION, apply=True, base_session=session) == 0
    assert sut.run(stage=STAGE, region=REGION, apply=True, enable_all=True,
                   enable_ids=frozenset({eid}), base_session=session) == 0
    item = _get(ddb, eid)
    assert item["enabled"]["BOOL"] is True and item["rule_version"]["N"] == "2"


@mock_aws()
def test_plain_apply_cannot_disable_enabled_row():
    """Why --disable exists: a plain --apply leaves an enabled same-version row enabled (S10 SKIP)."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    _seed_then_enable(ddb, session)
    assert sut.run(stage=STAGE, region=REGION, apply=True, base_session=session) == 0
    assert _get(ddb, _2A_ID)["enabled"]["BOOL"] is True


@mock_aws()
def test_disable_enabled_row_bumps_version():
    """--disable X on an enabled, otherwise identical row writes enabled=false, version stored+1.
    Mutant (a): no bump → version stays 2, conditional put fails, row stays enabled → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    _seed_then_enable(ddb, session)
    rc = sut.run(stage=STAGE, region=REGION, apply=True,
                 disable_ids=frozenset({_2A_ID}), base_session=session)
    assert rc == 0
    item = _get(ddb, _2A_ID)
    assert item["enabled"]["BOOL"] is False
    assert item["rule_version"]["N"] == "3"


@mock_aws()
def test_disable_already_disabled_row_is_unchanged(capsys):
    """--disable on a stored disabled row is 'unchanged' and its version is not bumped."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    assert sut.run(stage=STAGE, region=REGION, apply=True, base_session=session) == 0
    capsys.readouterr()
    rc = sut.run(stage=STAGE, region=REGION, apply=False,
                 disable_ids=frozenset({_2A_ID}), base_session=session)
    assert rc == 0
    assert f"[unchanged] {_2A_ID}" in capsys.readouterr().out
    assert sut.run(stage=STAGE, region=REGION, apply=True,
                   disable_ids=frozenset({_2A_ID}), base_session=session) == 0
    item = _get(ddb, _2A_ID)
    assert item["enabled"]["BOOL"] is False and item["rule_version"]["N"] == "1"


@mock_aws()
def test_disable_leaves_other_rows_as_stored():
    """--disable X never changes another row: enabled stage 1 rows stay enabled at their version."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    _seed_then_enable(ddb, session)
    before = {i["event_id"]["S"]: i for i in ddb.scan(TableName=RULES_TABLE)["Items"]}
    assert sut.run(stage=STAGE, region=REGION, apply=True,
                   disable_ids=frozenset({_2A_ID}), base_session=session) == 0
    after = {i["event_id"]["S"]: i for i in ddb.scan(TableName=RULES_TABLE)["Items"]}
    for eid in before:
        if eid != _2A_ID:
            assert after[eid] == before[eid], eid
    assert _enabled_ids(ddb) == _STAGE_1_IDS


def test_disable_and_enable_same_id_exits_1(capsys):
    """Same id in --enable and --disable → exit 1 before any AWS call (base_session never used).
    Mutant (c): check removed → enable branch wins and the run proceeds → fails.
    """
    from unittest.mock import MagicMock
    session = MagicMock()
    rc = sut.run(stage=STAGE, region=REGION, apply=True, base_session=session,
                 enable_ids=frozenset({_2A_ID}), disable_ids=frozenset({_2A_ID}))
    assert rc == 1
    assert "both --disable and --enable" in capsys.readouterr().err
    assert session.mock_calls == []


def test_disable_conflicts_with_enable_all_stage_1_id():
    """--enable-all plus --disable of a stage 1 id is the same conflict."""
    from unittest.mock import MagicMock
    session = MagicMock()
    rc = sut.run(stage=STAGE, region=REGION, apply=True, base_session=session, enable_all=True,
                 disable_ids=frozenset({"critical_event.tire_fast_leak"}))
    assert rc == 1
    assert session.mock_calls == []


def test_disable_unknown_id_exits_1(capsys):
    from unittest.mock import MagicMock
    session = MagicMock()
    rc = sut.run(stage=STAGE, region=REGION, apply=False, base_session=session,
                 disable_ids=frozenset({"critical_event.does_not_exist"}))
    assert rc == 1
    assert "critical_event.does_not_exist" in capsys.readouterr().err
    assert session.mock_calls == []


def test_disable_with_export_exits_1(tmp_path, capsys):
    out = tmp_path / "rows.json"
    rc = sut.main(["--export", str(out), "--disable", _2A_ID])
    assert rc == 1
    assert not out.exists()
    assert "--disable" in capsys.readouterr().err


@mock_aws()
def test_main_disable_cli_writes_disabled(monkeypatch):
    """main([... '--disable', X, '--disable', Y]) disables both (repeatable).
    Mutant (b): --disable dropped → rows stay enabled → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    _seed_then_enable(ddb, session)
    assert sut.run(stage=STAGE, region=REGION, apply=True, enable_all=True,
                   enable_ids=frozenset({_2A_ID, "critical_event.oil_pressure_lost"}),
                   base_session=session) == 0
    rc = sut.main(["--apply", "--stage", STAGE, "--disable", _2A_ID,
                   "--disable", "critical_event.oil_pressure_lost"])
    assert rc == 0
    assert _get(ddb, _2A_ID)["enabled"]["BOOL"] is False
    assert _get(ddb, "critical_event.oil_pressure_lost")["enabled"]["BOOL"] is False
    assert _enabled_ids(ddb) == _STAGE_1_IDS


def test_docstring_names_disable():
    assert "--disable critical_event." in sut.__doc__


# Fix group 1 (review t54 cycle 1 W3/W4). Mutants:
#   (2) disable writes an unnamed row (named-row filter removed) → test_disable_does_not_write_unnamed_pending_bump
#   (3) disable post-read removed                                  → test_disable_drifted_named_row_exits_nonzero


@mock_aws()
def test_disable_drifted_named_row_exits_nonzero(capsys):
    """W3: stored named row carries an extra field at a version >= the seed's, so S10 skips it.
    The run must exit non-zero and say so, not exit 0 with the row still enabled."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    _seed_then_enable(ddb, session)
    seed_row = next(r for r in sut.ROWS if r["event_id"] == _2A_ID)
    boto3.resource("dynamodb", region_name=REGION).Table(RULES_TABLE).put_item(
        Item={**seed_row, "enabled": True, "rule_version": 9, "operator_note": "other worktree"})
    capsys.readouterr()
    rc = sut.run(stage=STAGE, region=REGION, apply=True,
                 disable_ids=frozenset({_2A_ID}), base_session=session)
    assert rc != 0
    err = capsys.readouterr().err
    assert f"--disable {_2A_ID}: stored row is still enabled (rule_version=9)" in err
    assert _get(ddb, _2A_ID)["enabled"]["BOOL"] is True  # unchanged, but reported


@mock_aws()
def test_disable_does_not_write_unnamed_pending_bump():
    """W4: an unnamed enabled row with a pending seed bump (seed v5 > stored v2) is NOT written
    by a --disable run; only the named row changes."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    other = "critical_event.oil_pressure_lost"
    _seed_then_enable(ddb, session)
    assert sut.run(stage=STAGE, region=REGION, apply=True, enable_all=True,
                   enable_ids=frozenset({_2A_ID, other}), base_session=session) == 0
    before = _get(ddb, other)
    assert before["enabled"]["BOOL"] is True
    bumped = [dict(r, rule_version=5) if r["event_id"] == other else r for r in sut.ROWS]
    rc = sut.run(stage=STAGE, region=REGION, apply=True, rows=bumped,
                 disable_ids=frozenset({_2A_ID}), base_session=session)
    assert rc == 0
    assert _get(ddb, other) == before
    assert _get(ddb, _2A_ID)["enabled"]["BOOL"] is False


def test_disable_with_enable_all_refused():
    """--disable writes only named rows, so --enable-all (names none) is refused before AWS."""
    from unittest.mock import MagicMock
    session = MagicMock()
    rc = sut.run(stage=STAGE, region=REGION, apply=True, base_session=session, enable_all=True,
                 disable_ids=frozenset({_2A_ID}))
    assert rc == 1
    assert session.mock_calls == []


# ── Security review t54 cycle 1 S2: --disable scopes the alert_code check to the named rows ──
#   Mutation: the check runs over all rows again → the unrelated drifted row fails the disable
#   → test_disable_ignores_drifted_alert_code_on_unnamed_row fails.


@mock_aws()
def test_disable_ignores_drifted_alert_code_on_unnamed_row():
    """An unnamed row whose alert_code drifted from evt_codes.json does not block --disable X;
    the named row is still turned off."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    _seed_then_enable(ddb, session)
    other = "critical_event.oil_pressure_lost"
    drifted = [dict(r, alert_code="EVT_DRIFTED") if r["event_id"] == other else r for r in sut.ROWS]
    before = _get(ddb, other)
    rc = sut.run(stage=STAGE, region=REGION, apply=True, rows=drifted,
                 disable_ids=frozenset({_2A_ID}), base_session=session)
    assert rc == 0
    assert _get(ddb, _2A_ID)["enabled"]["BOOL"] is False
    assert _get(ddb, other) == before


def test_disable_still_checks_named_row_alert_code(capsys):
    """The scoped check still covers the rows --disable writes (and any --enable named with it):
    a drifted code on a named row exits 1 before any AWS call."""
    from unittest.mock import MagicMock
    other = "critical_event.oil_pressure_lost"
    for named, enable in ((_2A_ID, frozenset()), (other, frozenset({other}))):
        drifted = [dict(r, alert_code="EVT_DRIFTED") if r["event_id"] == named else r for r in sut.ROWS]
        session = MagicMock()
        rc = sut.run(stage=STAGE, region=REGION, apply=True, rows=drifted, base_session=session,
                     enable_ids=enable, disable_ids=frozenset({_2A_ID}))
        assert rc == 1
        assert session.mock_calls == []
        assert "EVT_DRIFTED" in capsys.readouterr().err


def test_plain_run_still_checks_every_row_alert_code(capsys):
    """Without --disable the check still covers every row."""
    from unittest.mock import MagicMock
    drifted = [dict(r, alert_code="EVT_DRIFTED") if r["event_id"] == "critical_event.oil_pressure_lost"
               else r for r in sut.ROWS]
    session = MagicMock()
    rc = sut.run(stage=STAGE, region=REGION, apply=True, rows=drifted, base_session=session,
                 enable_ids=frozenset({_2A_ID}))
    assert rc == 1 and session.mock_calls == []
    assert "EVT_DRIFTED" in capsys.readouterr().err


# ── Prompt 240: stage 1 rows at rule_version 2 so the seed writes alert_group ──
#   Mutation: a stage 1 row left at rule_version 1 → S10 skips it (changed, 1 not higher than stored 1),
#   the stored v1 row keeps no alert_group → fails. Mutation: the WARN true->false note removed → fails.


@mock_aws()
def test_stage1_v1_rows_without_alert_group_upgrade_to_v2(monkeypatch, capsys):
    """Stored stage 1 rows enabled at v1 without alert_group (what main seeded): `--apply --enable-all` writes
    all three at v2, enabled, with alert_group. A dry run naming only a stage 2a row prints
    `WARN: enabled true->false` for each stage 1 row: applying it would turn stage 1 off."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    table = boto3.resource("dynamodb", region_name=REGION).Table(RULES_TABLE)
    stage1 = [r for r in sut.ROWS if r["event_id"] in _STAGE_1_IDS]
    assert len(stage1) == 3
    for r in stage1:
        stored = {k: v for k, v in r.items() if k != "alert_group"}
        table.put_item(Item={**stored, "rule_version": 1, "enabled": True})

    other = "critical_event.oil_pressure_lost"
    capsys.readouterr()
    assert sut.main(["--stage", STAGE, "--enable", other]) == 0
    out = capsys.readouterr().out
    for eid in sorted(_STAGE_1_IDS):
        line = next(ln for ln in out.splitlines() if f"] {eid}" in ln)
        assert line.endswith(f"] {eid}  WARN: enabled true->false"), out
    assert "WARN" not in next(ln for ln in out.splitlines() if f"] {other}" in ln), out
    assert all(i["enabled"]["BOOL"] is True and i["rule_version"]["N"] == "1" and "alert_group" not in i
               for i in ddb.scan(TableName=RULES_TABLE)["Items"]), "dry run must not write"

    assert sut.main(["--apply", "--stage", STAGE, "--enable-all"]) == 0
    items = {i["event_id"]["S"]: i for i in ddb.scan(TableName=RULES_TABLE)["Items"]}
    for r in stage1:
        item = items[r["event_id"]]
        assert item["rule_version"]["N"] == "2", r["event_id"]
        assert item["enabled"]["BOOL"] is True, r["event_id"]
        assert item["alert_group"]["S"] == r["alert_group"], r["event_id"]
    assert _enabled_ids(ddb) == _STAGE_1_IDS


@mock_aws()
def test_apply_refuses_to_turn_off_unnamed_enabled_rows(monkeypatch, capsys):
    """Security review g6 cycle 2 W1: with stage 1 stored enabled at v1 and the seed at v2, an --apply that doesn't
    keep them on (`--enable <2a id>` only, or no flags) exits 1 and writes nothing; the dry run names the refusal.
    Mutant: the would_disable refusal removed -> both applies exit 0 and stage 1 is written disabled (fails here)."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    table = boto3.resource("dynamodb", region_name=REGION).Table(RULES_TABLE)
    for r in sut.ROWS:
        if r["event_id"] in _STAGE_1_IDS:
            stored = {k: v for k, v in r.items() if k != "alert_group"}
            table.put_item(Item={**stored, "rule_version": 1, "enabled": True})
    before = sorted((i["event_id"]["S"], i["rule_version"]["N"], i["enabled"]["BOOL"])
                    for i in ddb.scan(TableName=RULES_TABLE)["Items"])

    other = "critical_event.oil_pressure_lost"
    capsys.readouterr()
    assert sut.main(["--stage", STAGE, "--enable", other]) == 0
    out = capsys.readouterr().out
    assert "REFUSE on --apply" in out and all(eid in out.split("REFUSE on --apply")[1] for eid in _STAGE_1_IDS)

    for argv in (["--apply", "--stage", STAGE, "--enable", other], ["--apply", "--stage", STAGE]):
        assert sut.main(argv) == 1, argv
        err = capsys.readouterr().err
        assert "refusing --apply, nothing written" in err and all(eid in err for eid in _STAGE_1_IDS), err
        after = sorted((i["event_id"]["S"], i["rule_version"]["N"], i["enabled"]["BOOL"])
                       for i in ddb.scan(TableName=RULES_TABLE)["Items"])
        assert after == before, argv

    # Keeping them on is allowed, and naming one with --disable is the only way to turn it off.
    assert sut.main(["--apply", "--stage", STAGE, "--enable-all", "--enable", other]) == 0
    assert _enabled_ids(ddb) == _STAGE_1_IDS | {other}
    assert sut.main(["--apply", "--stage", STAGE, "--disable", "critical_event.tire_overheat"]) == 0
    assert _enabled_ids(ddb) == (_STAGE_1_IDS - {"critical_event.tire_overheat"}) | {other}

# ── 12. Geofence rows (spec 2026-12-12-geofencing D3, D7, D8; T2.3 red, T3.6 green) ──────────
#
# Six catalog rows with `family: "geofence"`. Texts are the D8 texts the user signed 2026-12-12T20:57Z
# (~/.kiro/portfolio/briefings/handbacks/qg-signed-2026-12-12.md), written here as literals, never
# read from the module under test. The same row shape (fence_rule, param_bounds) is what
# services/commands/tests/test_geofences_v2.py seeds for the API's bound checks.
#
# Field contract pinned here for T3.6:
#   family "geofence"; alert_code; severity info|high; delivery record|notice;
#   addressee fleet|driver|owner_or_fleet; fence_rule (the D3 rule type; None for vehicle_moved);
#   param_bounds {param: {min, max}}; texts {place: text}; enabled False; kind "event"; rule_version 1.
#
# Mutations (T3.6, mutation-record-g3-5.md):
#   vehicle_moved addressee "driver"       -> test_geofence_row_routing[critical_event.vehicle_moved]
#   speeding delivery "p0"                 -> test_geofence_row_routing[critical_event.geofence_speed]
#   a text reworded                        -> test_geofence_row_texts_are_the_signed_texts[...]
#   dwell max 1441                         -> test_geofence_row_bounds[critical_event.geofence_dwell]

_GEOFENCE_ROWS = {
    # event_id: (alert_code, severity, delivery, addressee, fence_rule)
    "critical_event.geofence_enter": ("EVT_GEOFENCE_ENTER", "info", "record", "fleet", "enter"),
    "critical_event.geofence_exit": ("EVT_GEOFENCE_EXIT", "info", "record", "fleet", "exit"),
    "critical_event.geofence_dwell": ("EVT_GEOFENCE_DWELL", "info", "record", "fleet", "dwell"),
    "critical_event.geofence_speed": ("EVT_GEOFENCE_SPEEDING", "high", "notice", "driver", "speed"),
    "critical_event.geofence_missed_arrival": ("EVT_GEOFENCE_MISSED_ARRIVAL", "info", "record", "fleet", "arrival"),
    "critical_event.vehicle_moved": ("EVT_VEHICLE_MOVED", "high", "notice", "owner_or_fleet", None),
}

_GEOFENCE_BOUNDS = {
    "critical_event.geofence_enter": {},
    "critical_event.geofence_exit": {},
    "critical_event.geofence_dwell": {"minutes": {"min": 5, "max": 1440}},
    "critical_event.geofence_speed": {"limit_kph": {"min": 5, "max": 130}},
    "critical_event.geofence_missed_arrival": {"window_minutes": {"max": 720}},  # window <= 12 h; min not pinned
    "critical_event.vehicle_moved": {},
}

_SIGNED_TEXTS = {
    "critical_event.geofence_enter": {
        "fleet_event": "Entered {fence_name}",
    },
    "critical_event.geofence_exit": {
        "fleet_event": "Left {fence_name}",
        "fleet_event_active_hours": "Left {fence_name} outside {when}",
    },
    "critical_event.geofence_dwell": {
        "fleet_event": "In {fence_name} for over {minutes} min",
    },
    "critical_event.geofence_speed": {
        "driver_card_title": "Slow down in {fence_name}",
        "driver_card_body": "You're above the {limit} limit set for {fence_name}.",
        "fleet_event": "Over the {limit} limit in {fence_name}",
    },
    "critical_event.geofence_missed_arrival": {
        "fleet_event": "Not at {fence_name} by {time}",
        "fleet_event_location_stale": "No recent location; not seen at {fence_name} by {time}",
    },
    "critical_event.vehicle_moved": {
        "owner_card_title": "Your car is moving",
        "owner_card_body": (
            "Your car is moving while it's switched off. "
            "If you didn't expect this, check where it is in the app."
        ),
        "owner_assistant": (
            "Your car started moving at {time} with the ignition off. I can show you where it is now."
        ),
        "fleet_event": "Moving with the ignition off",
        "fleet_event_left_home": "Left its home area with the ignition off",
    },
}

# D8: slots are filled only from engine-computed fields; no coordinates, VINs or plates (S18).
_ALLOWED_SLOTS = {"fence_name", "limit", "minutes", "when", "time"}


def _geo_rows() -> dict:
    return {r["event_id"]: r for r in sut.ROWS if r.get("family") == "geofence"}


def test_six_geofence_rows():
    assert sorted(_geo_rows()) == sorted(_GEOFENCE_ROWS)


@pytest.mark.parametrize("event_id", sorted(_GEOFENCE_ROWS))
def test_geofence_row_routing(event_id):
    row = _geo_rows().get(event_id)
    assert row is not None, f"{event_id} not seeded"
    code, severity, delivery, addressee, fence_rule = _GEOFENCE_ROWS[event_id]
    assert row["alert_code"] == code
    assert row["severity"] == severity
    assert row["delivery"] == delivery
    assert row["addressee"] == addressee
    assert row.get("fence_rule") == fence_rule
    assert row["family"] == "geofence"
    assert row["kind"] == "event"
    assert row["rule_version"] == 1
    assert row["enabled"] is False, "seeded disabled like every other row"


@pytest.mark.parametrize("event_id", sorted(_GEOFENCE_ROWS))
def test_geofence_row_bounds(event_id):
    row = _geo_rows().get(event_id)
    assert row is not None, f"{event_id} not seeded"
    bounds = row["param_bounds"]
    expected = _GEOFENCE_BOUNDS[event_id]
    assert set(bounds) == set(expected)
    for param, want in expected.items():
        for k, v in want.items():
            assert bounds[param][k] == v, (event_id, param, k, bounds[param])


@pytest.mark.parametrize("event_id", sorted(_GEOFENCE_ROWS))
def test_geofence_row_texts_are_the_signed_texts(event_id):
    row = _geo_rows().get(event_id)
    assert row is not None, f"{event_id} not seeded"
    assert row["texts"] == _SIGNED_TEXTS[event_id]


def test_no_q_g_placeholder_in_geofence_rows():
    blob = json.dumps(list(_geo_rows().values()), ensure_ascii=False)
    assert _geo_rows(), "no geofence rows seeded"
    assert "Q-G-PLACEHOLDER" not in blob


def test_geofence_text_slots_are_engine_fields_only():
    import re
    assert _geo_rows(), "no geofence rows seeded"
    for eid, row in _geo_rows().items():
        for place, text in row["texts"].items():
            slots = set(re.findall(r"\{([^{}]*)\}", text))
            assert slots <= _ALLOWED_SLOTS, (eid, place, slots - _ALLOWED_SLOTS)


def test_no_geofence_code_is_p0():
    """D8/D9: no geofence row reaches the P0 path (delivery p0 or a P0 severity hint)."""
    assert _geo_rows(), "no geofence rows seeded"
    for eid, row in _geo_rows().items():
        assert row["delivery"] != "p0", eid
        assert row["severity"] != "p0", eid
        assert str(row.get("severity_hint", "")).upper() != "P0", eid


def test_stage1_rows_carry_no_family():
    """Absent `family` means a stage 1/2 event (D8); the stage 1 rows must not gain one."""
    for eid in ("critical_event.tire_fast_leak", "critical_event.engine_overheat_fast",
                "critical_event.tire_overheat"):
        row = next(r for r in sut.ROWS if r["event_id"] == eid)
        assert "family" not in row, eid


@mock_aws()
def test_apply_writes_the_six_geofence_rows():
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    # ignition (60) and speed (66) as the staging catalog stores them, for rows that name them as inputs
    _seed_catalog(ddb, _CATALOG_SIGNALS + [(60, "bool"), (66, "mph")])
    rc = sut.run(stage=STAGE, region=REGION, apply=True, base_session=boto3.Session(region_name=REGION))
    assert rc == 0
    table = boto3.resource("dynamodb", region_name=REGION).Table(RULES_TABLE)
    items, kw = [], {}
    while True:
        resp = table.scan(**kw)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            break
        kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    stored = {i["event_id"]: i for i in items}
    for eid, (code, severity, delivery, addressee, _rule) in _GEOFENCE_ROWS.items():
        assert eid in stored, f"{eid} not written"
        it = stored[eid]
        assert it["family"] == "geofence"
        assert (it["alert_code"], it["severity"], it["delivery"], it["addressee"]) == (
            code, severity, delivery, addressee)
        assert it["texts"] == _SIGNED_TEXTS[eid]
        assert it["enabled"] is False
    assert "critical_event.tire_fast_leak" in stored
