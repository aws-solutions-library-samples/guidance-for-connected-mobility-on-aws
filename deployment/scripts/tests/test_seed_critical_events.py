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

_REPO = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))

# Kept for SeedRowsParityTest.java (uses old IDs, unchanged)
_SEED_ROWS_JSON = os.path.join(
    _REPO, "modules", "flink", "src", "test", "resources",
    "critical-events", "rules", "seed-rows.json"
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
    assert len(sut.ROWS) == 3, f"Expected 3 rows, got {len(sut.ROWS)}"
    for row, (eid, code) in zip(sut.ROWS, expected):
        assert row["event_id"] == eid, f"event_id mismatch: {row['event_id']!r} != {eid!r}"
        assert row["alert_code"] == code, f"{eid}: alert_code {row['alert_code']!r} != {code!r}"
        assert row["enabled"] is False, f"{eid}: enabled must be False"
        assert row["kind"] == "event"
        assert row["rule_version"] == 1
        assert row["rule_type"] == "condition"


def test_rows_enabled_false():
    """Every row in ROWS has enabled=False.  Mutation: set one to True → fails here."""
    for row in sut.ROWS:
        assert row["enabled"] is False, f"{row['event_id']}: enabled must be False"


def test_provisional_flag():
    """PROVISIONAL_PENDING_T2_6 is True (the constant exists and is set)."""
    assert sut.PROVISIONAL_PENDING_T2_6 is True


def test_three_rows_with_kind_event():
    assert len(sut.ROWS) == 3
    for row in sut.ROWS:
        assert row["kind"] == "event"
        assert row["rule_version"] == 1
        assert row["rule_type"] == "condition"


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
    assert len(items) == 3, "all 3 rows must be written"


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
        "seed-rows.json is out of date; "
        "regenerate: python3 seed_critical_events.py "
        "--export modules/flink/src/test/resources/critical-events/rules/seed-rows.json"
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
    # Pre-seed with rule_version=1 and enabled=True (seed row has enabled=False)
    ddb.put_item(
        TableName=RULES_TABLE,
        Item={
            "event_id": {"S": "critical_event.tire_fast_leak"},
            "rule_version": {"N": "1"},
            "enabled": {"BOOL": True},
            "kind": {"S": "event"},
        },
    )
    session = boto3.Session(region_name=REGION)
    # run with rule_version=1 (same as stored); must NOT overwrite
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
    # Pre-seed with rule_version=1 and a different field value
    ddb.put_item(
        TableName=RULES_TABLE,
        Item={
            "event_id": {"S": "critical_event.tire_fast_leak"},
            "rule_version": {"N": "1"},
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

_TODAY_INPUT_IDS = frozenset({67, 69, 72, 74, 50, 196, 199, 202, 205, 197, 200, 203, 206, 211})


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
    assert len(items) == 3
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
    assert len(items) == 3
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
    assert len(items) == 3
    for eid in ["critical_event.tire_fast_leak", "critical_event.engine_overheat_fast",
                "critical_event.tire_overheat"]:
        assert items[eid]["enabled"]["BOOL"] is False, \
            f"{eid} must have enabled=False without --enable"


@mock_aws()
def test_enable_stored_identical_bumps_version():
    """Stored copy identical to seed row (only enabled differs) → version bumped to stored+1.
    Mutant: version not bumped → rule_version stays 1; condition 1<1 fails; row skipped → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    # First write: seed all rows with enabled=False, rule_version=1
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
    assert item["rule_version"]["N"] == "2", "version must be bumped to stored+1"
    assert item["enabled"]["BOOL"] is True, "enabled must be True after enable"


@mock_aws()
def test_enable_stored_differs_elsewhere_refused():
    """Stored row differing in a field other than enabled keeps S10 refusal (not overwritten).
    Mutant: condition dropped → write proceeds; alert_code becomes EVT_TIRE_FAST_LEAK → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    # Pre-seed with minimal row that differs from seed row (alert_code is different)
    ddb.put_item(
        TableName=RULES_TABLE,
        Item={
            "event_id": {"S": "critical_event.tire_fast_leak"},
            "rule_version": {"N": "1"},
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
    assert "rule_version=1" in out


@mock_aws()
def test_enable_condition_still_guards_newer_stored():
    """When enabling, the conditional put still refuses to overwrite a newer stored version.
    Mutant: condition dropped → put_item overwrites; rule_version becomes 1 → fails.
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
    # → no version bump → write_row rule_version=1; condition 3<1 is False → skipped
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
    assert len(items) == 3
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
    """main([..., '--enable-all']) enables all three rows.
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
    assert len(items) == 3
    for eid in [
        "critical_event.tire_fast_leak",
        "critical_event.engine_overheat_fast",
        "critical_event.tire_overheat",
    ]:
        assert items[eid]["enabled"]["BOOL"] is True, f"{eid} must be enabled"


@mock_aws()
def test_reenable_idempotent_no_version_bump(capsys):
    """Running --enable on an already-enabled identical row is a no-op.
    Version stays at 2 on the second enable; dry run prints no 'false->true'.
    Catches W1: if re-enable bumps version, stored version would be 3 → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    # Seed all rows first (rule_version=1, enabled=False)
    sut.run(stage=STAGE, region=REGION, apply=True, base_session=session)
    capsys.readouterr()  # discard output so far

    # First enable: v1 → v2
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
    assert item["rule_version"]["N"] == "2"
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

    # Second enable — apply: version must stay at 2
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
    assert item2["rule_version"]["N"] == "2", "re-enable must not bump version"
    assert item2["enabled"]["BOOL"] is True


@mock_aws()
def test_unnamed_row_not_touched():
    """Enabling row A, then re-running (no flags) or naming B leaves A at v2 enabled.
    Catches R1: if bump is applied to unnamed rows, A's version would increase or
    enabled would be overwritten with False → fails.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_catalog(ddb)
    session = boto3.Session(region_name=REGION)

    # Seed all rows first (v1, enabled=False)
    sut.run(stage=STAGE, region=REGION, apply=True, base_session=session)

    # Enable tire_fast_leak → v2, enabled=True
    rc1 = sut.run(
        stage=STAGE, region=REGION, apply=True,
        enable_ids=frozenset({"critical_event.tire_fast_leak"}),
        base_session=session,
    )
    assert rc1 == 0

    # Re-run with no --enable flag: tire_fast_leak must stay v2 enabled
    rc2 = sut.run(stage=STAGE, region=REGION, apply=True, base_session=session)
    assert rc2 == 0
    item = ddb.get_item(
        TableName=RULES_TABLE,
        Key={"event_id": {"S": "critical_event.tire_fast_leak"}},
    )["Item"]
    assert item["rule_version"]["N"] == "2", "unnamed row must not be bumped (no-flag run)"
    assert item["enabled"]["BOOL"] is True, "unnamed row's enabled must stay True (no-flag run)"

    # Re-run naming a different id: tire_fast_leak still stays v2 enabled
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
    assert item2["rule_version"]["N"] == "2", "unnamed row must not be bumped (other-id run)"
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
