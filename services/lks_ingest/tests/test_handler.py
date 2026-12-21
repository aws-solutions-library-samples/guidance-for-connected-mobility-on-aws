# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for services/lks_ingest/handler.py (the AWS adapter).

Run:
    python3 -m pytest -q services/lks_ingest/tests/test_handler.py \
                         services/lks_ingest/tests/test_ingest_core.py

No AWS credentials required: all external dependencies are fakes.

Mutation guards — each named mutant MUST cause at least one test to FAIL:
  M1  Unconditional value write (remove ConditionExpression from signal UpdateItem)
        → test_stale_signal_not_overwritten, test_stale_counted
  M2  VIN from payload instead of event["vin"]
        → test_vin_only_from_event_key (plan_message receives wrong vin)
  M3  Retention not added to TTL  (ttl = car_time_ms // 1000, no + retention_s)
        → test_ttl_includes_retention
  M4  Session moves backwards  (remove ConditionExpression from session UpdateItem)
        → test_session_does_not_move_backward
  M5  No publish for accepted block
        → test_republish_called_for_accepted_block
  M6  Decode error raised instead of counted
        → test_bad_payload_swallowed_not_raised
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import sys
from decimal import Decimal

import boto3
import pytest
from botocore.awsrequest import AWSResponse
from botocore.exceptions import ClientError

# ── sys.path: services/ and services/lks_ingest must both be importable ──────
_SERVICES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_LKS_INGEST = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for _p in (_SERVICES, _LKS_INGEST):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from last_known_state_data_pb2 import LastKnownStateData
from last_known_state_message_pb2 import LastKnownState
from _shared import lks_items
import handler as _handler
from handler import _Settings, handle

# ── Minimal raw-Snappy literal writer (no native dependency) ─────────────────

def _snappy_literal(data: bytes) -> bytes:
    """Compress *data* as a single raw-Snappy literal element."""
    n = len(data)
    buf = bytearray()
    v = n
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            buf.append(b | 0x80)
        else:
            buf.append(b)
            break
    if n > 0:
        extra = n - 1
        if extra < 60:
            buf.append(extra << 2)
        elif extra < 256:
            buf.append(0xF0)
            buf.append(extra)
        else:
            buf.append(0xF4)
            buf.append(extra & 0xFF)
            buf.append(extra >> 8)
        buf.extend(data)
    return bytes(buf)


def _make_b64(proto_msg) -> str:
    """Serialise a proto message, Snappy-compress it, and base64-encode it."""
    return base64.b64encode(_snappy_literal(proto_msg.SerializeToString())).decode()


def _make_lks_data(sync_id: str, car_time_ms: int, signals: list) -> LastKnownStateData:
    """Build a minimal LastKnownStateData message.

    *signals* is a list of (signal_id, oneof_field_name, value).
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


# ── Canonical test fixtures ───────────────────────────────────────────────────

_SYNC_ID = "lks:vehicle-status@3d1cc3c88578"
_TEMPLATE = "vehicle-status"
_SIG_ID = 66
_BASE_MANIFEST = "manifest-v1"
# A versioned sync ID: a bare-base ID is old units whatever its MANIFEST says (the pin, review W2), so the default
# "new snapshot" fixture must carry '@'.
_MANIFEST = f"{_BASE_MANIFEST}@a1b2c3d4e5f6"
_FQN = "Vehicle.Speed"
_UNCONVERTED_ID = 56   # no conversions-6.1.json entry (unlike _SIG_ID)

_CAR_TIME = 1_764_640_000_123
_RECEIVED_AT = 1_764_640_001_000
_NOW_MS = 1_764_640_002_000


def _sent_entry(
    template: str = _TEMPLATE,
    signal_ids: list | None = None,
    manifest: str = _MANIFEST,
) -> dict:
    return {
        lks_items.SENT_TEMPLATE: template,
        lks_items.SENT_SIGNAL_IDS: signal_ids if signal_ids is not None else [_SIG_ID],
        lks_items.SENT_MANIFEST: manifest,
        lks_items.SENT_AT: 1_000_000,
    }


def _sync_item(sent: dict | None = None) -> dict:
    return {lks_items.F_SENT: sent if sent is not None else {_SYNC_ID: _sent_entry()}}


def _make_event(
    sync_id: str = _SYNC_ID,
    car_time_ms: int = _CAR_TIME,
    signals: list | None = None,
    vin: str = "TESTVIN1",
    received_at: int = _RECEIVED_AT,
) -> dict:
    if signals is None:
        signals = [(_SIG_ID, "double_value", 55.5)]
    proto = _make_lks_data(sync_id, car_time_ms, signals)
    return {
        "data": _make_b64(proto),
        "vin": vin,
        "receivedAt": received_at,
    }


def _default_settings(retention_days: int = 30, snapshot_window_s: int = 60, watch_grace_s: int = 0) -> _Settings:
    s = _Settings.__new__(_Settings)
    s.republish_prefix = "cms/lks/"
    s.retention_days = retention_days
    s.snapshot_window_seconds = snapshot_window_s
    s.watch_grace_seconds = watch_grace_s
    return s


# ── Fake infrastructure ───────────────────────────────────────────────────────

_COND_RE = re.compile(
    r"attribute_not_exists\((\S+)\)\s+OR\s+(\S+)\s*<\s*(:[\w]+)",
    re.IGNORECASE,
)


def _check_condition(cond_expr: str, item: dict, attr_values: dict, attr_names: dict) -> bool:
    """Evaluate ``attribute_not_exists(X) OR X < :V`` conditions.

    Returns True (condition met) or False (violated → raise).
    Unknown patterns are allowed (conservative).
    """
    m = _COND_RE.match(cond_expr.strip())
    if not m:
        return True
    alias_a, alias_b, val_key = m.group(1), m.group(2), m.group(3)
    attr_a = attr_names.get(alias_a, alias_a)
    attr_b = attr_names.get(alias_b, alias_b)
    new_val = attr_values[val_key]
    if attr_a not in item:
        return True  # attribute_not_exists
    existing = item.get(attr_b)
    if existing is None:
        return True
    return existing < new_val


def _apply_set(item: dict, update_expr: str, attr_values: dict, attr_names: dict) -> None:
    """Apply SET assignments from an UpdateExpression to *item* in-place."""
    m = re.search(
        r"\bSET\b\s+(.+?)(?:\s+\b(?:REMOVE|ADD|DELETE)\b|$)",
        update_expr,
        re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return
    for clause in m.group(1).split(","):
        clause = clause.strip()
        if "=" not in clause:
            continue
        lhs, rhs = clause.split("=", 1)
        lhs, rhs = lhs.strip(), rhs.strip()
        attr = attr_names.get(lhs, lhs)
        if rhs in attr_values:
            item[attr] = attr_values[rhs]
    r = re.search(r"\bREMOVE\b\s+(.+?)(?:\s+\b(?:SET|ADD|DELETE)\b|$)", update_expr, re.IGNORECASE | re.DOTALL)
    if r:
        for name in r.group(1).split(","):
            name = name.strip()
            item.pop(attr_names.get(name, name), None)


class FakeStateTable:
    """Fake DynamoDB Table for cms-{stage}-lks-vehicle-state.

    Enforces ConditionExpression when present (raising ConditionalCheckFailedException
    when violated) and applies SET updates so the test can inspect the resulting state.
    If no ConditionExpression is passed the write proceeds unconditionally, which is
    exactly the mutant-detection behaviour the task requires: a mutant that removes the
    ConditionExpression from a signal write will allow an older value to overwrite a
    newer one, and the test will catch the wrong final state.
    """

    def __init__(self, seed: dict[tuple, dict] | None = None) -> None:
        self._store: dict[tuple, dict] = dict(seed or {})

    def _key(self, Key: dict) -> tuple:
        return (Key.get(lks_items.STATE_PK), Key.get(lks_items.STATE_SK))

    def get(self, vin: str, sk: str) -> dict | None:
        return self._store.get((vin, sk))

    def get_item(self, Key: dict, ConsistentRead: bool = False, **kwargs) -> dict:
        item = self._store.get(self._key(Key))
        return {"Item": dict(item)} if item is not None else {}

    def update_item(
        self,
        Key: dict,
        UpdateExpression: str = "",
        ConditionExpression: str | None = None,
        ExpressionAttributeNames: dict | None = None,
        ExpressionAttributeValues: dict | None = None,
        **kwargs,
    ) -> dict:
        attr_names = ExpressionAttributeNames or {}
        attr_values = ExpressionAttributeValues or {}
        pk = self._key(Key)
        item = dict(self._store.get(pk, {}))

        if ConditionExpression:
            if not _check_condition(ConditionExpression, item, attr_values, attr_names):
                raise ClientError(
                    {
                        "Error": {
                            "Code": "ConditionalCheckFailedException",
                            "Message": "The conditional request failed",
                        }
                    },
                    "UpdateItem",
                )

        item.update(Key)
        _apply_set(item, UpdateExpression, attr_values, attr_names)
        self._store[pk] = item
        return {}


class FakeDecoderTable:
    """Fake decoder-manifest table that returns pre-configured names.

    *name_map* is ``{manifest_id: {signal_id (int): fqn (str)}}``.
    Supports ``query(KeyConditionExpression, ExpressionAttributeValues, ...)``
    with the pk = ``DECODER#{manifest_id}#1`` shape used by handler._get_names.
    """

    def __init__(
        self,
        name_map: dict[str, dict[int, str]] | None = None,
        vss_units: dict[str, str] | None = None,
    ) -> None:
        self._names = name_map or {}
        # {manifest_id: vssUnits value on its MANIFEST item}; a manifest absent here has no MANIFEST item
        self._units = vss_units or {}
        self.queries: list[str] = []

    def query(
        self,
        KeyConditionExpression: str = "",
        ExpressionAttributeValues: dict | None = None,
        ProjectionExpression: str = "",
        **kwargs,
    ) -> dict:
        pk_val = (ExpressionAttributeValues or {}).get(":pk", "")
        if pk_val.startswith("DECODER#") and pk_val.endswith("#1"):
            manifest_id = pk_val[len("DECODER#"):-len("#1")]
            self.queries.append(manifest_id)
            names = self._names.get(manifest_id, {})
            items = [
                {"sk": f"SIGNAL#{sid}", "signalId": Decimal(str(sid)), "fullyQualifiedName": fqn}
                for sid, fqn in names.items()
            ]
            if manifest_id in self._units:
                item = {"sk": "MANIFEST"}
                if self._units[manifest_id] is not None:
                    item["vssUnits"] = self._units[manifest_id]
                items.append(item)
            if ProjectionExpression:
                # Like DynamoDB: return only the projected attributes (#name placeholders resolved).
                attr_names = kwargs.get("ExpressionAttributeNames") or {}
                keep = {attr_names.get(a.strip(), a.strip()) for a in ProjectionExpression.split(",")}
                items = [{k: v for k, v in it.items() if k in keep} for it in items]
            return {"Items": items}
        return {"Items": []}


class FakeIot:
    """Fake iot-data client that records publish calls."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def publish(self, *, topic, qos, payload, userProperties=None, contentType=None, **kwargs) -> dict:
        self.calls.append({
            "topic": topic,
            "qos": qos,
            "payload": payload,
            "userProperties": userProperties,
            "contentType": contentType,
        })
        return {}


class _MetricsCapture:
    """Collects the dict passed to emit() for assertion."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, metrics: dict) -> None:
        self.calls.append(dict(metrics))

    @property
    def last(self) -> dict:
        return self.calls[-1]


# ── Helpers ───────────────────────────────────────────────────────────────────

def _run(
    event: dict,
    *,
    state_seed: dict | None = None,
    decoder_names: dict | None = None,
    settings: _Settings | None = None,
    now_ms: int = _NOW_MS,
    vss_units: dict | None = None,
) -> tuple[FakeStateTable, FakeDecoderTable, FakeIot, _MetricsCapture]:
    """Run handle() with fakes and return (state_table, decoder_table, iot, emit).

    *vss_units* is ``{manifest_id: vssUnits}`` for the MANIFEST items; default: every manifest in *decoder_names*
    is a new (``"6.1"``) snapshot, so values pass through unconverted (old-snapshot conversion: test_vss_units.py).
    """
    state_table = FakeStateTable(seed=state_seed)
    name_map = decoder_names if decoder_names is not None else {_MANIFEST: {_SIG_ID: _FQN}}
    decoder_table = FakeDecoderTable(
        name_map=name_map,
        vss_units=vss_units if vss_units is not None else {m: "6.1" for m in name_map},
    )
    iot = FakeIot()
    emit = _MetricsCapture()
    if settings is None:
        settings = _default_settings()
    # Clear the module name cache so tests are independent.
    _handler._name_cache.clear()
    handle(
        event,
        state_table=state_table,
        decoder_table=decoder_table,
        iot=iot,
        settings=settings,
        now_ms=now_ms,
        emit=emit,
    )
    return state_table, decoder_table, iot, emit


# ═══════════════════════════════════════════════════════════════════════════════
# VIN validation
# ═══════════════════════════════════════════════════════════════════════════════

class TestVinValidation:
    def test_invalid_vin_none_rejected(self):
        event = _make_event()
        event["vin"] = None
        _, _, _, emit = _run(event)
        assert emit.last["LksDataRejected"] == 1

    def test_invalid_vin_empty_rejected(self):
        event = _make_event()
        event["vin"] = ""
        _, _, _, emit = _run(event)
        assert emit.last["LksDataRejected"] == 1

    def test_invalid_vin_no_republish(self):
        event = _make_event()
        event["vin"] = ""
        _, _, iot, _ = _run(event)
        assert iot.calls == []

    def test_valid_vin_alphanumeric(self):
        event = _make_event(vin="WBA3A5G59ENP26405")
        state_seed = {("WBA3A5G59ENP26405", lks_items.SYNC_SK): _sync_item()}
        _, _, _, emit = _run(event, state_seed=state_seed)
        assert emit.last["LksDataRejected"] == 0

    def test_vin_only_from_event_key(self):
        """M2: VIN must come from event['vin'], never the payload.

        We pass a valid event VIN and ensure the signal is written under
        that VIN — if a mutant read the VIN from the payload (which has
        no vin field), the state table would be empty and valuesWritten=0.
        """
        event = _make_event(vin="CORRECT_VIN")
        state_seed = {("CORRECT_VIN", lks_items.SYNC_SK): _sync_item()}
        st, _, _, emit = _run(event, state_seed=state_seed)
        assert emit.last["LksValuesWritten"] == 1
        # Written under the event VIN, not some other key.
        sig_sk = lks_items.signal_sk(_SIG_ID)
        assert st.get("CORRECT_VIN", sig_sk) is not None


# ═══════════════════════════════════════════════════════════════════════════════
# Payload decode errors
# ═══════════════════════════════════════════════════════════════════════════════

class TestPayloadDecode:
    def test_bad_payload_swallowed_not_raised(self):
        """M6: IngestError must be counted and swallowed, not propagated."""
        event = _make_event()
        event["data"] = "!!!not-valid-base64!!!"
        # Must not raise
        _, _, _, emit = _run(event)
        assert emit.last["LksDataRejected"] == 1

    def test_bad_payload_no_publish(self):
        event = _make_event()
        event["data"] = "aGVsbG8="  # valid base64 but not snappy
        _, _, iot, _ = _run(event)
        assert iot.calls == []

    def test_missing_data_key_counted_not_raised(self):
        """A rule event without a string 'data' is a bad payload: counted, never retried (architect review)."""
        for event in ({"vin": "TESTVIN1", "receivedAt": _RECEIVED_AT},
                      {"vin": "TESTVIN1", "receivedAt": _RECEIVED_AT, "data": 12}):
            _, _, iot, emit = _run(event)
            assert emit.last["LksDataRejected"] == 1
            assert iot.calls == []


# ═══════════════════════════════════════════════════════════════════════════════
# No SYNC item
# ═══════════════════════════════════════════════════════════════════════════════

class TestNoSync:
    def test_no_sync_item_all_rejected(self):
        event = _make_event()
        # No SYNC item in state_seed → plan_message returns rejected blocks
        _, _, _, emit = _run(event, state_seed={})
        assert emit.last["LksDataRejected"] > 0
        assert emit.last["LksValuesWritten"] == 0

    def test_no_sync_item_no_publish(self):
        event = _make_event()
        _, _, iot, _ = _run(event, state_seed={})
        assert iot.calls == []


# ═══════════════════════════════════════════════════════════════════════════════
# Signal conditional writes
# ═══════════════════════════════════════════════════════════════════════════════

class TestSignalWrite:
    def _seed_with_sync(self) -> dict:
        return {("TESTVIN1", lks_items.SYNC_SK): _sync_item()}

    def test_signal_written_on_first_write(self):
        event = _make_event()
        st, _, _, emit = _run(event, state_seed=self._seed_with_sync())
        assert emit.last["LksValuesWritten"] == 1
        assert emit.last["LksValuesStale"] == 0
        sig_sk = lks_items.signal_sk(_SIG_ID)
        item = st.get("TESTVIN1", sig_sk)
        assert item is not None
        assert item[lks_items.F_VALUE] == Decimal("55.5")
        assert item[lks_items.F_VALUE_TYPE] == "double_value"
        assert item[lks_items.F_TEMPLATE] == _TEMPLATE

    def test_stale_signal_not_overwritten(self):
        """M1: Unconditional write lets old value overwrite new one — this test catches it.

        Strategy: seed the table with a *newer* carTimeMs, then send an older message.
        The correct handler counts stale=1 and the newer value persists.
        A mutant without ConditionExpression would overwrite the newer value,
        causing the value assertion below to fail.
        """
        sig_sk = lks_items.signal_sk(_SIG_ID)
        newer_car_time = _CAR_TIME + 10_000
        seed = {
            ("TESTVIN1", lks_items.SYNC_SK): _sync_item(),
            ("TESTVIN1", sig_sk): {
                lks_items.STATE_PK: "TESTVIN1",
                lks_items.STATE_SK: sig_sk,
                "carTimeMs": Decimal(newer_car_time),
                lks_items.F_VALUE: Decimal("99.9"),
                lks_items.F_VALUE_TYPE: "double_value",
            },
        }
        # Send event with an older car time (55.5 at _CAR_TIME, which < newer_car_time).
        event = _make_event(car_time_ms=_CAR_TIME, signals=[(_SIG_ID, "double_value", 55.5)])
        st, _, _, emit = _run(event, state_seed=seed)
        assert emit.last["LksValuesStale"] == 1
        assert emit.last["LksValuesWritten"] == 0
        # Newer value must NOT have been overwritten.
        item = st.get("TESTVIN1", sig_sk)
        assert item[lks_items.F_VALUE] == Decimal("99.9"), (
            "Older value must not overwrite a newer stored value"
        )

    def test_stale_counted(self):
        """M1 secondary: stale metric is incremented, not written."""
        sig_sk = lks_items.signal_sk(_SIG_ID)
        seed = {
            ("TESTVIN1", lks_items.SYNC_SK): _sync_item(),
            ("TESTVIN1", sig_sk): {
                lks_items.STATE_PK: "TESTVIN1",
                lks_items.STATE_SK: sig_sk,
                "carTimeMs": Decimal(_CAR_TIME + 1),
                lks_items.F_VALUE: Decimal("1.0"),
                lks_items.F_VALUE_TYPE: "double_value",
            },
        }
        event = _make_event(car_time_ms=_CAR_TIME)
        _, _, _, emit = _run(event, state_seed=seed)
        assert emit.last["LksValuesStale"] == 1
        assert emit.last["LksValuesWritten"] == 0

    def test_newer_signal_overwrites_older(self):
        """A message with a newer car time replaces the stored value."""
        sig_sk = lks_items.signal_sk(_SIG_ID)
        seed = {
            ("TESTVIN1", lks_items.SYNC_SK): _sync_item(),
            ("TESTVIN1", sig_sk): {
                lks_items.STATE_PK: "TESTVIN1",
                lks_items.STATE_SK: sig_sk,
                "carTimeMs": Decimal(_CAR_TIME - 10_000),
                lks_items.F_VALUE: Decimal("1.0"),
                lks_items.F_VALUE_TYPE: "double_value",
            },
        }
        event = _make_event(car_time_ms=_CAR_TIME, signals=[(_SIG_ID, "double_value", 77.7)])
        st, _, _, emit = _run(event, state_seed=seed)
        assert emit.last["LksValuesWritten"] == 1
        item = st.get("TESTVIN1", sig_sk)
        assert item[lks_items.F_VALUE] == Decimal("77.7")

    def test_signal_name_stored(self):
        """The signal name from the decoder manifest is stored with the value."""
        event = _make_event()
        st, _, _, _ = _run(
            event,
            state_seed={("TESTVIN1", lks_items.SYNC_SK): _sync_item()},
            decoder_names={_MANIFEST: {_SIG_ID: "Vehicle.Speed"}},
        )
        sig_sk = lks_items.signal_sk(_SIG_ID)
        item = st.get("TESTVIN1", sig_sk)
        assert item[lks_items.F_SIGNAL_NAME] == "Vehicle.Speed"


# ═══════════════════════════════════════════════════════════════════════════════
# Bad-value rejection (W1)
# ═══════════════════════════════════════════════════════════════════════════════

class TestBadValueRejection:
    """W1: NaN, ±Inf, 1e300, 1e-200 must be counted in LksDataRejected and skipped.

    Uses a FakeStateTable subclass that enforces DynamoDB's documented Number range
    (non-zero magnitude 1E-130 to 9.99…E+125) and refuses NaN/Inf on every value
    passed to update_item — if a bad value reaches the write, the fake raises
    ValidationException, failing the test even if the LksDataRejected assertion
    is somehow bypassed.

    Mutant: bad-value check removed → update_item is called with the invalid value →
    the range-checking fake raises → test fails (unexpected exception or wrong metric).
    """

    def _make_serialising_table(self, seed=None):
        """Return a FakeStateTable whose update_item validates the DynamoDB Number range.

        Raises ClientError(ValidationException) when a Decimal value is outside
        DynamoDB's documented range (abs in [1E-130, 9.9999...E+125]) or is NaN/Inf.
        Mirrors the real service so a mutant that removes the handler's range guard
        causes update_item to be called with an invalid value and the test fails.
        """
        _ddb_max = Decimal("1E+126")
        _ddb_min = Decimal("1E-130")

        class _RangeCheckTable(FakeStateTable):
            def update_item(self, Key, ExpressionAttributeValues=None, **kwargs):
                for v in (ExpressionAttributeValues or {}).values():
                    if isinstance(v, Decimal):
                        if v.is_nan() or v.is_infinite():
                            raise ClientError(
                                {"Error": {"Code": "ValidationException",
                                           "Message": "NaN or Inf not allowed"}},
                                "UpdateItem",
                            )
                        if not v.is_zero():
                            abs_v = abs(v)
                            if abs_v >= _ddb_max or abs_v < _ddb_min:
                                raise ClientError(
                                    {"Error": {"Code": "ValidationException",
                                               "Message": "Number out of range"}},
                                    "UpdateItem",
                                )
                return super().update_item(
                    Key, ExpressionAttributeValues=ExpressionAttributeValues, **kwargs
                )

        return _RangeCheckTable(seed=seed)

    def _seed(self):
        return {("TESTVIN1", lks_items.SYNC_SK): _sync_item()}

    def _run_bad_value(self, bad_val, field="double_value"):
        """Send one signal with *bad_val* and return (state_table, iot, emit)."""
        msg = _make_lks_data(_SYNC_ID, _CAR_TIME, [(_SIG_ID, field, bad_val)])
        event = {"data": _make_b64(msg), "vin": "TESTVIN1", "receivedAt": _RECEIVED_AT}
        state_table = self._make_serialising_table(seed=self._seed())
        decoder_table = FakeDecoderTable(name_map={_MANIFEST: {_SIG_ID: _FQN}}, vss_units={_MANIFEST: "6.1"})
        iot = FakeIot()
        emit = _MetricsCapture()
        _handler._name_cache.clear()
        handle(
            event,
            state_table=state_table,
            decoder_table=decoder_table,
            iot=iot,
            settings=_default_settings(),
            now_ms=_NOW_MS,
            emit=emit,
        )
        return state_table, iot, emit

    def test_nan_signal_rejected(self):
        _, _, emit = self._run_bad_value(float("nan"))
        assert emit.last["LksDataRejected"] == 1

    def test_pos_inf_signal_rejected(self):
        _, _, emit = self._run_bad_value(float("inf"))
        assert emit.last["LksDataRejected"] == 1

    def test_neg_inf_signal_rejected(self):
        _, _, emit = self._run_bad_value(float("-inf"))
        assert emit.last["LksDataRejected"] == 1

    def test_1e300_signal_rejected(self):
        _, _, emit = self._run_bad_value(1e300)
        assert emit.last["LksDataRejected"] == 1

    def test_1e_neg200_signal_rejected(self):
        _, _, emit = self._run_bad_value(1e-200)
        assert emit.last["LksDataRejected"] == 1

    def test_bad_value_not_written_to_table(self):
        """The rejected signal must not appear in the state table."""
        state_table, _, _ = self._run_bad_value(float("nan"))
        sig_sk = lks_items.signal_sk(_SIG_ID)
        assert state_table.get("TESTVIN1", sig_sk) is None

    def test_good_signal_survives_bad_value(self):
        """Other signals in the same block continue to be processed after a bad one."""
        good_id = 243
        msg = _make_lks_data(
            _SYNC_ID, _CAR_TIME,
            [(_SIG_ID, "double_value", float("nan")), (good_id, "double_value", 42.0)],
        )
        sent_e = _sent_entry(signal_ids=[_SIG_ID, good_id])
        sync_i = {lks_items.F_SENT: {_SYNC_ID: sent_e}}
        seed = {("TESTVIN1", lks_items.SYNC_SK): sync_i}
        event = {"data": _make_b64(msg), "vin": "TESTVIN1", "receivedAt": _RECEIVED_AT}
        state_table = self._make_serialising_table(seed=seed)
        iot = FakeIot()
        emit = _MetricsCapture()
        _handler._name_cache.clear()
        handle(
            event,
            state_table=state_table,
            decoder_table=FakeDecoderTable(
                name_map={_MANIFEST: {_SIG_ID: _FQN, good_id: "Vehicle.TraveledDistance"}},
                vss_units={_MANIFEST: "6.1"},
            ),
            iot=iot,
            settings=_default_settings(),
            now_ms=_NOW_MS,
            emit=emit,
        )
        good_sk = lks_items.signal_sk(good_id)
        assert state_table.get("TESTVIN1", good_sk) is not None, "good signal must still be written"
        assert emit.last["LksDataRejected"] == 1    # only the bad signal counted
        assert emit.last["LksValuesWritten"] == 1   # only the good signal written

    def _run_range_scenario(self, bad_val, field="double_value"):
        """Send *bad_val* and a valid second signal; return (state_table, good_id, emit)."""
        good_id = 243
        msg = _make_lks_data(
            _SYNC_ID, _CAR_TIME,
            [(  _SIG_ID, field, bad_val), (good_id, "double_value", 42.0)],
        )
        sent_e = _sent_entry(signal_ids=[_SIG_ID, good_id])
        seed = {("TESTVIN1", lks_items.SYNC_SK): {lks_items.F_SENT: {_SYNC_ID: sent_e}}}
        event = {"data": _make_b64(msg), "vin": "TESTVIN1", "receivedAt": _RECEIVED_AT}
        state_table = self._make_serialising_table(seed=seed)
        iot = FakeIot()
        emit = _MetricsCapture()
        _handler._name_cache.clear()
        handle(
            event,
            state_table=state_table,
            decoder_table=FakeDecoderTable(
                name_map={_MANIFEST: {_SIG_ID: _FQN, good_id: "Vehicle.TraveledDistance"}},
                vss_units={_MANIFEST: "6.1"},
            ),
            iot=iot,
            settings=_default_settings(),
            now_ms=_NOW_MS,
            emit=emit,
        )
        return state_table, good_id, emit

    def test_1e126_refused_good_signal_stored(self):
        """W1: 1e126 >= upper DDB bound → refused; a co-block good signal is still stored.

        Mutant N3-equivalent: remove the range check → 1e126 reaches update_item →
        range-checking fake raises ValidationException → handler re-raises → test fails.
        """
        state_table, good_id, emit = self._run_range_scenario(1e126)
        assert emit.last["LksDataRejected"] == 1
        assert state_table.get("TESTVIN1", lks_items.signal_sk(_SIG_ID)) is None
        assert state_table.get("TESTVIN1", lks_items.signal_sk(good_id)) is not None

    def test_1e_neg140_refused_good_signal_stored(self):
        """W1: 1e-140 < lower DDB bound → refused; a co-block good signal is still stored."""
        state_table, good_id, emit = self._run_range_scenario(1e-140)
        assert emit.last["LksDataRejected"] == 1
        assert state_table.get("TESTVIN1", lks_items.signal_sk(_SIG_ID)) is None
        assert state_table.get("TESTVIN1", lks_items.signal_sk(good_id)) is not None

    def test_neg_1e_neg140_refused_good_signal_stored(self):
        """W1: -1e-140 (abs below lower DDB bound) → refused; co-block good signal stored."""
        state_table, good_id, emit = self._run_range_scenario(-1e-140)
        assert emit.last["LksDataRejected"] == 1
        assert state_table.get("TESTVIN1", lks_items.signal_sk(_SIG_ID)) is None
        assert state_table.get("TESTVIN1", lks_items.signal_sk(good_id)) is not None

    def test_zero_accepted(self):
        """W1: zero is a valid DynamoDB Number — must be stored, not counted rejected."""
        state_table, _, emit = self._run_range_scenario(0.0)
        assert emit.last["LksDataRejected"] == 0
        assert state_table.get("TESTVIN1", lks_items.signal_sk(_SIG_ID)) is not None

    def test_lower_bound_1e_neg130_accepted(self):
        """1E-130 is DynamoDB's smallest positive Number → stored (pins `<`, not `<=`)."""
        state_table, _, emit = self._run_range_scenario(1e-130)
        assert emit.last["LksDataRejected"] == 0
        assert state_table.get("TESTVIN1", lks_items.signal_sk(_SIG_ID)) is not None

    def test_near_upper_bound_accepted(self):
        """9.99999999999999e125 is inside DynamoDB's range → stored (pins the 1E+126 bound)."""
        state_table, _, emit = self._run_range_scenario(9.99999999999999e125)
        assert emit.last["LksDataRejected"] == 0
        assert state_table.get("TESTVIN1", lks_items.signal_sk(_SIG_ID)) is not None


# ═══════════════════════════════════════════════════════════════════════════════
# TTL (D10)
# ═══════════════════════════════════════════════════════════════════════════════

class TestTtl:
    def test_ttl_includes_retention(self):
        """M3: TTL must be car_time_ms//1000 + retention_days * 86400.

        A mutant that forgets the + retention_s would produce a TTL equal to
        car_time_ms//1000 only, which is in the past for our test timestamp.
        """
        retention_days = 30
        settings = _default_settings(retention_days=retention_days)
        event = _make_event(car_time_ms=_CAR_TIME)
        st, _, _, _ = _run(
            event,
            state_seed={("TESTVIN1", lks_items.SYNC_SK): _sync_item()},
            settings=settings,
        )
        sig_sk = lks_items.signal_sk(_SIG_ID)
        item = st.get("TESTVIN1", sig_sk)
        expected_ttl = (_CAR_TIME // 1000) + retention_days * 86400
        assert item[lks_items.F_TTL] == Decimal(expected_ttl), (
            f"TTL must be car_time_s + retention_s; got {item[lks_items.F_TTL]!r}"
        )

    def test_ttl_uses_car_time_not_received_at(self):
        """TTL epoch is derived from car time, not wall-clock receive time."""
        settings = _default_settings(retention_days=365)
        event = _make_event(car_time_ms=_CAR_TIME, received_at=_NOW_MS + 999_999)
        st, _, _, _ = _run(
            event,
            state_seed={("TESTVIN1", lks_items.SYNC_SK): _sync_item()},
            settings=settings,
        )
        sig_sk = lks_items.signal_sk(_SIG_ID)
        item = st.get("TESTVIN1", sig_sk)
        expected_ttl = (_CAR_TIME // 1000) + 365 * 86400
        assert item[lks_items.F_TTL] == Decimal(expected_ttl)


# ═══════════════════════════════════════════════════════════════════════════════
# Session updates
# ═══════════════════════════════════════════════════════════════════════════════

class TestSession:
    def _seed(self, **session_fields) -> dict:
        base: dict = {("TESTVIN1", lks_items.SYNC_SK): _sync_item()}
        if session_fields:
            session_sk = lks_items.session_sk(_TEMPLATE)
            base[("TESTVIN1", session_sk)] = {
                lks_items.STATE_PK: "TESTVIN1",
                lks_items.STATE_SK: session_sk,
                **session_fields,
            }
        return base

    def test_session_last_data_at_set(self):
        event = _make_event()
        st, _, _, _ = _run(event, state_seed=self._seed())
        sess = st.get("TESTVIN1", lks_items.session_sk(_TEMPLATE))
        assert sess is not None
        assert sess[lks_items.F_LAST_DATA_AT] == Decimal(_RECEIVED_AT)

    def test_session_last_data_car_time_set(self):
        event = _make_event()
        st, _, _, _ = _run(event, state_seed=self._seed())
        sess = st.get("TESTVIN1", lks_items.session_sk(_TEMPLATE))
        assert sess[lks_items.F_LAST_DATA_CAR_TIME] == Decimal(_CAR_TIME)

    def test_session_does_not_move_backward(self):
        """M4: Session times must not regress.

        Seed the session with a *newer* lastDataAt, then deliver an older message.
        The correct handler's ConditionExpression prevents the update.
        A mutant that removes the condition would overwrite the newer time.
        """
        newer_received = _RECEIVED_AT + 5_000
        session_sk = lks_items.session_sk(_TEMPLATE)
        seed = {
            ("TESTVIN1", lks_items.SYNC_SK): _sync_item(),
            ("TESTVIN1", session_sk): {
                lks_items.STATE_PK: "TESTVIN1",
                lks_items.STATE_SK: session_sk,
                lks_items.F_LAST_DATA_AT: Decimal(newer_received),
                lks_items.F_LAST_DATA_CAR_TIME: Decimal(_CAR_TIME + 5_000),
            },
        }
        # Deliver an older message (receivedAt = _RECEIVED_AT < newer_received).
        event = _make_event(received_at=_RECEIVED_AT)
        st, _, _, _ = _run(event, state_seed=seed)
        sess = st.get("TESTVIN1", session_sk)
        assert sess[lks_items.F_LAST_DATA_AT] == Decimal(newer_received), (
            "Session lastDataAt must not move backward"
        )

    def test_session_moves_forward(self):
        """A message with a newer receivedAt advances the session."""
        session_sk = lks_items.session_sk(_TEMPLATE)
        old_received = _RECEIVED_AT - 10_000
        seed = {
            ("TESTVIN1", lks_items.SYNC_SK): _sync_item(),
            ("TESTVIN1", session_sk): {
                lks_items.STATE_PK: "TESTVIN1",
                lks_items.STATE_SK: session_sk,
                lks_items.F_LAST_DATA_AT: Decimal(old_received),
            },
        }
        event = _make_event(received_at=_RECEIVED_AT)
        st, _, _, _ = _run(event, state_seed=seed)
        sess = st.get("TESTVIN1", session_sk)
        assert sess[lks_items.F_LAST_DATA_AT] == Decimal(_RECEIVED_AT)


# ═══════════════════════════════════════════════════════════════════════════════
# Unexpected data metric
# ═══════════════════════════════════════════════════════════════════════════════

class TestUnexpectedData:
    def _seed(self) -> dict:
        return {("TESTVIN1", lks_items.SYNC_SK): _sync_item()}

    def test_no_session_counts_unexpected(self):
        """No watch and no recent snapshot → LksUnexpectedData += 1."""
        event = _make_event()
        _, _, _, emit = _run(event, state_seed=self._seed(), now_ms=_NOW_MS)
        assert emit.last["LksUnexpectedData"] == 1

    def test_active_watch_until_not_unexpected(self):
        """watchUntil + grace >= now → expected."""
        session_sk = lks_items.session_sk(_TEMPLATE)
        seed = {
            ("TESTVIN1", lks_items.SYNC_SK): _sync_item(),
            ("TESTVIN1", session_sk): {
                lks_items.STATE_PK: "TESTVIN1",
                lks_items.STATE_SK: session_sk,
                lks_items.F_WATCH_UNTIL: Decimal(_NOW_MS + 1_000),
            },
        }
        event = _make_event()
        _, _, _, emit = _run(event, state_seed=seed, now_ms=_NOW_MS)
        assert emit.last["LksUnexpectedData"] == 0

    def test_expired_watch_counts_unexpected(self):
        """watchUntil < now (and no recent snapshot) → LksUnexpectedData."""
        session_sk = lks_items.session_sk(_TEMPLATE)
        seed = {
            ("TESTVIN1", lks_items.SYNC_SK): _sync_item(),
            ("TESTVIN1", session_sk): {
                lks_items.STATE_PK: "TESTVIN1",
                lks_items.STATE_SK: session_sk,
                lks_items.F_WATCH_UNTIL: Decimal(_NOW_MS - 60_000),
            },
        }
        event = _make_event()
        _, _, _, emit = _run(event, state_seed=seed, now_ms=_NOW_MS)
        assert emit.last["LksUnexpectedData"] == 1

    def test_recent_snapshot_not_unexpected(self):
        """lastSnapshotAt within the window → expected."""
        settings = _default_settings(snapshot_window_s=60)
        session_sk = lks_items.session_sk(_TEMPLATE)
        seed = {
            ("TESTVIN1", lks_items.SYNC_SK): _sync_item(),
            ("TESTVIN1", session_sk): {
                lks_items.STATE_PK: "TESTVIN1",
                lks_items.STATE_SK: session_sk,
                lks_items.F_LAST_SNAPSHOT_AT: Decimal(_NOW_MS - 30_000),
            },
        }
        event = _make_event()
        _, _, _, emit = _run(event, state_seed=seed, now_ms=_NOW_MS, settings=settings)
        assert emit.last["LksUnexpectedData"] == 0

    def test_old_snapshot_counts_unexpected(self):
        """lastSnapshotAt outside the window (and no active watch) → unexpected."""
        settings = _default_settings(snapshot_window_s=60)
        session_sk = lks_items.session_sk(_TEMPLATE)
        seed = {
            ("TESTVIN1", lks_items.SYNC_SK): _sync_item(),
            ("TESTVIN1", session_sk): {
                lks_items.STATE_PK: "TESTVIN1",
                lks_items.STATE_SK: session_sk,
                lks_items.F_LAST_SNAPSHOT_AT: Decimal(_NOW_MS - 90_000),
            },
        }
        event = _make_event()
        _, _, _, emit = _run(event, state_seed=seed, now_ms=_NOW_MS, settings=settings)
        assert emit.last["LksUnexpectedData"] == 1

    def test_grace_seconds_extend_watch(self):
        """watchUntil < now but watchUntil + grace >= now → expected."""
        settings = _default_settings(watch_grace_s=5_000)
        session_sk = lks_items.session_sk(_TEMPLATE)
        # watchUntil is 3 s before now, grace is 5 s → still expected.
        seed = {
            ("TESTVIN1", lks_items.SYNC_SK): _sync_item(),
            ("TESTVIN1", session_sk): {
                lks_items.STATE_PK: "TESTVIN1",
                lks_items.STATE_SK: session_sk,
                lks_items.F_WATCH_UNTIL: Decimal(_NOW_MS - 3_000),
            },
        }
        event = _make_event()
        _, _, _, emit = _run(event, state_seed=seed, now_ms=_NOW_MS, settings=settings)
        assert emit.last["LksUnexpectedData"] == 0

    def test_expected_check_uses_received_at_not_now_ms(self):
        """W2: expected check compares against receivedAt, not the Lambda clock.

        receivedAt is inside an active watch; now_ms is 2 minutes later (simulating
        a delayed retry or throttle backlog).  The data arrived on time and must NOT
        be counted as unexpected.

        Mutant: check against now_ms → watch_until < now_ms → expected=False →
        LksUnexpectedData == 1, assertion fails → mutant caught.
        """
        received = _RECEIVED_AT
        now = received + 2 * 60 * 1000           # 2 min after receivedAt
        watch_until = received + 1_000            # 1 s after receivedAt (inside window)
        session_sk = lks_items.session_sk(_TEMPLATE)
        seed = {
            ("TESTVIN1", lks_items.SYNC_SK): _sync_item(),
            ("TESTVIN1", session_sk): {
                lks_items.STATE_PK: "TESTVIN1",
                lks_items.STATE_SK: session_sk,
                lks_items.F_WATCH_UNTIL: Decimal(watch_until),
            },
        }
        event = _make_event(received_at=received)
        _, _, _, emit = _run(event, state_seed=seed, now_ms=now)
        assert emit.last["LksUnexpectedData"] == 0, (
            "Data that arrived while the watch was open must not be counted unexpected"
        )

    def test_snapshot_clause_uses_received_at_not_now_ms(self):
        """N1: snapshot clause compares received_at to last_snapshot_at, not now_ms.

        lastSnapshotAt = receivedAt − 30 s, window = 60 s, now_ms = receivedAt + 2 min.
        received_at − last_snapshot_at = 30 s ≤ 60 s → expected → LksUnexpectedData == 0.

        Mutant N1: change to now_ms − last_snapshot_at = 150 s > 60 s → unexpected →
        LksUnexpectedData == 1 → test caught.
        """
        received = _RECEIVED_AT
        now = received + 2 * 60 * 1000             # 2 min after received_at
        last_snapshot = received - 30_000           # 30 s before received_at
        settings = _default_settings(snapshot_window_s=60)
        session_sk = lks_items.session_sk(_TEMPLATE)
        seed = {
            ("TESTVIN1", lks_items.SYNC_SK): _sync_item(),
            ("TESTVIN1", session_sk): {
                lks_items.STATE_PK: "TESTVIN1",
                lks_items.STATE_SK: session_sk,
                lks_items.F_LAST_SNAPSHOT_AT: Decimal(last_snapshot),
            },
        }
        event = _make_event(received_at=received)
        _, _, _, emit = _run(event, state_seed=seed, now_ms=now, settings=settings)
        assert emit.last["LksUnexpectedData"] == 0, (
            "Snapshot 30 s before received_at inside a 60 s window must not be counted "
            "unexpected, even when the Lambda clock is 2 min later (delayed processing)."
        )


# ═══════════════════════════════════════════════════════════════════════════════
# Republish
# ═══════════════════════════════════════════════════════════════════════════════

class TestRepublish:
    def _seed(self) -> dict:
        return {("TESTVIN1", lks_items.SYNC_SK): _sync_item()}

    def test_republish_called_for_accepted_block(self):
        """M5: publish must be called for every accepted block with a known name."""
        event = _make_event()
        _, _, iot, emit = _run(
            event,
            state_seed=self._seed(),
            decoder_names={_MANIFEST: {_SIG_ID: _FQN}},
        )
        assert len(iot.calls) == 1

    def test_republish_topic_format(self):
        event = _make_event(vin="VIN42")
        state_seed = {("VIN42", lks_items.SYNC_SK): _sync_item()}
        _, _, iot, _ = _run(
            event,
            state_seed=state_seed,
            decoder_names={_MANIFEST: {_SIG_ID: _FQN}},
        )
        assert iot.calls[0]["topic"] == f"cms/lks/vehicles/VIN42/last_known_state/{_TEMPLATE}/data"

    def test_republish_qos_1(self):
        event = _make_event()
        _, _, iot, _ = _run(event, state_seed=self._seed())
        assert iot.calls[0]["qos"] == 1

    def test_republish_content_type(self):
        event = _make_event()
        _, _, iot, _ = _run(event, state_seed=self._seed())
        assert iot.calls[0]["contentType"] == "application/octet-stream"

    def test_republish_user_properties(self):
        """userProperties passed to iot.publish() is the list (not a JSON string).

        C1 fix: botocore (jsonvalue header) serialises the list itself.
        Mutant: json.dumps(list) passes a str → json.loads would succeed but
        the assert isinstance(list) below would fail.
        """
        event = _make_event(vin="TESTVIN1")
        _, _, iot, _ = _run(event, state_seed=self._seed())
        props = iot.calls[0]["userProperties"]
        assert isinstance(props, list), f"userProperties must be a list, got {type(props)}"
        assert props[0] == {"vehicleName": "TESTVIN1"}
        assert props[1] == {"stateTemplateName": _TEMPLATE}

    def test_republish_payload_decodes_correctly(self):
        event = _make_event(car_time_ms=_CAR_TIME, signals=[(_SIG_ID, "double_value", 42.0)])
        _, _, iot, _ = _run(
            event,
            state_seed=self._seed(),
            decoder_names={_MANIFEST: {_SIG_ID: "Vehicle.Speed"}},
        )
        parsed = LastKnownState.FromString(iot.calls[0]["payload"])
        assert parsed.time_ms == _CAR_TIME
        names_in_payload = {s.name for s in parsed.signals}
        assert "Vehicle.Speed" in names_in_payload

    def test_no_republish_when_no_names(self):
        """build_republish returns None when names is empty → no publish."""
        event = _make_event()
        _, _, iot, _ = _run(event, state_seed=self._seed(), decoder_names={})
        assert iot.calls == []

    def test_republish_prefix_from_settings(self):
        settings = _default_settings()
        settings.republish_prefix = "custom/prefix/"
        event = _make_event(vin="VIN99")
        state_seed = {("VIN99", lks_items.SYNC_SK): _sync_item()}
        _, _, iot, _ = _run(
            event,
            state_seed=state_seed,
            decoder_names={_MANIFEST: {_SIG_ID: _FQN}},
            settings=settings,
        )
        assert iot.calls[0]["topic"].startswith("custom/prefix/")

    def test_user_properties_botocore_serialization(self):
        """C1: botocore serialises the user_properties list as base64(json.dumps(list)).

        Runs the real botocore serialiser offline via a before-send hook; no network
        call is made.  The hook captures the HTTP request headers and returns a stub
        AWSResponse so handle() completes normally.

        Mutant: user_properties passed as json.dumps(list) (a string) →
        botocore double-encodes it → decoded header is a JSON string, not a list →
        assertion fails → mutant caught.
        """
        captured: dict = {}

        # botocore.AWSResponse.content calls raw.stream(); provide a minimal stub.
        class _StubRaw:
            def stream(self, **kwargs):
                yield b"{}"

        def _intercept(request, **kwargs):
            captured["headers"] = dict(request.headers)
            return AWSResponse(
                request.url,
                200,
                {"content-type": "application/json"},
                _StubRaw(),
            )

        iot_client = boto3.client(
            "iot-data",
            region_name="us-west-2",
            endpoint_url="https://example.invalid",
            aws_access_key_id="x",
            aws_secret_access_key="x",
        )
        iot_client.meta.events.register("before-send.iot-data.Publish", _intercept)

        event = _make_event(vin="VIN1")
        state_seed = {("VIN1", lks_items.SYNC_SK): _sync_item()}
        _handler._name_cache.clear()
        handle(
            event,
            state_table=FakeStateTable(seed=state_seed),
            decoder_table=FakeDecoderTable(name_map={_MANIFEST: {_SIG_ID: _FQN}}, vss_units={_MANIFEST: "6.1"}),
            iot=iot_client,
            settings=_default_settings(),
            now_ms=_NOW_MS,
            emit=_MetricsCapture(),
        )

        assert "headers" in captured, "before-send hook not fired — iot.publish was not called"
        header_val = captured["headers"].get("x-amz-mqtt5-user-properties")
        assert header_val is not None, "x-amz-mqtt5-user-properties header absent from request"
        decoded = json.loads(base64.b64decode(header_val))
        assert decoded == [{"vehicleName": "VIN1"}, {"stateTemplateName": _TEMPLATE}]


# ═══════════════════════════════════════════════════════════════════════════════
# Decoder manifest cache
# ═══════════════════════════════════════════════════════════════════════════════

class TestDecoderCache:
    def test_names_cached_across_calls(self):
        """The decoder table is queried once per manifest per Lambda lifetime."""

        class CountingDecoderTable(FakeDecoderTable):
            query_count = 0

            def query(self, **kwargs):
                CountingDecoderTable.query_count += 1
                return super().query(**kwargs)

        _handler._name_cache.clear()
        CountingDecoderTable.query_count = 0

        decoder_table = CountingDecoderTable(name_map={_MANIFEST: {_SIG_ID: _FQN}}, vss_units={_MANIFEST: "6.1"})
        state_seed = {("TESTVIN1", lks_items.SYNC_SK): _sync_item()}
        settings = _default_settings()
        emit = _MetricsCapture()

        for received in (_RECEIVED_AT, _RECEIVED_AT + 1_000):
            event = _make_event(received_at=received, car_time_ms=received - 500)
            handle(
                event,
                state_table=FakeStateTable(seed=state_seed),
                decoder_table=decoder_table,
                iot=FakeIot(),
                settings=settings,
                now_ms=_NOW_MS,
                emit=emit,
            )

        assert CountingDecoderTable.query_count == 1, (
            f"Expected 1 decoder query (cached); got {CountingDecoderTable.query_count}"
        )

    def test_at_fallback_uses_base_manifest(self):
        """If manifest_id contains '@' and query returns empty, try the base.

        Signal 56 has no conversions-6.1.json entry: a fallback's units are unknown, so a converted ID (66) would be
        dropped (spec 2026-12-07 D11, review R2; test_vss_units.test_versioned_fallback_is_unknown)."""
        manifest_with_at = "manifest-v1@abc123"
        base_manifest = "manifest-v1"
        decoder_names = {base_manifest: {_UNCONVERTED_ID: "Vehicle.Speed"}}

        entry = _sent_entry(manifest=manifest_with_at, signal_ids=[_UNCONVERTED_ID])
        sync_id = "lks:vehicle-status@3d1cc3c88578"
        entry[lks_items.SENT_TEMPLATE] = "vehicle-status"
        sync = {lks_items.F_SENT: {sync_id: entry}}
        state_seed = {("TESTVIN1", lks_items.SYNC_SK): sync}

        event = _make_event(sync_id=sync_id, signals=[(_UNCONVERTED_ID, "double_value", 55.5)])
        _, _, iot, emit = _run(
            event,
            state_seed=state_seed,
            decoder_names=decoder_names,
        )
        # Names were resolved via the base, so republish happened.
        assert len(iot.calls) == 1


# ═══════════════════════════════════════════════════════════════════════════════
# EMF emit
# ═══════════════════════════════════════════════════════════════════════════════

class TestEmit:
    def test_emit_called_once(self):
        event = _make_event()
        _, _, _, emit = _run(event)
        assert len(emit.calls) == 1

    def test_emit_called_on_invalid_vin(self):
        event = _make_event()
        event["vin"] = ""
        _, _, _, emit = _run(event)
        assert len(emit.calls) == 1

    def test_emit_all_metric_keys_present(self):
        event = _make_event()
        _, _, _, emit = _run(
            event,
            state_seed={("TESTVIN1", lks_items.SYNC_SK): _sync_item()},
        )
        for name in ("LksDataRejected", "LksUnexpectedData", "LksValuesWritten", "LksValuesStale"):
            assert name in emit.last, f"Missing metric key {name!r}"


# ═══════════════════════════════════════════════════════════════════════════════
# Architect review additions (T2.2b)
# ═══════════════════════════════════════════════════════════════════════════════

class TestArchitectReview:
    def _seed(self) -> dict:
        return {("TESTVIN1", lks_items.SYNC_SK): _sync_item()}

    def test_future_car_time_refused(self):
        """A car clock 10 min ahead would pin values; the message is refused and nothing is written."""
        ok_state, _, _, _ = _run(_make_event(), state_seed=self._seed())
        assert ok_state.get("TESTVIN1", lks_items.signal_sk(_SIG_ID)) is not None  # control leg
        event = _make_event(car_time_ms=_RECEIVED_AT + 10 * 60 * 1000)
        state, _, iot, emit = _run(event, state_seed=self._seed())
        assert state.get("TESTVIN1", lks_items.signal_sk(_SIG_ID)) is None
        assert iot.calls == []
        assert emit.last["LksDataRejected"] == 1

    def test_car_time_within_skew_accepted(self):
        event = _make_event(car_time_ms=_RECEIVED_AT + 60 * 1000)
        state, _, _, _ = _run(event, state_seed=self._seed())
        assert state.get("TESTVIN1", lks_items.signal_sk(_SIG_ID)) is not None

    def test_car_time_at_bound_accepted(self):
        """W4: car time exactly MAX_FUTURE_SKEW_MS (5 min) ahead of receivedAt → accepted.

        Catches mutants that tighten the bound below 5 min — for example changing the
        comparison from ``>`` to ``>=``, or reducing MAX_FUTURE_SKEW_MS — which would
        cause a 5-min-ahead car time to be wrongly refused.  The symmetric test
        (test_car_time_just_over_bound_refused) catches the loosening direction.
        """
        event = _make_event(car_time_ms=_RECEIVED_AT + 5 * 60 * 1000)
        state, _, _, emit = _run(event, state_seed=self._seed())
        assert state.get("TESTVIN1", lks_items.signal_sk(_SIG_ID)) is not None, (
            "car_time = receivedAt + 5 min must be accepted (at the bound, not over)"
        )
        assert emit.last["LksDataRejected"] == 0

    def test_car_time_just_over_bound_refused(self):
        """W4: car time 1 ms past MAX_FUTURE_SKEW_MS → refused.

        Mutant: bound 5 → 6 min → 5 min + 1 ms is now inside the new bound →
        message accepted → signal written → LksDataRejected == 0, but test asserts 1 →
        mutant caught.
        """
        event = _make_event(car_time_ms=_RECEIVED_AT + 5 * 60 * 1000 + 1)
        state, _, iot, emit = _run(event, state_seed=self._seed())
        assert state.get("TESTVIN1", lks_items.signal_sk(_SIG_ID)) is None, (
            "car_time = receivedAt + 5 min + 1 ms must be refused (over the bound)"
        )
        assert iot.calls == []
        assert emit.last["LksDataRejected"] == 1

    def test_base_name_fallback_not_cached_under_versioned_id(self):
        """Names found only under the base manifest name are used but not cached for the versioned ID.

        Uses unconverted signal 56: the fallback's units are unknown, so a converted ID would be dropped (R2)."""
        sid = _UNCONVERTED_ID
        versioned = "manifest-v1@0123456789ab"
        seed = {("TESTVIN1", lks_items.SYNC_SK): _sync_item({_SYNC_ID: _sent_entry(manifest=versioned,
                                                                                     signal_ids=[sid])})}
        event = _make_event(signals=[(sid, "double_value", 55.5)])
        state, _, _, _ = _run(event, state_seed=seed, decoder_names={"manifest-v1": {sid: _FQN}})
        assert state.get("TESTVIN1", lks_items.signal_sk(sid))[lks_items.F_SIGNAL_NAME] == _FQN
        assert versioned not in _handler._name_cache
        # Once the exact snapshot exists, it wins (_run clears the cache between runs).
        state, _, _, _ = _run(event, state_seed=seed,
                              decoder_names={versioned: {sid: "Vehicle.SpeedExact"}, "manifest-v1": {sid: _FQN}})
        assert state.get("TESTVIN1", lks_items.signal_sk(sid))[lks_items.F_SIGNAL_NAME] == "Vehicle.SpeedExact"

    def test_session_item_gets_ttl(self):
        state, _, _, _ = _run(_make_event(), state_seed=self._seed())
        session = state.get("TESTVIN1", lks_items.session_sk(_TEMPLATE))
        assert int(session[lks_items.F_TTL]) == _RECEIVED_AT // 1000 + 7 * 86400
