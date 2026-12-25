# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The VSS 6.1 units marker on LKS SIGNAL# items (spec 2026-12-07-vss-6-1-signal-alignment D11, review g3d4b cycle 2 W1).

The release's ingest sets ``vssUnits`` = ``"6.1"`` (a DynamoDB String) on an item in the same update as a value in VSS
6.1 units, and removes it with a value that is not (a retired wire ID's unconverted old-snapshot sample, remap off).
main_api reads LKS units by this marker, not by ``receivedAt`` (the LKS stack deploys before the switch is recorded).
The write stays conditional on a newer ``carTimeMs``: a stale sample changes neither the value nor the marker.

Run: python3 -m pytest -q services/lks_ingest/tests/test_vss_units_marker.py

Mutation guards (coder, 2026-12-11), each run and caught, then edited back:
  MK1 marker dropped from the VSS write path (``units_clause = ""``, no ``:vssu``)   -> every test_marked_* FAILS
  MK2 marker set on the not-VSS path too (``_stored_in_vss_units`` always True)
        -> test_retired_wire_id_unconverted_is_unmarked, test_unmarked_overwrite_removes_marker FAIL
  MK3 marker without REMOVE on the not-VSS path (``units_clause = ""``)          -> test_unmarked_overwrite_removes_marker FAILS
  MK4 marker value "6.1" -> True (any truthy)                                     -> test_marker_is_the_string_6_1 FAILS
"""
from __future__ import annotations

import os
import re
import sys
from decimal import Decimal

import pytest

_SERVICES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_LKS_INGEST = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for _p in (_SERVICES, _LKS_INGEST):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import retired_ids  # noqa: E402
from _shared import lks_items  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_handler import _BASE_MANIFEST, _CAR_TIME, _MANIFEST, FakeStateTable, _make_event, _run  # noqa: E402
from test_vss_units import _VIN, _seed  # noqa: E402

_POWER, _COOLANT, _UNLISTED = 267, 257, 56
_RETIRED_COOLANT = 50      # retired into 257 (retired-ids-6.1.json); no conversion of its own
_SEAT_RETIRED = 190        # retired into 189, a value-map ID
_NAMES = {_POWER: "Vehicle.P", _COOLANT: "Vehicle.C", _UNLISTED: "Vehicle.U", _RETIRED_COOLANT: "Vehicle.OBD.C",
          _SEAT_RETIRED: "Vehicle.Seat", 140: "Vehicle.Lights"}


def _item(st, sid):
    return st.get(_VIN, lks_items.signal_sk(sid))


def _marker(st, sid):
    return _item(st, sid).get(lks_items.F_VSS_UNITS, "<absent>")


def _go(signals, units, manifest=_MANIFEST, seed=None, car_time_ms=_CAR_TIME):
    state = _seed([sid for sid, _, _ in signals], manifest)
    state.update(seed or {})
    st, _, _, emit = _run(_make_event(signals=signals, car_time_ms=car_time_ms), state_seed=state,
                          decoder_names={manifest: _NAMES}, vss_units={manifest: units} if units != "none" else {})
    return st, emit


@pytest.fixture(autouse=True)
def _remap_off(monkeypatch):
    monkeypatch.delenv(retired_ids.REMAP_ENV, raising=False)   # the stack's default (RETIRED_ID_REMAP=false)


# ── Every VSS write path marks the item ───────────────────────────────────────

def test_marked_new_snapshot():
    st, _ = _go([(_POWER, "double_value", 50_000.0), (_UNLISTED, "double_value", 5.0)], "6.1")
    assert _marker(st, _POWER) == "6.1" and _marker(st, _UNLISTED) == "6.1"


def test_marked_old_snapshot_converted():
    st, _ = _go([(_POWER, "double_value", 50.0), (_COOLANT, "uint8_value", 212), (_UNLISTED, "double_value", 5.0)],
                None)
    assert _item(st, _POWER)[lks_items.F_VALUE] == Decimal("50000.0")
    assert _marker(st, _POWER) == "6.1" and _marker(st, _COOLANT) == "6.1" and _marker(st, _UNLISTED) == "6.1"


def test_marked_bare_base_converted():
    st, _ = _go([(_POWER, "double_value", 50.0)], None, manifest=_BASE_MANIFEST)
    assert _item(st, _POWER)[lks_items.F_VALUE] == Decimal("50000.0") and _marker(st, _POWER) == "6.1"


@pytest.mark.parametrize("units", [None, "6.1"])
def test_marked_value_mapped(units):
    st, _ = _go([(140, "uint32_value", 2), (_SEAT_RETIRED, "double_value", 2.0)], units)
    assert _item(st, 140)[lks_items.F_VALUE] == "BEAM" and _marker(st, 140) == "6.1"
    assert _item(st, _SEAT_RETIRED)[lks_items.F_VALUE] == Decimal("67.0") and _marker(st, _SEAT_RETIRED) == "6.1"


def test_marked_retired_remapped_and_converted(monkeypatch):
    monkeypatch.setenv(retired_ids.REMAP_ENV, "true")
    st, _ = _go([(_RETIRED_COOLANT, "double_value", 212.0)], None)
    assert abs(float(_item(st, _COOLANT)[lks_items.F_VALUE]) - 100.0) < 1e-9 and _marker(st, _COOLANT) == "6.1"


def test_marked_overwrites_older_unmarked_item():
    """An item stored by the old ingest (no marker) is marked by the release's newer write."""
    old = {(_VIN, lks_items.signal_sk(_POWER)): {lks_items.STATE_PK: _VIN, lks_items.STATE_SK: lks_items.signal_sk(_POWER),
                                                 "carTimeMs": Decimal(_CAR_TIME - 1), lks_items.F_VALUE: Decimal("50")}}
    st, emit = _go([(_POWER, "double_value", 50_000.0)], "6.1", seed=old)
    assert emit.last["LksValuesWritten"] == 1 and _marker(st, _POWER) == "6.1"


def test_marker_is_the_string_6_1():
    st, _ = _go([(_POWER, "double_value", 1.0)], "6.1")
    marker = _item(st, _POWER)[lks_items.F_VSS_UNITS]
    assert type(marker) is str and marker == "6.1" == lks_items.VSS_UNITS_MARKER


# ── The not-VSS sample is unmarked ────────────────────────────────────────────

@pytest.mark.parametrize("units", [None, "none"])
def test_retired_wire_id_unconverted_is_unmarked(units):
    """Remap off, old or unknown snapshot: 50 keeps its wire ID and its °F value; main_api must see it as old units."""
    st, _ = _go([(_RETIRED_COOLANT, "double_value", 212.0)], units)
    assert _item(st, _RETIRED_COOLANT)[lks_items.F_VALUE] == Decimal("212.0")
    assert _marker(st, _RETIRED_COOLANT) == "<absent>"


def test_retired_wire_id_new_snapshot_is_marked():
    st, _ = _go([(_RETIRED_COOLANT, "double_value", 100.0)], "6.1")
    assert _marker(st, _RETIRED_COOLANT) == "6.1"


def test_unmarked_overwrite_removes_marker():
    sk = lks_items.signal_sk(_RETIRED_COOLANT)
    seed = {(_VIN, sk): {lks_items.STATE_PK: _VIN, lks_items.STATE_SK: sk, "carTimeMs": Decimal(_CAR_TIME - 1),
                         lks_items.F_VALUE: Decimal("100"), lks_items.F_VSS_UNITS: "6.1"}}
    st, emit = _go([(_RETIRED_COOLANT, "double_value", 212.0)], None, seed=seed)
    assert emit.last["LksValuesWritten"] == 1
    assert _item(st, _RETIRED_COOLANT)[lks_items.F_VALUE] == Decimal("212.0")
    assert _marker(st, _RETIRED_COOLANT) == "<absent>"


# ── The newer-carTimeMs condition still holds ─────────────────────────────────

@pytest.mark.parametrize("stored_marker", ["6.1", None])
def test_stale_sample_changes_neither_value_nor_marker(stored_marker):
    sk = lks_items.signal_sk(_POWER)
    newer = {lks_items.STATE_PK: _VIN, lks_items.STATE_SK: sk, "carTimeMs": Decimal(_CAR_TIME + 10_000),
             lks_items.F_VALUE: Decimal("99")}
    if stored_marker is not None:
        newer[lks_items.F_VSS_UNITS] = stored_marker
    st, emit = _go([(_POWER, "double_value", 50.0)], "6.1", seed={(_VIN, sk): newer})
    assert emit.last["LksValuesStale"] == 1 and emit.last["LksValuesWritten"] == 0
    assert _item(st, _POWER)[lks_items.F_VALUE] == Decimal("99")
    assert _marker(st, _POWER) == (stored_marker if stored_marker is not None else "<absent>")


class _Recording(FakeStateTable):
    def __init__(self, seed=None):
        super().__init__(seed)
        self.signal_updates: list[dict] = []

    def update_item(self, **kwargs):
        if kwargs["Key"][lks_items.STATE_SK].startswith(lks_items.SIGNAL_SK_PREFIX):
            self.signal_updates.append(kwargs)
        return super().update_item(**kwargs)


@pytest.mark.parametrize("sid,units", [(_POWER, "6.1"), (_RETIRED_COOLANT, None)])
def test_expression_is_valid_and_condition_unchanged(sid, units, monkeypatch):
    """Both branches: the condition is the carTimeMs one, and every placeholder is used (DynamoDB rejects unused
    ExpressionAttributeNames/Values), and every used placeholder is defined."""
    import test_handler
    rec = _Recording
    monkeypatch.setattr(test_handler, "FakeStateTable", rec)
    holder: list = []
    orig_init = rec.__init__

    def _init(self, seed=None):
        orig_init(self, seed)
        holder.append(self)
    monkeypatch.setattr(rec, "__init__", _init)
    _go([(sid, "double_value", 1.0)], units)
    (call,) = holder[0].signal_updates
    assert call["ConditionExpression"] == "attribute_not_exists(carTimeMs) OR carTimeMs < :t"
    text = call["UpdateExpression"] + " " + call["ConditionExpression"]
    used_names, used_values = set(re.findall(r"#\w+", text)), set(re.findall(r":\w+", text))
    assert used_names == set(call["ExpressionAttributeNames"])
    assert used_values == set(call["ExpressionAttributeValues"])
