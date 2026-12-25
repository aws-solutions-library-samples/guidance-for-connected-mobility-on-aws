# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``--ce-onset-s`` (prompt 460, spec 2026-12-21-car-trigger-post-load-hold): the crash and 2b presets start their
fault after that many seconds of driving instead of CE_ONSET_MIN, so a live check can put a P0 car condition in a
drive's first seconds, right after FWE has loaded its campaigns. Other presets ignore it. Also the "mph" label on
the human-readable telemetry line (geofencing decision 166).

Mutations (each caught):
  onset override ignored (VehicleState keeps CE_ONSET_MIN) -> test_onset_zero_starts_the_fault_on_the_first_reading
  override applied to every preset -> test_override_ignored_for_other_presets
  argparse bound dropped -> test_cli_bounds
  label back to km/h -> test_speed_log_label_is_mph
"""
from __future__ import annotations

import argparse
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import test_critical_event_stage2a_scenarios as s2a  # noqa: E402

rts = s2a.rts


def _vs_after(vehicle, scenario, ticks, **extra):
    """(frames, VehicleState) for a drive of *ticks* 15 s readings."""
    import random
    random.seed(7)
    sim = s2a._make_sim(critical_scenario=scenario, **extra)
    vs = rts.VehicleState(vehicle["vehicleId"], 7)
    sim.apply_forced_alert_params(vs)
    out = []
    with s2a.SimClock(rts, tick_s=s2a._TICK_S) as clk:
        for _ in range(ticks):
            clk.tick()
            t = sim.generate_telemetry_data(vehicle, vs, False)
            vs.last_timestamp = t["timestamp"]
            out.append(t)
    return out, vs


def _first_driving(frames):
    return next(i for i, f in enumerate(frames) if float(f.get("speed") or 0) > 0)


def test_default_onset_is_unchanged():
    frames, vs = _vs_after(s2a._ICE, "crash", 12)
    assert vs.ce_onset_min == rts.CE_ONSET_MIN == 0.5
    i = next(i for i, f in enumerate(frames) if f["crash_detected"] == 1)
    assert i >= rts.CE_ONSET_MIN * s2a._PER_MIN - 1


@pytest.mark.parametrize("scenario", ["crash", "tire_blowout", "wheel_vibration_severe", "engine_stalled_moving",
                                      "tire_sensor_fault"])
def test_onset_zero_starts_the_fault_on_the_first_reading(scenario):
    frames, vs = _vs_after(s2a._ICE, scenario, 6, ce_onset_s=0.0)
    assert vs.ce_onset_min == 0.0
    if scenario == "crash":
        i = next(i for i, f in enumerate(frames) if f["crash_detected"] == 1)
        assert i == 0, i
    else:
        assert vs.ce2b_onset_ts is not None
        assert vs.ce2b_onset_ts == frames[_first_driving(frames)]["timestamp"]


def test_onset_later_than_default():
    frames, vs = _vs_after(s2a._ICE, "crash", 12, ce_onset_s=90.0)
    assert vs.ce_onset_min == 1.5
    i = next(i for i, f in enumerate(frames) if f["crash_detected"] == 1)
    assert i >= 1.5 * s2a._PER_MIN - 1


def test_override_ignored_for_other_presets():
    _frames, vs = _vs_after(s2a._ICE, "oil_pressure_lost", 2, ce_onset_s=0.0)
    assert vs.ce_onset_min == rts.CE_ONSET_MIN
    _frames, vs = _vs_after(s2a._ICE, None, 2, ce_onset_s=0.0)
    assert vs.ce_onset_min == rts.CE_ONSET_MIN


def test_onset_scenarios_are_crash_and_2b():
    assert rts.CE_ONSET_SCENARIO_NAMES == ("crash",) + rts.CE2B_SCENARIO_NAMES


@pytest.mark.parametrize("ok", ["0", "2", "30", "300"])
def test_cli_accepts(ok):
    assert rts._ce_onset_s(ok) == float(ok)


@pytest.mark.parametrize("bad", ["-1", "300.5", "nan", "inf", "soon"])
def test_cli_bounds(bad):
    with pytest.raises(argparse.ArgumentTypeError):
        rts._ce_onset_s(bad)


def test_speed_log_label_is_mph():
    """telemetry_data['speed'] is mph (the DBC's unit; the AZIMUTH manifest converts signal 66 to km/h), so the
    human-readable line says mph (geofencing decision 166)."""
    src = open(rts.__file__, encoding="utf-8").read()
    assert "{telemetry_data['speed']:.1f} mph at (" in src
    assert "{telemetry_data['speed']:.1f} km/h at (" not in src
