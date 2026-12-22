"""meridian-ev-transform.json lands every field on a VSS 6.1 conversion ID in its VSS unit.

Spec 2026-12-07-vss-6-1-signal-alignment D11, task 3D.4 U5b. The manifest's producer is the CMS
realtime simulator, not a separate CS-portal program: the CS portal starts the same simulation with
rule_name cms_<stage>_cs_product_meridian_ev_rule (connected_services_ui_stack.py), and the simulator
publishes compress_telemetry(...) to $aws/rules/<rule_name>/<vehicle> (realtime_telemetry_simulator.py).
scripts/check_transform_manifest_parity.py pins the same pairing (generate_telemetry_data). Since U5a,
compress_telemetry converts the MQTT JSON to VSS 6.1 units (to_mqtt_vss_units), so the manifest stays a
pass-through: a conversion step here would convert twice.

Mutants (each turns a test red):
  M1  a unit_conversion on meridian-ev speed           -> test_conversion_fields_pass_through,
                                                          test_meridian_ev_emits_vss_units
  M2  the simulator leaves a mapped key in its old unit -> test_every_conversion_field_is_converted_by_the_producer
      (checked against a copy of MQTT_VSS_SIGNAL_IDS without 'oilPressure'; the simulator is not edited)
"""
import json
import os
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_MANIFEST = _REPO / "services/data_processing/manifests/meridian-ev-transform.json"
_CONVERSIONS = json.loads((_REPO / "deployment/config/vss/conversions-6.1.json").read_text())
_CATALOG = json.loads((_REPO / "deployment/scripts/signal_catalog_seed.json").read_text())
_SIM_DIR = _REPO / "services/simulation"

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
if str(_SIM_DIR) not in sys.path:
    sys.path.insert(0, str(_SIM_DIR))
import realtime_telemetry_simulator as rts  # noqa: E402

#: The simulator's old-unit values (mph, PSI, miles, PSI x4, F), typical of its ranges.
_OLD = {
    "speed": 47.3,
    "oilPressure": 41.0,
    "odometer": 50123.4,
    "tire_pressure_fl": 32.1,
    "tire_pressure_fr": 31.8,
    "tire_pressure_rl": 32.0,
    "tire_pressure_rr": 31.6,
    "coolant_temp": 195.0,
}


@pytest.fixture(scope="module")
def manifest():
    return json.loads(_MANIFEST.read_text())


def _conversion_fields(manifest):
    """{cms_field: conversion ID} for every mapping whose field is a catalog name of a conversions-6.1.json ID."""
    names = {}
    for row in _CATALOG:
        for key in ("json_field", "emit_json_field"):
            if row.get(key):
                names.setdefault(row[key], set()).add(str(row["signal_id"]))
    out = {}
    for m in manifest["signal_mappings"]:
        hit = names.get(m["cms_field"], set()) & set(_CONVERSIONS)
        assert len(hit) <= 1, (m["cms_field"], hit)
        if hit:
            out[m["cms_field"]] = hit.pop()
    return out


def _convert(sid, old):
    row = _CONVERSIONS[sid]
    return row["factor"] * old + row["offset"]


def test_conversion_fields_are_the_expected_set(manifest):
    """Anti-vacuity: the eight fields research.md 7.8 names are the manifest's conversion-ID fields."""
    assert _conversion_fields(manifest) == {
        "speed": "66", "oilPressure": "55", "odometer": "243",
        "tire_pressure_fl": "196", "tire_pressure_fr": "199",
        "tire_pressure_rl": "202", "tire_pressure_rr": "205",
        "coolant_temp": "257",
    }


def test_conversion_fields_pass_through(manifest):
    """The producer already sends VSS units, so no conversion-ID row carries a step."""
    by_field = {m["cms_field"]: m for m in manifest["signal_mappings"]}
    for field in _conversion_fields(manifest):
        assert "unit_conversion" not in by_field[field], field
        assert "conversion" not in by_field[field], field


def _producer_covers(field_map, sid_map):
    return {f: sid_map.get(f) for f in field_map if sid_map.get(f) != field_map[f]}


def test_every_conversion_field_is_converted_by_the_producer(manifest):
    """Each conversion-ID field is a key the simulator converts at compress_telemetry, under the same ID."""
    fields = _conversion_fields(manifest)
    assert _producer_covers(fields, rts.MQTT_VSS_SIGNAL_IDS) == {}
    mutant = {k: v for k, v in rts.MQTT_VSS_SIGNAL_IDS.items() if k != "oilPressure"}
    assert _producer_covers(fields, mutant) == {"oilPressure": None}


def test_meridian_ev_emits_vss_units(manifest):
    """Producer emit (to_mqtt_vss_units) then the manifest's pass-through gives convert(old) within 0.01."""
    emitted = rts.to_mqtt_vss_units(dict(_OLD))
    by_field = {m["cms_field"]: m for m in manifest["signal_mappings"]}
    for field, sid in _conversion_fields(manifest).items():
        assert by_field[field].get("unit_conversion") is None, field  # pass-through
        got = emitted[field]
        assert got == pytest.approx(_convert(sid, _OLD[field]), abs=0.01), (field, got)
        assert got != pytest.approx(_OLD[field], abs=0.01), f"{field} still in its old unit"
