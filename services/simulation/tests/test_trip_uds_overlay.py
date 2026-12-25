"""A trip intent's fault codes reach the CAN bus for that trip only.

issues/2026-10-19-reuse-path-sim-dtc-never-on-bus/: on the warm-agent (trip intent)
path, maintenance scenarios with a dtc_code never put their code on the bus. The
intent's `uds_dtc_map` was always "" and the sidecar's UDS responder served only the
vehicle's `faultState`, so 109 polls in one run saw only the standing P0171.
"""
import json
import os
import sys
import threading
from unittest.mock import MagicMock

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.dirname(_HERE))

import realtime_telemetry_simulator as rts  # noqa: E402
from test_presence_loop_trip_intent import _make_presence  # noqa: E402

FAULT_STATE = {"2": {"req": "0x7E1", "resp": "0x7E9", "dtcs": ["P0171"]}}
TRIP_MAP = {"ECU2": {"req": "0x7E1", "resp": "0x7E9", "dtcs": ["P0217"]}}


# ── parse_trip_uds_map ────────────────────────────────────────────────

def test_parse_accepts_json_string_and_map():
    assert rts.parse_trip_uds_map(json.dumps(TRIP_MAP)) == TRIP_MAP
    assert rts.parse_trip_uds_map(TRIP_MAP) == TRIP_MAP


def test_parse_empty_and_garbage_is_empty_never_raises():
    for raw in (None, "", {}, "not json", "[1,2]", 7, {"ECU2": "x"},
                {"ECU2": {"req": "0x7E1", "dtcs": ["P0217"]}},          # no resp
                {"ECU2": {"req": "0x7E1", "resp": "0x7E9", "dtcs": "P0217"}}):
        assert rts.parse_trip_uds_map(raw) == {}, raw


def test_parse_clamps_codes_and_drops_non_strings():
    raw = {"ECU2": {"req": "0x7E1", "resp": "0x7E9",
                    "dtcs": [f"P0{i:03d}" for i in range(15)] + [None, 5]}}
    out = rts.parse_trip_uds_map(raw)
    assert len(out["ECU2"]["dtcs"]) == 10


# ── merge_uds_maps ────────────────────────────────────────────────────

def test_merge_joins_entries_on_the_same_ecu_address():
    merged = rts.merge_uds_maps(FAULT_STATE, TRIP_MAP)
    # One entry for 0x7E1, not two responders answering the same request.
    assert list(merged) == ["2"]
    assert merged["2"]["dtcs"] == ["P0171", "P0217"]


def test_merge_adds_a_new_ecu_and_dedups_codes():
    other = {"ECU1": {"req": "0x7E0", "resp": "0x7E8", "dtcs": ["C1234"]}}
    merged = rts.merge_uds_maps(FAULT_STATE, {**other, "x": {"req": "0x7E1", "resp": "0x7E9", "dtcs": ["P0171"]}})
    assert merged["ECU1"]["dtcs"] == ["C1234"]
    assert merged["2"]["dtcs"] == ["P0171"]


def test_merge_does_not_mutate_inputs():
    base = json.loads(json.dumps(FAULT_STATE))
    rts.merge_uds_maps(base, TRIP_MAP)
    assert base == FAULT_STATE


# ── PresenceLoop: codes on the bus during the trip, gone after ────────

def _drive(intent, *, run_trips_raises=False):
    pl, sim = _make_presence()
    pl._fault_state_uds_map = MagicMock(return_value=json.loads(json.dumps(FAULT_STATE)))
    calls = []
    orig = rts.ensure_uds_responder
    rts.ensure_uds_responder = lambda m: calls.append(json.loads(json.dumps(m)))
    seen = {}

    def spy_run_trips(n, **kw):
        seen["at_trip"] = calls[-1] if calls else None
        if run_trips_raises:
            raise RuntimeError("injected")

    polls = [intent, None, None]
    pl.poll_trip_intent = lambda: polls.pop(0) if polls else None
    pl.consume_trip_intent = MagicMock(return_value=True)
    pl.run_trips = spy_run_trips
    pl.idle_emit = MagicMock(return_value=[])
    pl.heartbeat = MagicMock()
    stop = threading.Event()
    threading.Timer(0.12, stop.set).start()
    try:
        pl.run(idle_interval=0, _stop_event=stop)
    finally:
        rts.ensure_uds_responder = orig
    return pl, calls, seen


def _intent(uds):
    return {"simulationId": "sim-1", "tripsCount": 1, "uds_dtc_map": uds}


def test_trip_codes_are_on_the_bus_while_the_trip_runs():
    _, calls, seen = _drive(_intent(json.dumps(TRIP_MAP)))
    assert seen["at_trip"] == {"2": {"req": "0x7E1", "resp": "0x7E9", "dtcs": ["P0171", "P0217"]}}


def test_trip_codes_leave_the_bus_when_the_trip_ends():
    pl, calls, _ = _drive(_intent(json.dumps(TRIP_MAP)))
    assert calls[-1] == FAULT_STATE
    assert pl._trip_uds_overlay == {}


def test_trip_codes_leave_the_bus_even_if_the_trip_fails():
    pl, calls, _ = _drive(_intent(json.dumps(TRIP_MAP)), run_trips_raises=True)
    assert calls[-1] == FAULT_STATE
    assert pl._trip_uds_overlay == {}


def test_intent_without_codes_serves_fault_state_only():
    _, calls, seen = _drive(_intent(""))
    assert seen["at_trip"] == FAULT_STATE
    assert all(c == FAULT_STATE for c in calls)
