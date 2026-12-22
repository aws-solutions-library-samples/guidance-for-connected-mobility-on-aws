# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Task 7.4: verify generate_location_snapshots and its write are gone.

Spec: 2026-10-06-fi-rebalancing-stage-e § 7.4 (location-snapshot table retired).

Two AST checks:
  N1 — ``generate_location_snapshots`` no longer exists as a method.
       Mutant: re-add the method → test fails at 'method not absent'.
  N2 — ``batch_write_items`` is never called with ``self.table_names['location_snapshots']``
       as first argument anywhere in the module.
       Mutant: re-add the batch write → test fails at 'write call found'.
"""
from __future__ import annotations

import ast
from pathlib import Path

_INJECTOR_PATH = (
    Path(__file__).resolve().parent.parent
    / 'enhanced_historical_data_injector.py'
)


def _module_ast() -> ast.Module:
    return ast.parse(_INJECTOR_PATH.read_text(encoding='utf-8'))


def test_generate_location_snapshots_is_absent():
    """N1: the method was removed; no FunctionDef named 'generate_location_snapshots'."""
    mod = _module_ast()
    found = [
        node
        for node in ast.walk(mod)
        if isinstance(node, ast.FunctionDef) and node.name == 'generate_location_snapshots'
    ]
    assert not found, (
        f"generate_location_snapshots still defined at "
        f"line {found[0].lineno} — should have been removed in task 7.4"
    )


def _is_location_snapshots_subscript(node: ast.expr) -> bool:
    """Return True for ``self.table_names['location_snapshots']``."""
    if not isinstance(node, ast.Subscript):
        return False
    # value must be Attribute: self.table_names
    val = node.value
    if not (isinstance(val, ast.Attribute) and val.attr == 'table_names'):
        return False
    # slice must be Constant 'location_snapshots'
    slc = node.slice
    if isinstance(slc, ast.Constant) and slc.value == 'location_snapshots':
        return True
    # Python 3.8 wraps in Index node
    if isinstance(slc, ast.Index):  # type: ignore[attr-defined]
        inner = slc.value  # type: ignore[attr-defined]
        return isinstance(inner, ast.Constant) and inner.value == 'location_snapshots'
    return False


def test_no_batch_write_to_location_snapshots():
    """N2: no batch_write_items call writes to table_names['location_snapshots']."""
    mod = _module_ast()
    bad_calls = []
    for node in ast.walk(mod):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        # Match self.batch_write_items(...)
        if not (isinstance(func, ast.Attribute) and func.attr == 'batch_write_items'):
            continue
        if not node.args:
            continue
        first_arg = node.args[0]
        if _is_location_snapshots_subscript(first_arg):
            bad_calls.append(node.lineno)
    assert not bad_calls, (
        f"batch_write_items called with location_snapshots table at "
        f"line(s) {bad_calls} — snapshot write should have been removed in task 7.4"
    )
