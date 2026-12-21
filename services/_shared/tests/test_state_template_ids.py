# SPDX-License-Identifier: Apache-2.0
"""
Tests for _shared.state_template_ids.

Verifies:
- validate_name: pattern [A-Za-z0-9_:-]{1,100}
- validate_strategy: on-change or periodic with period 1000..86400000 (not bool)
- normalize_signal_ids: sorted, de-duped; ValueError on bad input
- encode_template_info: hand-written protobuf wire bytes
- sync_id: lks:{name}@{first 12 hex of sha256(encode_template_info)}
- parse_sync_id: strip lks:, split at LAST @, validate hash and name

Pinned: signals [2,1,1] + periodic 5000 encode to bytes 22 03 08 88 27 2a 02 01 02
and produce sync ID lks:periodic-5000@a9e3a54df501.

Both Python and Java read the same vector file at:
  modules/flink/src/test/resources/state_template_sync_id_vectors.json
"""

from __future__ import annotations

import json
import os
import sys

# sys.path setup: mirrors test_ecu_by_number.py's established pattern.
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
_SERVICES_ROOT = os.path.join(_REPO_ROOT, "services")
for _p in (_REPO_ROOT, _SERVICES_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest

from _shared.state_template_ids import (
    SYNC_ID_PREFIX,
    encode_template_info,
    normalize_signal_ids,
    parse_sync_id,
    sync_id,
    validate_name,
    validate_strategy,
)

_VECTOR_FILE = os.path.join(
    _REPO_ROOT,
    "modules", "flink", "src", "test", "resources",
    "state_template_sync_id_vectors.json",
)


def _load_vectors() -> dict:
    with open(_VECTOR_FILE, encoding="utf-8") as f:
        return json.load(f)


# ── Pinned wire-bytes test ──────────────────────────────────────────────────

def test_pinned_encoded_bytes() -> None:
    """signals [2,1,1] + periodic 5000 must encode to exactly 22 03 08 88 27 2a 02 01 02."""
    normed = normalize_signal_ids([2, 1, 1])
    b = encode_template_info(normed, {"periodic": {"periodMs": 5000}})
    expected = bytes([0x22, 0x03, 0x08, 0x88, 0x27, 0x2a, 0x02, 0x01, 0x02])
    assert b == expected, (
        f"pinned bytes mismatch: expected {expected.hex()!r}, got {b.hex()!r}"
    )


def test_pinned_sync_id() -> None:
    """The pinned sync ID for signals [2,1,1] + periodic 5000 is lks:periodic-5000@a9e3a54df501."""
    result = sync_id("periodic-5000", [2, 1, 1], {"periodic": {"periodMs": 5000}})
    assert result == "lks:periodic-5000@a9e3a54df501", (
        f"pinned sync_id mismatch: got {result!r}"
    )


# ── Vector-file: sync ID cases ──────────────────────────────────────────────

def test_sync_id_vectors() -> None:
    """Every syncIdCase in the vector file must round-trip through sync_id and encode_template_info."""
    vectors = _load_vectors()
    for case in vectors["syncIdCases"]:
        name = case["name"]
        raw_ids = case["signalIds"]
        strategy = case["strategy"]
        expected_id = case["syncId"]
        expected_normed = case["normalizedIds"]
        expected_hex = case["encodedHex"]

        # normalize
        normed = normalize_signal_ids(raw_ids)
        assert normed == expected_normed, (
            f"[{name}] normalize mismatch: expected {expected_normed}, got {normed}"
        )

        # encode bytes
        b = encode_template_info(normed, strategy)
        assert b.hex() == expected_hex, (
            f"[{name}] encoded bytes mismatch:\n"
            f"  expected: {expected_hex}\n"
            f"  got:      {b.hex()}"
        )

        # sync_id
        result = sync_id(name, raw_ids, strategy)
        assert result == expected_id, (
            f"[{name}] sync_id mismatch:\n"
            f"  expected: {expected_id!r}\n"
            f"  got:      {result!r}"
        )
        assert result.startswith(SYNC_ID_PREFIX), (
            f"[{name}] sync_id must start with {SYNC_ID_PREFIX!r}"
        )


# ── Vector-file: parse cases ────────────────────────────────────────────────

def test_parse_cases() -> None:
    """Every parseCases entry must match the expected valid/invalid outcome."""
    vectors = _load_vectors()
    for case in vectors["parseCases"]:
        s = case["input"]
        expected_valid = case["valid"]
        result = parse_sync_id(s)
        if expected_valid:
            assert result is not None, (
                f"parse_sync_id({s!r}) should be valid, got None"
            )
            assert result[0] == case["name"], (
                f"parse_sync_id({s!r}) name: expected {case['name']!r}, got {result[0]!r}"
            )
            assert result[1] == case["hash"], (
                f"parse_sync_id({s!r}) hash: expected {case['hash']!r}, got {result[1]!r}"
            )
        else:
            assert result is None, (
                f"parse_sync_id({s!r}) should be invalid, got {result!r}"
            )


# ── Vector-file: bad names ──────────────────────────────────────────────────

def test_bad_names() -> None:
    """Every badNames entry must fail validate_name."""
    vectors = _load_vectors()
    for case in vectors["badNames"]:
        name = case["name"]
        result = validate_name(name)
        assert result is not None, (
            f"validate_name({name!r}) should return an error for reason "
            f"{case['reason']!r}, but returned None"
        )


# ── Vector-file: bad strategies ────────────────────────────────────────────

def test_bad_strategies() -> None:
    """Every badStrategies entry must fail validate_strategy."""
    vectors = _load_vectors()
    for case in vectors["badStrategies"]:
        strat = case["strategy"]
        result = validate_strategy(strat)
        assert result is not None, (
            f"validate_strategy({strat!r}) should return an error for reason "
            f"{case['reason']!r}, but returned None"
        )


# ── validate_name: direct tests ─────────────────────────────────────────────

def test_valid_names() -> None:
    for name in ["a", "A", "abc", "my-template", "my_template", "my:template",
                 "a" * 100, "Az09_:-"]:
        assert validate_name(name) is None, f"should accept {name!r}"


def test_invalid_names() -> None:
    # slash, @, +, #, space
    for name in ["foo/bar", "foo@bar", "foo+bar", "foo#bar", "foo bar", "", "a" * 101]:
        assert validate_name(name) is not None, f"should reject {name!r}"


# ── validate_strategy: direct tests ─────────────────────────────────────────

def test_valid_strategies() -> None:
    assert validate_strategy({"onChange": {}}) is None
    assert validate_strategy({"periodic": {"periodMs": 1000}}) is None
    assert validate_strategy({"periodic": {"periodMs": 86_400_000}}) is None
    assert validate_strategy({"periodic": {"periodMs": 5000}}) is None


def test_invalid_strategies_bool_period() -> None:
    # bool is a subclass of int in Python; must be explicitly rejected
    err = validate_strategy({"periodic": {"periodMs": True}})
    assert err is not None, "bool True should be rejected as periodMs"
    err = validate_strategy({"periodic": {"periodMs": False}})
    assert err is not None, "bool False should be rejected as periodMs"


def test_invalid_strategies_period_bounds() -> None:
    assert validate_strategy({"periodic": {"periodMs": 999}}) is not None
    assert validate_strategy({"periodic": {"periodMs": 86_400_001}}) is not None
    assert validate_strategy({"periodic": {"periodMs": 0}}) is not None


def test_invalid_strategies_bad_onChange() -> None:
    assert validate_strategy({"onChange": {"extra": 1}}) is not None
    assert validate_strategy({"onChange": None}) is not None


# ── normalize_signal_ids: direct tests ──────────────────────────────────────

def test_normalize_sorts_and_deduplicates() -> None:
    result = normalize_signal_ids([5, 3, 1, 3, 2])
    assert result == [1, 2, 3, 5]


def test_normalize_empty_raises() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        normalize_signal_ids([])


def test_normalize_bool_raises() -> None:
    with pytest.raises(ValueError, match="bool"):
        normalize_signal_ids([True])
    with pytest.raises(ValueError, match="bool"):
        normalize_signal_ids([1, False])


def test_normalize_non_int_raises() -> None:
    with pytest.raises(ValueError):
        normalize_signal_ids(["1"])
    with pytest.raises(ValueError):
        normalize_signal_ids([1.0])


def test_normalize_out_of_range_raises() -> None:
    with pytest.raises(ValueError):
        normalize_signal_ids([0])
    with pytest.raises(ValueError):
        normalize_signal_ids([4_294_967_296])


# ── parse_sync_id: direct tests ─────────────────────────────────────────────

def test_parse_valid() -> None:
    result = parse_sync_id("lks:my-template@a9e3a54df501")
    assert result == ("my-template", "a9e3a54df501")


def test_parse_rejects_two_at_signs() -> None:
    # 'a@b' is not a valid name (@ not in charset), so this should be None
    result = parse_sync_id("lks:a@b@c0ffee111111")
    assert result is None, "name part 'a@b' contains '@' which is invalid"


def test_parse_splits_at_last_at_valid_name() -> None:
    # Only one @ in the body, should work
    result = parse_sync_id("lks:valid-name@a9e3a54df501")
    assert result == ("valid-name", "a9e3a54df501")


def test_parse_missing_prefix() -> None:
    assert parse_sync_id("campaign:foo@a9e3a54df501") is None
    assert parse_sync_id("foo@a9e3a54df501") is None


def test_parse_bad_hash() -> None:
    assert parse_sync_id("lks:foo@abc") is None          # too short
    assert parse_sync_id("lks:foo@ABC123abc123") is None  # uppercase
    assert parse_sync_id("lks:foo@a9e3a54df5011") is None  # 13 chars


def test_parse_no_at_separator() -> None:
    assert parse_sync_id("lks:foo") is None


def test_parse_empty_name() -> None:
    assert parse_sync_id("lks:@a9e3a54df501") is None


# ── sync_id: prefix invariant ────────────────────────────────────────────────

def test_sync_id_prefix() -> None:
    result = sync_id("my-template", [1, 2], {"onChange": {}})
    assert result.startswith("lks:"), f"sync_id must start with 'lks:'; got {result!r}"


def test_sync_id_on_change_differs_from_periodic() -> None:
    sid_on = sync_id("t", [1], {"onChange": {}})
    sid_pe = sync_id("t", [1], {"periodic": {"periodMs": 5000}})
    assert sid_on != sid_pe, "on-change and periodic must produce different sync IDs"


def test_sync_id_period_affects_hash() -> None:
    sid1 = sync_id("t", [1], {"periodic": {"periodMs": 1000}})
    sid2 = sync_id("t", [1], {"periodic": {"periodMs": 2000}})
    assert sid1 != sid2, "different periods must produce different sync IDs"


def test_sync_id_signal_set_affects_hash() -> None:
    sid1 = sync_id("t", [1], {"onChange": {}})
    sid2 = sync_id("t", [1, 2], {"onChange": {}})
    assert sid1 != sid2, "different signal sets must produce different sync IDs"


def test_sync_id_refuses_invalid_name_and_strategy() -> None:
    """sync_id must not mint an ID for a name parse_sync_id rejects, or for a strategy FWE refuses."""
    import _shared.state_template_ids as sti

    ok = {"periodic": {"periodMs": 5000}}
    assert sti.sync_id("vehicle-status", [1], ok).startswith("lks:vehicle-status@")
    for bad_name in ("a/b", "a@b", "", "x" * 101):
        with pytest.raises(ValueError):
            sti.sync_id(bad_name, [1], ok)
    for bad_strategy in ({"periodic": {"periodMs": 999}}, {"periodic": {"periodMs": 0}}, {"onChange": {}, "periodic": {}}, {}):
        with pytest.raises(ValueError):
            sti.sync_id("vehicle-status", [1], bad_strategy)
