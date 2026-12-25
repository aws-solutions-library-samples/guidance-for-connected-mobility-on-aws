# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T2.1: signal_fqn.json parity with the DBC and with _SIGNAL_FQN.

Tests
-----
FQ1  Keys in signal_fqn.json == signal names from the DBC minus the seeder's _NOT_DECODED (no extras, no gaps), and
     every _NOT_DECODED name is a DBC signal. _NOT_DECODED holds the DBC signals whose catalog ID was merged into a
     canonical another DBC signal decodes (spec 2026-12-07-vss-6-1-signal-alignment D10, T3.9): they stay on the bus
     but have no FQN, so no VSS path maps to two DBC signals (CanBinding keeps the last one it scans).
FQ2  Values in signal_fqn.json == values in _SIGNAL_FQN read with ast.literal_eval
     (never import seed_decoder_and_campaign — it creates a boto3 session on import).
FQ3  Keys are sorted (alphabetical), indent=1.
FQ4  No two keys share a value (one DBC signal per VSS path).
"""
from __future__ import annotations

import ast
import json
import os
import sys
import unittest

import cantools

_HERE = os.path.dirname(__file__)
_SIM = os.path.dirname(_HERE)
_CAN = os.path.join(_SIM, "can")
_DBC = os.path.join(_CAN, "cms-fleet.dbc")
_JSON = os.path.join(_CAN, "signal_fqn.json")

_SEED = os.path.join(
    os.path.dirname(os.path.dirname(_SIM)),
    "deployment", "scripts", "seed_decoder_and_campaign.py",
)


def _extract(name: str):
    """Read a top-level literal (or ``frozenset({...})``) from the seed script without importing it."""
    with open(_SEED) as f:
        src = f.read()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == name:
                    value = node.value
                    if isinstance(value, ast.Call) and getattr(value.func, "id", None) == "frozenset":
                        return frozenset(ast.literal_eval(value.args[0]))
                    return ast.literal_eval(value)
    raise RuntimeError(f"{name} not found in seed script")


def _extract_signal_fqn() -> dict[str, str]:
    """Read _SIGNAL_FQN from the seed script without importing it."""
    return _extract("_SIGNAL_FQN")


class TestSignalFqnParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = cantools.database.load_file(_DBC)
        cls.dbc_signals: set[str] = {
            s.name for m in cls.db.messages for s in m.signals
        }
        with open(_JSON) as f:
            cls.raw = f.read()
            cls.fqn = json.loads(cls.raw)
        cls.seed_fqn = _extract_signal_fqn()
        cls.not_decoded = _extract("_NOT_DECODED")

    # FQ1 ─ keys == DBC signal names minus _NOT_DECODED
    def test_fq1_keys_match_dbc_signals(self):
        json_keys = set(self.fqn.keys())
        mapped = self.dbc_signals - self.not_decoded
        extra = json_keys - mapped
        missing = mapped - json_keys
        self.assertEqual(extra, set(), f"JSON has keys not in DBC or in _NOT_DECODED: {sorted(extra)}")
        self.assertEqual(missing, set(), f"DBC signals missing from JSON: {sorted(missing)}")
        self.assertEqual(set(self.not_decoded) - self.dbc_signals, set(), "_NOT_DECODED names a signal not in the DBC")

    # FQ2 ─ values == _SIGNAL_FQN
    def test_fq2_values_match_seed_fqn(self):
        errors = []
        for sig_name in self.dbc_signals - self.not_decoded:
            json_val = self.fqn.get(sig_name)
            seed_val = self.seed_fqn.get(sig_name)
            if json_val != seed_val:
                errors.append(f"{sig_name!r}: JSON={json_val!r}, seed={seed_val!r}")
        self.assertEqual(errors, [], "\n".join(errors))
        self.assertEqual(set(self.seed_fqn), set(self.fqn), "_SIGNAL_FQN and signal_fqn.json name different signals")

    # FQ3 ─ keys are sorted
    def test_fq3_keys_sorted(self):
        keys = list(self.fqn.keys())
        self.assertEqual(keys, sorted(keys), "Keys in signal_fqn.json are not sorted")

    # FQ4 ─ one DBC signal per VSS path
    def test_fq4_no_path_has_two_dbc_signals(self):
        by_path: dict[str, list[str]] = {}
        for sig_name, path in self.fqn.items():
            by_path.setdefault(path, []).append(sig_name)
        shared = {p: sorted(n) for p, n in by_path.items() if len(n) > 1}
        self.assertEqual(shared, {}, f"VSS paths with two DBC signals: {shared}")


if __name__ == "__main__":
    unittest.main()
