# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""VSS 6.1 value maps at LKS ingest (spec 2026-12-07-vss-6-1-signal-alignment D2, D11, T3.10 U3).

The ``VALUE_MAP`` rows' cars keep sending the CMS integer (140's 0/1/2, 181's fan steps, 189/192/194's heat levels,
271's 0/1); LKS maps it on **every** upload, whatever the snapshot's units: U1 converts only the
``conversions-6.1.json`` rows' decoders, so no snapshot's decoder emits these IDs' VSS values. The processor and the
lake writer do the same (``VssValueMaps``).

The table is loaded once from ``vss/value-maps-6.1.json`` next to this file, a byte-equal copy of
``deployment/config/vss/value-maps-6.1.json`` (``deployment/scripts/tests/test_vss_bundled_copies.py``), shipped by
``lks_stack.py``'s asset bundler (it copies all of ``vss/``). A bad or missing file raises at import (the Lambda fails
init; events retry and reach the DLQ), as ``vss_units`` does: a fallback would store raw integers under VSS signals.
"""
from __future__ import annotations

import json
import math
import os
from typing import Mapping

__all__ = ["RESOURCE", "VALUE_MAPS", "load", "map_value"]

RESOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vss", "value-maps-6.1.json")


def load(path: str) -> dict[int, dict[int, object]]:
    """``{signal_id: {cms_int: vss_value}}`` (a ``str`` or a ``float``) from ``value-maps-6.1.json``.

    Raises ``ValueError`` (or ``OSError`` / ``json.JSONDecodeError``) on no entries, a non-integer ID or CMS value, a
    kind other than ``"map"``, an empty map, or values that aren't all non-empty strings or all finite numbers."""
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        raise ValueError("value-maps file is not an object")
    out: dict[int, dict[int, object]] = {}
    for sid, entry in raw.items():
        if sid == "about":
            continue
        if not isinstance(sid, str) or not sid.isdigit() or int(sid) <= 0:
            raise ValueError(f"value-maps entry {sid!r}: ID is not a positive integer")
        if not isinstance(entry, dict) or entry.get("kind") != "map" or not isinstance(entry.get("map"), dict) \
                or not entry["map"]:
            raise ValueError(f"value-maps entry {sid}: not a non-empty map")
        values: dict[int, object] = {}
        for k, v in entry["map"].items():
            if not isinstance(k, str) or not k.lstrip("-").isdigit():
                raise ValueError(f"value-maps entry {sid}: CMS value {k!r} is not an integer")
            if isinstance(v, str) and v:
                values[int(k)] = v
            elif isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                values[int(k)] = float(v)
            else:
                raise ValueError(f"value-maps entry {sid}: bad VSS value for {k}")
        if len({type(v) for v in values.values()}) > 1:
            raise ValueError(f"value-maps entry {sid}: mixed string and number values")
        out[int(sid)] = values
    if not out:
        raise ValueError("value-maps file has no entries")
    return out


VALUE_MAPS: Mapping[int, Mapping[int, object]] = load(RESOURCE)

#: sentinel: the value has no map entry (drop the sample)
UNMAPPED = object()


def map_value(signal_id: int, field: str, value: object):
    """``(field, value)`` for *signal_id*'s sample in its VSS value: a whole-number CMS value with an entry becomes
    ``("string_value", s)`` or ``("double_value", x)``; a string already among the ID's VSS strings is kept.
    Returns ``UNMAPPED`` for any other value of a map ID (out of range, fractional, another string), and
    ``(field, value)`` unchanged for an ID without a map. A bool counts as its integer (True is 1)."""
    values = VALUE_MAPS.get(signal_id)
    if values is None:
        return field, value
    if isinstance(value, str):
        return (field, value) if value in values.values() and field == "string_value" else UNMAPPED
    if isinstance(value, bool):
        value = int(value)  # a BOOL-typed 1-bit signal (271): True is the CMS 1
    if not isinstance(value, (int, float)):
        return UNMAPPED
    if not math.isfinite(value) or value != int(value):
        return UNMAPPED
    # MUTANT target (unmapped raw value passed through): returning (field, value) when the key is missing.
    target = values.get(int(value), UNMAPPED)
    if target is UNMAPPED:
        return UNMAPPED
    return ("string_value", target) if isinstance(target, str) else ("double_value", float(target))
