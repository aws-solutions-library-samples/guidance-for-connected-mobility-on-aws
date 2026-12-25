# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Geofencing T7.6 (spec 2026-12-12-geofencing D7, live table row "vehicle_moved car trigger"): the ``towed`` preset on
an FWE (CAN-mode) car holds the bus the way the stage 2b presets do, so the car's FWE agent sees ignition and speed at
the DBC frame cycle and the ``cms-critical-vehicle_moved`` campaign's 62 s upload holds the engine's 60 s hold.

Each test drives the REAL sender path (``_open_critical_hold``, ``publish_can``, the hold's ``tick`` on a fake clock,
from test_critical_event_stage2b_scenarios), decodes the captured frames with the DBC into catalog units, runs the
seeded car condition over them (the FWE trigger), builds the compiled campaign's upload (the mirror in
deployment/scripts/tests/test_car_trigger_confirmable.py) and checks the engine's moved hold opens on it.

Mutations (each caught):
  T1 'towed' left out of CE_HOLD_SCENARIO_NAMES (plain once-per-tick path) -> test_towed_holds_the_bus_in_can_mode,
     test_towed_upload_opens_the_moved_hold
  T2 'towed' added to CE2B_SCENARIO_NAMES instead (gets the 2b signal shapes) -> test_towed_is_not_a_2b_shape_preset
  T3 the realistic-bus guard keyed on CE2B_SCENARIO_NAMES -> test_realistic_bus_stays_off_for_towed
  T4 towed's moving speed 3-5 mph (under the trigger) -> test_towed_upload_opens_the_moved_hold
  T5 towed moving with the ignition on -> test_towed_upload_opens_the_moved_hold
"""
from __future__ import annotations

import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import test_critical_event_stage2b_scenarios as s2b  # noqa: E402

s2a, rts, mirror = s2b.s2a, s2b.rts, s2b.mirror
MOVED = "critical_event.vehicle_moved"
ROW = s2b.ROWS[MOVED]
bus = s2b.bus  # the module-scoped fixture


def _towed_frames(vehicle=None, ticks: int = 30) -> list:
    return s2b._drive(vehicle or s2a._ICE, "towed", ticks=ticks)


def _compiled_moved() -> dict:
    cc = mirror.cc
    catalog = cc.load_catalog()
    campaigns, _skips, refusals = cc.compile_rows([ROW], cc.load_model_signals(catalog), cc.catalog_index(catalog),
                                                  cc.load_frame_cycles(catalog))
    assert refusals == []
    return campaigns[0]


def test_towed_holds_the_bus_in_can_mode(bus):
    """publish_can writes nothing itself while towed runs on an FWE car; the hold repeats frame 0x100 (ignition and
    speed) at its 100 ms DBC cycle."""
    frames = _towed_frames(ticks=6)
    clock = s2b._Clock()
    sim, writer, made = s2b._can_sim("towed", clock)
    direct, hold = s2b._send(sim, writer, clock, frames)
    assert made and hold is made[0] and hold._overlay_fn is None, "a base-only CyclicCanBus"
    assert direct == [0] * len(frames)
    _enc, cycles, route = bus
    fid = route[66][0].frame_id
    assert fid == route[60][0].frame_id == 0x100 and cycles[fid] == 100
    span = frames[-1]["timestamp"] / 1000.0 + s2a._TICK_S - frames[0]["timestamp"] / 1000.0
    n = sum(1 for _t, m in writer.sent if m.arbitration_id == fid)
    assert n >= int(span * 10) - 1, (n, span)
    assert not sim.__dict__.get("_ce2b_holds"), "closed after the run"


def test_towed_upload_opens_the_moved_hold(bus):
    """The held towed stream fires the seeded car condition once the plan starts moving with the ignition off, and
    the compiled campaign's upload (last maxSampleCount samples up to trigger + 62 s) opens the engine's hold."""
    stream = s2b._sender_stream(bus, "towed", _towed_frames())
    stream = [r for r in stream if r[1] in (60, 66)]
    campaign = _compiled_moved()
    t_trig, upload = mirror._upload(campaign, ROW, stream, 0, 0, False)
    assert t_trig is not None, "the car condition never fired on the towed stream"
    assert {sid for _t, sid, _v in upload} == {60, 66}
    assert all(v == 0.0 for _t, sid, v in upload if sid == 60), "the ignition stays off through the upload"
    assert mirror._moved_confirmed(upload)


def test_parked_part_of_towed_does_not_trigger(bus):
    """The plan's parked readings (ignition on, then off, stopped) never fire the car condition."""
    frames = _towed_frames(ticks=3)  # 2 parked with the ignition on, 1 off: no movement yet
    stream = [r for r in s2b._sender_stream(bus, "towed", frames) if r[1] in (60, 66)]
    assert s2b._first_true(ROW["car_form"]["condition"], ROW, stream) is None


def test_mqtt_towed_keeps_the_plain_path(bus):
    """Control: towed on an MQTT (non-FWE) car opens no hold; group 6's cloud-form checks run unchanged."""
    sim = s2a._make_sim(critical_scenario="towed", mode="mqtt")
    assert sim._open_critical_hold(s2b._VID) is None


def test_towed_is_not_a_2b_shape_preset():
    assert "towed" in rts.CE_HOLD_SCENARIO_NAMES and "towed" not in rts.CE2B_SCENARIO_NAMES
    assert set(rts.CE2B_SCENARIO_NAMES) < set(rts.CE_HOLD_SCENARIO_NAMES)
    assert "towed" in rts.GEOFENCE_SCENARIO_NAMES


def test_towed_refused_when_two_cars_share_a_writer():
    a, b = dict(s2a._ICE, vehicleId="CAR-A"), dict(s2a._ICE, vehicleId="CAR-B")
    import can_encoder
    sim = s2a._make_sim(critical_scenario="towed", mode="can", can_encoder=can_encoder.CANEncoder())
    sim.can_writer, sim.can_writers = s2b._SendLog("vcan0"), {}
    refusal = sim._ce2b_shared_writer_refusal([a, b])
    assert refusal and "towed holds each car's CAN bus" in refusal


def test_realistic_bus_stays_off_for_towed():
    src = open(rts.__file__, encoding="utf-8").read()
    assert "_ce2b_hold = getattr(sim, 'critical_scenario', None) in CE_HOLD_SCENARIO_NAMES" in src


@pytest.mark.parametrize("vehicle", [s2a._ICE, s2a._EV], ids=["ice", "ev"])
def test_towed_plan_moves_with_the_ignition_off(vehicle):
    """The plan the hold carries: 2 parked with the ignition on, 1 off, then 20 readings at 8-15 mph ignition off."""
    frames = _towed_frames(vehicle, ticks=25)
    moving = [f for f in frames if f["speed"] > 0]
    assert len(moving) == 20
    assert all(not f["ignitionOn"] and 8.0 <= f["speed"] <= 15.0 for f in moving)
