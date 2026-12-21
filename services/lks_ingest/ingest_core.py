# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Pure ingest logic for FWE Last Known State data messages.

No boto3, no env vars, no I/O. The AWS adapter (handler.py) calls these
functions and owns all external interactions.

Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D8 steps 2-3, 7.
"""
from __future__ import annotations

import base64
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Optional

from last_known_state_data_pb2 import LastKnownStateData
from last_known_state_message_pb2 import LastKnownState
from last_known_state_message_pb2 import Signal as LKSSignal
import snappy_raw
import retired_ids
from _shared import lks_items, state_template_ids

__all__ = [
    "IngestError",
    "decode_payload",
    "valid_vin",
    "plan_message",
    "build_republish",
    "Plan",
    "Block",
    "SignalValue",
    "Republish",
]

_MAX_SNAPPY_OUTPUT: int = 1 << 20  # 1 MiB — checked before any allocation

_VIN_RE = re.compile(r"[A-Za-z0-9:_\-]{1,128}\Z")


class IngestError(ValueError):
    """Raised for any failure in decode_payload (bad base64, Snappy, proto)."""


@dataclass(frozen=True)
class SignalValue:
    """A single captured signal extracted from a CapturedSignal proto field."""

    id: int      # canonical signal ID (a retired wire ID is mapped, spec D10)
    field: str   # WhichOneof('SignalValue') result, e.g. 'double_value'
    value: object  # the typed value


@dataclass
class Block:
    """One accepted template block from a LastKnownStateData message."""

    template: str         # template name from the sent entry (not the wire sync_id)
    sync_id: str          # state_template_sync_id as received on the wire
    manifest: str         # manifest sync ID recorded with this sent entry
    signals: list[SignalValue] = field(default_factory=list)


@dataclass
class Plan:
    """Result of plan_message: accepted blocks plus per-reason rejection counts."""

    car_time_ms: int
    blocks: list[Block] = field(default_factory=list)
    rejected: Counter = field(default_factory=Counter)


@dataclass(frozen=True)
class Republish:
    """A single MQTT message to republish for one accepted template block."""

    topic: str
    payload: bytes
    user_properties: list


# ── Public API ───────────────────────────────────────────────────────────────

def decode_payload(b64: str) -> LastKnownStateData:
    """Decode a base64 + raw-Snappy + protobuf LKS payload.

    Uses strict base64 decoding (validate=True) so non-alphabet characters
    are rejected immediately rather than silently stripped.

    Raises IngestError for any failure (bad base64, SnappyError, proto parse).
    """
    try:
        compressed = base64.b64decode(b64, validate=True)
    except Exception as exc:
        raise IngestError(f"base64 decode failed: {exc}") from exc

    try:
        raw = snappy_raw.decompress(compressed, max_output=_MAX_SNAPPY_OUTPUT)
    except snappy_raw.SnappyError as exc:
        raise IngestError(f"Snappy decompress failed: {exc}") from exc

    try:
        return LastKnownStateData.FromString(raw)
    except Exception as exc:
        raise IngestError(f"protobuf parse failed: {exc}") from exc


def valid_vin(vin: object) -> bool:
    """Return True when *vin* is safe as an MQTT topic level for a vehicle.

    Pattern: [A-Za-z0-9:_-]{1,128} fullmatch.
    """
    if not isinstance(vin, str):
        return False
    return bool(_VIN_RE.match(vin))


def plan_message(
    vin: str,
    msg: LastKnownStateData,
    sync_item: Optional[dict],
) -> Plan:
    """Build a Plan from a decoded LastKnownStateData message.

    *sync_item* is the car's ``SYNC`` DynamoDB item (Design B, lks_items.py)
    or None when the car has no SYNC record.

    Acceptance rules (spec D8 step 3):
    - The car's check-in ``heldIds`` never count — only ``sent`` map entries.
    - A sync ID must be a key in ``sync_item[F_SENT]``, must parse successfully,
      and the parsed name must equal the entry's ``SENT_TEMPLATE``.
    - Only signal IDs in the entry's ``SENT_SIGNAL_IDS`` are kept.
    - Signals with no value set (WhichOneof returns None) are dropped.

    Per-block rejection reasons written to Plan.rejected:
      ``no_sync_record``        – sync_item is None
      ``unknown_sync_id``       – sync_id not in sent map, or parse fails
      ``name_mismatch``         – parsed name != SENT_TEMPLATE
      ``signal_not_in_template``– signal_id not in SENT_SIGNAL_IDS
      ``no_value``              – signal has no value set
      ``retired_duplicate``     – while the retired-ID mapping is on, a block's second wire ID for one
                                  canonical, not the one retired_ids.keep_wire_id keeps (review g3d2 W1)
      ``no_car_time``           – collection_event_time_ms_epoch is 0
                                  (counted once; whole message rejected)
    """
    rejected: Counter = Counter()

    car_time_ms = int(msg.collection_event_time_ms_epoch)
    if car_time_ms == 0:
        # Whole message rejected; count once so the handler can emit a metric.
        rejected["no_car_time"] += 1
        return Plan(car_time_ms=0, blocks=[], rejected=rejected)

    blocks: list[Block] = []

    for wire_block in msg.captured_state_template_signals:
        sync_id_str = wire_block.state_template_sync_id

        # Rule: sync_item must exist — check-in held list never qualifies.
        if sync_item is None:
            rejected["no_sync_record"] += 1
            continue

        sent_map: dict = sync_item.get(lks_items.F_SENT, {})

        # Rule: sync_id must appear in the ``sent`` map (not in heldIds).
        if sync_id_str not in sent_map:
            rejected["unknown_sync_id"] += 1
            continue

        # Rule: sync_id must be parseable.
        parsed = state_template_ids.parse_sync_id(sync_id_str)
        if parsed is None:
            rejected["unknown_sync_id"] += 1
            continue

        parsed_name, _ = parsed
        sent_entry = sent_map[sync_id_str]

        # Rule: parsed name must match the template name CMS recorded.
        if parsed_name != sent_entry.get(lks_items.SENT_TEMPLATE):
            rejected["name_mismatch"] += 1
            continue

        # Collect signals, keeping only those CMS recorded for this sync ID.
        # DynamoDB returns numbers as Decimal; compare as ints.
        # Spec D10: while RETIRED_ID_REMAP is on (retired_ids.remap_enabled), a retired ID is mapped to its
        # canonical ID, on the wire and in the recorded list (a template sent before the rewrite lists the retired
        # ID), so the value is kept and keyed by the canonical. Off (the default until D7 step 3): wire IDs as-is.
        # Mutation M-LKS-RETIRED-OFF (canonical() → identity): test_retired_id_stored_under_canonical FAILs.
        allowed_ids: frozenset = frozenset(
            retired_ids.canonical(int(x)) for x in sent_entry.get(lks_items.SENT_SIGNAL_IDS, [])
        )
        manifest: str = sent_entry.get(lks_items.SENT_MANIFEST, "")

        # Review g3d2 W1: a block carrying two wire IDs of one canonical (an old manifest decodes the retired and
        # the canonical signal) keeps one sample, the new decoder seed's source (retired_ids.keep_wire_id), so the
        # car time never holds two values for one ID. Identity when the mapping is off.
        # Mutation M-LKS-KEEP-WRONG (keep the other wire ID): test_both_present_* FAIL.
        wire_by_canon: dict[int, set] = {}
        for sig in wire_block.captured_signals:
            wire_by_canon.setdefault(retired_ids.canonical(sig.signal_id), set()).add(sig.signal_id)

        kept: list[SignalValue] = []
        for sig in wire_block.captured_signals:
            sig_id = retired_ids.canonical(sig.signal_id)
            if sig_id not in allowed_ids:
                rejected["signal_not_in_template"] += 1
                continue
            wires = wire_by_canon[sig_id]
            if len(wires) > 1 and sig.signal_id != retired_ids.keep_wire_id(sig_id, wires):
                rejected["retired_duplicate"] += 1
                continue
            field_name = sig.WhichOneof("SignalValue")
            if field_name is None:
                rejected["no_value"] += 1
                continue
            kept.append(SignalValue(
                id=sig_id,
                field=field_name,
                value=getattr(sig, field_name),
            ))

        blocks.append(Block(
            template=parsed_name,
            sync_id=sync_id_str,
            manifest=manifest,
            signals=kept,
        ))

    return Plan(car_time_ms=car_time_ms, blocks=blocks, rejected=rejected)


def build_republish(
    prefix: str,
    vin: str,
    block: Block,
    car_time_ms: int,
    names: dict,
) -> Optional[Republish]:
    """Build a decoded MQTT republish for one accepted template block.

    Returns None when no signal in *block* has a name in *names* (the
    manifest snapshot does not contain any of these signal IDs).

    topic:  ``{prefix}vehicles/{vin}/last_known_state/{block.template}/data``
            The template name comes from the sent entry, never from the
            raw sync_id on the wire.
    payload: serialised LastKnownState(time_ms=car_time_ms, signals=[...])
             with one Signal per kept signal whose id is in *names*,
             the same typed oneof field set.
    user_properties: JSON ``[{"vehicleName": vin}, {"stateTemplateName": name}]``
    """
    # Topic uses the template name recorded in the sent entry, not the
    # raw wire sync_id (which carries a content-hash suffix).
    topic = f"{prefix}vehicles/{vin}/last_known_state/{block.template}/data"

    out_signals: list[LKSSignal] = []
    for sv in block.signals:
        name = names.get(sv.id)
        if name is None:
            continue
        s = LKSSignal()
        s.name = name
        setattr(s, sv.field, sv.value)
        out_signals.append(s)

    if not out_signals:
        return None

    lks_msg = LastKnownState()
    lks_msg.time_ms = car_time_ms  # car's send time, not receive time
    lks_msg.signals.extend(out_signals)

    user_properties = [
        {"vehicleName": vin},
        {"stateTemplateName": block.template},
    ]

    return Republish(
        topic=topic,
        payload=lks_msg.SerializeToString(),
        user_properties=user_properties,
    )
