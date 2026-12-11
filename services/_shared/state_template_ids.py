# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Template sync-ID helpers for FWE Last Known State state templates.

Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D2.

SYNC ID FORMAT: lks:{name}@{h12}
  - h12 = first 12 lowercase hex chars of SHA-256 over the hand-encoded
    StateTemplateInformation protobuf wire bytes, with sync_id cleared,
    signal IDs sorted and de-duplicated, strategy in field-number order.

WIRE ENCODING (hand-written, stdlib only, no protobuf dependency):
  Field 1 (string sync_id): omitted (cleared/empty → no bytes in proto3).
  Field 3 (on_change, empty message): tag 0x1a, length 0x00.
  Field 4 (periodic, nested): tag 0x22, varint-prefixed inner message
      (field 1 uint64 period_ms: tag 0x08 + varint(period_ms)).
  Field 5 (packed uint32 signal_ids): tag 0x2a, varint length, packed varints.
  Fields emitted in field-number order: 3 or 4, then 5.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

SYNC_ID_PREFIX: str = "lks:"

_NAME_RE = re.compile(r"[A-Za-z0-9_:\-]{1,100}\Z")
_HEX12_RE = re.compile(r"[0-9a-f]{12}\Z")


def validate_name(name: str) -> str | None:
    """Return error text if name is invalid, None if valid.

    Rule: [A-Za-z0-9_:-]{1,100}  (fullmatch).
    """
    if not isinstance(name, str):
        return "name must be a string"
    if not _NAME_RE.match(name):
        return f"name must match [A-Za-z0-9_:-]{{1,100}}; got {name!r}"
    return None


def validate_strategy(s: Any) -> str | None:
    """Return error text if strategy is invalid, None if valid.

    Valid forms:
      {"onChange": {}}
      {"periodic": {"periodMs": N}}  where N is int (not bool), 1000..86400000.
    """
    if not isinstance(s, dict):
        return "strategy must be a dict"
    keys = set(s.keys())
    if keys == {"onChange"}:
        v = s["onChange"]
        if not isinstance(v, dict) or v != {}:
            return "onChange value must be an empty dict {}"
        return None
    if keys == {"periodic"}:
        v = s["periodic"]
        if not isinstance(v, dict):
            return "periodic value must be a dict"
        pkeys = set(v.keys())
        if pkeys != {"periodMs"}:
            return f"periodic must have exactly 'periodMs' key; got {pkeys}"
        period = v["periodMs"]
        # bool is a subclass of int in Python; explicitly reject it
        if isinstance(period, bool):
            return "periodMs must be an int, not bool"
        if not isinstance(period, int):
            return "periodMs must be an int"
        if not (1000 <= period <= 86_400_000):
            return f"periodMs must be in 1000..86400000; got {period}"
        return None
    return (
        "strategy must be {\"onChange\": {}} or "
        "{\"periodic\": {\"periodMs\": N}}; got keys " + str(keys)
    )


def normalize_signal_ids(ids: list[Any]) -> list[int]:
    """Return sorted, de-duplicated list of signal IDs.

    Raises ValueError on empty input, booleans, non-int values, or IDs
    outside 1..4294967295.
    """
    if not ids:
        raise ValueError("signal_ids must be non-empty")
    result: list[int] = []
    for v in ids:
        if isinstance(v, bool):
            raise ValueError(f"signal ID must be int, not bool: {v!r}")
        if not isinstance(v, int):
            raise ValueError(
                f"signal ID must be int; got {type(v).__name__}: {v!r}"
            )
        if not (1 <= v <= 4_294_967_295):
            raise ValueError(f"signal ID must be 1..4294967295; got {v}")
        result.append(v)
    return sorted(set(result))


# ── Protobuf varint helpers ──────────────────────────────────────────────────

def _encode_varint(value: int) -> bytes:
    """Encode a non-negative integer as a protobuf base-128 varint."""
    if value < 0:
        raise ValueError(f"varint value must be non-negative; got {value}")
    if value == 0:
        return b"\x00"
    out: list[int] = []
    while value > 0:
        byte = value & 0x7F
        value >>= 7
        if value:
            byte |= 0x80
        out.append(byte)
    return bytes(out)


def _encode_len_delim(field_number: int, payload: bytes) -> bytes:
    """Encode a length-delimited field (wire type 2)."""
    tag = _encode_varint((field_number << 3) | 2)
    return tag + _encode_varint(len(payload)) + payload


def encode_template_info(
    signal_ids: list[int], strategy: dict[str, Any]
) -> bytes:
    """Return hand-written protobuf wire bytes for StateTemplateInformation.

    signal_ids must already be sorted and de-duplicated (call
    normalize_signal_ids first).  strategy must be valid (call
    validate_strategy first).

    Field 1 (state_template_sync_id) is omitted — an empty string in proto3
    produces no bytes on the wire.  Fields emitted in field-number order:
    field 3 or 4 (strategy), then field 5 (signal_ids packed).
    """
    parts: list[bytes] = []

    # Field 3 or 4: update strategy
    if "onChange" in strategy:
        # OnChangeUpdateStrategy is an empty message: tag 0x1a, length 0
        parts.append(_encode_len_delim(3, b""))
    else:
        # PeriodicUpdateStrategy: nested message with field 1 uint64 period_ms
        period_ms: int = strategy["periodic"]["periodMs"]
        # Tag for field 1, wire type 0 (varint) = 0x08
        inner = bytes([0x08]) + _encode_varint(period_ms)
        parts.append(_encode_len_delim(4, inner))

    # Field 5: packed uint32 signal_ids
    packed = b"".join(_encode_varint(sid) for sid in signal_ids)
    parts.append(_encode_len_delim(5, packed))

    return b"".join(parts)


def sync_id(
    name: str, signal_ids: list[Any], strategy: dict[str, Any]
) -> str:
    """Return the sync ID for a state template.

    Format: lks:{name}@{h12}
    h12 = first 12 lowercase hex chars of SHA-256(encode_template_info(...)).
    signal_ids are sorted and de-duplicated before encoding. Raises ValueError for an invalid name or strategy, so
    no caller can mint an ID that parse_sync_id would reject or a strategy FWE would refuse.
    """
    name_error = validate_name(name)
    if name_error:
        raise ValueError(name_error)
    strategy_error = validate_strategy(strategy)
    if strategy_error:
        raise ValueError(strategy_error)
    normed = normalize_signal_ids(signal_ids)
    info_bytes = encode_template_info(normed, strategy)
    h12 = hashlib.sha256(info_bytes).hexdigest()[:12]
    return f"{SYNC_ID_PREFIX}{name}@{h12}"


def parse_sync_id(s: str) -> tuple[str, str] | None:
    """Parse a sync ID string.

    Returns (name, hash12) or None if s is not a valid sync ID.
    Strips 'lks:' prefix, splits at the LAST '@', validates that:
      - hash12 matches [0-9a-f]{12}
      - name matches [A-Za-z0-9_:-]{1,100}
    """
    if not isinstance(s, str):
        return None
    if not s.startswith(SYNC_ID_PREFIX):
        return None
    after_prefix = s[len(SYNC_ID_PREFIX):]
    at_pos = after_prefix.rfind("@")
    if at_pos < 0:
        return None
    name_part = after_prefix[:at_pos]
    hash_part = after_prefix[at_pos + 1:]
    if not _HEX12_RE.match(hash_part):
        return None
    if validate_name(name_part) is not None:
        return None
    return (name_part, hash_part)
