# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""VSS 6.1 unit conversion at LKS ingest (spec 2026-12-07-vss-6-1-signal-alignment D11, T3.10).

A sample decoded by an old manifest snapshot (a MANIFEST item without ``vssUnits = "6.1"``, or a bare-base sync ID:
the pin) is converted to its 6.1 unit (``x -> factor * x + offset`` from ``conversions-6.1.json``) before it is
stored or republished; a new snapshot's sample is stored as decoded. A retired ID is re-IDed first (D10) and then
converted with its canonical's entry.

Mutation guards:
  M-UNITS-OFF       ``_convert_signals`` returns its input (conversion off)
        → test_267_kw_old_equals_w_new, test_257_fahrenheit_to_celsius, test_retired_id_mapped_and_converted,
          test_bare_base_without_marker_is_old FAIL
  M-UNITS-NEW-CONVERTED  the ``if new_units: return signals`` branch removed (new snapshot converted)
        → test_267_kw_old_equals_w_new, test_new_snapshot_unchanged FAIL
  M-UNITS-MISSING-NEW  a MANIFEST item without ``vssUnits`` read as new
        → test_missing_marker_is_old FAIL
  M-UNITS-NO-MANIFEST-OLD  ``_get_snapshot`` answers False (cached) for names without a MANIFEST item (review W1)
        → test_names_without_manifest_are_unknown FAIL
  M-UNITS-BASE-MARKED-NEW  ``_get_snapshot`` returns a bare-base ID's own marker instead of the pin (review W2)
        → test_bare_base_with_marker_is_still_old FAIL
  M-UNITS-FALLBACK-OLD  ``_get_snapshot``'s fallback returns False (old) instead of None (review R2)
        → test_versioned_fallback_is_unknown, test_versioned_with_no_snapshot_is_unknown FAIL
  M-UNITS-UNKNOWN-OLD  ``_convert_signals`` converts instead of dropping when new_units is None
        → test_versioned_fallback_is_unknown, test_versioned_with_no_snapshot_is_unknown FAIL
  M-UNITS-UNKNOWN-NEW  ``_convert_signals`` returns its input when new_units is None (``if new_units is not False: return signals``)
        → test_versioned_fallback_is_unknown, test_versioned_with_no_snapshot_is_unknown FAIL
"""
from __future__ import annotations

import json
import math
import os
import sys
from decimal import Decimal

import pytest
from botocore.exceptions import ClientError

_SERVICES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_LKS_INGEST = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for _p in (_SERVICES, _LKS_INGEST):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import handler as _handler  # noqa: E402
import retired_ids  # noqa: E402
import vss_units  # noqa: E402
from _shared import lks_items  # noqa: E402
from last_known_state_message_pb2 import LastKnownState  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_handler import (  # noqa: E402
    _BASE_MANIFEST,
    _MANIFEST,
    _NOW_MS,
    _SYNC_ID,
    FakeDecoderTable,
    FakeIot,
    FakeStateTable,
    _default_settings,
    _make_event,
    _MetricsCapture,
    _run,
    _sent_entry,
    _sync_item,
)

_REPO = os.path.abspath(os.path.join(_SERVICES, ".."))
_VIN = "TESTVIN1"
_POWER, _COOLANT = 267, 257


def _seed(signal_ids, manifest: str = _MANIFEST) -> dict:
    return {(_VIN, lks_items.SYNC_SK): _sync_item({_SYNC_ID: _sent_entry(signal_ids=signal_ids, manifest=manifest)})}


def _stored(st, sid):
    item = st.get(_VIN, lks_items.signal_sk(sid))
    return None if item is None else (item[lks_items.F_VALUE], item[lks_items.F_VALUE_TYPE])


def _republished(iot) -> dict:
    msg = LastKnownState()
    msg.ParseFromString(iot.calls[-1]["payload"])
    return {s.name: getattr(s, s.WhichOneof("SignalValue")) for s in msg.signals}


# ── The bundled table ─────────────────────────────────────────────────────────

def test_bundled_copy_is_byte_equal_to_config():
    with open(os.path.join(_REPO, "deployment/config/vss/conversions-6.1.json"), "rb") as a, \
            open(vss_units.RESOURCE, "rb") as b:
        assert a.read() == b.read()


def test_bundled_table_loads_every_entry():
    with open(vss_units.RESOURCE, encoding="utf-8") as fh:
        raw = json.load(fh)
    assert set(vss_units.CONVERSIONS) == {int(k) for k in raw}
    assert vss_units.CONVERSIONS[_POWER] == vss_units.Conversion("kW", "W", 1000.0, 0.0)
    assert vss_units.to_unit(_COOLANT) == "Celsius"
    assert vss_units.to_unit(9_999) is None


_GOOD = {"from_unit": "kW", "to_unit": "W", "factor": 1000.0, "offset": 0.0}


@pytest.mark.parametrize("bad", [
    {"267": {**_GOOD, "factor": "1000"}},
    {"267": {**_GOOD, "factor": 0}},
    {"267": {**_GOOD, "factor": True}},
    {"267": {**_GOOD, "offset": float("nan")}},
    {"267": {k: v for k, v in _GOOD.items() if k != "offset"}},
    {"267": {**_GOOD, "to_unit": ""}},
    {"267": {k: v for k, v in _GOOD.items() if k != "from_unit"}},
    {"x267": _GOOD},
    {"267": [1000.0, 0.0]},
    {},
])
def test_load_refuses_bad_entry(tmp_path, bad):
    """One bad entry refuses the whole file (fail closed: an identity fallback would store old units as 6.1)."""
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"55": {**_GOOD}, **bad}))
    if not bad:
        p.write_text("{}")
    with pytest.raises(ValueError):
        vss_units.load(str(p))


def test_load_refuses_missing_or_garbled_file(tmp_path):
    with pytest.raises(OSError):
        vss_units.load(str(tmp_path / "missing.json"))
    (tmp_path / "g.json").write_text("{not json")
    with pytest.raises(ValueError):
        vss_units.load(str(tmp_path / "g.json"))


def test_convert_numbers_only():
    assert vss_units.convert(_POWER, 50) == 50_000.0
    assert vss_units.convert(_POWER, 50.0) == 50_000.0
    assert math.isclose(vss_units.convert(_COOLANT, 212.0), 100.0)
    assert vss_units.convert(_POWER, True) is True
    assert vss_units.convert(_POWER, "50") == "50"
    assert vss_units.convert(9_999, 50.0) == 50.0


# ── Handler: old vs new snapshot ──────────────────────────────────────────────

def test_267_kw_old_equals_w_new():
    """50 kW decoded by an old snapshot is stored as the same value as 50,000 W decoded by a new one."""
    old_st, _, old_iot, _ = _run(_make_event(signals=[(_POWER, "double_value", 50.0)]), state_seed=_seed([_POWER]),
                                 decoder_names={_MANIFEST: {_POWER: "Vehicle.Powertrain.TractionBattery.Power"}},
                                 vss_units={_MANIFEST: None})
    new_st, _, new_iot, _ = _run(_make_event(signals=[(_POWER, "double_value", 50_000.0)]),
                                 state_seed=_seed([_POWER]),
                                 decoder_names={_MANIFEST: {_POWER: "Vehicle.Powertrain.TractionBattery.Power"}},
                                 vss_units={_MANIFEST: "6.1"})
    assert _stored(old_st, _POWER) == (Decimal("50000.0"), "double_value")
    assert _stored(old_st, _POWER) == _stored(new_st, _POWER)
    assert _republished(old_iot) == _republished(new_iot) == {"Vehicle.Powertrain.TractionBattery.Power": 50_000.0}


def test_257_fahrenheit_to_celsius():
    st, _, iot, _ = _run(_make_event(signals=[(_COOLANT, "double_value", 212.0)]), state_seed=_seed([_COOLANT]),
                         decoder_names={_MANIFEST: {_COOLANT: "Vehicle.Coolant"}}, vss_units={_MANIFEST: None})
    value, vtype = _stored(st, _COOLANT)
    assert vtype == "double_value" and math.isclose(float(value), 100.0)
    assert math.isclose(_republished(iot)["Vehicle.Coolant"], 100.0)


def test_integer_field_converted_to_double():
    """32 °F on a uint8 field is 0 °C; -40 °F on an int16 field is -40 °C (a converted sample is a double)."""
    st, _, _, _ = _run(_make_event(signals=[(_COOLANT, "uint8_value", 32)]), state_seed=_seed([_COOLANT]),
                       decoder_names={_MANIFEST: {_COOLANT: "Vehicle.Coolant"}}, vss_units={_MANIFEST: None})
    value, vtype = _stored(st, _COOLANT)
    assert vtype == "double_value" and abs(float(value)) < 1e-9
    st, _, iot, _ = _run(_make_event(signals=[(_COOLANT, "int16_value", -40)]), state_seed=_seed([_COOLANT]),
                         decoder_names={_MANIFEST: {_COOLANT: "Vehicle.Coolant"}}, vss_units={_MANIFEST: None})
    assert math.isclose(float(_stored(st, _COOLANT)[0]), -40.0)
    assert math.isclose(_republished(iot)["Vehicle.Coolant"], -40.0)


def test_new_snapshot_unchanged():
    st, _, _, _ = _run(_make_event(signals=[(_COOLANT, "uint8_value", 90)]), state_seed=_seed([_COOLANT]),
                       decoder_names={_MANIFEST: {_COOLANT: "Vehicle.Coolant"}}, vss_units={_MANIFEST: "6.1"})
    assert _stored(st, _COOLANT) == (Decimal(90), "uint8_value")


def test_non_numeric_and_unlisted_unchanged_on_old_snapshot():
    st, _, _, _ = _run(_make_event(signals=[(_POWER, "string_value", "50"), (66_000, "double_value", 5.0)]),
                       state_seed=_seed([_POWER, 66_000]),
                       decoder_names={_MANIFEST: {_POWER: "Vehicle.P", 66_000: "Vehicle.X"}}, vss_units={_MANIFEST: None})
    assert _stored(st, _POWER) == ("50", "string_value")
    assert _stored(st, 66_000) == (Decimal("5.0"), "double_value")


@pytest.mark.parametrize("marker", [None, "6.0", "", 6.1])
def test_missing_marker_is_old(marker):
    """A MANIFEST item without vssUnits, or with any value but the string "6.1": old (converted). (No MANIFEST item
    at all is unknown: test_names_without_manifest_are_unknown.)"""
    units = {_MANIFEST: marker}
    st, _, _, _ = _run(_make_event(signals=[(_POWER, "double_value", 50.0)]), state_seed=_seed([_POWER]),
                       decoder_names={_MANIFEST: {_POWER: "Vehicle.P"}}, vss_units=units)
    assert _stored(st, _POWER) == (Decimal("50000.0"), "double_value")


@pytest.mark.parametrize("base_marker", [None, "6.1"])
def test_versioned_fallback_is_unknown(base_marker):
    """Review R2: a versioned sync ID with no snapshot of its own falls back to the base's names, which are not this
    sync ID's MANIFEST, so the units are unknown whatever the base's marker: converted IDs are dropped, the rest kept
    (with the base's names) and nothing is cached."""
    versioned = f"{_BASE_MANIFEST}@20261211"
    units = {} if base_marker is None else {_BASE_MANIFEST: base_marker}
    st, _, _, _ = _run(_make_event(signals=[(_POWER, "double_value", 50.0), (56, "double_value", 2000.0)]),
                       state_seed=_seed([_POWER, 56], versioned),
                       decoder_names={_BASE_MANIFEST: {_POWER: "Vehicle.P", 56: "Vehicle.R"}}, vss_units=units)
    assert _stored(st, _POWER) is None
    assert _stored(st, 56) == (Decimal("2000.0"), "double_value")
    assert st.get(_VIN, lks_items.signal_sk(56))[lks_items.F_SIGNAL_NAME] == "Vehicle.R"
    assert versioned not in _handler._name_cache


def test_versioned_with_no_snapshot_is_unknown():
    """Neither the versioned nor the base partition has anything: unknown, converted IDs dropped."""
    st, _, _, _ = _run(_make_event(signals=[(_POWER, "double_value", 50.0), (56, "double_value", 2000.0)]),
                       state_seed=_seed([_POWER, 56], f"{_BASE_MANIFEST}@gone"), decoder_names={}, vss_units={})
    assert _stored(st, _POWER) is None
    assert _stored(st, 56) == (Decimal("2000.0"), "double_value")


@pytest.mark.parametrize("units", [{}, {_BASE_MANIFEST: None}])
def test_bare_base_without_marker_is_old(units):
    """A bare-base manifest ID (no '@') without the marker, or with no MANIFEST item, is old units: converted (the
    pin; the Java reader answers OLD without reading)."""
    st, _, _, _ = _run(_make_event(signals=[(_POWER, "double_value", 50.0)]),
                       state_seed=_seed([_POWER], _BASE_MANIFEST),
                       decoder_names={_BASE_MANIFEST: {_POWER: "Vehicle.P"}}, vss_units=units)
    assert _stored(st, _POWER) == (Decimal("50000.0"), "double_value")


def test_bare_base_with_marker_is_still_old():
    """Review W2: a bare-base ID whose MANIFEST carries vssUnits = "6.1" is still old (the pin, not the marker):
    _get_snapshot answers False and the 50 kW sample is stored as 50,000 W."""
    base = "retired-base-v1"
    _handler._name_cache.clear()
    dt = FakeDecoderTable(name_map={base: {_POWER: "Vehicle.P"}}, vss_units={base: "6.1"})
    assert _handler._get_snapshot(dt, base) == ({_POWER: "Vehicle.P"}, False)
    st, _, _, _ = _run(_make_event(signals=[(_POWER, "double_value", 50.0)]), state_seed=_seed([_POWER], base),
                       decoder_names={base: {_POWER: "Vehicle.P"}}, vss_units={base: "6.1"})
    assert _stored(st, _POWER) == (Decimal("50000.0"), "double_value")


def test_retired_id_mapped_and_converted(monkeypatch):
    """D10 then D11: wire ID 50 (retired) becomes 257 and is converted with 257's °F → °C entry."""
    monkeypatch.setenv(retired_ids.REMAP_ENV, "true")
    assert retired_ids.RETIRED_TO_CANONICAL[50] == _COOLANT and 50 not in vss_units.CONVERSIONS
    st, _, _, _ = _run(_make_event(signals=[(50, "double_value", 212.0)]), state_seed=_seed([50]),
                       decoder_names={_MANIFEST: {50: "Vehicle.OBD.CoolantTemperature"}}, vss_units={_MANIFEST: None})
    assert st.get(_VIN, lks_items.signal_sk(50)) is None
    value, vtype = _stored(st, _COOLANT)
    assert vtype == "double_value" and math.isclose(float(value), 100.0)


def test_retired_id_flag_off_keeps_wire_id_unconverted(monkeypatch):
    monkeypatch.delenv(retired_ids.REMAP_ENV, raising=False)
    st, _, _, _ = _run(_make_event(signals=[(50, "double_value", 212.0)]), state_seed=_seed([50]),
                       decoder_names={_MANIFEST: {50: "Vehicle.OBD.CoolantTemperature"}}, vss_units={_MANIFEST: None})
    assert _stored(st, 50) == (Decimal("212.0"), "double_value")


def test_names_without_manifest_are_unknown():
    """Review W1: names but no MANIFEST item is a read mid-write (write_version_snapshot puts MANIFEST last), so the
    units are unknown: _get_snapshot answers None, caches nothing, and the next call re-queries. A new snapshot's
    50,000 W is then dropped, not turned into 50,000,000 W; an unconverted ID (56) is kept."""
    _handler._name_cache.clear()
    dt = FakeDecoderTable(name_map={_MANIFEST: {_POWER: "Vehicle.P"}}, vss_units={})
    assert _handler._get_snapshot(dt, _MANIFEST) == ({_POWER: "Vehicle.P"}, None)
    assert _handler._get_snapshot(dt, _MANIFEST) == ({_POWER: "Vehicle.P"}, None)
    assert dt.queries == [_MANIFEST, _MANIFEST]
    assert _MANIFEST not in _handler._name_cache
    st, _, _, _ = _run(_make_event(signals=[(_POWER, "double_value", 50_000.0), (56, "double_value", 2000.0)]),
                       state_seed=_seed([_POWER, 56]),
                       decoder_names={_MANIFEST: {_POWER: "Vehicle.P", 56: "Vehicle.R"}}, vss_units={})
    assert _stored(st, _POWER) is None
    assert _stored(st, 56) == (Decimal("2000.0"), "double_value")


def test_manifest_appearing_later_is_read():
    """Once the MANIFEST item lands (the write finishes), the next call reads it and caches it."""
    _handler._name_cache.clear()
    dt = FakeDecoderTable(name_map={_MANIFEST: {_POWER: "Vehicle.P"}}, vss_units={})
    assert _handler._get_snapshot(dt, _MANIFEST)[1] is None
    dt._units[_MANIFEST] = "6.1"
    assert _handler._get_snapshot(dt, _MANIFEST)[1] is True
    assert _handler._get_snapshot(dt, _MANIFEST)[1] is True
    assert dt.queries == [_MANIFEST, _MANIFEST]


def test_manifest_without_marker_is_cached_old():
    _handler._name_cache.clear()
    dt = FakeDecoderTable(name_map={_MANIFEST: {_POWER: "Vehicle.P"}}, vss_units={_MANIFEST: None})
    assert _handler._get_snapshot(dt, _MANIFEST)[1] is False
    assert _handler._get_snapshot(dt, _MANIFEST)[1] is False
    assert dt.queries == [_MANIFEST]


# ── Cache and read errors ─────────────────────────────────────────────────────

def _handle(event, decoder_table, seed):
    st = FakeStateTable(seed=seed)
    _handler.handle(event, state_table=st, decoder_table=decoder_table, iot=FakeIot(),
                    settings=_default_settings(), now_ms=_NOW_MS, emit=_MetricsCapture())
    return st


def test_marker_cached_with_names():
    _handler._name_cache.clear()
    dt = FakeDecoderTable(name_map={_MANIFEST: {_POWER: "Vehicle.P"}}, vss_units={_MANIFEST: "6.1"})
    _handle(_make_event(signals=[(_POWER, "double_value", 1.0)]), dt, _seed([_POWER]))
    st = _handle(_make_event(signals=[(_POWER, "double_value", 2.0)], car_time_ms=_NOW_MS - 500), dt, _seed([_POWER]))
    assert dt.queries == [_MANIFEST]                              # second block served from the cache
    assert _stored(st, _POWER) == (Decimal("2.0"), "double_value")  # still new: not converted


def test_read_error_propagates_and_caches_nothing():
    """Same path as a name-read error: the ClientError propagates (Lambda retries → DLQ), nothing is cached."""
    class _Failing(FakeDecoderTable):
        def query(self, **kwargs):
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}}, "Query")

    _handler._name_cache.clear()
    with pytest.raises(ClientError):
        _handle(_make_event(signals=[(_POWER, "double_value", 50.0)]), _Failing(), _seed([_POWER]))
    assert _handler._name_cache == {}
