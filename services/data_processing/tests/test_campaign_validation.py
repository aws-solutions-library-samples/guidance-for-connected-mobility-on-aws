# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for campaign_validation.py using the shared vector file.

Loads modules/flink/src/test/resources/campaign_validation_vectors.json from
the repo root (resolved relative to this file's location).  Covers every
condition case and every content case, including apiOnly ones (the Python
validator has the catalog and must check them).
"""
from __future__ import annotations

import json
import os
import sys

import pytest

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.normpath(os.path.join(_HERE, "..", "..", ".."))
_LAMBDA = os.path.join(os.path.dirname(_HERE), "lambda")
if _LAMBDA not in sys.path:
    sys.path.insert(0, _LAMBDA)

_VECTORS_PATH = os.path.join(
    _REPO,
    "modules", "flink", "src", "test", "resources",
    "campaign_validation_vectors.json",
)

# ---------------------------------------------------------------------------
# Load vectors
# ---------------------------------------------------------------------------
with open(_VECTORS_PATH, encoding="utf-8") as _f:
    _V = json.load(_f)

_CATALOG: frozenset = frozenset(_V["catalogSignalIds"])
_MANIFEST: frozenset = frozenset(_V["manifestSignalIds"])

# ---------------------------------------------------------------------------
# Import under test
# ---------------------------------------------------------------------------
from campaign_validation import (  # noqa: E402
    ConditionError,
    ValidationResult,
    _SCHEME_FWE_OPTIONS,
    parse_condition,
    validate_campaign_content,
)


# ===========================================================================
# Condition tests
# ===========================================================================

_CONDITIONS_OK = [c for c in _V["conditions"] if c.get("ok") and "signalId" in c]
_CONDITIONS_ERR = [
    c for c in _V["conditions"]
    if not c.get("ok")
    # CONDITION_SIGNAL_STRING and CONDITION_SIGNAL_UNDECODABLE require manifest/string
    # context that parse_condition (thin wrapper with empty sets) does not carry.
    and c.get("code") not in ("CONDITION_SIGNAL_STRING", "CONDITION_SIGNAL_UNDECODABLE")
]


@pytest.mark.parametrize(
    "case",
    _CONDITIONS_OK,
    ids=[c["expr"][:40] for c in _CONDITIONS_OK],
)
def test_condition_ok(case):
    signal_id, op, value = parse_condition(case["expr"])
    assert signal_id == case["signalId"]
    assert op == case["op"]
    assert abs(value - case["value"]) < 1e-9, f"value: expected {case['value']}, got {value}"


@pytest.mark.parametrize(
    "case",
    _CONDITIONS_ERR,
    ids=[c["expr"][:40] for c in _CONDITIONS_ERR],
)
def test_condition_error(case):
    with pytest.raises(ConditionError) as exc_info:
        parse_condition(case["expr"])
    assert exc_info.value.code == case["code"], (
        f"expr={case['expr']!r}: expected code {case['code']}, got {exc_info.value.code}"
    )


# ===========================================================================
# Content tests
# ===========================================================================

_CONTENTS_OK = [c for c in _V["contents"] if c.get("ok") and c.get("since") not in ("2a", "s4", "p481")]
_CONTENTS_ERR = [c for c in _V["contents"] if not c.get("ok") and c.get("since") not in ("2a", "s4", "p481")]


@pytest.mark.parametrize(
    "case",
    _CONTENTS_OK,
    ids=[c["name"] for c in _CONTENTS_OK],
)
def test_content_ok(case):
    result = validate_campaign_content(
        case["content"],
        catalog_signal_ids=_CATALOG,
        manifest_signal_ids=_MANIFEST,
    )
    assert result.errors == [], f"[{case['name']}] unexpected errors: {result.errors}"
    expected_undecodable = sorted(case.get("undecodable", []))
    assert result.undecodable_signals == expected_undecodable, (
        f"[{case['name']}] undecodable: expected {expected_undecodable}, got {result.undecodable_signals}"
    )
    # Duplicate-signal warnings and deduplicated normalizedSignals.
    if "duplicates" in case:
        expected_dups = sorted(case["duplicates"])
        assert result.duplicate_signals == expected_dups, (
            f"[{case['name']}] duplicate_signals: expected {expected_dups}, got {result.duplicate_signals}"
        )
    if "normalizedSignals" in case:
        got = result.normalized.get("signalsToCollect")
        assert got == case["normalizedSignals"], (
            f"[{case['name']}] normalized signalsToCollect: expected {case['normalizedSignals']}, got {got}"
        )
    # Check normalized defaults when the vector specifies them.
    if "normalized" in case:
        scheme_norm = result.normalized.get("collectionScheme", {})
        for k, expected in case["normalized"].items():
            assert scheme_norm.get(k) == expected, (
                f"[{case['name']}] normalized[{k}]: expected {expected}, got {scheme_norm.get(k)}"
            )


@pytest.mark.parametrize(
    "case",
    _CONTENTS_ERR,
    ids=[c["name"] for c in _CONTENTS_ERR],
)
def test_content_error(case):
    result = validate_campaign_content(
        case["content"],
        catalog_signal_ids=_CATALOG,
        manifest_signal_ids=_MANIFEST,
    )
    codes = [e[0] for e in result.errors]
    assert case["code"] in codes, (
        f"[{case['name']}] expected code {case['code']} in {codes}"
    )


# ===========================================================================
# fweOptionKeys: every key refused at content level AND inside collectionScheme
# ===========================================================================

@pytest.mark.parametrize("key", _V["fweOptionKeys"], ids=_V["fweOptionKeys"])
def test_fwe_option_at_content_level_refused(key):
    """Every key in the fweOptionKeys list produces FWE_OPTION_UNSUPPORTED at content level."""
    content = {
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 30000},
        "signalsToCollect": [1],
        key: 1,
    }
    result = validate_campaign_content(
        content, catalog_signal_ids=_CATALOG, manifest_signal_ids=_MANIFEST
    )
    codes = [e[0] for e in result.errors]
    assert "FWE_OPTION_UNSUPPORTED" in codes, (
        f"key {key!r}: expected FWE_OPTION_UNSUPPORTED in {codes}"
    )


@pytest.mark.parametrize("key", _V["fweOptionKeys"], ids=_V["fweOptionKeys"])
def test_fwe_option_inside_scheme_refused(key):
    """Every key in the fweOptionKeys list produces FWE_OPTION_UNSUPPORTED inside collectionScheme."""
    content = {
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 30000, key: 1},
        "signalsToCollect": [1],
    }
    result = validate_campaign_content(
        content, catalog_signal_ids=_CATALOG, manifest_signal_ids=_MANIFEST
    )
    codes = [e[0] for e in result.errors]
    assert "FWE_OPTION_UNSUPPORTED" in codes, (
        f"key {key!r}: expected FWE_OPTION_UNSUPPORTED in {codes}"
    )


def test_fwe_option_keys_all_in_module_set():
    """Every key in fweOptionKeys must be in the module's _SCHEME_FWE_OPTIONS."""
    assert set(_V["fweOptionKeys"]) == set(_SCHEME_FWE_OPTIONS), (
        set(_V["fweOptionKeys"]) ^ set(_SCHEME_FWE_OPTIONS))


# ---------------------------------------------------------------------------
# DynamoDB rows: the boto3 resource API returns numbers as Decimal. assign
# validates the template row as read from the table, so every vector must
# give the same verdict when its numbers arrive as Decimal (architect, review of T1.2).
# ---------------------------------------------------------------------------

def _to_ddb_numbers(value):
    from decimal import Decimal
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, list):
        return [_to_ddb_numbers(v) for v in value]
    if isinstance(value, dict):
        return {k: _to_ddb_numbers(v) for k, v in value.items()}
    return value


@pytest.mark.parametrize(
    "case",
    _CONTENTS_OK + _CONTENTS_ERR,
    ids=[c["name"] for c in _CONTENTS_OK + _CONTENTS_ERR],
)
def test_content_same_verdict_with_decimal_numbers(case):
    kwargs = dict(
        catalog_signal_ids=_CATALOG,
        manifest_signal_ids=_MANIFEST,
        string_signal_ids=_STRING_IDS,
        features=case.get("features", {}),
    )
    if "campaignName" in case:
        kwargs["campaign_name"] = case["campaignName"]
    plain = validate_campaign_content(case["content"], **kwargs)
    ddb = validate_campaign_content(_to_ddb_numbers(case["content"]), **kwargs)
    assert [e[0] for e in ddb.errors] == [e[0] for e in plain.errors], case["name"]
    assert ddb.undecodable_signals == plain.undecodable_signals, case["name"]


def test_signals_not_a_list_is_refused():
    result = validate_campaign_content(
        {"collectionScheme": {"type": "TIME_BASED", "periodMs": 30000}, "signalsToCollect": "1,2"},
        catalog_signal_ids=_CATALOG, manifest_signal_ids=_MANIFEST,
    )
    assert "SIGNAL_NOT_INTEGER" in [e[0] for e in result.errors]


def test_every_extra_content_key_is_refused():
    # `fixedWindowPeriodMs` is in fweOptionKeys → FWE_OPTION_UNSUPPORTED at any level.
    result = validate_campaign_content(
        {"collectionScheme": {"type": "TIME_BASED", "periodMs": 30000}, "signalsToCollect": [1], "fixedWindowPeriodMs": 1},
        catalog_signal_ids=_CATALOG, manifest_signal_ids=_MANIFEST,
    )
    assert "FWE_OPTION_UNSUPPORTED" in [e[0] for e in result.errors]

# ===========================================================================
# 2a: condition grammar — tree, depth, and code (spec 2026-12-02 T1.2a)
# condition_grammar.parse_condition_tree is imported inside each test so the
# file can still be collected by pytest while the module is absent (red phase).
# ===========================================================================

_STRING_IDS: frozenset = frozenset(_V.get("stringSignalIds", []))

_CONDITIONS_WITH_TREE = [c for c in _V["conditions"] if c.get("ok") and "tree" in c]
_CONDITIONS_ERR_CODE  = [c for c in _V["conditions"] if not c.get("ok") and "code" in c]


def _trees_equal(a, b) -> bool:
    """Structural equality with numeric const comparison to 1e-9."""
    if type(a) != type(b):
        return False
    if isinstance(a, dict):
        if a.keys() != b.keys():
            return False
        return all(_trees_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        if len(a) != len(b):
            return False
        return all(_trees_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) < 1e-9
    return a == b


@pytest.mark.parametrize(
    "case",
    _CONDITIONS_WITH_TREE,
    ids=[c["expr"][:50] for c in _CONDITIONS_WITH_TREE],
)
def test_condition_tree_ok(case):
    """parse_condition_tree returns expected tree and depth for every accepted condition."""
    from condition_grammar import parse_condition_tree  # fails until T2.1 implemented
    tree, depth, _sig_ids, _wins = parse_condition_tree(
        case["expr"],
        manifest_signal_ids=_MANIFEST,
        string_signal_ids=_STRING_IDS,
    )
    assert _trees_equal(tree, case["tree"]), (
        f"expr={case['expr']!r}\n  expected tree: {case['tree']}\n  got:           {tree}"
    )
    assert depth == case["depth"], (
        f"expr={case['expr']!r}: expected depth {case['depth']}, got {depth}"
    )


@pytest.mark.parametrize(
    "case",
    _CONDITIONS_ERR_CODE,
    ids=[c["expr"][:50] for c in _CONDITIONS_ERR_CODE],
)
def test_condition_tree_error(case):
    """parse_condition_tree raises ConditionError with the expected code for refused cases."""
    from condition_grammar import parse_condition_tree, ConditionError as GrammarConditionError  # noqa: E402
    with pytest.raises(GrammarConditionError) as exc_info:
        parse_condition_tree(
            case["expr"],
            manifest_signal_ids=_MANIFEST,
            string_signal_ids=_STRING_IDS,
        )
    assert exc_info.value.code == case["code"], (
        f"expr={case['expr']!r}: expected code {case['code']}, got {exc_info.value.code}"
    )

# ===========================================================================
# 2a: content cases — new signature and option-key parity (spec T1.2 part B)
# stage-1 _CONTENTS_OK/_CONTENTS_ERR already exclude since=="2a" cases above.
# ===========================================================================

_CONTENTS_OK_2A = [c for c in _V["contents"] if c.get("ok") and c.get("since") == "2a"]
_CONTENTS_ERR_2A = [c for c in _V["contents"] if not c.get("ok") and c.get("since") == "2a"]


@pytest.mark.parametrize(
    "case",
    _CONTENTS_OK_2A,
    ids=[c["name"] for c in _CONTENTS_OK_2A],
)
def test_content_ok_2a(case):
    """2a-only accepted cases via the new validate_campaign_content signature (red phase: fails until T3.1)."""
    # The vector carries the campaign name; no default here, so a missing name is a vector bug, not a pass.
    campaign_name = case.get("campaignName")
    result = validate_campaign_content(
        case["content"],
        catalog_signal_ids=_CATALOG,
        manifest_signal_ids=_MANIFEST,
        string_signal_ids=_STRING_IDS,
        features=case.get("features", {}),
        campaign_name=campaign_name,
    )
    assert result.errors == [], f"[{case['name']}] unexpected errors: {result.errors}"


@pytest.mark.parametrize(
    "case",
    _CONTENTS_ERR_2A,
    ids=[c["name"] for c in _CONTENTS_ERR_2A],
)
def test_content_error_2a(case):
    """2a-only refused cases via the new validate_campaign_content signature (red phase: fails until T3.1)."""
    # campaign_name is a keyword argument (T3.1 decision); not embedded in content.
    result = validate_campaign_content(
        case["content"],
        catalog_signal_ids=_CATALOG,
        manifest_signal_ids=_MANIFEST,
        string_signal_ids=_STRING_IDS,
        features=case.get("features", {}),
        campaign_name=case.get("campaignName"),
    )
    codes = [e[0] for e in result.errors]
    assert case["code"] in codes, (
        f"[{case['name']}] expected code {case['code']} in {codes}"
    )


# ---------------------------------------------------------------------------
# 2a Decimal parity: same verdicts with Decimal numbers on 2a cases.
# (Placed after _CONTENTS_OK_2A / _CONTENTS_ERR_2A are defined above.)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "case",
    _CONTENTS_OK_2A + _CONTENTS_ERR_2A,
    ids=[c["name"] for c in _CONTENTS_OK_2A + _CONTENTS_ERR_2A],
)
def test_content_same_verdict_with_decimal_numbers_2a(case):
    """2a cases give the same error codes when numbers arrive as Decimal (boto3 rows)."""
    kwargs = dict(
        catalog_signal_ids=_CATALOG,
        manifest_signal_ids=_MANIFEST,
        string_signal_ids=_STRING_IDS,
        features=case.get("features", {}),
    )
    if "campaignName" in case:
        kwargs["campaign_name"] = case["campaignName"]
    plain = validate_campaign_content(case["content"], **kwargs)
    ddb = validate_campaign_content(_to_ddb_numbers(case["content"]), **kwargs)
    assert [e[0] for e in ddb.errors] == [e[0] for e in plain.errors], case["name"]
    assert ddb.undecodable_signals == plain.undecodable_signals, case["name"]


# ---------------------------------------------------------------------------
# renamedOptionKeys parity: every FWE proto name inside collectionScheme →
# OPTION_RENAMED (red phase: fails until T3.1 implements the split).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "key",
    _V.get("renamedOptionKeys", []),
    ids=_V.get("renamedOptionKeys", []),
)
def test_renamed_option_inside_scheme_refused(key):
    """Every renamedOptionKey inside collectionScheme must produce OPTION_RENAMED."""
    content = {
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 30000, key: 1},
        "signalsToCollect": [1],
    }
    result = validate_campaign_content(
        content, catalog_signal_ids=_CATALOG, manifest_signal_ids=_MANIFEST,
    )
    codes = [e[0] for e in result.errors]
    assert "OPTION_RENAMED" in codes, (
        f"key {key!r}: expected OPTION_RENAMED in {codes} (got FWE_OPTION_UNSUPPORTED in stage 1 — not yet split)"
    )


# ---------------------------------------------------------------------------
# placementOptionKeys parity: every FleetWise D4 name at content top level →
# OPTION_PLACEMENT (red phase: fails until T3.1 implements the split).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "key",
    _V.get("placementOptionKeys", []),
    ids=_V.get("placementOptionKeys", []),
)
def test_placement_option_at_content_level_refused(key):
    """Every placementOptionKey at content top level must produce OPTION_PLACEMENT."""
    content = {
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 30000},
        "signalsToCollect": [1],
        key: "dummy",
    }
    result = validate_campaign_content(
        content, catalog_signal_ids=_CATALOG, manifest_signal_ids=_MANIFEST,
    )
    codes = [e[0] for e in result.errors]
    assert "OPTION_PLACEMENT" in codes, (
        f"key {key!r}: expected OPTION_PLACEMENT in {codes} (got FWE_OPTION_UNSUPPORTED in stage 1 — not yet split)"
    )

# ===========================================================================
# FA.0: M5 harness — partition 2^32-byte guard with raised cap
# Can't be expressed in the JSON vector format (needs sf_caps override).
# Red phase: passes NOW (guard is in place); catches mutant M5 (guard removed).
# ===========================================================================


def test_partition_size_above_uint32_refused_when_cap_allows():
    """M5: 4096 MB = 2^32 bytes is refused by the uint32 guard even when max_partition_bytes > 4 GiB.

    With a 5 GiB cap, the 100 MB ceiling does NOT fire, so only the 2^32 guard can produce
    PARTITION_SIZE.  Removing the guard (mutant M5) causes this test to fail.
    """
    from campaign_validation import _validate_partitions  # noqa: E402
    errors: list = []
    partitions = [
        {
            "id": "p1",
            "storageOptions": {
                "storageLocation": "loc1",
                "maximumSize": {"unit": "MB", "value": 4096},
                "minimumTimeToLive": {"unit": "DAYS", "value": 7},
            },
            "uploadOptions": {"expression": "signal(40) < 1"},
        }
    ]
    _validate_partitions(
        partitions,
        frozenset(),                                    # string_signal_ids
        {"max_partition_bytes": 5 * 1024 * 1024 * 1024},  # 5 GiB cap → 100 MB cap doesn't fire
        None,                                           # campaign_name
        {},                                             # coll_window_periods
        errors,
        features={},
    )
    codes = [e[0] for e in errors]
    assert "PARTITION_SIZE" in codes, (
        f"expected PARTITION_SIZE (uint32 guard) in {codes}; "
        "if codes is empty, mutant M5 (guard removed) has silently passed"
    )


# ===========================================================================
# TT.1: TTL cap — monkeypatched to 3600 s (1 h) to prove the cap is read from config
# ===========================================================================

def _ttl_partition(unit, value):
    return {
        "id": "ttl-part",
        "storageOptions": {
            "storageLocation": "ttl_data",
            "maximumSize": {"unit": "MB", "value": 50},
            "minimumTimeToLive": {"unit": unit, "value": value},
        },
        "uploadOptions": {"expression": "signal(40) < 1"},
    }


def _ttl_caps(ttl_cap_s):
    """Return sf_caps dict with the given TTL cap (seconds) alongside standard byte caps."""
    return {
        "max_partition_bytes": 104_857_600,
        "max_car_bytes": 524_288_000,
        "forward_records_per_s": 10,
        "max_time_to_live_seconds": ttl_cap_s,
    }


def _run_ttl_validate(unit, value, sf_caps):
    """Call _validate_partitions directly so we can inject any sf_caps."""
    from campaign_validation import _validate_partitions  # noqa: E402
    errors: list = []
    _validate_partitions(
        [_ttl_partition(unit, value)],
        frozenset(),
        sf_caps,
        "ttl-test-campaign",
        {},
        errors,
        features={"store_and_forward": True},
    )
    return [e[0] for e in errors]


def test_ttl_at_cap_accepted():
    """1 HOURS == 3600 s == cap → no PARTITION_TTL error (at the cap is accepted)."""
    codes = _run_ttl_validate("HOURS", 1, _ttl_caps(3600))
    assert "PARTITION_TTL" not in codes, f"unexpected errors: {codes}"


def test_ttl_above_cap_refused():
    """2 HOURS == 7200 s > 3600 s cap → PARTITION_TTL error (proves cap is read, not hardcoded)."""
    codes = _run_ttl_validate("HOURS", 2, _ttl_caps(3600))
    assert "PARTITION_TTL" in codes, f"expected PARTITION_TTL in {codes}"


def test_ttl_cap_missing_refuses_any_ttl():
    """Fail closed: missing cap refuses even a 1-HOURS TTL."""
    from campaign_validation import _validate_partitions  # noqa: E402
    errors: list = []
    _validate_partitions(
        [_ttl_partition("HOURS", 1)],
        frozenset(),
        {"max_partition_bytes": 104_857_600, "max_car_bytes": 524_288_000},  # no max_time_to_live_seconds
        "ttl-test-campaign",
        {},
        errors,
        features={"store_and_forward": True},
    )
    codes = [e[0] for e in errors]
    assert "PARTITION_TTL" in codes, f"expected PARTITION_TTL in {codes}"
    assert any("not configured" in msg for _, msg in errors), errors


def test_sample_buffer_cap_is_the_profiles_yaml_limit():
    """2b spec D7: the validator's maxSampleCount cap is fwe_collection_profiles.yaml's cms_sample_buffer_cap
    (through the generated JSON the Lambda ships). The 3000/3001 vectors assume 3000; Java's default is pinned to the
    same YAML in AgentFeaturesTest."""
    import yaml
    import campaign_validation as cv
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    with open(os.path.join(root, "deployment", "config", "fwe_collection_profiles.yaml"), encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    assert cv.sample_buffer_cap() == cfg["limits"]["cms_sample_buffer_cap"] == 3000


# ===========================================================================
# s4: stage 4 content cases — fetch, OBD/SOME/IP signals, active DTCs
# (spec 2026-12-02-fwe-edge-interfaces D3-D5, D9)
# Pass features=case["features"], campaign_name, and string_signal_ids to the validator.
# ===========================================================================

_CONTENTS_OK_S4 = [c for c in _V["contents"] if c.get("ok") and c.get("since") == "s4"]
_CONTENTS_ERR_S4 = [c for c in _V["contents"] if not c.get("ok") and c.get("since") == "s4"]


@pytest.mark.parametrize(
    "case",
    _CONTENTS_OK_S4,
    ids=[c["name"] for c in _CONTENTS_OK_S4],
)
def test_content_ok_s4(case):
    """Stage 4 accepted cases: features, campaign_name and string_signal_ids all forwarded."""
    result = validate_campaign_content(
        case["content"],
        catalog_signal_ids=_CATALOG,
        manifest_signal_ids=_MANIFEST,
        string_signal_ids=_STRING_IDS,
        features=case.get("features", {}),
        campaign_name=case.get("campaignName"),
    )
    assert result.errors == [], f"[{case['name']}] unexpected errors: {result.errors}"
    # Warnings: when the vector lists them, assert each code is present; when absent, assert none.
    if "warnings" in case:
        warning_codes = [w[0] for w in result.warnings]
        for expected_wcode in case["warnings"]:
            assert expected_wcode in warning_codes, (
                f"[{case['name']}] expected warning {expected_wcode!r} in {warning_codes}"
            )
    else:
        # S3: ok cases that list no warnings must produce none (guards spurious warnings from mutations)
        assert result.warnings == [], f"[{case['name']}] unexpected warnings: {result.warnings}"


@pytest.mark.parametrize(
    "case",
    _CONTENTS_ERR_S4,
    ids=[c["name"] for c in _CONTENTS_ERR_S4],
)
def test_content_error_s4(case):
    """Stage 4 refused cases: features, campaign_name and string_signal_ids all forwarded."""
    result = validate_campaign_content(
        case["content"],
        catalog_signal_ids=_CATALOG,
        manifest_signal_ids=_MANIFEST,
        string_signal_ids=_STRING_IDS,
        features=case.get("features", {}),
        campaign_name=case.get("campaignName"),
    )
    codes = [e[0] for e in result.errors]
    assert case["code"] in codes, (
        f"[{case['name']}] expected code {case['code']!r} in {codes}"
    )


# ---------------------------------------------------------------------------
# s4 Decimal parity: same verdicts with Decimal numbers on s4 cases.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "case",
    _CONTENTS_OK_S4 + _CONTENTS_ERR_S4,
    ids=[c["name"] for c in _CONTENTS_OK_S4 + _CONTENTS_ERR_S4],
)
def test_content_same_verdict_with_decimal_numbers_s4(case):
    """s4 cases give the same error codes when numbers arrive as Decimal (boto3 rows)."""
    kwargs = dict(
        catalog_signal_ids=_CATALOG,
        manifest_signal_ids=_MANIFEST,
        string_signal_ids=_STRING_IDS,
        features=case.get("features", {}),
    )
    if "campaignName" in case:
        kwargs["campaign_name"] = case["campaignName"]
    plain = validate_campaign_content(case["content"], **kwargs)
    ddb = validate_campaign_content(_to_ddb_numbers(case["content"]), **kwargs)
    assert [e[0] for e in ddb.errors] == [e[0] for e in plain.errors], case["name"]
    assert ddb.undecodable_signals == plain.undecodable_signals, case["name"]


# ---------------------------------------------------------------------------
# W1 fix: fetch-vs-fetch and fetch-vs-upload window period conflict (P1, P2)
# Two DTC_INFO signals (901, 902) for the fetch-vs-fetch case; 902 is not in
# the shared _MANIFEST/_STRING_IDS, so these tests use custom sets.
# ---------------------------------------------------------------------------

_P_CATALOG = frozenset({1, 2, 3, 4, 5, 40, 44, 300, 301, 901, 902, 1013, 1300, 1350})
_P_MANIFEST = frozenset({1, 2, 3, 4, 5, 40, 44, 901, 902, 1013, 1300, 1350})
_P_STR_SIDS = frozenset({901, 902})
_P_FEATURES_FETCH = {"uds_dtc_fetch": True, "condition_based_fetch": True}
_P_FEATURES_SF = {"uds_dtc_fetch": True, "condition_based_fetch": True, "store_and_forward": True}

_P_PARTITION = {
    "id": "default",
    "storageOptions": {
        "storageLocation": "default_data",
        "maximumSize": {"unit": "MB", "value": 50},
        "minimumTimeToLive": {"unit": "DAYS", "value": 7},
    },
}


def _make_fetch_entry(sig_id: int, window_ms: int) -> dict:
    return {
        "signalId": sig_id,
        "functionName": "DTC_QUERY",
        "params": [1, 2, -1],
        "conditionBased": {
            "conditionExpression": f"last_window_avg(signal(40), {window_ms}) > 5",
            "triggerMode": "RISING_EDGE",
        },
    }


def _call(content, features=None, campaign_name=None):
    return validate_campaign_content(
        content,
        catalog_signal_ids=_P_CATALOG,
        manifest_signal_ids=_P_MANIFEST,
        string_signal_ids=_P_STR_SIDS,
        features=features or _P_FEATURES_FETCH,
        campaign_name=campaign_name,
    )


# --- P1: fetch-vs-fetch ---

def test_fetch_vs_fetch_window_period_conflict():
    """P1: two fetch entries on different DTC_INFO signals with different window periods → WINDOW_PERIOD_CONFLICT.
    MUTANT-CHECK-W1-fetch-vs-fetch: disabling cross-entry accumulation would miss this conflict.
    """
    content = {
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 30000},
        "signalsToCollect": [901, 902, 40],
        "signalsToFetch": [
            _make_fetch_entry(901, 1000),
            _make_fetch_entry(902, 5000),
        ],
    }
    result = _call(content)
    codes = [e[0] for e in result.errors]
    assert "WINDOW_PERIOD_CONFLICT" in codes, f"expected WINDOW_PERIOD_CONFLICT, got {codes}"


def test_fetch_vs_fetch_window_period_no_conflict():
    """P1 control: two fetch entries with the same window period → no conflict."""
    content = {
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 30000},
        "signalsToCollect": [901, 902, 40],
        "signalsToFetch": [
            _make_fetch_entry(901, 1000),
            _make_fetch_entry(902, 1000),
        ],
    }
    result = _call(content)
    codes = [e[0] for e in result.errors]
    assert "WINDOW_PERIOD_CONFLICT" not in codes, f"unexpected WINDOW_PERIOD_CONFLICT in {codes}"


# --- P2: fetch-vs-upload ---

def test_fetch_vs_upload_window_period_conflict():
    """P2: upload condition uses window 5000; fetch condition uses window 1000 → WINDOW_PERIOD_CONFLICT.
    MUTANT-CHECK-W1-upload: base_window_periods must include upload periods; collection-only base misses this.
    """
    partition = dict(_P_PARTITION)
    partition["uploadOptions"] = {"expression": "last_window_avg(signal(40), 5000) > 1"}
    content = {
        "collectionScheme": {
            "type": "TIME_BASED",
            "periodMs": 30000,
            "dataPartitions": [partition],
        },
        "signalsToCollect": [901, 40],
        "signalsToFetch": [_make_fetch_entry(901, 1000)],
    }
    result = _call(content, features=_P_FEATURES_SF, campaign_name="s4-p2-campaign")
    codes = [e[0] for e in result.errors]
    assert "WINDOW_PERIOD_CONFLICT" in codes, f"expected WINDOW_PERIOD_CONFLICT, got {codes}"


def test_fetch_vs_upload_window_period_no_conflict():
    """P2 control: upload and fetch both use window 1000 → no conflict."""
    partition = dict(_P_PARTITION)
    partition["uploadOptions"] = {"expression": "last_window_avg(signal(40), 1000) > 1"}
    content = {
        "collectionScheme": {
            "type": "TIME_BASED",
            "periodMs": 30000,
            "dataPartitions": [partition],
        },
        "signalsToCollect": [901, 40],
        "signalsToFetch": [_make_fetch_entry(901, 1000)],
    }
    result = _call(content, features=_P_FEATURES_SF, campaign_name="s4-p2-campaign")
    codes = [e[0] for e in result.errors]
    assert "WINDOW_PERIOD_CONFLICT" not in codes, f"unexpected WINDOW_PERIOD_CONFLICT in {codes}"


# ===========================================================================
# OBD ID ranges match the default OBD block (spec 2026-12-07-vss-6-1-signal-alignment D9)
# ===========================================================================

_OBD_BLOCK_PATH = os.path.join(_REPO, "deployment", "config", "obd", "obd_default_block.json")


def _obd_block_ids() -> list:
    with open(_OBD_BLOCK_PATH, encoding="utf-8") as f:
        block = json.load(f)
    ids = [int(s["signalId"]) for s in block["signals"]]
    ids += [int(s["signalId"]) for s in block["reservedSignalIds"]]
    return ids


def test_every_obd_block_id_is_classified_obd():
    """Every signal and reserved ID in the default OBD block is gated by obd_pids."""
    from campaign_validation import _is_obd_signal

    ids = _obd_block_ids()
    assert any(i >= 2000 for i in ids), "block has no 2000-6095 IDs; this test would not cover them"
    missed = sorted(i for i in ids if not _is_obd_signal(i))
    assert missed == [], f"OBD block IDs not classified OBD: {missed}"


@pytest.mark.parametrize("signal_id", [999, 1256, 1999, 6096, 1300])
def test_ids_outside_obd_ranges_not_classified_obd(signal_id):
    from campaign_validation import _is_obd_signal

    assert not _is_obd_signal(signal_id)


@pytest.mark.parametrize("signal_id", [1000, 1255, 2000, 3264, 6095])
def test_obd_range_bounds_inclusive(signal_id):
    from campaign_validation import _is_obd_signal

    assert _is_obd_signal(signal_id)


# ---------------------------------------------------------------------------
# VSS 6.1 spec D10 (prompt 263): opt-in retired-ID conversion, the processor's rule
# ---------------------------------------------------------------------------

_D10 = {67: 196, 7: 139, 27: 139}
_POST_VSS = frozenset({66, 196, 139})


def _d10(signals, manifest=_POST_VSS, retired=_D10):
    from campaign_validation import validate_campaign_content
    return validate_campaign_content(
        {"collectionScheme": {"type": "TIME_BASED", "periodMs": 30000},
         "signalsToCollect": signals},
        catalog_signal_ids=manifest, manifest_signal_ids=manifest,
        features={}, retired_signal_ids=retired)


def test_d10_retired_converted_and_merged():
    r = _d10([66, 67, 196, 7, 27])
    assert r.errors == []
    assert r.normalized["signalsToCollect"] == [66, 196, 139]
    assert r.duplicate_signals == []
    assert r.undecodable_signals == []


def test_d10_same_retired_twice_is_duplicate():
    r = _d10([67, 67])
    assert r.normalized["signalsToCollect"] == [196]
    assert r.duplicate_signals == [67]


def test_d10_manifest_decodes_retired_keeps_it():
    r = _d10([66, 67], manifest=frozenset({66, 67, 196}))
    assert r.normalized["signalsToCollect"] == [66, 67]


def test_d10_canonical_not_decodable_keeps_retired():
    r = _d10([66, 67], manifest=frozenset({66}))
    assert ("SIGNAL_UNKNOWN", "signalsToCollect: signal 67 is not in the catalog") in r.errors


def test_d10_default_off_keeps_ids_as_written():
    r = _d10([66, 67], retired=None)
    assert any(code == "SIGNAL_UNKNOWN" for code, _ in r.errors)


def test_d10_retired_with_signal_option_kept_as_written():
    """review p263 c1 W1: converting 67 would leave its signalOptions key uncollected."""
    from campaign_validation import validate_campaign_content
    r = validate_campaign_content(
        {"collectionScheme": {"type": "TIME_BASED", "periodMs": 30000,
                              "signalOptions": {"67": {"maxSampleCount": 5}}},
         "signalsToCollect": [66, 67]},
        catalog_signal_ids=_POST_VSS | {67}, manifest_signal_ids=_POST_VSS,
        features={}, retired_signal_ids=_D10)
    assert not any(c == "SIGNAL_OPTION_NOT_COLLECTED" for c, _ in r.errors), r.errors
    assert r.normalized["signalsToCollect"] == [66, 67]
    assert r.undecodable_signals == [67]


def test_d10_ids_named_outside_collect():
    from campaign_validation import _ids_named_outside_collect
    assert _ids_named_outside_collect({
        "collectionScheme": {"signalOptions": {"67": {}, "x": {}}},
        "signalsToFetch": [{"signalId": 7}, "junk", {"signalId": True}],
    }) == frozenset({67, 7})


def test_d10_api_default_omits_kwarg_no_conversion():
    """security p263 c1 S4: the API calls without retired_signal_ids; nothing converts."""
    from campaign_validation import validate_campaign_content
    r = validate_campaign_content(
        {"collectionScheme": {"type": "TIME_BASED", "periodMs": 30000},
         "signalsToCollect": [66, 67]},
        catalog_signal_ids=_POST_VSS, manifest_signal_ids=_POST_VSS, features={})
    assert any(code == "SIGNAL_UNKNOWN" for code, _ in r.errors)


# ===========================================================================
# p481: python custom functions (spec 2026-12-23-fwe-python-custom-functions D3-D5)
# Features and campaign name forwarded like the s4 cases.
# ===========================================================================

_CONTENTS_OK_P481 = [c for c in _V["contents"] if c.get("ok") and c.get("since") == "p481"]
_CONTENTS_ERR_P481 = [c for c in _V["contents"] if not c.get("ok") and c.get("since") == "p481"]
# Vector python-function-upload-expression-accepted-when-on is store-and-forward but carries no
# campaignName (reported to the architect); the default keeps PARTITION_NAME_INVALID out of a
# python test.
_P481_DEFAULT_NAME = "p481-campaign"


def _validate_p481(case):
    return validate_campaign_content(
        case["content"],
        catalog_signal_ids=_CATALOG,
        manifest_signal_ids=_MANIFEST,
        string_signal_ids=_STRING_IDS,
        features=case.get("features", {}),
        campaign_name=case.get("campaignName", _P481_DEFAULT_NAME),
    )


def test_p481_vectors_present():
    assert len(_CONTENTS_OK_P481) >= 2 and len(_CONTENTS_ERR_P481) >= 5


@pytest.mark.parametrize("case", _CONTENTS_OK_P481, ids=[c["name"] for c in _CONTENTS_OK_P481])
def test_content_ok_p481(case):
    result = _validate_p481(case)
    assert result.errors == [], f"[{case['name']}] unexpected errors: {result.errors}"


@pytest.mark.parametrize("case", _CONTENTS_ERR_P481, ids=[c["name"] for c in _CONTENTS_ERR_P481])
def test_content_error_p481(case):
    codes = [e[0] for e in _validate_p481(case).errors]
    assert case["code"] in codes, f"[{case['name']}] expected code {case['code']!r} in {codes}"


def test_python_alone_does_not_need_custom_function_examples():
    content = {"collectionScheme": {"type": "CONDITION_BASED",
                                    "conditionExpression": "custom_function('python', 'scripts/a/', 'm', signal(40) > 0.3)"},
               "signalsToCollect": [40]}
    codes = [e[0] for e in validate_campaign_content(
        content, catalog_signal_ids=_CATALOG, manifest_signal_ids=_MANIFEST,
        features={"python_custom_functions": True}).errors]
    assert "FEATURE_CUSTOM_FUNCTION" not in codes and codes == []


def test_python_script_refs_dedup_first_seen_order():
    from campaign_validation import python_script_refs
    content = {
        "collectionScheme": {
            "type": "CONDITION_BASED",
            "conditionExpression": "custom_function('python', 'scripts/b/', 'm2', signal(40)) "
                                   "AND custom_function('python', 'scripts/a/', 'm', signal(40))",
            "dataPartitions": [{"id": "default", "uploadOptions": {
                "expression": "custom_function('python', 'scripts/a/', 'm', signal(40) < 1)"}}],
        },
        "signalsToFetch": [{"signalId": 901, "conditionBased": {
            "conditionExpression": "custom_function('python', 'scripts/c/', 'm3', signal(40) == 1)"}}],
    }
    assert python_script_refs(content) == [("scripts/b/", "m2"), ("scripts/a/", "m"), ("scripts/c/", "m3")]


def test_python_script_refs_nested_and_unparsable():
    from campaign_validation import python_script_refs
    nested = {"collectionScheme": {"conditionExpression":
              "custom_function('python', 'scripts/o/', 'outer', custom_function('python', 'scripts/i/', 'inner', signal(40)))"}}
    assert python_script_refs(nested) == [("scripts/o/", "outer"), ("scripts/i/", "inner")]
    bad = {"collectionScheme": {"conditionExpression": "custom_function('python', 'scripts/a', 'm', signal(40))"}}
    assert python_script_refs(bad) == []
    assert python_script_refs({"collectionScheme": {"conditionExpression": "signal(40) > 1"}}) == []
