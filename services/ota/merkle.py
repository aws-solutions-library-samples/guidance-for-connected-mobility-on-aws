# SPDX-License-Identifier: Apache-2.0
"""Wave VIN Merkle tree (spec D27 W1, encoding fixed in D28).

    leaf = SHA-256(0x00 || VIN ASCII)
    node = SHA-256(0x01 || left || right)
    leaves sorted by VIN; an odd node is promoted, not duplicated.
    A proof step is ``{"sibling": <hex>, "side": "L" | "R"}``, side = position of the sibling.
    Proofs longer than MAX_PROOF_STEPS are refused.

Shared vectors: SDV repo ``edge/ota-extension/test/fixtures/merkle_vectors.json`` (T3.2).
"""
from __future__ import annotations

import hashlib
import hmac
from typing import Iterable

MAX_PROOF_STEPS = 32


class InvalidVin(ValueError):
    """A VIN that is not a non-empty string of printable ASCII (0x21-0x7E) forming a single MQTT topic level
    (no ``/``, ``+`` or ``#``), as the Java twin and the per-VIN topics require."""


# Characters that cannot appear in a single MQTT topic level (review G5 cycle 2 flink-sync W2): one VIN rule for the
# signer's root and the Flink assignment reader.
TOPIC_RESERVED = frozenset("/+#")


def check_vin(vin) -> str:
    """Return *vin* if it is a non-empty str of bytes 0x21-0x7E without ``/``, ``+`` or ``#``, else raise
    InvalidVin."""
    if (not isinstance(vin, str) or not vin or any(not 0x21 <= ord(c) <= 0x7E for c in vin)
            or any(c in TOPIC_RESERVED for c in vin)):
        raise InvalidVin(f"VIN {vin!r} must be non-empty printable ASCII (0x21-0x7E) without '/', '+' or '#'")
    return vin


def leaf_hash(vin: str) -> bytes:
    """Return SHA-256(0x00 || vin.encode('ascii')); raises InvalidVin outside 0x21-0x7E."""
    return hashlib.sha256(b"\x00" + check_vin(vin).encode("ascii")).digest()


def node_hash(left: bytes, right: bytes) -> bytes:
    """Return SHA-256(0x01 || left || right)."""
    return hashlib.sha256(b"\x01" + left + right).digest()


def merkle_root(vins: Iterable[str]) -> str:
    """Return the hex root over the sorted, de-duplicated VIN set. Raises ValueError on an empty set."""
    level = [leaf_hash(v) for v in _sorted_set(vins)]
    while len(level) > 1:
        level = _next_level(level)
    return level[0].hex()


def merkle_proof(vins: Iterable[str], vin: str) -> list[dict]:
    """Return the proof steps for *vin* in the set. Raises KeyError if *vin* is not in the set."""
    ordered = _sorted_set(vins)
    if vin not in ordered:
        raise KeyError(vin)
    idx = ordered.index(vin)
    level = [leaf_hash(v) for v in ordered]
    steps: list[dict] = []
    while len(level) > 1:
        sib = idx ^ 1
        if sib < len(level):  # an odd last node is promoted with no step
            steps.append({"sibling": level[sib].hex(), "side": "L" if sib < idx else "R"})
        level = _next_level(level)
        idx //= 2
    return steps


def verify_proof(vin: str, steps: list[dict], root_hex: str) -> bool:
    """Return True iff *steps* lead from leaf(vin) to *root_hex*; False for >MAX_PROOF_STEPS steps."""
    if not isinstance(steps, list) or len(steps) > MAX_PROOF_STEPS:
        return False
    try:
        h = leaf_hash(vin)
        for st in steps:
            sib = bytes.fromhex(st["sibling"])
            if len(sib) != 32:
                return False
            if st["side"] == "L":
                h = node_hash(sib, h)
            elif st["side"] == "R":
                h = node_hash(h, sib)
            else:
                return False
        return hmac.compare_digest(h, bytes.fromhex(root_hex))
    except (KeyError, TypeError, ValueError, UnicodeEncodeError):
        return False


def _sorted_set(vins: Iterable[str]) -> list[str]:
    ordered = sorted(set(vins))
    if not ordered:
        raise ValueError("empty VIN set")
    return ordered


def _next_level(level: list[bytes]) -> list[bytes]:
    out = [node_hash(level[i], level[i + 1]) for i in range(0, len(level) - 1, 2)]
    if len(level) % 2:
        out.append(level[-1])
    return out
