# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fix Group 7 task 7F.4: pin ``fleetId`` on injector-written safety events.

ADP spec ``2026-10-04-cms-adp-convergence-stage2``. The scoped
``/api/v1/safety-events`` reads ``fleetId-timestamp-index``, which holds only
stamped events (a GSI key cannot be empty). ``generate_enhanced_safety_events``
stamps every event with its parent trip's ``fleetId`` at line ~1082 of
``services/simulation/enhanced_historical_data_injector.py``. If that stamp
disappears, operator-scoped reads lose simulator-generated events for the
whole window the restamp has not touched.

The tests are AST-based (no injector run): they read the source and assert
that the safety-event literal in ``generate_enhanced_safety_events`` holds a
``'fleetId'`` key whose value is a subscript of a name named ``trip`` with
constant ``'fleetId'``. A mutant that removes the line, renames the key, or
reads from a non-trip source makes its own test fail.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

_INJECTOR_PATH = (
    Path(__file__).resolve().parent.parent
    / 'enhanced_historical_data_injector.py'
)


def _module_ast() -> ast.Module:
    """Parse the injector source once per test invocation."""
    return ast.parse(_INJECTOR_PATH.read_text(encoding='utf-8'))


def _function(mod: ast.Module, name: str) -> ast.FunctionDef:
    for node in ast.walk(mod):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"function {name!r} not found in {_INJECTOR_PATH}")


def _safety_event_dict_literals(fn: ast.FunctionDef) -> list[ast.Dict]:
    """Dict literals that look like a safety event: ``eventId`` key present."""
    out = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Dict):
            continue
        keys = {_const(k) for k in node.keys if _const(k) is not None}
        if 'eventId' in keys and 'vehicleId' in keys:
            out.append(node)
    return out


def _const(node):
    if isinstance(node, ast.Constant):
        return node.value
    return None


def _value_for(dict_node: ast.Dict, key: str):
    """The value AST node for ``key``, or None."""
    for k, v in zip(dict_node.keys, dict_node.values):
        if _const(k) == key:
            return v
    return None


# ── control ──────────────────────────────────────────────────────────────────

def test_control_find_safety_event_literal():
    """Control: a safety-event dict literal with the expected keys exists in
    ``generate_enhanced_safety_events``. The following tests all rely on this.
    """
    fn = _function(_module_ast(), 'generate_enhanced_safety_events')
    dicts = _safety_event_dict_literals(fn)
    assert len(dicts) >= 1, (
        f'no safety-event dict literal found in generate_enhanced_safety_events '
        f'(file {_INJECTOR_PATH})')


# ── property under test ──────────────────────────────────────────────────────

def test_safety_event_literal_stamps_fleetId_from_trip():
    """The safety-event dict literal MUST set ``'fleetId': trip['fleetId']``.

    Mutations caught here:
      (a) ``'fleetId'`` key removed entirely          -> _value_for returns None
      (b) key renamed (``'fleet'`` etc.)              -> _value_for returns None
      (c) value read from somewhere else (``'ANY'``,
          ``vehicle['fleetId']``, ``trip['vin']``)   -> structural assertions fail
    """
    fn = _function(_module_ast(), 'generate_enhanced_safety_events')
    dicts = _safety_event_dict_literals(fn)
    assert dicts, 'no safety-event dict literal (control fails?)'
    for d in dicts:
        value = _value_for(d, 'fleetId')
        assert value is not None, (
            "safety event dict literal missing 'fleetId' key (mutation a or b)")
        # trip['fleetId']  →  Subscript(value=Name('trip'), slice=Constant('fleetId'))
        assert isinstance(value, ast.Subscript), (
            f"'fleetId' is not a Subscript (mutation c): got {ast.dump(value)!r}")
        assert isinstance(value.value, ast.Name) and value.value.id == 'trip', (
            f"'fleetId' is not read from a name 'trip' "
            f"(mutation c): got {ast.dump(value.value)!r}")
        # Py3.9+ uses the slice directly as the Constant node (no ast.Index wrapper).
        slice_node = value.slice
        slice_const = _const(slice_node)
        if slice_const is None and hasattr(slice_node, 'value'):
            # Legacy Py3.8 shape — keep tolerant.
            slice_const = _const(slice_node.value)
        assert slice_const == 'fleetId', (
            f"'fleetId' value is not trip['fleetId'] "
            f"(mutation c): slice is {ast.dump(slice_node)!r}")


# ── mutation guard: a bad injector copy fails this test ──────────────────────

def test_mutation_removing_the_stamp_fails_this_file(tmp_path, monkeypatch):
    """Run the AST assertions against a *mutant* copy of the injector that
    drops ``'fleetId': trip['fleetId']``. The mutant must fail
    ``test_safety_event_literal_stamps_fleetId_from_trip``.

    If this guard itself stops failing (e.g. the AST walker's heuristic
    stopped matching the real dict), that is a signal to reconfirm the test
    is not vacuous.
    """
    import sys
    src = _INJECTOR_PATH.read_text(encoding='utf-8')
    # Remove the exact line.
    mutated = src.replace(
        "                        'fleetId': trip['fleetId'],\n", '')
    assert mutated != src, (
        'the mutation target line is not where it was expected '
        f"(file {_INJECTOR_PATH} — did the formatter touch it?)")

    mutant = tmp_path / 'enhanced_historical_data_injector.py'
    mutant.write_text(mutated)
    this = sys.modules[__name__]
    monkeypatch.setattr(this, '_INJECTOR_PATH', mutant)

    with pytest.raises(AssertionError):
        this.test_safety_event_literal_stamps_fleetId_from_trip()
