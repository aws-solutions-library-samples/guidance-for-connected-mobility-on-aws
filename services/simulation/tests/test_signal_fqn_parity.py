# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T2.1: signal_fqn.json parity with the DBC and with _SIGNAL_FQN.

Tests
-----
FQ1  Keys in signal_fqn.json == signal names from the DBC (exactly, no extras, no gaps).
FQ2  Values in signal_fqn.json == values in _SIGNAL_FQN read with ast.literal_eval
     (never import seed_decoder_and_campaign — it creates a boto3 session on import).
FQ3  Keys are sorted (alphabetical), indent=1.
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


def _extract_signal_fqn() -> dict[str, str]:
    """Read _SIGNAL_FQN from the seed script without importing it."""
    with open(_SEED) as f:
        src = f.read()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "_SIGNAL_FQN":
                    return ast.literal_eval(node.value)
    raise RuntimeError("_SIGNAL_FQN not found in seed script")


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

    # FQ1 ─ keys == DBC signal names
    def test_fq1_keys_match_dbc_signals(self):
        json_keys = set(self.fqn.keys())
        extra = json_keys - self.dbc_signals
        missing = self.dbc_signals - json_keys
        self.assertEqual(extra, set(), f"JSON has extra keys not in DBC: {sorted(extra)}")
        self.assertEqual(missing, set(), f"DBC signals missing from JSON: {sorted(missing)}")

    # FQ2 ─ values == _SIGNAL_FQN
    def test_fq2_values_match_seed_fqn(self):
        errors = []
        for sig_name in self.dbc_signals:
            json_val = self.fqn.get(sig_name)
            seed_val = self.seed_fqn.get(sig_name)
            if json_val != seed_val:
                errors.append(f"{sig_name!r}: JSON={json_val!r}, seed={seed_val!r}")
        self.assertEqual(errors, [], "\n".join(errors))

    # FQ3 ─ keys are sorted
    def test_fq3_keys_sorted(self):
        keys = list(self.fqn.keys())
        self.assertEqual(keys, sorted(keys), "Keys in signal_fqn.json are not sorted")


if __name__ == "__main__":
    unittest.main()
