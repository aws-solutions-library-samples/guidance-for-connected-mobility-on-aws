"""Offline guard: the flat-tire P0 rule (C2206) can fire on every demo car, and says only
what it can detect.

Specs: CMS `2026-12-08-cms-flat-tire-p0-catalog`, AVX `2026-12-08-avx-flat-tire-dtc-entry`.
Issue: issues/2026-12-08-flat-tire-rule-watches-unsent-keys/

Pinned:
- the row's text, code and P0 grade, byte-exact;
- each ingestion path's wheel keys are watched, derived the way that path names them:
  * FWE: FWTelemetryProcessor writes each decoded signal as a top-level key named by the
    signal catalog's vss_path -> json_field, the emit_json_field row winning (VSS 6.1 D10);
    the D8 live campaign collects Vehicle.Chassis.Axle.Row{1,2}.Wheel.{Left,Right}.Tire.Pressure.
    So an FWE car sends tire_pressure_fl..rr (tiresFLPressure..RR until D10 retired it).
  * simulator/MQTT: the realtime simulator's tire_pressure_fl..rr keys.
  * OEM1: the transform manifest's cms_field for each tire pressure signal.
  The first version watched tire_fl..rr only (OEM1), so no demo car could raise it;
- every watched key has a producer;
- no watched key is a retired catalog name unless a producer still sends it (D-2);
- an FWE-shaped record with one flat wheel fires on that wheel, a healthy one does not;
- the threshold is under half the simulator's starting tire pressure, which is what the AVX
  C2206 diagnosis claims ("under half its normal pressure");
- the threshold is in kPa, 196-205's unit since VSS 6.1 D11 (15 PSI = 103.42 kPa); the
  records below carry kPa (test_vss_thresholds_units.py ties it to the catalog unit).

Reads static data only: no AWS, no network.
"""
import json
import re
import sys
from decimal import Decimal
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1]
_REPO = _SCRIPTS.parents[1]
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_SCRIPTS / "_lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _vss_producers  # noqa: E402
import _vss_units  # noqa: E402
import d8_signals  # noqa: E402
import seed_vsa_demo_events  # noqa: E402

_SIM = _REPO / "services" / "simulation" / "realtime_telemetry_simulator.py"
_SIGNAL_SEED = _SCRIPTS / "signal_catalog_seed.json"
_MANIFEST_DIR = _REPO / "services" / "data_processing" / "manifests"
_OEM1_MANIFEST = _MANIFEST_DIR / "oem1-transform.json"

_WHEELS = ("FL", "FR", "RL", "RR")
# VSS 6.1 tire-pressure path of each wheel.
_WHEEL_VSS = {
    "FL": "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure",
    "FR": "Vehicle.Chassis.Axle.Row1.Wheel.Right.Tire.Pressure",
    "RL": "Vehicle.Chassis.Axle.Row2.Wheel.Left.Tire.Pressure",
    "RR": "Vehicle.Chassis.Axle.Row2.Wheel.Right.Tire.Pressure",
}


def _row():
    rows = [e for e in seed_vsa_demo_events.EVENTS if e["event_id"] == "maintenance.flat_tire"]
    assert len(rows) == 1, f"expected one maintenance.flat_tire row, got {len(rows)}"
    return rows[0]


def _catalog_rows():
    data = json.loads(_SIGNAL_SEED.read_text())
    return data if isinstance(data, list) else data.get("signals", data.get("items", []))


def _catalog_json_field_by_vss():
    """vss_path -> json_field, the map FWTelemetryProcessor.ensureCmsFieldsLoaded builds:
    any row's json_field, then the emit_json_field row's path -> emit field overrides it (D10;
    alias rows share their canonical's vss_path)."""
    rows = _catalog_rows()
    by_vss = {r["vss_path"]: r["json_field"] for r in rows
              if r.get("vss_path") and r.get("json_field")}
    by_vss.update({r["vss_path"]: r["emit_json_field"] for r in rows
                   if r.get("vss_path") and r.get("emit_json_field")})
    return by_vss


def _retired_catalog_names():
    """json_fields of the catalog's retired (alias) rows that are not their ID's emitted field."""
    rows = _catalog_rows()
    emitted = {r["emit_json_field"] for r in rows if r.get("emit_json_field")}
    return {r["json_field"] for r in rows
            if r.get("alias_of_signal_id") and r.get("json_field")
            and r["json_field"] not in emitted}


def _raw_producer_keys():
    """Keys the MQTT simulators' payload builders and the OEM manifests send unrenamed (D-2's producers);
    one definition, shared with test_vss_no_retired_json_fields (tests/_vss_producers.py)."""
    return _vss_producers.raw_producer_keys()


def _fwe_wheel_keys():
    """The tire-pressure keys an FWE car on the D8 campaign puts on its record."""
    by_vss = _catalog_json_field_by_vss()
    fqns = [_WHEEL_VSS[w] for w in _WHEELS]
    assert all(f in d8_signals.D8_LIVE_CAMPAIGN_SIGNALS for f in fqns), "D8 no longer collects tire pressure"
    missing = [f for f in fqns if f not in by_vss]
    assert not missing, f"signal catalog has no json_field for {missing}"
    return [by_vss[f] for f in fqns]


def _sim_wheel_keys():
    """The tire-pressure keys the realtime simulator puts on an MQTT message."""
    keys = re.findall(r"'(tire_pressure_(?:fl|fr|rl|rr))': round\(", _SIM.read_text())
    assert sorted(set(keys)) == ["tire_pressure_fl", "tire_pressure_fr", "tire_pressure_rl", "tire_pressure_rr"], keys
    return sorted(set(keys))


def _oem1_wheel_keys():
    sigs = json.loads(_OEM1_MANIFEST.read_text()).get("signal_mappings", [])
    keys = [s["cms_field"] for s in sigs if str(s.get("source_signal", "")).startswith("TIRE_PRESSURE_")]
    assert len(keys) == 4, keys
    return keys


def _produced_keys():
    """Every telemetry key something upstream of Flink can put on a message: catalog json_fields, OEM manifest
    cms_fields, and the MQTT simulators' payload keys (D-2's raw producers; since 3D.3a OEM1 sends tire_pressure_*,
    and tire_fl..rr come only from telemetry_generator's payload)."""
    keys = {r.get("json_field") for r in _catalog_rows() if r.get("json_field")}
    keys |= _raw_producer_keys()
    for manifest in _MANIFEST_DIR.glob("*.json"):
        for sig in json.loads(manifest.read_text()).get("signal_mappings", []):
            if sig.get("cms_field"):
                keys.add(sig["cms_field"])
    return keys


def _fires(rule, record):
    """The field EventCatalogEvaluator.evaluateSimple would raise on, or None.

    Mirrors EventCatalogEvaluator.java evaluateSimple for a "<" rule: walk json_fields in
    order, skip a field the record lacks, skip a 0.0 reading with the engine off, and stop at
    the first value below the threshold.
    """
    engine_on = (bool(record["ignitionOn"]) if "ignitionOn" in record
                 else float(record.get("engineRPM", 0) or 0) > 0)
    threshold = float(rule["threshold_value"])
    for field in rule["json_fields"]:
        if field not in record:
            continue
        value = record[field]
        if not isinstance(value, (int, float)):
            continue
        if not engine_on and value == 0.0:
            continue
        if value < threshold:
            return field
    return None


def _kpa(psi):
    """A tire pressure in PSI as the record's kPa (196's conversion, VSS 6.1 D11)."""
    return _vss_units.convert("196", psi)


def _fwe_record(pressures):
    """An FWE record as FWTelemetryProcessor emits it: `signals` keyed by FQN, plus one
    top-level key per signal named by the catalog's json_field. ``pressures`` in PSI, written as kPa."""
    by_vss = _catalog_json_field_by_vss()
    record = {"vehicleId": "MRDN0000000000003", "timestamp": 1765200000000,
              "source": "fwe", "ignitionOn": True, "signals": {}}
    for wheel, psi in zip(_WHEELS, pressures):
        fqn = _WHEEL_VSS[wheel]
        record["signals"][fqn] = _kpa(psi)
        record[by_vss[fqn]] = _kpa(psi)
    return record


def test_text_code_and_grade_are_pinned():
    """Mutation: change any character of the description, the code, or the grade → fails."""
    row = _row()
    assert row["description"] == "Tire pressure critically low — pull over safely"
    assert row["dtc_code"] == "C2206"
    assert row["severity"] == Decimal("4")
    assert row["severity_hint"] == "P0"
    assert row["condition_type"] == "simple"
    assert row["threshold_operator"] == "<"


def test_fwe_wheel_keys_are_watched():
    """Mutation: drop any FWE wheel key, or put tiresFLPressure back for tire_pressure_fl
    (or go back to tire_fl..rr only) → fails."""
    assert _fwe_wheel_keys() == ["tire_pressure_fl", "tire_pressure_fr", "tire_pressure_rl", "tire_pressure_rr"]
    assert set(_fwe_wheel_keys()) <= set(_row()["json_fields"])


def test_simulator_mqtt_wheel_keys_are_watched():
    """Mutation: drop any tire_pressure_* key → fails."""
    assert set(_sim_wheel_keys()) <= set(_row()["json_fields"])


def test_oem1_wheel_keys_are_watched():
    """Mutation: drop any of OEM1's tire_pressure_* keys (its TIRE_PRESSURE_* cms_fields since 3D.3a) → fails."""
    assert set(_oem1_wheel_keys()) <= set(_row()["json_fields"])


def test_every_watched_key_has_a_producer():
    """A key nothing produces is a rule that never fires. Mutation: add a key no producer
    sends (e.g. "tire_pressure_front_left") → fails."""
    produced = _produced_keys()
    unproduced = [k for k in _row()["json_fields"] if k not in produced]
    assert not unproduced, f"no producer sends {unproduced}"


def test_no_retired_name_without_a_raw_producer():
    """D-2: a retired catalog name stays in the rule only while the MQTT simulator or an OEM
    manifest still sends it. Mutation: put tiresFLPressure back in json_fields → fails."""
    retired = _retired_catalog_names()
    assert "tiresFLPressure" in retired, "catalog no longer marks tiresFLPressure retired"
    raw = _raw_producer_keys()
    stale = [k for k in _row()["json_fields"] if k in retired and k not in raw]
    assert not stale, f"retired names no raw producer sends: {stale}"


def test_fwe_record_with_one_flat_wheel_fires_on_that_wheel():
    """The case the steering report raised: an FWE car carries its emitted wheel keys
    (tire_pressure_*), no tire_fl. Mutation: remove those keys from json_fields → fails."""
    rule = _row()
    for i, wheel in enumerate(_WHEELS):
        pressures = [32.0] * 4
        pressures[i] = 8.0
        assert _fires(rule, _fwe_record(pressures)) == _fwe_wheel_keys()[i], wheel


def test_healthy_fwe_record_does_not_fire():
    """Mutation: raise the threshold above 32 PSI (220.6 kPa), or leave it at 15 (kPa) → the
    first fails; tests/test_vss_thresholds_units.py fails the second."""
    assert _fires(_row(), _fwe_record([32.0, 32.1, 31.9, 32.0])) is None


def test_threshold_is_under_half_the_simulators_starting_pressure():
    """AVX says "under half its normal pressure". Mutations: raise the threshold to 16 PSI
    (110.32 kPa) or more, or lower any wheel's starting pressure in the simulator to 30 PSI or
    less → fails. The simulator's start values are PSI until its producer switch (3D.4); a start
    over 100 is read as kPa (no road tire runs at 100 PSI, none healthy under 100 kPa)."""
    starts = {
        m.group(1): (float(m.group(2)) if float(m.group(2)) > 100 else _kpa(float(m.group(2))))
        for m in re.finditer(r"self\.tire_pressure_(fl|fr|rl|rr) = ([0-9.]+)", _SIM.read_text())
    }
    assert set(starts) == {"fl", "fr", "rl", "rr"}, f"simulator start pressures not found: {starts}"
    threshold = float(_row()["threshold_value"])
    assert threshold < min(starts.values()) / 2, (threshold, starts)
