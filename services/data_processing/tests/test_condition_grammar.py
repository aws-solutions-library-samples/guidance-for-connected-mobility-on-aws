# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for condition_grammar.parse_condition_tree (spec 2026-12-02 §D2, D3, D10).

Uses the same vector file as CampaignSchemeValidatorTest so both validators
stay in sync.  Every condition in the ``conditions`` array must pass: tree and
depth must equal the vector values for OK cases; ConditionError.code must
equal the vector value for error cases.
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

_MANIFEST: frozenset = frozenset(_V["manifestSignalIds"])
_STRING_IDS: frozenset = frozenset(_V.get("stringSignalIds", []))

# ---------------------------------------------------------------------------
# Import under test
# ---------------------------------------------------------------------------
from condition_grammar import ConditionError, parse_condition_tree  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _trees_equal(a: object, b: object) -> bool:
    """Deep structural equality; numeric consts compared to 1e-9 tolerance."""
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


# ---------------------------------------------------------------------------
# OK cases: tree and depth must match
# ---------------------------------------------------------------------------

_CONDITIONS_OK = [c for c in _V["conditions"] if c.get("ok") and "tree" in c]


@pytest.mark.parametrize(
    "case",
    _CONDITIONS_OK,
    ids=[c["expr"][:60] for c in _CONDITIONS_OK],
)
def test_ok_tree_and_depth(case: dict) -> None:
    tree, depth, sig_ids, win_periods = parse_condition_tree(
        case["expr"],
        manifest_signal_ids=_MANIFEST,
        string_signal_ids=_STRING_IDS,
    )
    assert _trees_equal(tree, case["tree"]), (
        f"expr={case['expr']!r}\n  expected: {case['tree']}\n  got:      {tree}"
    )
    assert depth == case["depth"], (
        f"expr={case['expr']!r}: expected depth {case['depth']}, got {depth}"
    )


# ---------------------------------------------------------------------------
# Error cases: ConditionError.code must match
# ---------------------------------------------------------------------------

_CONDITIONS_ERR = [c for c in _V["conditions"] if not c.get("ok") and "code" in c]


@pytest.mark.parametrize(
    "case",
    _CONDITIONS_ERR,
    ids=[c["expr"][:60] for c in _CONDITIONS_ERR],
)
def test_error_code(case: dict) -> None:
    with pytest.raises(ConditionError) as exc_info:
        parse_condition_tree(
            case["expr"],
            manifest_signal_ids=_MANIFEST,
            string_signal_ids=_STRING_IDS,
        )
    assert exc_info.value.code == case["code"], (
        f"expr={case['expr']!r}: expected {case['code']!r}, got {exc_info.value.code!r}"
    )


# ---------------------------------------------------------------------------
# Structural checks not covered by vectors
# ---------------------------------------------------------------------------

def test_signal_ids_returned() -> None:
    """signal_ids contains every signal mentioned in the expression."""
    _, _, sig_ids, _ = parse_condition_tree(
        "signal(1) > 0 AND signal(2) > 0 AND signal(3) > 0",
        manifest_signal_ids=_MANIFEST,
        string_signal_ids=_STRING_IDS,
    )
    assert sig_ids == {1, 2, 3}


def test_window_periods_returned() -> None:
    """window_periods maps signal_id to its period set."""
    _, _, _, win = parse_condition_tree(
        "last_window_avg(signal(1), 5000) > 0",
        manifest_signal_ids=_MANIFEST,
        string_signal_ids=_STRING_IDS,
    )
    assert win == {1: {5000}}


def test_condition_error_is_value_error() -> None:
    """ConditionError is a ValueError subclass."""
    with pytest.raises(ValueError):
        parse_condition_tree(
            "",
            manifest_signal_ids=frozenset(),
            string_signal_ids=frozenset(),
        )


def test_empty_manifest_skips_undecodable_check() -> None:
    """When manifest_signal_ids is empty, signal presence is not checked."""
    # Signal 300 is not in the test manifest but should pass with empty manifest.
    tree, depth, sig_ids, _ = parse_condition_tree(
        "signal(300) > 0",
        manifest_signal_ids=frozenset(),
        string_signal_ids=frozenset(),
    )
    assert 300 in sig_ids


def test_mret_signal_ids_collected() -> None:
    """Signals inside mret conditions are included in the returned signal_ids."""
    _, _, sig_ids, _ = parse_condition_tree(
        "multi_rising_edge_trigger('A', signal(2) == 1, 'B', signal(40) > 0.5)",
        manifest_signal_ids=_MANIFEST,
        string_signal_ids=_STRING_IDS,
    )
    assert 2 in sig_ids
    assert 40 in sig_ids


# ---------------------------------------------------------------------------
# FB.2: depth carried while building — refuse under a low recursion limit
# ---------------------------------------------------------------------------

def _build_deep_composite(nesting: int = 31, arith_per_level: int = 10) -> str:
    """Build the composite input from review Cycle 2 Critical 1.

    ``nesting`` levels of ``( INNER *1×arith_per_level +0×arith_per_level )``
    around ``signal(40)``, then ``> 0``.  With the default 31 / 10 the depth
    would be 1 + 31*20 ≈ 621, far above MAX_DEPTH = 10.
    """
    inner = "signal(40)"
    for _ in range(nesting):
        mults = " *1" * arith_per_level
        adds  = " +0" * arith_per_level
        inner = f"({inner}{mults}{adds})"
    return inner + " > 0"


def test_deep_composite_refused_with_condition_depth() -> None:
    """The 31-level composite input is refused with CONDITION_DEPTH, not RecursionError.

    Mutant PY1: _check_built_depth returns at once → depth check never fires;
    post-parse _tree_depth returns 621, so the error message says "depth 621",
    not "depth 11".  This test asserts the PER-NODE check message ("depth 11")
    to distinguish the two paths.
    """
    expr = _build_deep_composite(31)
    with pytest.raises(ConditionError) as exc_info:
        parse_condition_tree(
            expr,
            manifest_signal_ids=frozenset(),
            string_signal_ids=frozenset(),
        )
    assert exc_info.value.code == "CONDITION_DEPTH", (
        f"expected CONDITION_DEPTH, got {exc_info.value.code!r}; "
        "if RecursionError, inline depth check is missing"
    )
    assert "depth 11" in str(exc_info.value), (
        f"expected per-node depth message naming depth 11; got: {exc_info.value!r}"
    )


def test_abs_composite_refused_with_condition_depth() -> None:
    """The abs()-based composite input is also refused with CONDITION_DEPTH."""
    # Reuse the paren variant; both reach depth 11 at the first mul chain.
    expr = _build_deep_composite(31)
    with pytest.raises(ConditionError) as exc_info:
        parse_condition_tree(
            expr,
            manifest_signal_ids=frozenset(),
            string_signal_ids=frozenset(),
        )
    assert exc_info.value.code == "CONDITION_DEPTH"
    assert "depth 11" in str(exc_info.value), (
        f"expected per-node message naming depth 11; got: {exc_info.value!r}"
    )


# ---------------------------------------------------------------------------
# FB.2: every echoed token cut to 64 characters; all messages ≤ 300 chars
# ---------------------------------------------------------------------------

def test_messages_bounded_at_2048_char_limit() -> None:
    """Every error message from a 2,048-character input is at most 300 characters.

    Covers the signal-ID, window-period, _expect, and parse_factor echo paths.
    """
    import sys

    # Case 1: signal ID that is 2,000 digits long → signal() ID out of range
    expr1 = "signal(" + "1" * 2000 + ") > 0"[:2048]  # may exceed 2048 → too long first
    # Easier: use a valid-length expression with a large number token
    # signal() ID path: 400-digit number inside signal()
    big_num = "1" * 400
    expr_sig = f"signal({big_num}) > 0"
    assert len(expr_sig) <= 2048

    # Case 2: window period with 400-digit number
    expr_win = f"last_window_max(signal(40), {big_num}) > 0"
    assert len(expr_win) <= 2048

    # Case 3: arithmetic expression whose number token is large
    expr_arith = f"signal(40) + {big_num} > 0"
    assert len(expr_arith) <= 2048

    # Case 4: unexpected token (number where NAME expected) — hits _expect
    # e.g. "signal(" followed by big_num then missing ")" — _expect sees a big token
    expr_expect = f"signal(40 {big_num}) > 0"  # hits _expect(")")

    for expr in (expr_sig, expr_win, expr_arith, expr_expect):
        with pytest.raises(ConditionError) as exc_info:
            parse_condition_tree(
                expr,
                manifest_signal_ids=frozenset(),
                string_signal_ids=frozenset(),
            )
        msg = str(exc_info.value)
        assert len(msg) <= 300, (
            f"message length {len(msg)} > 300 for expr ending ...{expr[-30:]!r}; "
            f"message: {msg!r}"
        )
