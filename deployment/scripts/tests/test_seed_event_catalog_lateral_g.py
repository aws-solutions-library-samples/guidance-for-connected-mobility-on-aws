# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The lateral rules read signal 127's emitted field (spec 2026-12-07-vss-6-1-signal-alignment T3.11, 3D.3a).

``safety.drowsy_driving`` (> 1) and ``safety.unsafe_lane_change`` (> 3) watched ``lateral_g`` / ``LateralG``, which
no producer sends. Both now read ``lateralG``, the ``emit_json_field`` of signal 127 (``Vehicle.Acceleration.Lateral``,
m/s^2), in the seed and in the align contract, with thresholds stated in m/s^2 (research § 7.9 item 3).

Mutants: a rule's condition left on ``lateral_g`` (seed or align) -> fails; a threshold restated as g -> fails;
unsafe_lane_change's lateral operator back to ``>`` (seed or align) -> fails (3D.4 U4c).
"""
from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import align_event_catalog_signals as align  # noqa: E402
import seed_event_catalog as sec  # noqa: E402

# event_id -> threshold in m/s^2
LATERAL_RULES = {"safety.drowsy_driving": Decimal("1"), "safety.unsafe_lane_change": Decimal("3")}
# event_id -> the lateral condition's operator. lateralG is signed (left +, right -): unsafe_lane_change compares
# |lateralG| (SafetyProcessor.evalOp `abs>`, 3D.4 U4c). drowsy_driving is held closed and keeps `>` (not in U4c).
LATERAL_OPS = {"safety.drowsy_driving": ">", "safety.unsafe_lane_change": "abs>"}
UNPRODUCED = {"lateral_g", "LateralG"}


def _emitted_field_127() -> str:
    data = json.loads((_SCRIPTS / "signal_catalog_seed.json").read_text())
    rows = data if isinstance(data, list) else data.get("signals", data.get("items", []))
    emitted = {r["emit_json_field"] for r in rows if str(r.get("signal_id")) == "127" and r.get("emit_json_field")}
    assert len(emitted) == 1, emitted
    return emitted.pop()


def _seed_row(event_id: str) -> dict:
    rows = [e for e in sec.EVENTS if e["event_id"] == event_id]
    assert len(rows) == 1, event_id
    return rows[0]


def test_127_emits_lateral_g_in_m_per_s2():
    data = json.loads((_SCRIPTS / "signal_catalog_seed.json").read_text())
    rows = data if isinstance(data, list) else data.get("signals", data.get("items", []))
    units = {r.get("unit") for r in rows if str(r.get("signal_id")) == "127"}
    assert _emitted_field_127() == "lateralG"
    assert units == {"m/s^2"}


@pytest.mark.parametrize("event_id", sorted(LATERAL_RULES))
def test_seed_rule_reads_127_in_m_per_s2(event_id):
    row = _seed_row(event_id)
    cond = row["composite_condition"]["conditions"][0]
    field = _emitted_field_127()
    assert cond["json_fields"] == [field]
    assert cond["signal"] == field
    assert cond["operator"] == LATERAL_OPS[event_id]
    assert cond["value"] == LATERAL_RULES[event_id]
    assert row["threshold_value"] == LATERAL_RULES[event_id]


def test_lane_change_top_level_operator_stays_plain():
    """evaluateRule never reads a composite row's threshold_operator; the campaign wizard copies it into a FleetWise
    expression, which has no `abs>`."""
    assert _seed_row("safety.unsafe_lane_change")["threshold_operator"] == ">"


@pytest.mark.parametrize("event_id", sorted(LATERAL_RULES))
def test_align_contract_reads_127_only(event_id):
    patches = {p["idx"]: p["json_fields"] for p in align.DESIRED[event_id]["composite"]}
    assert patches[0] == [_emitted_field_127()]


@pytest.mark.parametrize("event_id", sorted(LATERAL_RULES))
def test_align_rewrites_a_stale_row(event_id):
    """A live row still on lateral_g (and on a signed `>`) is moved to lateralG and the rule's lateral operator; its
    threshold value is not touched."""
    stale = {
        "event_id": event_id,
        "condition_type": "composite",
        "threshold_value": LATERAL_RULES[event_id],
        "composite_condition": {"conditions": [
            {"json_fields": ["lateral_g", "LateralG"], "signal": "lateral_g",
             "value": LATERAL_RULES[event_id], "operator": ">"},
            {"json_fields": ["turn_signal"], "signal": "turn_signal", "value": Decimal("0"), "operator": "="},
        ], "logic": "AND"},
    }
    desired = align._compute_desired(stale, align.DESIRED[event_id])
    cond = desired["composite_condition"]["conditions"][0]
    assert cond["json_fields"] == ["lateralG"]
    assert cond["value"] == LATERAL_RULES[event_id]
    assert cond["operator"] == LATERAL_OPS[event_id]


def test_no_rule_reads_an_unproduced_lateral_name():
    """No seed condition or align patch names lateral_g / LateralG."""
    for row in sec.EVENTS + getattr(sec, "OEM1_EVENTS", []):
        fields = list(row.get("json_fields", []))
        for c in (row.get("composite_condition") or {}).get("conditions", []):
            fields += list(c.get("json_fields", [])) + [c.get("signal")]
        assert not UNPRODUCED & set(fields), (row["event_id"], fields)
    for event_id, spec in align.DESIRED.items():
        fields = list(spec.get("simple", []))
        for p in spec.get("composite", []):
            fields += p["json_fields"]
        assert not UNPRODUCED & set(fields), (event_id, fields)
