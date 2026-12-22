# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for services/lks_ingest/ingest_core.py.

Run:
    python3 -m pytest -q services/lks_ingest/tests/test_ingest_core.py

AWS credentials are not used (pure module, no I/O).

Mutation guards — each mutant must cause at least one test to FAIL:
  M1  accept any sync ID (skip sent-map check)
        → test_plan_unknown_sync_id_rejected
  M2  accept IDs from heldIds instead of sent map
        → test_plan_held_ids_not_accepted
  M3  keep signals outside the template (skip allowed_ids filter)
        → test_plan_signal_not_in_template_dropped
  M4  topic from sync_id string instead of recorded template name
        → test_build_republish_topic_uses_template_name
  M5  time_ms from receive time (or 0) instead of car_time_ms
        → test_build_republish_time_ms_is_car_time
  M6  non-strict base64 (remove validate=True)
        → test_decode_payload_non_strict_base64
"""
from __future__ import annotations

import base64
import os
import sys

import pytest

# ── sys.path: services/ and services/lks_ingest must both be importable ──────
_SERVICES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_LKS_INGEST = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for _p in (_SERVICES, _LKS_INGEST):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from last_known_state_data_pb2 import (
    CapturedSignal,
    CapturedStateTemplateSignals,
    LastKnownStateData,
)
from last_known_state_message_pb2 import LastKnownState

from _shared import lks_items
from ingest_core import (
    Block,
    IngestError,
    Plan,
    Republish,
    SignalValue,
    build_republish,
    decode_payload,
    plan_message,
    valid_vin,
)

# ── Fixture paths ─────────────────────────────────────────────────────────────
_FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "snappy")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _snappy_literal(data: bytes) -> bytes:
    """Compress *data* as a single raw-Snappy literal element.

    Format: varint(uncompressed_len) | literal_tag | literal_bytes.
    This is the minimal writer described in the task brief:
    varint length + literal tags only, no copy elements.
    """
    n = len(data)
    buf = bytearray()

    # Preamble: LEB-128 varint of uncompressed length.
    v = n
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            buf.append(b | 0x80)
        else:
            buf.append(b)
            break

    if n == 0:
        # Zero-length: no literal element needed.
        return bytes(buf)

    extra = n - 1  # length - 1 for the tag encoding
    if extra < 60:
        # Tag byte: (extra << 2) | 0x00
        buf.append(extra << 2)
    elif extra < 256:
        buf.append(0xF0)   # 60 << 2
        buf.append(extra)
    elif extra < 65536:
        buf.append(0xF4)   # 61 << 2
        buf.append(extra & 0xFF)
        buf.append(extra >> 8)
    else:
        raise ValueError("_snappy_literal: data too large (> 64 KB + 1)")

    buf.extend(data)
    return bytes(buf)


def _make_b64(data: bytes) -> str:
    """Compress *data* with the literal writer and base64-encode it."""
    return base64.b64encode(_snappy_literal(data)).decode()


def _make_lks_data(
    sync_id: str,
    car_time_ms: int,
    signals: list[tuple[int, str, object]],
) -> LastKnownStateData:
    """Build a LastKnownStateData message.

    *signals* is a list of (signal_id, oneof_field_name, value).
    Pass an empty list to produce a block with no captured signals.
    """
    msg = LastKnownStateData()
    msg.collection_event_time_ms_epoch = car_time_ms
    block = msg.captured_state_template_signals.add()
    block.state_template_sync_id = sync_id
    for sid, fld, val in signals:
        s = block.captured_signals.add()
        s.signal_id = sid
        setattr(s, fld, val)
    return msg


def _sent_entry(template: str, signal_ids: list[int], manifest: str = "manifest-v1") -> dict:
    """Build a sent-map entry as the SYNC item stores it."""
    return {
        lks_items.SENT_TEMPLATE: template,
        lks_items.SENT_SIGNAL_IDS: signal_ids,
        lks_items.SENT_MANIFEST: manifest,
        lks_items.SENT_AT: 1000000,
    }


def _sync_item(sent: dict, held_ids: list[str] | None = None) -> dict:
    """Build a minimal SYNC item dict."""
    item: dict = {lks_items.F_SENT: sent}
    if held_ids is not None:
        item[lks_items.F_HELD_IDS] = held_ids
    return item


# ── Canonical sync_id used throughout tests ───────────────────────────────────
# The lks_vehicle_status.snappy fixture carries this exact sync_id.
_VEHICLE_STATUS_SYNC_ID = "lks:vehicle-status@3d1cc3c88578"
_VEHICLE_STATUS_SIGNALS = [66, 243, 60, 283, 59, 276, 275, 45, 257, 56, 156, 150, 210, 269, 223]


# ═══════════════════════════════════════════════════════════════════════════════
# valid_vin
# ═══════════════════════════════════════════════════════════════════════════════

class TestValidVin:
    def test_alphanumeric(self):
        assert valid_vin("WBA3A5G59ENP26405") is True

    def test_colon_underscore_hyphen(self):
        assert valid_vin("thing:my_car-01") is True

    def test_min_length(self):
        assert valid_vin("A") is True

    def test_max_length_128(self):
        assert valid_vin("A" * 128) is True

    def test_too_long_rejected(self):
        assert valid_vin("A" * 129) is False

    def test_empty_rejected(self):
        assert valid_vin("") is False

    def test_slash_rejected(self):
        assert valid_vin("VIN/slash") is False

    def test_plus_rejected(self):
        assert valid_vin("VIN+plus") is False

    def test_bang_rejected(self):
        assert valid_vin("VIN!") is False

    def test_non_string_rejected(self):
        assert valid_vin(42) is False
        assert valid_vin(None) is False


# ═══════════════════════════════════════════════════════════════════════════════
# decode_payload
# ═══════════════════════════════════════════════════════════════════════════════

class TestDecodePayload:
    def test_happy_path_round_trip(self):
        """Build, compress, encode, decode — full round-trip."""
        orig = _make_lks_data(_VEHICLE_STATUS_SYNC_ID, 1_000_000, [(66, "double_value", 42.0)])
        result = decode_payload(_make_b64(orig.SerializeToString()))
        assert result.collection_event_time_ms_epoch == 1_000_000
        assert len(result.captured_state_template_signals) == 1
        assert result.captured_state_template_signals[0].state_template_sync_id == _VEHICLE_STATUS_SYNC_ID

    def test_fixture_round_trip(self):
        """Decode the committed lks_vehicle_status.snappy fixture."""
        raw = open(os.path.join(_FIXTURES, "lks_vehicle_status.snappy"), "rb").read()
        b64 = base64.b64encode(raw).decode()
        result = decode_payload(b64)
        assert result.collection_event_time_ms_epoch > 0
        block = result.captured_state_template_signals[0]
        assert block.state_template_sync_id == _VEHICLE_STATUS_SYNC_ID
        signal_ids = {s.signal_id for s in block.captured_signals}
        assert signal_ids == set(_VEHICLE_STATUS_SIGNALS)

    def test_bad_base64_chars_raises(self):
        """Non-base64 characters raise IngestError."""
        with pytest.raises(IngestError, match="base64"):
            decode_payload("not!valid!base64!!!")

    def test_non_strict_base64_raises(self):  # MUTANT M6 guard
        """Appending '!' to a valid b64 string must raise IngestError.

        With validate=True (strict): raises immediately.
        Without validate=True (mutant): strips '!', decodes valid data,
        no error raised → pytest.raises fails → mutant caught.
        """
        orig = _make_lks_data(_VEHICLE_STATUS_SYNC_ID, 1, [(66, "double_value", 1.0)])
        valid_b64 = base64.b64encode(_snappy_literal(orig.SerializeToString())).decode()
        # Append an invalid character after the padding; validate=True rejects it.
        with pytest.raises(IngestError, match="base64"):
            decode_payload(valid_b64 + "!")

    def test_bad_snappy_raises(self):
        """Random bytes that are not valid Snappy raise IngestError."""
        b64 = base64.b64encode(b"\xff\xfe\xfd\xfc\x00\x01\x02").decode()
        with pytest.raises(IngestError, match="[Ss]nappy"):
            decode_payload(b64)

    def test_snappy_over_max_raises(self):
        """A payload declaring > 1 MiB decompressed length raises IngestError."""
        # Build a raw Snappy preamble claiming 2 MiB (2 << 20 = 2097152).
        # Varint for 2097152 = 0x200000: 0xa0 0x80 0x80 0x01
        over_max = bytes([0xA0, 0x80, 0x80, 0x01]) + b"\x00" * 4
        b64 = base64.b64encode(over_max).decode()
        with pytest.raises(IngestError, match="[Ss]nappy"):
            decode_payload(b64)


# ═══════════════════════════════════════════════════════════════════════════════
# plan_message
# ═══════════════════════════════════════════════════════════════════════════════

class TestPlanMessage:
    # ── Basic structure ───────────────────────────────────────────────────────

    def test_no_car_time_whole_message_rejected(self):
        msg = _make_lks_data(_VEHICLE_STATUS_SYNC_ID, 0, [(66, "double_value", 1.0)])
        plan = plan_message("VIN1", msg, sync_item=None)
        assert plan.car_time_ms == 0
        assert plan.blocks == []
        assert plan.rejected["no_car_time"] >= 1

    def test_no_sync_item_all_blocks_rejected(self):
        msg = _make_lks_data(_VEHICLE_STATUS_SYNC_ID, 1_000_000, [(66, "double_value", 1.0)])
        plan = plan_message("VIN1", msg, sync_item=None)
        assert plan.blocks == []
        assert plan.rejected["no_sync_record"] == 1

    # ── MUTANT M1: accept any sync ID ─────────────────────────────────────────

    def test_unknown_sync_id_rejected(self):  # M1 guard
        """A sync_id not in the sent map must be rejected.

        Mutant: skip the sent-map check → block accepted → assertions fail.
        """
        unknown_id = "lks:vehicle-status@aabbccddeeff"
        msg = _make_lks_data(unknown_id, 1_000_000, [(66, "double_value", 1.0)])
        # sent map contains a *different* sync_id
        sent = {_VEHICLE_STATUS_SYNC_ID: _sent_entry("vehicle-status", _VEHICLE_STATUS_SIGNALS)}
        plan = plan_message("VIN1", msg, sync_item=_sync_item(sent))
        assert plan.blocks == []
        assert plan.rejected["unknown_sync_id"] == 1

    # ── MUTANT M2: accept heldIds ─────────────────────────────────────────────

    def test_held_ids_not_accepted(self):  # M2 guard
        """A sync_id in heldIds but absent from sent must still be rejected.

        Mutant: consult heldIds instead of sent → block accepted → assertions fail.
        """
        sync_id = "lks:vehicle-status@aabbccddeeff"
        msg = _make_lks_data(sync_id, 1_000_000, [(66, "double_value", 1.0)])
        # heldIds contains the sync_id; sent does NOT.
        item = _sync_item(sent={}, held_ids=[sync_id])
        plan = plan_message("VIN1", msg, sync_item=item)
        assert plan.blocks == []
        assert plan.rejected["unknown_sync_id"] == 1

    # ── Name mismatch ─────────────────────────────────────────────────────────

    def test_name_mismatch_rejected(self):
        """A sync_id in sent whose recorded template name doesn't match parse result."""
        # Build a valid sync_id for "vehicle-status" but store it under a sent
        # entry that claims SENT_TEMPLATE = "other-template".
        sent = {
            _VEHICLE_STATUS_SYNC_ID: _sent_entry("other-template", _VEHICLE_STATUS_SIGNALS)
        }
        msg = _make_lks_data(_VEHICLE_STATUS_SYNC_ID, 1_000_000, [(66, "double_value", 1.0)])
        plan = plan_message("VIN1", msg, sync_item=_sync_item(sent))
        assert plan.blocks == []
        assert plan.rejected["name_mismatch"] == 1

    # ── MUTANT M3: keep signals outside template ──────────────────────────────

    def test_signal_not_in_template_dropped(self):  # M3 guard
        """Signal IDs absent from SENT_SIGNAL_IDS must be dropped and counted.

        Mutant: skip allowed_ids filter → extra signal kept, count stays 0 → fails.
        """
        allowed = [66, 243]        # only two signals allowed
        extra_id = 999             # not in allowed list
        sent = {
            _VEHICLE_STATUS_SYNC_ID: _sent_entry("vehicle-status", allowed)
        }
        msg = _make_lks_data(
            _VEHICLE_STATUS_SYNC_ID,
            1_000_000,
            [(66, "double_value", 10.0), (243, "double_value", 20.0), (extra_id, "double_value", 30.0)],
        )
        plan = plan_message("VIN1", msg, sync_item=_sync_item(sent))
        assert len(plan.blocks) == 1
        kept_ids = {sv.id for sv in plan.blocks[0].signals}
        assert kept_ids == {66, 243}
        assert extra_id not in kept_ids
        assert plan.rejected["signal_not_in_template"] == 1

    def test_signal_no_value_dropped(self):
        """Signals with no oneof value set are dropped."""
        sent = {
            _VEHICLE_STATUS_SYNC_ID: _sent_entry("vehicle-status", [66])
        }
        # Build a CapturedSignal with signal_id=66 but no value field set.
        msg = LastKnownStateData()
        msg.collection_event_time_ms_epoch = 1_000_000
        blk = msg.captured_state_template_signals.add()
        blk.state_template_sync_id = _VEHICLE_STATUS_SYNC_ID
        s = blk.captured_signals.add()
        s.signal_id = 66
        # Intentionally leave SignalValue unset.
        plan = plan_message("VIN1", msg, sync_item=_sync_item(sent))
        assert plan.rejected["no_value"] == 1
        # Block still created, but with no signals.
        assert len(plan.blocks) == 1
        assert plan.blocks[0].signals == []

    # ── Happy path ────────────────────────────────────────────────────────────

    def test_happy_path_full(self):
        """Full happy path: two signals accepted, block populated correctly."""
        car_time = 1_764_640_000_123
        sent = {
            _VEHICLE_STATUS_SYNC_ID: _sent_entry(
                "vehicle-status", _VEHICLE_STATUS_SIGNALS, manifest="manifest-v2"
            )
        }
        signals_in = [(66, "double_value", 16.5), (243, "double_value", 70.75)]
        msg = _make_lks_data(_VEHICLE_STATUS_SYNC_ID, car_time, signals_in)
        plan = plan_message("VIN1", msg, sync_item=_sync_item(sent))

        assert plan.car_time_ms == car_time
        assert len(plan.blocks) == 1
        assert not plan.rejected

        blk = plan.blocks[0]
        assert blk.template == "vehicle-status"
        assert blk.sync_id == _VEHICLE_STATUS_SYNC_ID
        assert blk.manifest == "manifest-v2"
        assert len(blk.signals) == 2
        assert blk.signals[0] == SignalValue(id=66, field="double_value", value=16.5)
        assert blk.signals[1] == SignalValue(id=243, field="double_value", value=70.75)

    def test_happy_path_fixture(self):
        """plan_message on the decompressed lks_vehicle_status fixture."""
        raw = open(os.path.join(_FIXTURES, "lks_vehicle_status.snappy"), "rb").read()
        b64 = base64.b64encode(raw).decode()
        lks_data = decode_payload(b64)

        sent = {
            _VEHICLE_STATUS_SYNC_ID: _sent_entry("vehicle-status", _VEHICLE_STATUS_SIGNALS)
        }
        plan = plan_message("VIN1", lks_data, sync_item=_sync_item(sent))

        assert plan.car_time_ms == 1_764_640_000_123
        assert len(plan.blocks) == 1
        assert not plan.rejected
        assert len(plan.blocks[0].signals) == len(_VEHICLE_STATUS_SIGNALS)


# ═══════════════════════════════════════════════════════════════════════════════
# build_republish
# ═══════════════════════════════════════════════════════════════════════════════

def _simple_block(
    template: str = "vehicle-status",
    sync_id: str = _VEHICLE_STATUS_SYNC_ID,
    signals: list[SignalValue] | None = None,
) -> Block:
    if signals is None:
        signals = [
            SignalValue(id=66, field="double_value", value=16.5),
            SignalValue(id=243, field="double_value", value=70.75),
        ]
    return Block(template=template, sync_id=sync_id, manifest="manifest-v1", signals=signals)


class TestBuildRepublish:
    # ── MUTANT M4: topic from sync_id ─────────────────────────────────────────

    def test_topic_uses_template_name(self):  # M4 guard
        """Topic must use the recorded template name, not the raw sync_id string.

        Mutant: replace block.template with block.sync_id in topic →
        topic contains 'lks:' or '@' → assertion fails → mutant caught.
        """
        blk = _simple_block()
        names = {66: "Vehicle.Speed", 243: "Vehicle.TraveledDistance"}
        rep = build_republish("cms/lks/", "VIN1", blk, 1_000_000, names)
        assert rep is not None
        expected_topic = "cms/lks/vehicles/VIN1/last_known_state/vehicle-status/data"
        assert rep.topic == expected_topic
        # The raw sync_id must NOT appear in the topic.
        assert "lks:" not in rep.topic
        assert "@" not in rep.topic

    # ── MUTANT M5: time_ms from receive time ──────────────────────────────────

    def test_time_ms_is_car_time(self):  # M5 guard
        """The republished LastKnownState.time_ms must equal car_time_ms.

        Mutant: set time_ms to 0 or current wall time →
        deserialized value != car_time_ms → assertion fails → mutant caught.
        """
        car_time = 1_764_640_999_888
        blk = _simple_block()
        names = {66: "Vehicle.Speed", 243: "Vehicle.TraveledDistance"}
        rep = build_republish("cms/lks/", "VIN1", blk, car_time, names)
        assert rep is not None
        parsed = LastKnownState.FromString(rep.payload)
        assert parsed.time_ms == car_time

    def test_time_ms_distinct_values(self):
        """Different car_time_ms values produce different time_ms in the payload."""
        blk = _simple_block()
        names = {66: "Vehicle.Speed"}
        rep_a = build_republish("cms/lks/", "VIN1", blk, 100, names)
        rep_b = build_republish("cms/lks/", "VIN1", blk, 200, names)
        assert rep_a is not None and rep_b is not None
        a = LastKnownState.FromString(rep_a.payload)
        b = LastKnownState.FromString(rep_b.payload)
        assert a.time_ms == 100
        assert b.time_ms == 200
        assert a.time_ms != b.time_ms

    # ── Other build_republish properties ─────────────────────────────────────

    def test_returns_none_when_no_names(self):
        """Returns None when names dict has no entries for the block's signals."""
        blk = _simple_block()
        rep = build_republish("cms/lks/", "VIN1", blk, 1_000_000, {})
        assert rep is None

    def test_returns_none_when_names_dont_overlap(self):
        """Returns None when names covers none of the block's signal IDs."""
        blk = _simple_block()
        # names has signal 999, but block only has 66 and 243
        rep = build_republish("cms/lks/", "VIN1", blk, 1_000_000, {999: "Vehicle.Other"})
        assert rep is None

    def test_round_trip_signal_values(self):
        """Payload round-trips through LastKnownState.FromString with correct values."""
        signals = [
            SignalValue(id=66, field="double_value", value=16.5),
            SignalValue(id=243, field="double_value", value=70.75),
            SignalValue(id=60, field="double_value", value=1.0),
        ]
        blk = _simple_block(signals=signals)
        names = {66: "Vehicle.Speed", 243: "Vehicle.TraveledDistance", 60: "Vehicle.CMS.Powertrain.IgnitionOn"}
        rep = build_republish("cms/lks/", "VIN1", blk, 5_555, names)
        assert rep is not None

        parsed = LastKnownState.FromString(rep.payload)
        assert parsed.time_ms == 5_555
        name_to_val = {s.name: s.WhichOneof("SignalValue") for s in parsed.signals}
        assert name_to_val == {
            "Vehicle.Speed": "double_value",
            "Vehicle.TraveledDistance": "double_value",
            "Vehicle.CMS.Powertrain.IgnitionOn": "double_value",
        }
        name_to_num = {s.name: s.double_value for s in parsed.signals}
        assert name_to_num["Vehicle.Speed"] == pytest.approx(16.5)
        assert name_to_num["Vehicle.TraveledDistance"] == pytest.approx(70.75)

    def test_user_properties_json(self):
        """user_properties is a Python list with vehicleName and stateTemplateName.

        botocore (jsonvalue header) serialises the list itself — it must NOT be
        pre-encoded as a JSON string (C1 fix).  Mutant: json.dumps(list) produces
        a str, isinstance(str, list) is False → caught.
        """
        blk = _simple_block()
        names = {66: "Vehicle.Speed"}
        rep = build_republish("cms/lks/", "MYVIN", blk, 1, names)
        assert rep is not None
        props = rep.user_properties
        assert isinstance(props, list), f"user_properties must be a list, got {type(props)}"
        assert props[0] == {"vehicleName": "MYVIN"}
        assert props[1] == {"stateTemplateName": "vehicle-status"}

    def test_prefix_and_vin_in_topic(self):
        """Topic embeds prefix, vin, and template correctly."""
        blk = _simple_block(template="vehicle-location", sync_id="lks:vehicle-location@aabbccddeeff")
        names = {219: "Vehicle.CurrentLocation.Latitude"}
        blk.signals = [SignalValue(id=219, field="double_value", value=48.1)]
        rep = build_republish("cms/lks/", "MYVIN42", blk, 1, names)
        assert rep is not None
        assert rep.topic == "cms/lks/vehicles/MYVIN42/last_known_state/vehicle-location/data"

    def test_signals_without_names_omitted(self):
        """Signals whose IDs are absent from *names* are silently omitted."""
        signals = [
            SignalValue(id=66, field="double_value", value=1.0),   # has name
            SignalValue(id=243, field="double_value", value=2.0),  # no name
        ]
        blk = _simple_block(signals=signals)
        names = {66: "Vehicle.Speed"}  # 243 intentionally absent
        rep = build_republish("cms/lks/", "VIN1", blk, 1, names)
        assert rep is not None
        parsed = LastKnownState.FromString(rep.payload)
        assert len(parsed.signals) == 1
        assert parsed.signals[0].name == "Vehicle.Speed"
