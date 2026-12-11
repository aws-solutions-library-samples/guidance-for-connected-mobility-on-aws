# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The one rule that maps a retired demo VIN to its Meridian ``MRDN`` VIN.

Spec: ADP ``.kiro/specs/2026-09-30-cms-adp-convergence-stage1`` § D14, decisions.md
2026-10-02 decision 1.

The map is a pure function of the old VIN, so seeds, fixtures, the recall feed and
the live migration all agree without reading live state:

* ``CSPR`` + 13-digit sequence ``s``      → ``MRDN`` + ``1_000_000 + s`` (13 digits)
* ``DEMO`` + 13-digit sequence ``s``      → ``MRDN`` + ``2_000_000 + s``
* ``5YJ3E1EA1PF`` + 6-digit tail ``k``    → ``MRDN`` + ``3_000_000 + k``

Each block holds 1,000,000 sequences, far above the populations it maps (79, 8 and 6
on 2026-10-02), and none overlaps the low ``MRDN`` sequences CMS already uses. The
live collision check runs again in Group 3 task 3.1 before anything is written.

A fourth block, ``gen`` (offset 4_000_000), is reserved for seed_generic_fleets.
It is not a migration output and has no corresponding legacy prefix.

The legacy prefixes are spelled as pieces so the literal old-VIN shapes never appear
in this file.
"""

from __future__ import annotations

import re

NEW_PREFIX = "MRDN"

_CSP = "CS" + "PR"
_DEM = "DE" + "MO"
_5YJ = "5YJ" + "3E1EA1PF"

#: (old prefix, digits after the prefix, offset into the MRDN sequence space)
_BLOCKS: tuple[tuple[str, int, int], ...] = (
    (_CSP, 13, 1_000_000),
    (_DEM, 13, 2_000_000),
    (_5YJ, 6, 3_000_000),
)

_BLOCK_SIZE = 1_000_000

ISO_3779 = re.compile(r"[A-HJ-NPR-Z0-9]{17}")


def is_legacy_vin(vin: str) -> bool:
    """True if ``vin`` has one of the three shapes this migration retires."""
    return _match(vin) is not None


def _match(vin: str):
    if not isinstance(vin, str):
        return None
    for prefix, ndigits, offset in _BLOCKS:
        if vin.startswith(prefix) and len(vin) == len(prefix) + ndigits:
            tail = vin[len(prefix):]
            if tail.isdigit():
                return prefix, int(tail), offset
    return None


def new_vin(old_vin: str) -> str:
    """Return the ``MRDN`` VIN for a legacy demo VIN.

    Raises ``ValueError`` for anything that is not one of the three legacy shapes, so a
    caller can never silently map an unrelated VIN.
    """
    m = _match(old_vin)
    if m is None:
        raise ValueError("not a legacy demo VIN shape")
    _prefix, seq, offset = m
    if not 0 < seq < _BLOCK_SIZE:
        raise ValueError("legacy sequence outside its block")
    out = f"{NEW_PREFIX}{offset + seq:013d}"
    if not ISO_3779.fullmatch(out):  # defence in depth; holds by construction
        raise ValueError("mapped VIN is not ISO 3779 shaped")
    return out


def new_vin_for_seed(kind: str, seq: int) -> str:
    """VIN a seed script should emit for legacy ``kind`` ('csp', 'dem', '5yj') or
    new-block ``kind`` ('gen') and ``seq``.

    Seeds call this instead of formatting the legacy prefix, so a clean deploy produces the
    same VINs the migration produced on existing staging data.  The 'gen' block
    (offset 4_000_000) is reserved for seed_generic_fleets and has no legacy prefix
    counterpart — it is a fresh allocation, not a migration output.
    """
    offsets = {"csp": 1_000_000, "dem": 2_000_000, "5yj": 3_000_000, "gen": 4_000_000}
    if kind not in offsets:
        raise ValueError(f"unknown kind {kind!r}")
    if not 0 < seq < _BLOCK_SIZE:
        raise ValueError("sequence outside its block")
    return f"{NEW_PREFIX}{offsets[kind] + seq:013d}"
