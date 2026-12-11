#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Parity test M25: the TypeScript realisticBusRules.ts constants and CODES
match the Python services/_shared/sim_realistic_bus.py module exactly.

Spec: .kiro/specs/2026-12-07-fwe-realistic-bus-switch/ § D10, C M25.
Precedent: scripts/tests/test_check_trip_simulator_modal_sync.py

Run from repo root::

    python3 -m pytest scripts/tests/test_realistic_bus_rules_sync.py -v
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Load the Python shared module
# ---------------------------------------------------------------------------
_SHARED_PATH = Path(__file__).resolve().parent.parent.parent / "services" / "_shared" / "sim_realistic_bus.py"
_py_spec = importlib.util.spec_from_file_location("sim_realistic_bus", _SHARED_PATH)
assert _py_spec and _py_spec.loader, f"Cannot load {_SHARED_PATH}"
py_mod = importlib.util.module_from_spec(_py_spec)
sys.modules.setdefault("sim_realistic_bus", py_mod)
_py_spec.loader.exec_module(py_mod)  # type: ignore[union-attr]

# ---------------------------------------------------------------------------
# Parse the TypeScript file
# ---------------------------------------------------------------------------
_TS_PATH = (
    Path(__file__).resolve().parent.parent.parent
    / "modules/cms_ui/source/frontend/src/components/simulation/realisticBusRules.ts"
)

def _load_ts() -> str:
    return _TS_PATH.read_text(encoding="utf-8")

def _extract_const(text: str, name: str) -> int:
    """Extract a numeric constant: `export const NAME = <int>;`"""
    m = re.search(rf"export\s+const\s+{re.escape(name)}\s*=\s*(\d+)\s*;", text)
    assert m, f"Constant {name!r} not found in {_TS_PATH.name}"
    return int(m.group(1))

def _extract_codes(text: str) -> list[str]:
    """Extract the CODES array — the quoted strings in order."""
    # Find the CODES array block: export const CODES = [ ... ] as const;
    m = re.search(r"export\s+const\s+CODES\s*=\s*\[(.*?)\]\s*as\s+const", text, re.DOTALL)
    assert m, f"CODES array not found in {_TS_PATH.name}"
    block = m.group(1)
    # Extract all quoted strings
    return re.findall(r'"([^"]+)"', block)

# ---------------------------------------------------------------------------
# Numeric constants we compare
# ---------------------------------------------------------------------------
_NUMERIC_CONSTANTS = [
    "SCHEMA_VERSION",
    "DEFAULT_MAX_CONCURRENT_CARS",
    "HARD_MAX_CONCURRENT_CARS",
    "MAX_EXPIRY_DAYS",
    "MAX_SETTINGS_BYTES",
    "NOTE_MAX_CHARS",
    "MAX_WINDOWS",
    "MAX_CARS",
]


class TestNumericConstantsMatch:
    """Each numeric constant in realisticBusRules.ts equals the Python module's."""

    @pytest.mark.parametrize("name", _NUMERIC_CONSTANTS)
    def test_constant_matches(self, name: str) -> None:
        ts_text = _load_ts()
        ts_value = _extract_const(ts_text, name)
        py_value = getattr(py_mod, name)
        assert ts_value == py_value, (
            f"{name}: TypeScript={ts_value}, Python={py_value}. "
            "Update one side to keep them in sync."
        )


class TestCodesMatch:
    """CODES in realisticBusRules.ts equals Python's CODES tuple, same strings, same order."""

    def test_codes_list_matches_python(self) -> None:
        ts_text = _load_ts()
        ts_codes = _extract_codes(ts_text)
        py_codes = list(py_mod.CODES)
        assert ts_codes == py_codes, (
            f"TypeScript CODES:\n  {ts_codes}\n"
            f"Python CODES:\n  {py_codes}\n"
            "Update one side to keep them in sync."
        )

    def test_codes_length_matches(self) -> None:
        ts_text = _load_ts()
        ts_codes = _extract_codes(ts_text)
        py_codes = list(py_mod.CODES)
        assert len(ts_codes) == len(py_codes), (
            f"Code count mismatch: TypeScript={len(ts_codes)}, Python={len(py_codes)}"
        )

    def test_codes_order_matches(self) -> None:
        """Order must match exactly — a reorder breaks the parity guarantee."""
        ts_text = _load_ts()
        ts_codes = _extract_codes(ts_text)
        py_codes = list(py_mod.CODES)
        for i, (ts, py) in enumerate(zip(ts_codes, py_codes)):
            assert ts == py, f"Code at index {i}: TypeScript={ts!r}, Python={py!r}"


# ---------------------------------------------------------------------------
# Mutation probe: changing any value on either side makes the test fail.
# This is verified externally via scratch copies (see rules.md / tasks.md).
# The test structure itself ensures it: a mutant altering a TS constant or
# reordering / replacing a code will hit one of the parametrised assertions
# above and produce a clear diff-style failure message.
# ---------------------------------------------------------------------------
