# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""VSS 6.1 value conversion at the source (spec 2026-12-07-vss-6-1-signal-alignment D11, T3.10, 3D.4 U1).

A CAN row whose signal ID has a ``conversions-6.1.json`` entry carries factor*a and offset*a + b, so the decoder
emits the 6.1 unit from unchanged CAN bits. ``write_version_snapshot`` marks the MANIFEST item ``vssUnits = "6.1"``
only when every such signal is converted, writes no marker when none is, and refuses a mix before any write.

Mutants (all caught): conversion skipped for one ID; marker written on a mixed manifest; offset not multiplied by a.
"""
from __future__ import annotations

import json
import math
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
_LIB = os.path.join(_SCRIPTS, "_lib")
for _p in (_SCRIPTS, _LIB):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import decoder_rows  # noqa: E402
import generate_decoder_manifest as gdm  # noqa: E402

_SEED_JSON = os.path.join(_SCRIPTS, "signal_catalog_seed.json")


@pytest.fixture(scope="module")
def ids():
    with open(_SEED_JSON) as fh:
        return decoder_rows.catalog_ids(json.load(fh))


@pytest.fixture(scope="module")
def can_rows(ids):
    """{signal_id: decoded CAN payload} of candidate_rows."""
    return {r["signalId"]: decoder_rows._decode(r) for r in decoder_rows.candidate_rows(ids)
            if r["signalDecoderType"] == "CAN_SIGNAL_DECODER"}


@pytest.fixture(scope="module")
def conversions():
    return decoder_rows.load_conversions()


@pytest.fixture(scope="module")
def dbc():
    return decoder_rows.dbc_scaling_by_location()


def _close(x, y):
    return math.isclose(x, y, rel_tol=1e-9, abs_tol=1e-9)


def _physical(payload, raw):
    return raw * payload["factor"] + payload["offset"]


# ── decoder rows ───────────────────────────────────────────────────────────

def test_every_conversion_id_is_a_dbc_row(can_rows, conversions):
    """All 24 conversion IDs are CAN rows today (none is OBD or SOME/IP), so each one is checked below."""
    assert set(conversions) <= set(can_rows)


def test_each_converted_row_carries_the_formula(can_rows, conversions, dbc):
    """factor == DBC factor*a, offset == DBC offset*a + b for every conversion ID (mutant: one ID skipped -> caught)."""
    wrong = []
    for sid, (a, b) in conversions.items():
        p = can_rows[sid]
        raw_f, raw_o = dbc[(p["messageId"], p["startBit"], p["length"])]
        if not (_close(p["factor"], raw_f * a) and _close(p["offset"], raw_o * a + b)):
            wrong.append(sid)
    assert wrong == []


def test_rows_without_a_conversion_keep_the_dbc_scaling(can_rows, conversions, dbc):
    for sid, p in can_rows.items():
        if sid in conversions:
            continue
        loc = (p["messageId"], p["startBit"], p["length"])
        if loc in dbc:
            assert (p["factor"], p["offset"]) == dbc[loc], sid


def _raw_for(dbc, payload, dbc_value):
    """The raw CAN value the DBC encodes ``dbc_value`` (old unit) as at this row's bits."""
    f, o = dbc[(payload["messageId"], payload["startBit"], payload["length"])]
    return (dbc_value - o) / f


@pytest.mark.parametrize("sid, old_value, new_value", [
    (66, 60, 96.56064),          # 60 mph -> km/h
    (257, 212, 100),             # 212 °F -> 100 °C (offset * a + b: mutant "offset not multiplied" -> caught)
    (196, 32, 220.632),          # 32 PSI -> kPa (6.894757293168361 * 32)
    (1406, 2, 2000),             # 2 s -> 2000 ms
    (243, 1000, 1609344),        # 1000 mi -> m
])
def test_raw_frame_value_decodes_to_the_new_unit(can_rows, dbc, sid, old_value, new_value):
    p = can_rows[sid]
    raw = _raw_for(dbc, p, old_value)
    assert math.isclose(raw, round(raw), abs_tol=1e-6), f"{old_value} isn't on {sid}'s raw grid"
    # the expected values are rounded to 3 decimals (220.632 kPa is 220.63223...)
    assert math.isclose(_physical(p, round(raw)), new_value, rel_tol=1e-9, abs_tol=5e-4), (sid, _physical(p, round(raw)))


def test_decoder_ranges_fit_and_carry_no_min_max(can_rows, conversions):
    """FWE's CANSignal has no min/max; the converted full-scale value stays finite and well inside FLOAT64."""
    for sid in conversions:
        p = can_rows[sid]
        assert set(p) == {"messageId", "startBit", "length", "factor", "offset", "isSigned", "isBigEndian"}
        top = (2 ** p["length"] - 1) * abs(p["factor"]) + abs(p["offset"])
        assert math.isfinite(top) and top < 1e15, sid
    assert can_rows[243]["length"] == 24 and _close(can_rows[243]["factor"], 1609.344)
    assert _close(can_rows[1406]["factor"], 10.0)   # 0.01 s -> 10 ms per bit


def test_load_conversions_refuses_a_bad_entry(tmp_path):
    bad = tmp_path / "c.json"
    bad.write_text(json.dumps({"66": {"factor": 0, "offset": 0}}))
    with pytest.raises(decoder_rows.CandidateRowsError):
        decoder_rows.load_conversions(str(bad))
    bad.write_text(json.dumps({"x": {"factor": 1.5, "offset": 0}}))
    with pytest.raises(decoder_rows.CandidateRowsError):
        decoder_rows.load_conversions(str(bad))


# ── MANIFEST vssUnits marker (fake table, no AWS) ───────────────────────────

class _Table:
    def __init__(self):
        self.puts = []

    def put_item(self, *, Item, **_kw):
        self.puts.append(dict(Item))
        return {}


class _Sig:
    def __init__(self, signal_id, message_id, start_bit, length, factor, offset):
        self.signal_id, self.message_id, self.start_bit, self.length = signal_id, message_id, start_bit, length
        self.factor, self.offset, self.primitive_type = factor, offset, 0


class _DM:
    def __init__(self, can):
        self.sync_id = "meridian-test-v1@0123456789ab"
        self.can_signals = can
        self.obd_pid_signals = []
        self.custom_decoding_signals = []


_CONV = {66: (1.609344, 0.0), 257: (5 / 9, -160 / 9)}
_DBC = {(256, 0, 16): (0.01, 0), (257, 10, 12): (0.1, -40), (300, 0, 8): (1, 0)}


def _sig(sid, loc, converted):
    f, o = _DBC[loc]
    if converted:
        a, b = _CONV[sid]
        f, o = f * a, o * a + b
    return _Sig(sid, *loc, f, o)


def _write(can):
    t = _Table()
    gdm.write_version_snapshot(t, _DM(can), [], conversions=_CONV, dbc_scaling=_DBC)
    return t, [i for i in t.puts if i["sk"] == "MANIFEST"][0]


def test_marker_present_when_every_conversion_signal_is_converted():
    _t, item = _write([_sig(66, (256, 0, 16), True), _sig(257, (257, 10, 12), True), _Sig(9, 300, 0, 8, 1, 0)])
    assert item["vssUnits"] == "6.1"


def test_marker_absent_when_none_is_converted():
    _t, item = _write([_sig(66, (256, 0, 16), False), _sig(257, (257, 10, 12), False)])
    assert "vssUnits" not in item


def test_marker_present_when_the_manifest_has_nothing_to_convert():
    _t, item = _write([_Sig(9, 300, 0, 8, 1, 0)])
    assert item["vssUnits"] == "6.1"


def test_a_mixed_manifest_is_refused_before_any_write():
    """Mutant: marker written on a mixed manifest -> caught."""
    t = _Table()
    with pytest.raises(ValueError, match="mixed"):
        gdm.write_version_snapshot(t, _DM([_sig(66, (256, 0, 16), True), _sig(257, (257, 10, 12), False)]),
                                   [("Vehicle.Speed", 66, "1", {})], conversions=_CONV, dbc_scaling=_DBC)
    assert t.puts == []


def test_offset_not_multiplied_by_a_is_not_taken_as_converted():
    """257 with offset -40 + b (not -40*a + b) is neither unit: refused, no write."""
    a, b = _CONV[257]
    t = _Table()
    with pytest.raises(ValueError):
        gdm.write_version_snapshot(t, _DM([_Sig(257, 257, 10, 12, 0.1 * a, -40 + b)]), [],
                                   conversions=_CONV, dbc_scaling=_DBC)
    assert t.puts == []


def test_bits_the_dbc_lacks_count_as_dbc_units():
    """An old manifest's 243/257 at frames 424/425 can't be shown converted: no marker alone, refusal beside a
    converted signal."""
    _t, item = _write([_Sig(257, 425, 0, 12, 0.1, -40)])
    assert "vssUnits" not in item
    with pytest.raises(ValueError, match="mixed"):
        _write([_Sig(257, 425, 0, 12, 0.1, -40), _sig(66, (256, 0, 16), True)])


def test_real_candidate_rows_build_a_marked_manifest(ids):
    """The rows candidate_rows writes give a manifest the default (checked-in) rule marks."""
    sigs = []
    for r in decoder_rows.candidate_rows(ids):
        if r["signalDecoderType"] != "CAN_SIGNAL_DECODER":
            continue
        p = decoder_rows._decode(r)
        sigs.append(_Sig(r["signalId"], p["messageId"], p["startBit"], p["length"], p["factor"], p["offset"]))
    assert gdm.vss_units_marker(_DM(sigs)) is True


# ── retired IDs are judged and converted by their canonical ID (review g3d4a W3) ──

_RETIRED = {50: 257}


def test_marker_absent_for_a_retired_id_at_dbc_scaling():
    """50 -> 257: 50 at DBC (°F) scaling is unconverted 257, so no marker. Mutant: own-ID lookup -> caught."""
    t = _Table()
    gdm.write_version_snapshot(t, _DM([_Sig(50, 257, 10, 12, 0.1, -40)]), [], conversions=_CONV, dbc_scaling=_DBC,
                               retired=_RETIRED)
    item = [i for i in t.puts if i["sk"] == "MANIFEST"][0]
    assert "vssUnits" not in item


def test_a_retired_id_at_dbc_scaling_beside_a_converted_canonical_is_refused_as_a_mix():
    t = _Table()
    with pytest.raises(ValueError, match="mixed"):
        gdm.write_version_snapshot(t, _DM([_Sig(50, 257, 10, 12, 0.1, -40), _sig(257, (257, 10, 12), True)]), [],
                                   conversions=_CONV, dbc_scaling=_DBC, retired=_RETIRED)
    assert t.puts == []


def test_a_retired_id_converted_with_its_canonical_entry_is_marked():
    a, b = _CONV[257]
    t = _Table()
    gdm.write_version_snapshot(t, _DM([_Sig(50, 257, 10, 12, 0.1 * a, -40 * a + b)]), [], conversions=_CONV,
                               dbc_scaling=_DBC, retired=_RETIRED)
    assert [i for i in t.puts if i["sk"] == "MANIFEST"][0]["vssUnits"] == "6.1"


def test_default_marker_maps_retired_ids_through_the_checked_in_file(can_rows, dbc):
    """The default (checked-in) retired map is applied: 50 at the DBC's coolant scaling gives no marker."""
    p = can_rows[257]
    loc = (p["messageId"], p["startBit"], p["length"])
    assert decoder_rows.load_retired()[50] == 257
    assert gdm.vss_units_marker(_DM([_Sig(50, *loc, *dbc[loc])])) is False


def test_dbc_rows_convert_a_retired_row_with_its_canonical_entry(ids, conversions, dbc):
    """A DBC row written under retired 50 gets 257's conversion, consistent with the marker (which then marks it).
    Mutant: own-ID lookup in _dbc_rows -> caught."""
    fqn = "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature"
    assert ids[fqn] == 257
    rows = decoder_rows._dbc_rows({**ids, fqn: 50})
    p = decoder_rows._decode(rows[f"SIGNAL_DECODER#{fqn}"])
    f, o = dbc[(p["messageId"], p["startBit"], p["length"])]
    a, b = conversions[257]
    assert _close(p["factor"], f * a) and _close(p["offset"], o * a + b)
    sig = _Sig(50, p["messageId"], p["startBit"], p["length"], p["factor"], p["offset"])
    assert gdm.vss_units_marker(_DM([sig])) is True
