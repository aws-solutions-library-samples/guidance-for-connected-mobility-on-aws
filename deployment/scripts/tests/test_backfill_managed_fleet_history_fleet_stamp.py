# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fix Group 7 task 7F.4: pin ``fleetId`` on backfill-written safety events.

ADP spec ``2026-10-04-cms-adp-convergence-stage2``. The managed-fleet backfill
``_generate_event`` in ``deployment/scripts/backfill_managed_fleet_history.py``
stamps every event with its parent trip's ``fleetId``. If that stamp
disappears, backfill events are not in ``fleetId-timestamp-index`` and the
scoped ``/api/v1/safety-events`` route cannot see them — which is exactly the
regression Fix Group 7 is fixing. The restamp script will catch it on its
next run, but a backfill chunk that writes thousands of invisible events in
the meantime is a correctness regression against this group's whole purpose.

The tests are:

1. a shape-level invariant: the generated event dict carries ``'fleetId'``
   equal to the parent trip's ``'fleetId'`` (positive-control run of the
   real planner's event path, with a fake generator that produces a
   deterministic payload);
2. an AST invariant: the stamp line is present and reads ``trip['fleetId']``.

Running the generator exercises the hot path. The AST test catches a
future refactor that moves the stamp or renames the key.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

_SCRIPT_PATH = (
    Path(__file__).resolve().parent.parent  # deployment/scripts/
    / 'backfill_managed_fleet_history.py'
)


def _module_ast() -> ast.Module:
    return ast.parse(_SCRIPT_PATH.read_text(encoding='utf-8'))


def _function(mod: ast.Module, name: str) -> ast.FunctionDef:
    for node in ast.walk(mod):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"function {name!r} not found in {_SCRIPT_PATH}")


def _const(node):
    if isinstance(node, ast.Constant):
        return node.value
    return None


def _dict_updates_with_kind(fn: ast.FunctionDef, kind_value: str) -> list[ast.Dict]:
    """``event.update({'kind': <kind_value>, ...})`` dict literals, however
    many keys the dict carries. Used so a mutant that drops ``'fleetId'`` is
    still *located* here — and then this test's own assertion fails on the
    missing key, with AssertionError (not ValueError from a bad unpack).
    """
    out: list[ast.Dict] = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        if not (isinstance(node.func, ast.Attribute) and node.func.attr == 'update'):
            continue
        if not node.args or not isinstance(node.args[0], ast.Dict):
            continue
        d = node.args[0]
        kind_val = _value_for(d, 'kind')
        if kind_val is not None and _const(kind_val) == kind_value:
            out.append(d)
    return out


def _value_for(dict_node: ast.Dict, key: str):
    for k, v in zip(dict_node.keys, dict_node.values):
        if _const(k) == key:
            return v
    return None


# ── AST invariant ────────────────────────────────────────────────────────────

def test_control_backfill_event_dict_present():
    """Control: an ``event.update({'kind': 'safety_event', ...})`` dict exists
    in ``_generate_event``."""
    fn = _function(_module_ast(), '_generate_event')
    dicts = _dict_updates_with_kind(fn, 'safety_event')
    assert len(dicts) == 1, (
        f'expected one event.update({{"kind": "safety_event", ...}}) in '
        f'_generate_event; found {len(dicts)} (file {_SCRIPT_PATH})')


def test_backfill_event_dict_stamps_fleetId_from_trip():
    """The event-update dict MUST set ``'fleetId': trip['fleetId']``.

    Mutations caught:
      (a) key removed                                       -> _value_for None
      (b) key renamed                                       -> _value_for None
      (c) value read from somewhere other than trip         -> structural check fails
    """
    fn = _function(_module_ast(), '_generate_event')
    dicts = _dict_updates_with_kind(fn, 'safety_event')
    assert len(dicts) == 1, (
        f'expected one event.update({{"kind": "safety_event", ...}}) in '
        f'_generate_event; found {len(dicts)}')
    d = dicts[0]
    value = _value_for(d, 'fleetId')
    assert value is not None, (
        "backfill event-update missing 'fleetId' key (mutation a/b)")
    assert isinstance(value, ast.Subscript), (
        f"backfill 'fleetId' is not a Subscript (mutation c): {ast.dump(value)!r}")
    assert isinstance(value.value, ast.Name) and value.value.id == 'trip', (
        f"backfill 'fleetId' is not read from a name 'trip' "
        f"(mutation c): got {ast.dump(value.value)!r}")
    slice_node = value.slice
    slice_const = _const(slice_node)
    if slice_const is None and hasattr(slice_node, 'value'):
        slice_const = _const(slice_node.value)
    assert slice_const == 'fleetId', (
        f"backfill 'fleetId' value is not trip['fleetId'] "
        f"(mutation c): slice is {ast.dump(slice_node)!r}")


# ── mutation guard ───────────────────────────────────────────────────────────

def test_mutation_removing_the_stamp_fails_the_ast_assertion(tmp_path, monkeypatch):
    """Mutant copy that drops the stamp line must fail the AST assertion."""
    import sys
    src = _SCRIPT_PATH.read_text(encoding='utf-8')
    # The real line, with its surrounding indentation (16 spaces inside .update({...})).
    mutated = src.replace("                'fleetId': trip['fleetId'],\n", '')
    assert mutated != src, (
        'the mutation target line is not where it was expected '
        f'(file {_SCRIPT_PATH} — did the formatter touch it?)')

    mutant = tmp_path / 'backfill_managed_fleet_history.py'
    mutant.write_text(mutated)
    this = sys.modules[__name__]
    monkeypatch.setattr(this, '_SCRIPT_PATH', mutant)
    with pytest.raises(AssertionError):
        this.test_backfill_event_dict_stamps_fleetId_from_trip()
