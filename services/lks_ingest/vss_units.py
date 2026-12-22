# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""VSS 6.1 unit conversion at LKS ingest (spec 2026-12-07-vss-6-1-signal-alignment D11, T3.10).

LKS resolves names per upload block's manifest snapshot and stores no manifest ID per item, so a sample decoded by
an old snapshot (pre-switch units) is converted here, before it is stored or republished. A snapshot is new when its
decoder ``MANIFEST`` item carries ``vssUnits = "6.1"`` (``NEW_SNAPSHOT_MARKER``); the handler decides old or new.

The table is loaded once from ``vss/conversions-6.1.json`` next to this file, a byte-equal copy of
``deployment/config/vss/conversions-6.1.json`` (``tests/test_vss_units.py``), shipped by ``lks_stack.py``'s asset
bundler (it copies all of ``vss/``). Per signal ID: ``x -> factor * x + offset``, ``from_unit`` -> ``to_unit``.

Load policy differs from ``retired_ids`` on purpose: a bad or missing file, or one bad entry, raises at import
(the Lambda fails init, events retry and land in the DLQ, from where they can be redriven). An identity fallback
here would store old-unit values as if they were 6.1 values, with nothing downstream able to tell; a retired-ID
fallback only keeps a wire ID.

Signal IDs are the canonical ones (``ingest_core.plan_message`` re-IDs first when ``RETIRED_ID_REMAP`` is on, D10),
so a retired wire ID is converted with its canonical's entry.
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from typing import Mapping

__all__ = ["Conversion", "CONVERSIONS", "RESOURCE", "NEW_SNAPSHOT_MARKER", "NUMERIC_FIELDS", "load", "convert",
           "to_unit"]

RESOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vss", "conversions-6.1.json")

#: decoder MANIFEST item ``vssUnits`` value of a snapshot whose decoders already emit 6.1 units
NEW_SNAPSHOT_MARKER = "6.1"

#: CapturedSignal oneof fields that hold a number (``boolean_value`` and ``string_value`` are never converted)
NUMERIC_FIELDS = frozenset({
    "double_value", "float_value",
    "int8_value", "uint8_value", "int16_value", "uint16_value",
    "int32_value", "uint32_value", "int64_value", "uint64_value",
})


@dataclass(frozen=True)
class Conversion:
    from_unit: str
    to_unit: str
    factor: float
    offset: float


def _finite_number(entry: dict, key: str, sid: str) -> float:
    v = entry.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ValueError(f"conversions entry {sid}: {key} is not a finite number")
    return float(v)


def _unit(entry: dict, key: str, sid: str) -> str:
    v = entry.get(key)
    if not isinstance(v, str) or not v.strip():
        raise ValueError(f"conversions entry {sid}: {key} is not a non-empty string")
    return v


def load(path: str) -> dict[int, Conversion]:
    """Parse ``{"<signal id>": {"from_unit", "to_unit", "factor", "offset", ...}}``.

    Raises ``ValueError`` (or ``OSError`` / ``json.JSONDecodeError``) on a missing or empty file or any bad entry:
    a non-integer ID, a missing or non-string unit, a non-finite or missing factor/offset, or a zero factor."""
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict) or not raw:
        raise ValueError("conversions file is not a non-empty object")
    out: dict[int, Conversion] = {}
    for sid, entry in raw.items():
        if not isinstance(sid, str) or not sid.isdigit():
            raise ValueError(f"conversions entry {sid!r}: ID is not a decimal integer")
        if not isinstance(entry, dict):
            raise ValueError(f"conversions entry {sid}: not an object")
        factor = _finite_number(entry, "factor", sid)
        if factor == 0.0:
            raise ValueError(f"conversions entry {sid}: factor is zero")
        out[int(sid)] = Conversion(
            from_unit=_unit(entry, "from_unit", sid),
            to_unit=_unit(entry, "to_unit", sid),
            factor=factor,
            offset=_finite_number(entry, "offset", sid),
        )
    return out


CONVERSIONS: Mapping[int, Conversion] = load(RESOURCE)


def convert(signal_id: int, value: object) -> object:
    """``factor * value + offset`` (a float) when *signal_id* has an entry and *value* is a number (not a bool);
    *value* unchanged otherwise. The caller applies this only to samples decoded by an old snapshot."""
    conv = CONVERSIONS.get(signal_id)
    if conv is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    return conv.factor * value + conv.offset


def to_unit(signal_id: int) -> str | None:
    """The 6.1 unit of *signal_id*'s converted value, or None when it has no entry."""
    conv = CONVERSIONS.get(signal_id)
    return conv.to_unit if conv is not None else None
