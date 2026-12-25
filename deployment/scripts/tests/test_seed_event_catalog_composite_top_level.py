# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Composite rules carry every condition's fields at the top level (review g3d3a cycle 1 W1).

SafetyProcessor.evaluateRule (modules/flink/.../SafetyProcessor.java) scans the rule's top-level
json_fields first and returns false when none is in the record, before it reads composite_condition.
A composite row without top-level json_fields therefore never fires. The Java side is pinned by
SafetyProcessorCompositeSeedTest, which runs the seed's rows through the processor.

Mutant: drop tailgating's top-level json_fields (seed or align) -> these tests fail.
Rows in _lib/event_gate_holds.GATE_HELD_CLOSED are the exception: the seed writes them WITHOUT top-level json_fields
(security review g3d3a cycle 1 W). Mutant: drowsy's json_fields back in the seed -> the held-row tests fail.

Run from deployment/scripts:  python3 -m pytest tests/test_seed_event_catalog_composite_top_level.py -q
"""
from __future__ import annotations

import os
import sys
from decimal import Decimal

import pytest

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import align_event_catalog_signals as align  # noqa: E402
import seed_event_catalog as sec  # noqa: E402

_COMPOSITE = [e for e in sec.EVENTS + sec.OEM1_EVENTS if e.get("condition_type") == "composite"]
_ARMED = [e for e in _COMPOSITE if e["event_id"] not in align.GATE_HELD_CLOSED]
_SEED_IDS = {e["event_id"] for e in sec.EVENTS + sec.OEM1_EVENTS}


def _condition_fields(row: dict) -> list:
    out: list = []
    for cond in row["composite_condition"]["conditions"]:
        for field in cond.get("json_fields") or []:
            if field not in out:
                out.append(field)
    return out


def test_the_seed_has_composite_rows():
    """Guard against the parametrised test passing on an empty list."""
    assert {"safety.drowsy_driving", "safety.tailgating", "safety.unsafe_lane_change",
            "safety.seatbelt_unfastened"} <= {e["event_id"] for e in _COMPOSITE}
    assert {"safety.tailgating", "safety.unsafe_lane_change"} <= {e["event_id"] for e in _ARMED}


@pytest.mark.parametrize("row", _ARMED, ids=lambda e: e["event_id"])
def test_composite_seed_row_top_level_fields_cover_its_conditions(row):
    top = row.get("json_fields") or []
    missing = [f for f in _condition_fields(row) if f not in top]
    assert top and not missing, (
        f"{row['event_id']}: top-level json_fields {top} lacks {missing}; SafetyProcessor.evaluateRule "
        "returns false before composite_condition when no top-level field is in the record")


def test_seed_and_aligner_share_one_hold_list():
    """Security review g3d3a cycle 1 W: the seed re-armed holds the aligner keeps closed. One definition now."""
    from _lib import event_gate_holds
    assert sec.GATE_HELD_CLOSED is align.GATE_HELD_CLOSED is event_gate_holds.GATE_HELD_CLOSED


@pytest.mark.parametrize("event_id", sorted(align.GATE_HELD_CLOSED))
def test_held_closed_seed_rows_have_no_top_level_fields(event_id):
    """`make seed-event-catalog` put_items every EVENTS row, so a held row seeded with top-level json_fields is armed
    on every fresh deploy or re-seed. Mutant: drowsy's `json_fields` back in the seed -> this fails."""
    assert event_id in _SEED_IDS, f"{event_id} is held but not seeded; drop the hold or seed the row"
    rows = [e for e in sec.EVENTS + sec.OEM1_EVENTS if e["event_id"] == event_id]
    assert all(not e.get("json_fields") for e in rows), (
        f"{event_id} is in GATE_HELD_CLOSED but the seed gives it top-level json_fields {[e.get('json_fields') for e in rows]}")


def test_seed_refuses_to_write_an_armed_held_row():
    armed = [dict(e, json_fields=["lateralG", "speed"]) if e["event_id"] == "safety.drowsy_driving" else e
             for e in sec.EVENTS]
    with pytest.raises(ValueError, match="safety.drowsy_driving"):
        sec._assert_holds(armed)
    sec._assert_holds(sec.EVENTS + sec.OEM1_EVENTS)


def _live_like(event_id: str) -> dict:
    """A live-shaped composite row with no top-level json_fields (how the seed wrote them before g3d3a W1)."""
    row = next(e for e in sec.EVENTS if e["event_id"] == event_id)
    return {k: v for k, v in row.items() if k != "json_fields"}


@pytest.mark.parametrize("event_id", sorted(
    k for k, spec in align.DESIRED.items() if "composite" in spec and k not in align.GATE_HELD_CLOSED))
def test_align_sets_top_level_fields_on_composite_rows(event_id):
    spec = align.DESIRED[event_id]
    new = align._compute_desired(_live_like(event_id), spec)
    assert new["json_fields"] == _condition_fields(new)
    assert "json_fields" in align._diff(_live_like(event_id), new)
    again = align._compute_desired(new, spec)
    assert align._diff(new, again) == {}, f"{event_id}: second align is not a no-op"


def test_gate_held_closed_rows_lose_their_top_level_fields():
    """drowsy_driving: held closed (dated in GATE_HELD_CLOSED), so the aligner keeps SafetyProcessor's gate closed
    rather than arming it. seatbelt_unfastened left the list with p474 item 2 (it reads seatbelt_violation now).
    Mutant: drop the drowsy entry -> this and the held-row seed tests fail."""
    assert set(align.GATE_HELD_CLOSED) == {"safety.drowsy_driving", "safety.collision_detected"}
    seed_row = next(e for e in sec.EVENTS if e["event_id"] == "safety.drowsy_driving")
    new = align._compute_desired(seed_row, align.DESIRED["safety.drowsy_driving"])
    assert "json_fields" not in new
    assert align._diff(new, align._compute_desired(new, align.DESIRED["safety.drowsy_driving"])) == {}


def test_seatbelt_unfastened_never_reads_the_seatbelt_key():
    """p474 item 2: `seatbelt` is 1 = FASTENED on MQTT and 1 = UNBELTED on FWE (287), and seatbeltStatus /
    driverFastened are fastened-polarity too. Seed and aligner both arm the row on the violation-polarity fields only.
    Mutant: the seed's top-level json_fields gains `seatbelt` -> fails."""
    seed_row = next(e for e in sec.EVENTS if e["event_id"] == "safety.seatbelt_unfastened")
    aligned = align._compute_desired(_live_like("safety.seatbelt_unfastened"), align.DESIRED["safety.seatbelt_unfastened"])
    for name, row in (("seed", seed_row), ("aligned", aligned)):
        assert row["json_fields"] == ["seatbelt_violation", "SeatbeltViolation", "speed"], name
        belt = row["composite_condition"]["conditions"][0]
        assert belt["json_fields"] == ["seatbelt_violation", "SeatbeltViolation"], name
        assert (belt["operator"], belt["value"]) == ("=", Decimal("1")), name


def test_align_tailgating_top_level_matches_the_seed():
    new = align._compute_desired(_live_like("safety.tailgating"), align.DESIRED["safety.tailgating"])
    seed_row = next(e for e in sec.EVENTS if e["event_id"] == "safety.tailgating")
    assert new["json_fields"] == seed_row["json_fields"] == ["following_distance", "speed"]


def test_align_does_not_add_top_level_fields_to_a_simple_row():
    """phone_usage is "simple" in DESIRED: its own list wins, speed is not appended."""
    item = {"event_id": "safety.phone_usage", "category": "safety", "condition_type": "composite",
            "composite_condition": {"conditions": [
                {"json_fields": ["phone_use"], "value": Decimal("1"), "operator": "="},
                {"json_fields": ["speed"], "value": Decimal("5"), "operator": ">"}]}}
    new = align._compute_desired(item, align.DESIRED["safety.phone_usage"])
    assert new["json_fields"] == ["phone_use"]


def test_held_simple_row_loses_its_live_json_fields():
    """collision_detected (simple, held closed, prompt 185): a live row still carrying the warning fields is aligned to
    none, so SafetyProcessor (which loads no simple rule without json_fields) can't fire the P0 crash directive on a
    forward-collision warning. Mutant: the aligner's final GATE_HELD_CLOSED pop removed -> FAILs."""
    live = {"event_id": "safety.collision_detected", "condition_type": "simple", "threshold_operator": "=",
            "threshold_value": 1, "dtc_code": "U3000_CRASH",
            "json_fields": ["forward_collision_warning", "ForwardCollisionWarning"]}
    new = align._compute_desired(live, align.DESIRED["safety.collision_detected"])
    assert "json_fields" not in new
    assert new["dtc_code"] == "U3000_CRASH" and new["threshold_value"] == 1
    assert align._diff(new, align._compute_desired(new, align.DESIRED["safety.collision_detected"])) == {}


def test_align_arms_staging_bare_seatbelt_row_as_the_seed_row():
    """p474 item 2 review cycle 1 W3: staging's row is a bare simple row from seed_signal_catalog.py (no condition_type,
    json_fields or composite_condition), which the composite patch skips. DESIRED's "set" writes the seed row's rule.
    Mutants: drop "set" -> fails (nothing armed); set's speed 5 instead of 8.05, or its belt leg reads `seatbelt` -> fails."""
    bare = {"event_id": "safety.seatbelt_unfastened", "category": "safety", "description": "Seatbelt unfastened while driving",
            "trigger_signal": "SeatbeltViolation", "severity": Decimal("1"), "threshold_operator": "=",
            "threshold_value": Decimal("1")}
    seed_row = next(e for e in sec.EVENTS if e["event_id"] == "safety.seatbelt_unfastened")
    new = align._compute_desired(bare, align.DESIRED["safety.seatbelt_unfastened"])
    for key in ("condition_type", "json_fields", "composite_condition"):
        assert new[key] == seed_row[key], key
    assert new["description"] == bare["description"]  # other attributes are kept
    # Idempotent: a second pass over the armed row changes nothing.
    assert align._diff(new, align._compute_desired(new, align.DESIRED["safety.seatbelt_unfastened"])) == {}
