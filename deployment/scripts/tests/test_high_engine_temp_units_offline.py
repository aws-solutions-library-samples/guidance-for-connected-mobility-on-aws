# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""`maintenance.high_engine_temp` compares °F readings to a °F threshold (230 °F = 110 °C).

Issue: issues/2026-12-09-high-engine-temp-rule-units/ (backlog row "High engine temp rule units").

Until 2026-12-09 seed_event_catalog.py and align_event_catalog_signals.DESIRED gave this rule 110,
the °C number, on fields that carry °F (normal running 180-210 °F). A row seeded or aligned from
either would alert on every running combustion car. seed_signal_catalog.py already said 230 but
writes no json_fields, so the live row it puts watches nothing.

Pinned, for every source that writes the rule:
- operator ">" and threshold 230;
- the threshold sits above the producers' normal running maximum (210 °F), so a healthy running
  engine never fires and an overheat does (a model of EventCatalogEvaluator.evaluateSimple);
- each watched field has a stated unit source and that unit is °F: `engineTemp` from the signal
  catalog snapshot (signal 57, DBC EngineTemp "degF"); `eng_temp` is simulator only and has no
  catalog row (if one appears it must say °F). A new field must state its source here first;
- no watched field is one EVs also send (`powertrainEngineCoolantTemp` is the FWE `coolant_temp`);
- the two sources with fields list the same fields in the same order.

If a field changes unit (the VSS 6.1 spec 2026-12-07-vss-6-1-signal-alignment keeps signal 57 in °F),
restate the threshold in that unit and update this file.

Reads static data only: no AWS, no network.
"""
import json
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SCRIPTS))
import align_event_catalog_signals  # noqa: E402
import seed_event_catalog  # noqa: E402
import seed_signal_catalog  # noqa: E402

_EID = "maintenance.high_engine_temp"
_THRESHOLD_F = 230.0
# Normal running engine temperature on staging, °F: the simulator's engine_temp_base settles at
# 195 (+0-5 at speed; services/simulation/realtime_telemetry_simulator.py, "Engine temperature:
# tends toward normal operating temp"), and VSS research § 7.2 measured 180-210 on the fleet
# (~/cms-wt-vss-61/.kiro/specs/2026-12-07-vss-6-1-signal-alignment/research.md).
_NORMAL_RUNNING_MAX_F = 210.0
_SIGNAL_SEED = _SCRIPTS / "signal_catalog_seed.json"
# Where each watched field's unit is stated. "snapshot": the signal catalog seed row's unit.
# "simulator-only": no catalog row; realtime_telemetry_simulator.py sets it from engine_temp_base (°F).
_UNIT_SOURCE = {"engineTemp": "snapshot", "eng_temp": "simulator-only"}
# Coolant fields every car sends, EVs included (simulator coolant_temp/coolantTemp; FWE signal 50).
_EV_SENT_COOLANT_FIELDS = {"coolant_temp", "coolantTemp", "powertrainEngineCoolantTemp"}


def _align_rule():
    spec = align_event_catalog_signals.DESIRED[_EID]
    # The VSS 6.1 branch writes the threshold ("set"); main had it as a fill ("op"/"val").
    written = spec.get("set") or {"threshold_operator": spec["op"], "threshold_value": spec["val"]}
    return {"json_fields": spec["simple"], "threshold_operator": written["threshold_operator"],
            "threshold_value": written["threshold_value"]}


def _seed_rule():
    rows = [e for e in seed_event_catalog.EVENTS if e["event_id"] == _EID]
    assert len(rows) == 1, rows
    return rows[0]


def _signal_seed_rule():
    rows = [e for e in seed_signal_catalog.EVENTS if e[0] == _EID]
    assert len(rows) == 1, rows
    _eid, _cat, _sev, _desc, _sig, op, val, _dtc = rows[0]
    return {"threshold_operator": op, "threshold_value": val}


_ALL = {"align DESIRED": _align_rule, "seed_event_catalog": _seed_rule, "seed_signal_catalog": _signal_seed_rule}
_WITH_FIELDS = {k: v for k, v in _ALL.items() if k != "seed_signal_catalog"}


def _fires(rule, record):
    """The field EventCatalogEvaluator.evaluateSimple would raise on for a ">" rule, or None:
    walk json_fields in order, skip a field the record lacks, stop at the first value above."""
    assert rule["threshold_operator"] == ">"
    for field in rule["json_fields"]:
        if field in record and float(record[field]) > float(rule["threshold_value"]):
            return field
    return None


@pytest.mark.parametrize("source", sorted(_ALL))
def test_operator_and_threshold_are_230_degF(source):
    rule = _ALL[source]()
    assert rule["threshold_operator"] == ">"
    assert float(rule["threshold_value"]) == _THRESHOLD_F


@pytest.mark.parametrize("source", sorted(_ALL))
def test_threshold_sits_above_normal_running_temperature(source):
    assert float(_ALL[source]()["threshold_value"]) > _NORMAL_RUNNING_MAX_F


@pytest.mark.parametrize("source", sorted(_WITH_FIELDS))
def test_healthy_running_engine_does_not_fire(source):
    record = {"ignitionOn": True, "engineRPM": 2100, "engineTemp": 205.0, "eng_temp": 207.5,
              "powertrainEngineCoolantTemp": 196.0, "coolant_temp": 195.0}
    assert _fires(_WITH_FIELDS[source](), record) is None


@pytest.mark.parametrize("source", sorted(_WITH_FIELDS))
@pytest.mark.parametrize("field", sorted(_UNIT_SOURCE))
def test_overheat_on_each_field_fires_on_it(source, field):
    record = {"ignitionOn": True, "engineTemp": 200.0, "eng_temp": 200.0, "powertrainEngineCoolantTemp": 190.0}
    record[field] = 238.0
    assert _fires(_WITH_FIELDS[source](), record) == field


@pytest.mark.parametrize("source", sorted(_WITH_FIELDS))
def test_every_watched_field_states_its_unit_source(source):
    assert set(_WITH_FIELDS[source]()["json_fields"]) == set(_UNIT_SOURCE)


@pytest.mark.parametrize("field", sorted(_UNIT_SOURCE))
def test_each_watched_field_is_degF(field):
    units = [r.get("unit") for r in json.loads(_SIGNAL_SEED.read_text()) if r.get("json_field") == field]
    if _UNIT_SOURCE[field] == "snapshot":
        assert units == ["°F"], (field, units)
    else:
        assert all(u == "°F" for u in units), (field, units)


@pytest.mark.parametrize("source", sorted(_WITH_FIELDS))
def test_no_watched_field_is_a_coolant_field_evs_send(source):
    assert not set(_WITH_FIELDS[source]()["json_fields"]) & _EV_SENT_COOLANT_FIELDS


def test_both_sources_watch_the_same_fields_in_the_same_order():
    assert list(_align_rule()["json_fields"]) == list(_seed_rule()["json_fields"])
