"""Cross-language round-trip: the UI's emitted expressions re-parse to the vector's tree (spec D5, T7.1c).

``modules/flink/src/test/resources/condition_tree_emissions.json`` is written by the UI test
``conditionTree.roundtrip.test.ts`` (``UPDATE_GOLDEN=1``) and pinned there against the TypeScript emitter. Here every
emission is parsed with the real grammar, which must rebuild exactly the tree the vector carries. So a TypeScript
emitter change that the grammar reads differently fails on one side or the other.

Mutants caught (by the TS side regenerating the golden, then this test): window name emitted upper case
(``CONDITION_SYNTAX``: unknown function); window read as a bare signal (tree loses the window node).
"""
from __future__ import annotations

import json
import os
import sys

import pytest

LAMBDA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lambda"))
if LAMBDA_DIR not in sys.path:
    sys.path.insert(0, LAMBDA_DIR)

from condition_grammar import parse_condition_tree  # noqa: E402

_RES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "modules", "flink", "src",
                                    "test", "resources"))
_VECTORS = json.load(open(os.path.join(_RES, "campaign_validation_vectors.json"), encoding="utf-8"))
_GOLDEN = json.load(open(os.path.join(_RES, "condition_tree_emissions.json"), encoding="utf-8"))
_TREES = {c["expr"]: c["tree"] for c in _VECTORS["conditions"] if c.get("tree")}
_MANIFEST = frozenset(_VECTORS["manifestSignalIds"])
_STRING = frozenset(_VECTORS.get("stringSignalIds", []))


def test_golden_covers_every_tree_vector():
    assert sorted(e["src"] for e in _GOLDEN) == sorted(_TREES)


_CASES = [(e["src"], key, e[key]) for e in _GOLDEN for key in ("expr", "builderExpr") if e[key] is not None]


@pytest.mark.parametrize("src,key,emitted", _CASES, ids=[f"{k}:{s[:60]}" for s, k, _ in _CASES])
def test_emission_reparses_to_vector_tree(src, key, emitted):
    tree, _depth, _sigs, _windows = parse_condition_tree(
        emitted, manifest_signal_ids=_MANIFEST, string_signal_ids=_STRING)
    assert tree == _TREES[src], f"{key} {emitted!r} parsed to a different tree than {src!r}"
