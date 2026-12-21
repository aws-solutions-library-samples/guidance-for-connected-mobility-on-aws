# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The coverage route's car plan (spec 2026-12-10-critical-events-stage-2 D7, T7.2).

``main_api/critical_car_coverage.json`` is what ``compile_critical_campaigns.py --write-coverage-plan`` makes from
the checked-in rule rows, signal catalog and FWE model manifests. These tests fail while the committed copy differs
(regenerate it), and pin the plan's per-model verdicts and the window-only rule.
"""
from __future__ import annotations

import copy
import json
import os
import sys

import pytest

_SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import compile_critical_campaigns as cc  # noqa: E402


@pytest.fixture(scope="module")
def inputs():
    catalog = cc.load_catalog()
    return (cc.load_rule_rows(), cc.load_model_signals(catalog), cc.catalog_index(catalog),
            cc.catalog_names(catalog), cc.load_frame_cycles(catalog))


@pytest.fixture(scope="module")
def plan(inputs):
    return cc.coverage_plan(*inputs)


def test_committed_plan_is_what_the_checked_in_inputs_compile_to(plan):
    with open(cc.COVERAGE_PLAN_PATH, encoding="utf-8") as fh:
        committed = fh.read()
    assert committed == cc.coverage_plan_text(plan), (
        "main_api/critical_car_coverage.json is stale: run "
        "deployment/scripts/compile_critical_campaigns.py --write-coverage-plan")


def test_every_compiled_campaign_is_a_could_run_entry(inputs, plan):
    rows, models, idx, _names, cycles = inputs
    campaigns, _skips, _refusals = cc.compile_rows(rows, models, idx, cycles)
    from_plan = {m["campaignId"] for e in plan["events"].values() if e["carForm"]
                 for m in e["models"].values() if m["state"] == "COULD_RUN"}
    # Geofencing T7.2: vehicle_moved's campaign compiles but its event stays out of the plan (fence-list coverage).
    moved = {c["campaignId"] for c in campaigns if c["campaignName"] == "cms-critical-vehicle_moved"}
    assert moved and "critical_event.vehicle_moved" not in plan["events"]
    assert from_plan == {c["campaignId"] for c in campaigns} - moved


def test_every_car_form_event_lists_every_model(inputs, plan):
    models = inputs[1]
    for event_id, entry in plan["events"].items():
        if entry["carForm"]:
            assert sorted(entry["models"]) == sorted(models), event_id


def test_cloud_only_rule_types_are_not_car_expressible(plan):
    ev = plan["events"]
    assert ev["critical_event.crash_silent"] == {"carForm": False,
                                                 "notCarExpressible": "rule_type absence runs only in the cloud"}
    assert ev["critical_event.stranded"]["notCarExpressible"] == "rule_type hold runs only in the cloud"
    assert ev["critical_event.tire_overheat"] == {"carForm": False}  # condition row, no car form authored
    assert not any(k.startswith("critical_event.geofence") for k in ev)  # no rule_type: not in the plan


def test_powertrain_gate_is_not_applicable_with_its_reason(plan):
    stall = plan["events"]["critical_event.engine_stalled_moving"]["models"]
    assert stall["MERIDIAN-MISTRAL"]["state"] == "COULD_RUN"
    assert stall["MERIDIAN-AZIMUTH"] == {"state": "NOT_APPLICABLE", "reason": "powertrain EV not in [ICE]"}


def test_model_missing_an_input_is_not_decoded_with_the_input_named(inputs):
    rows, models, idx, names, cycles = inputs
    models = copy.deepcopy(models)
    models["MERIDIAN-AZIMUTH"]["signal_ids"] = models["MERIDIAN-AZIMUTH"]["signal_ids"] - {1401}
    entry = cc.coverage_plan(rows, models, idx, names, cycles)["events"]["critical_event.wheel_vibration_severe"]
    assert entry["models"]["MERIDIAN-AZIMUTH"] == {
        "state": "NOT_DECODED", "missing": [{"signalId": 1401, "name": names[1401]}]}
    assert names[1401]
    assert entry["models"]["MERIDIAN-WINDROSE"]["state"] == "COULD_RUN"


def test_car_form_row_without_rule_type_is_planned_as_a_condition(inputs):
    """_check_row defaults rule_type to condition; the plan must agree (review t72 c1 S1), not KeyError."""
    rows, models, idx, names, cycles = inputs
    rows = copy.deepcopy(rows)
    row = next(r for r in rows if r.get("event_id") == "critical_event.crash_stopped")
    del row["rule_type"]
    entry = cc.coverage_plan(rows, models, idx, names, cycles)["events"]["critical_event.crash_stopped"]
    assert entry["carForm"] is True
    assert all(m["state"] == "COULD_RUN" for m in entry["models"].values())


def test_refused_row_writes_no_plan(inputs):
    rows, models, idx, names, cycles = inputs
    rows = copy.deepcopy(rows)
    bad = next(r for r in rows if r.get("event_id") == "critical_event.tire_blowout")
    bad["car_form"]["minimumIntervalMs"] = 10
    with pytest.raises(ValueError, match="tire_blowout TRIGGER_INTERVAL_TOO_SHORT"):
        cc.coverage_plan(rows, models, idx, names, cycles)


@pytest.mark.parametrize("condition, expected", [
    ("last_window_max(signal(196), 3000) < 100 OR last_window_max(signal(199), 3000) < 100", True),
    ("prev_last_window_avg(signal(66), 2000) > 30", True),
    ("last_window_max(signal(56), 3000) < 100 AND signal(66) > 25", False),
    ("signal(1407) == 1 AND signal(66) < 3.2", False),
    ("signal (66) > 1 AND last_window_min(signal(66), 1000) > 0", False),
])
def test_window_only(condition, expected):
    assert cc.is_window_only(condition) is expected


def test_shipped_window_only_flags(plan):
    ev = plan["events"]
    assert ev["critical_event.tire_blowout"]["windowOnly"] is True
    assert ev["critical_event.wheel_vibration_severe"]["windowOnly"] is True
    assert ev["critical_event.crash_stopped"]["windowOnly"] is False


def test_cli_writes_the_plan(tmp_path, capsys):
    out = tmp_path / "plan.json"
    assert cc.main(["--write-coverage-plan", str(out)]) == 0
    with open(cc.COVERAGE_PLAN_PATH, encoding="utf-8") as fh:
        assert out.read_text(encoding="utf-8") == fh.read()
    json.loads(out.read_text(encoding="utf-8"))
