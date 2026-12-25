# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""VSS 6.1 value maps at LKS ingest (spec 2026-12-07-vss-6-1-signal-alignment D2, D11, T3.10 U3).

A value-map ID's CMS integer is stored as its VSS value on every upload (old and new snapshots alike): 140 2 →
"BEAM", 181 3 → 43, 271 1 → "START". A value with no map entry is not stored.

Mutation guards:
  M-MAP-PASSTHROUGH  ``vss_values.map_value`` returns ``(field, value)`` when the CMS value has no entry
        → test_unmapped_value_is_dropped FAIL
  M-MAP-OFF          ``_map_values`` returns its input → test_mapped_on_old_and_new_snapshots,
        test_retired_wire_id_uses_canonical_map FAIL
"""
from __future__ import annotations

import json
import os
import sys
from decimal import Decimal

import pytest

_SERVICES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_LKS_INGEST = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for _p in (_SERVICES, _LKS_INGEST):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import vss_values  # noqa: E402
from _shared import lks_items  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_handler import _MANIFEST, _make_event, _run  # noqa: E402
from test_vss_units import _VIN, _republished, _seed, _stored  # noqa: E402

_REPO = os.path.abspath(os.path.join(_SERVICES, ".."))
_NAMES = {140: "Vehicle.Body.Lights.LightSwitch", 181: "Vehicle.Cabin.HVAC.Station.Row1.Driver.FanSpeed",
          271: "Vehicle.Powertrain.TractionBattery.Charging.StartStopCharging", 56: "Vehicle.X"}


def test_bundled_copy_is_byte_equal_to_config():
    with open(os.path.join(_REPO, "deployment/config/vss/value-maps-6.1.json"), "rb") as a, \
            open(vss_values.RESOURCE, "rb") as b:
        assert a.read() == b.read()


def test_bundled_table_loads_every_entry():
    assert set(vss_values.VALUE_MAPS) == {140, 181, 189, 192, 194, 271}
    assert vss_values.VALUE_MAPS[181][3] == 43.0
    assert vss_values.VALUE_MAPS[140][2] == "BEAM"


@pytest.mark.parametrize("bad", [
    {},
    {"x140": {"kind": "map", "map": {"0": "OFF"}}},
    {"140": {"kind": "scale", "map": {"0": "OFF"}}},
    {"140": {"kind": "map", "map": {}}},
    {"140": {"kind": "map", "map": {"a": "OFF"}}},
    {"140": {"kind": "map", "map": {"0": ""}}},
    {"140": {"kind": "map", "map": {"0": True}}},
    {"140": {"kind": "map", "map": {"0": "OFF", "1": 1}}},
])
def test_load_refuses_bad_entry(tmp_path, bad):
    p = tmp_path / "m.json"
    p.write_text(json.dumps({"about": "x", **bad}))
    with pytest.raises(ValueError):
        vss_values.load(str(p))


def test_map_value_unit():
    assert vss_values.map_value(140, "uint8_value", 2) == ("string_value", "BEAM")
    assert vss_values.map_value(181, "double_value", 3.0) == ("double_value", 43.0)
    assert vss_values.map_value(271, "boolean_value", True) == ("string_value", "START")
    assert vss_values.map_value(271, "string_value", "STOP") == ("string_value", "STOP")
    assert vss_values.map_value(56, "double_value", 9.5) == ("double_value", 9.5)
    for sid, v in ((140, 3), (181, 8.0), (189, 1.5), (271, float("nan")), (140, "POSITION")):
        assert vss_values.map_value(sid, "double_value", v) is vss_values.UNMAPPED


@pytest.mark.parametrize("units", [{}, {_MANIFEST: "6.1"}])
def test_mapped_on_old_and_new_snapshots(units):
    st, _, iot, _ = _run(_make_event(signals=[(140, "double_value", 2.0), (181, "uint8_value", 3),
                                              (271, "double_value", 1.0)]),
                         state_seed=_seed([140, 181, 271]), decoder_names={_MANIFEST: _NAMES}, vss_units=units)
    assert _stored(st, 140) == ("BEAM", "string_value")
    assert _stored(st, 181) == (Decimal("43.0"), "double_value")
    assert _stored(st, 271) == ("START", "string_value")
    rep = _republished(iot)
    assert rep[_NAMES[140]] == "BEAM" and rep[_NAMES[181]] == 43.0 and rep[_NAMES[271]] == "START"


def test_unmapped_value_is_dropped():
    st, _, _, _ = _run(_make_event(signals=[(140, "double_value", 7.0), (181, "double_value", 8.0),
                                            (56, "double_value", 5.0)]),
                       state_seed=_seed([140, 181, 56]), decoder_names={_MANIFEST: _NAMES}, vss_units={_MANIFEST: None})
    assert _stored(st, 140) is None
    assert _stored(st, 181) is None
    assert _stored(st, 56) == (Decimal("5.0"), "double_value")


def test_retired_wire_id_uses_canonical_map():
    """190 is retired into 189 (retired-ids-6.1.json); with the remap off it keeps its wire ID but maps as 189."""
    st, _, _, _ = _run(_make_event(signals=[(190, "double_value", 2.0)]), state_seed=_seed([190]),
                       decoder_names={_MANIFEST: {190: "Vehicle.Seat"}}, vss_units={_MANIFEST: None})
    assert _stored(st, 190) == (Decimal("67.0"), "double_value")
