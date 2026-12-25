"""safety.harsh_cornering's threshold is in signal 120's catalog unit (deg/s), with the value its derivation gives.

Issue 2026-12-15-harsh-cornering-threshold-unit (option A, PO 2026-12-15). The rule reads ``harsh_turn``, signal 120
``Vehicle.CMS.ADAS.Safety.HarshTurn``, a yaw rate in deg/s (DBC 0-102.3). From 2026-10-19 to 2026-12-15 every writer
set 4.4, the simulator's lateral acceleration in m/s^2, so a real car sending deg/s would raise harsh cornering on a
lane change.

Pinned, offline (static data only):
1. Every signal_catalog_seed.json row that names ``harsh_turn`` (json_field or emit_json_field) is signal 120, and
   120 is in deg/s. If 120's unit moves, the rule's threshold must move with it: this test fails until it is restated.
2. Every writer of the rule (seed_event_catalog.py, seed_signal_catalog.EVENTS, the aligner's DESIRED "set") reads
   ``harsh_turn`` with ``>`` and the same threshold, and that threshold
   - is the derivation's value: the yaw rate at which lateral acceleration reaches the 4.4 m/s^2 harsh line at
     12.5 mph (``a = v * omega``), within 0.5 deg/s;
   - is above an ordinary junction turn (90 degrees in 3.5 s, ~26 deg/s) and below signal 120's maximum.
   4.4 (the old m/s^2 number) fails both.

Mutants (2026-12-15, prompt 340; each was applied and this file failed, then restored): seed threshold 45 -> 4.4;
aligner "set" 45 -> 4.4; seed_signal_catalog 45 -> 4.4; signal 120's unit -> "m/s^2" in signal_catalog_seed.json on
the harsh_turn row and, separately, on its alias row (Performance_HarshTurn); a second catalog row naming harsh_turn
under another ID.
"""
from __future__ import annotations

import json
import math
import sys
from decimal import Decimal
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parent
_SCRIPTS = _TESTS.parent
sys.path.insert(0, str(_SCRIPTS))

import align_event_catalog_signals as align  # noqa: E402
import seed_event_catalog  # noqa: E402
import seed_signal_catalog  # noqa: E402

EVENT_ID = "safety.harsh_cornering"
FIELD = "harsh_turn"
SIGNAL_ID = "120"
UNIT = "deg/s"

#: The harsh lateral-acceleration line (m/s^2) the rule used to compare harsh_turn with, and the speed (mph) above
#: which a car is cornering rather than manoeuvring. The deg/s threshold is the yaw rate that gives that lateral
#: acceleration at that speed.
HARSH_LATERAL_MPS2 = 4.4
CORNERING_FLOOR_MPH = 12.5
#: An ordinary 90-degree junction turn in 3.5 s.
ORDINARY_TURN_DEG_S = 90 / 3.5


def _derived_threshold_deg_s() -> float:
    return math.degrees(HARSH_LATERAL_MPS2 / (CORNERING_FLOOR_MPH * 0.44704))


def _catalog_rows() -> list[dict]:
    return json.load(open(_SCRIPTS / "signal_catalog_seed.json"))


def _rule_unit(rows: list[dict]) -> str:
    """The catalog unit of the signal the rule's field names; fails if the field names more than one signal."""
    named = [r for r in rows if FIELD in (r.get("json_field"), r.get("emit_json_field"))]
    assert named, f"no signal_catalog_seed.json row names {FIELD}"
    ids = {str(r["signal_id"]) for r in named}
    assert ids == {SIGNAL_ID}, f"{FIELD} names signals {sorted(ids)}, expected only {SIGNAL_ID}"
    units = {r.get("unit") for r in rows if str(r.get("signal_id")) == SIGNAL_ID}  # alias rows of 120 too
    assert len(units) == 1, f"signal {SIGNAL_ID} rows disagree on the unit: {units}"
    return units.pop()


def _writers() -> dict[str, tuple[list, str, Decimal]]:
    seed = next(r for r in seed_event_catalog.EVENTS if r["event_id"] == EVENT_ID)
    ev = next(e for e in seed_signal_catalog.EVENTS if e[0] == EVENT_ID)
    desired = align.DESIRED[EVENT_ID]
    return {
        "seed_event_catalog": (seed["json_fields"], seed["threshold_operator"], Decimal(str(seed["threshold_value"]))),
        "seed_signal_catalog": ([FIELD], ev[5], Decimal(str(ev[6]))),
        "align DESIRED set": (desired["simple"], desired["set"]["threshold_operator"],
                              Decimal(str(desired["set"]["threshold_value"]))),
    }


def _signal_max(rows: list[dict]) -> float:
    return min(float(r["max_value"]) for r in rows if str(r["signal_id"]) == SIGNAL_ID and r.get("max_value"))


def test_harsh_turn_is_signal_120_in_deg_per_second():
    assert _rule_unit(_catalog_rows()) == UNIT


@pytest.mark.parametrize("writer", ["seed_event_catalog", "seed_signal_catalog", "align DESIRED set"])
def test_every_writer_reads_harsh_turn_with_the_deg_s_threshold(writer):
    rows = _catalog_rows()
    assert _rule_unit(rows) == UNIT, "signal 120's unit changed: restate the harsh-cornering threshold in it"
    fields, op, value = _writers()[writer]
    assert list(fields) == [FIELD]
    assert op == ">"
    assert abs(float(value) - _derived_threshold_deg_s()) <= 0.5, (
        f"{writer}: {value} is not the deg/s derivation ({_derived_threshold_deg_s():.1f})")
    assert ORDINARY_TURN_DEG_S < float(value) < _signal_max(rows), (
        f"{writer}: {value} deg/s is not between an ordinary turn ({ORDINARY_TURN_DEG_S:.0f}) and 120's maximum")


def test_writers_agree():
    assert len({w[2] for w in _writers().values()}) == 1, _writers()


def test_the_old_m_per_s2_number_fails_the_checks():
    """Harness check: the 4.4 every writer carried until 2026-12-15 is refused by the same two checks."""
    old = 4.4
    assert abs(old - _derived_threshold_deg_s()) > 0.5
    assert not ORDINARY_TURN_DEG_S < old


def test_a_second_signal_naming_harsh_turn_is_refused():
    rows = _catalog_rows() + [{"signal_id": "127", "json_field": FIELD, "unit": "m/s^2"}]
    with pytest.raises(AssertionError):
        _rule_unit(rows)


def test_a_unit_change_on_120_is_refused():
    rows = [dict(r, unit="m/s^2") if str(r["signal_id"]) == SIGNAL_ID else r for r in _catalog_rows()]
    assert _rule_unit(rows) != UNIT


# ── The DBC states the same unit (prompt 350, from p340 cycle-1 suggestion) ────────────────────────────────────────
#
# cms-fleet.dbc carries the yaw rate twice: `HarshTurn` (frame 0x140, signal 120's CAN source) and `SafetyHarshTurn`
# (the safety-event frame). `SafetyHarshTurn` had unit "" while the simulator wrote deg/s into it. Nothing at runtime
# reads DBC units (decoder rows take factor/offset only), so this pins documentation, not decoding.
# Mutants (prompt 350): SafetyHarshTurn unit back to "" (fails); HarshTurn unit -> "m/s^2" (fails).

_DBC = _SCRIPTS.parents[1] / "services" / "simulation" / "can" / "cms-fleet.dbc"


def _dbc_harsh_turn_units() -> dict[str, str]:
    import cantools  # deployment/requirements.txt pin; imported here so the other checks need no cantools

    db = cantools.database.load_file(str(_DBC), strict=False)
    return {s.name: (s.unit or "") for m in db.messages for s in m.signals if s.name.endswith("HarshTurn")}


def test_every_dbc_harsh_turn_signal_is_in_120s_unit():
    units = _dbc_harsh_turn_units()
    assert {"HarshTurn", "SafetyHarshTurn"} <= set(units), units
    want = _rule_unit(_catalog_rows())
    assert units == {name: want for name in units}, units
