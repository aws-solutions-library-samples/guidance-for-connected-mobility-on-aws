# SPDX-License-Identifier: Apache-2.0
"""merkle.py against the shared vectors written once for the OTA API and the extension (D28, T3.2)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from services.ota import merkle

# Vendored copy of the SDV repo's edge/ota-extension/test/fixtures/merkle_vectors.json, pinned so the vectors always
# run in CMS CI (no sibling checkout). When the SDV file changes, re-copy it and update MERKLE_VECTORS_SHA256.
MERKLE_VECTORS_SHA256 = "6cedca9846a8294df25a27f58e1f7f568432c6f6c44a4a73b9c6e5d450f0e3d8"
_VENDORED = Path(__file__).resolve().parent / "fixtures" / "merkle_vectors.json"

_WORKTREE = Path(__file__).resolve().parents[3]
_SDV = Path(os.environ.get("SDV_REPO_PATH") or _WORKTREE.parent / "guidance-for-software-defined-vehicles-on-aws")
_SIBLING = _SDV / "edge" / "ota-extension" / "test" / "fixtures" / "merkle_vectors.json"

_V = json.loads(_VENDORED.read_text())


def test_vendored_vectors_match_the_pinned_sha256():
    assert hashlib.sha256(_VENDORED.read_bytes()).hexdigest() == MERKLE_VECTORS_SHA256


def test_vendored_vectors_are_non_empty():
    assert _V["sets"] and _V["negative"] and _V["boundary"]


@pytest.mark.skipif(not _SIBLING.is_file(), reason=f"SDV sibling checkout not found at {_SIBLING}")
def test_sibling_vectors_match_the_vendored_copy():
    assert hashlib.sha256(_SIBLING.read_bytes()).hexdigest() == MERKLE_VECTORS_SHA256, (
        "SDV merkle_vectors.json changed: re-copy it into services/ota/tests/fixtures/ and update MERKLE_VECTORS_SHA256")


@pytest.mark.parametrize("vset", _V["sets"], ids=lambda s: f"{len(s['vins'])}vins")
def test_root_matches_vector(vset):
    assert merkle.merkle_root(vset["vins"]) == vset["root"]


@pytest.mark.parametrize("vset", _V["sets"], ids=lambda s: f"{len(s['vins'])}vins")
def test_root_independent_of_input_order(vset):
    assert merkle.merkle_root(list(reversed(vset["vins"]))) == vset["root"]


@pytest.mark.parametrize("vset", _V["sets"], ids=lambda s: f"{len(s['vins'])}vins")
def test_proofs_match_vector_and_verify(vset):
    for p in vset["proofs"]:
        assert merkle.merkle_proof(vset["vins"], p["vin"]) == p["steps"]
        assert merkle.verify_proof(p["vin"], p["steps"], vset["root"]) is True


@pytest.mark.parametrize("neg", _V["negative"], ids=lambda n: n["case"])
def test_negative_vectors_refused(neg):
    assert merkle.verify_proof(neg["vin"], neg["steps"], neg["root"]) is False


def _fold(vin: str, steps: list[dict]) -> str:
    """Reference fold with no length limit, to prove the length vectors are valid apart from their length."""
    h = hashlib.sha256(b"\x00" + vin.encode("ascii")).digest()
    for st in steps:
        sib = bytes.fromhex(st["sibling"])
        h = hashlib.sha256(b"\x01" + (sib + h if st["side"] == "L" else h + sib)).digest()
    return h.hex()


def _case(cases: list[dict], name: str) -> dict:
    found = [c for c in cases if c["case"] == name]
    assert len(found) == 1, f"vector {name!r} missing from {_VENDORED}"
    return found[0]


def test_too_many_steps_vector_is_refused_only_for_its_length():
    neg = _case(_V["negative"], "too_many_steps")
    assert len(neg["steps"]) == merkle.MAX_PROOF_STEPS + 1
    assert _fold(neg["vin"], neg["steps"]) == neg["root"], "vector must fold to its root (non-vacuous)"
    assert merkle.verify_proof(neg["vin"], neg["steps"], neg["root"]) is False


def test_max_steps_32_boundary_verifies():
    b = _case(_V["boundary"], "max_steps_32")
    assert len(b["steps"]) == merkle.MAX_PROOF_STEPS
    assert _fold(b["vin"], b["steps"]) == b["root"]
    assert merkle.verify_proof(b["vin"], b["steps"], b["root"]) is True


def test_leaf_and_node_domain_separation():
    assert merkle.leaf_hash("MER00000000000101") == hashlib.sha256(b"\x00MER00000000000101").digest()
    left, right = b"\x01" * 32, b"\x02" * 32
    assert merkle.node_hash(left, right) == hashlib.sha256(b"\x01" + left + right).digest()


def test_proof_for_vin_outside_set_raises():
    with pytest.raises(KeyError):
        merkle.merkle_proof(["MER00000000000101", "MER00000000000102"], "MER00000000000999")
