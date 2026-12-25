# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for compile_critical_campaigns.py (spec 2026-12-10-critical-events-stage-2 D6, task T6.2).

Fixture rule rows follow D6's ``car_form`` shape; T6.5 adds the real rows to seed_critical_events later.
No AWS: boto3 constructors are patched to raise in the CLI test. No mvn: ``subprocess.run`` is stubbed for every
test (autouse ``mvn``), because ``--out-dir`` runs the Java check by default.
"""
from __future__ import annotations

import copy
import json
import os
import sys
import types

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.abspath(os.path.join(_HERE, ".."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import compile_critical_campaigns as cc  # noqa: E402

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

MODELS = {
    "MODEL-FULL": {"ref": "model-full-v1", "signal_ids": frozenset({56, 66, 67, 69})},
    "MODEL-NO-66": {"ref": "model-no66-v1", "signal_ids": frozenset({56, 67, 69})},
}
CATALOG = {
    56: {"cycle_ms": 100, "string": False, "unit": "rpm"},
    66: {"cycle_ms": 1000, "string": False, "unit": "km/h"},
    67: {"cycle_ms": None, "string": False, "unit": "kPa"},
    69: {"cycle_ms": None, "string": False, "unit": "kPa"},
}
# DBC frame cycles: a row with car_form.sample_interval_ms needs them (review g6a cycle 3 S2).
FRAMES = {56: 100, 66: 100, 67: 1000, 69: 1000}


def _stall_row(**car_overrides) -> dict:
    """A P0 condition row: engine speed collapses while moving; windows of 10 s (prev_ → 30 s history)."""
    car = {"condition": "signal(56) < 100 AND signal(66) > 5", "minimumIntervalMs": 1000}  # the P0 floor (p460)
    car.update(car_overrides)
    return {
        "event_id": "critical_event.engine_stalled_moving",
        "severity_hint": "P0",
        "rule_type": "condition",
        "condition": "signal(56) < 100 AND prev_last_window_avg(signal(66), 10000) > 5",
        "inputs": [{"signal_id": 56, "unit": "rpm"}, {"signal_id": 66, "unit": "km/h"}],
        "car_form": car,
    }


def _tire_row() -> dict:
    """A P0 per-wheel row (any_of) whose inputs have no catalog cycle_ms: intervals come from car_form."""
    return {
        "event_id": "critical_event.tire_blowout",
        "severity_hint": "P0",
        "rule_type": "condition",
        "any_of": [
            {"label": "FL", "condition": "prev_last_window_avg(signal(67), 60000) - last_window_avg(signal(67), 60000) >= 10"},
            {"label": "FR", "condition": "prev_last_window_avg(signal(69), 60000) - last_window_avg(signal(69), 60000) >= 10"},
        ],
        "clear": {"condition": "last_window_avg(signal(67), 3600000) >= 28"},  # clear windows don't size buffers
        "inputs": [{"signal_id": 67, "unit": "kPa"}, {"signal_id": 69, "unit": "kPa"}],
        "car_form": {
            "condition": "signal(67) < 15 OR signal(69) < 15",
            "sample_interval_ms": {"67": 500, "69": 500},  # half the 1000 ms frame (t71 c1 W2)
        },
    }


class _Mvn:
    """Stub for ``subprocess.run``: records calls, returns ``returncode`` (or ``fail_refs`` → 1)."""

    def __init__(self):
        self.calls = []
        self.fail_refs = set()
        self.raise_exc = None
        self.seen_files = []

    def __call__(self, argv, cwd=None, env=None, check=False):
        self.calls.append((argv, cwd, dict(env or {})))
        if self.raise_exc:
            raise self.raise_exc
        rows_file = env["LIVE_ROWS_FILE"]
        self.seen_files.append(os.path.exists(rows_file))
        failed = any(f"{os.sep}{ref}{os.sep}" in rows_file for ref in self.fail_refs)
        return types.SimpleNamespace(returncode=1 if failed else 0)


@pytest.fixture(autouse=True)
def mvn(monkeypatch):
    stub = _Mvn()
    monkeypatch.setattr(cc.subprocess, "run", stub)
    return stub


def _run(rows, tmp_path, **kw):
    out = tmp_path / "out"
    kw.setdefault("frame_cycles", FRAMES)
    rc = cc.run(rows, MODELS, CATALOG, out_dir=str(out), **kw)
    return rc, out


# ---------------------------------------------------------------------------
# MUST 1: one row per model that decodes every input; skip line otherwise
# ---------------------------------------------------------------------------

def test_one_row_per_model_decoding_every_input_and_skip_names_missing(capsys):
    campaigns, skips, refusals = cc.compile_rows([_stall_row(), _tire_row()], MODELS, CATALOG, FRAMES)
    assert refusals == []
    ids = [c["campaignId"] for c in campaigns]
    assert ids == [
        "cms-critical-engine_stalled_moving#model-full-v1",
        "cms-critical-tire_blowout#model-full-v1",
        "cms-critical-tire_blowout#model-no66-v1",
    ]
    assert skips == [("cms-critical-engine_stalled_moving", "MODEL-NO-66", [66])]
    cc.run([_stall_row()], MODELS, CATALOG, frame_cycles=FRAMES)
    assert "SKIP cms-critical-engine_stalled_moving MODEL-NO-66: manifest does not decode inputs [66]" \
        in capsys.readouterr().out


def test_rows_without_car_form_compile_nothing(capsys):
    row = _stall_row()
    del row["car_form"]
    assert cc.compile_rows([row], MODELS, CATALOG) == ([], [], [])
    assert cc.run([row], MODELS, CATALOG) == 0
    assert "nothing to compile" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# MUST 2: name, trigger, signals, sample buffers, post-trigger, row shape
# ---------------------------------------------------------------------------

def test_name_trigger_signals_and_row_shape():
    (c,), _skips, _ = cc.compile_rows([_stall_row()], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG)
    assert c["campaignName"] == "cms-critical-engine_stalled_moving"
    assert c["collectionScheme"]["triggerMode"] == "RISING_EDGE"
    assert c["collectionScheme"]["type"] == "CONDITION_BASED"
    assert c["collectionScheme"]["conditionExpression"] == "signal(56) < 100 AND signal(66) > 5"
    assert c["collectionScheme"]["minimumIntervalMs"] == 1000
    assert c["signalsToCollect"] == [56, 66]
    assert set(c) == {"campaignId", "campaignName", "status", "targetArn", "description", "collectionScheme",
                      "signalsToCollect", "owner", "restrictToDecoderManifest"}
    assert (c["status"], c["targetArn"], c["owner"], c["restrictToDecoderManifest"]) == \
        ("ACTIVE", "template", "oem", "model-full-v1")


def test_max_sample_count_covers_longest_window_at_sample_rate():
    # history = 3 * 10 000 (prev_ window on epoch-aligned windows); 56 at 100 ms → ceil(30000/100)+1, 66 at
    # 1000 ms → ceil(30000/1000)+1
    (c,), _, _ = cc.compile_rows([_stall_row()], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG)
    assert c["collectionScheme"]["signalOptions"] == {
        "56": {"maxSampleCount": 301, "minimumSamplingIntervalMs": 100},
        "66": {"maxSampleCount": 31, "minimumSamplingIntervalMs": 1000},
    }
    # tire: 3 * 60 000 at the 1000 ms frame (override 500 ms) → 181; the 1 h clear window is ignored
    tire = [x for x in cc.compile_rows([_tire_row()], MODELS, CATALOG, FRAMES)[0]][0]
    assert tire["collectionScheme"]["signalOptions"]["67"] == {"maxSampleCount": 181, "minimumSamplingIntervalMs": 500}


def test_summed_max_sample_count_over_the_record_total_is_refused():
    """Decision 52: 56 at 10 ms over a 30 s history is 3001 samples, 66 at 10 ms another 3001: 6002 > 4000 (frames
    at 5 ms here, so the count is sized at the interval, and 10 ms decimates, outside the half-cycle rule)."""
    frames = {56: 5, 66: 5}
    row = _stall_row(sample_interval_ms={"56": 10, "66": 10})
    _c, _s, refusals = cc.compile_rows([row], MODELS, CATALOG, frames)
    assert [r.code for r in refusals] == ["SAMPLE_BUFFER_OVER_TOTAL"]
    ok_row = _stall_row(sample_interval_ms={"56": 20, "66": 20})   # 1501 + 1501 = 3002
    (c,), _, refusals = cc.compile_rows([ok_row], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG, frames)
    assert refusals == []
    assert sum(o["maxSampleCount"] for o in c["collectionScheme"]["signalOptions"].values()) == 3002


def test_total_sample_cap_boundary_is_inclusive(monkeypatch):
    row = _stall_row()   # 301 + 31 = 332
    monkeypatch.setattr(cc, "FULL_SAMPLE_TOTAL_CAP", 332)
    assert cc.compile_rows([row], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG)[2] == []
    monkeypatch.setattr(cc, "FULL_SAMPLE_TOTAL_CAP", 331)
    assert [r.code for r in cc.compile_rows([row], MODELS, CATALOG)[2]] == ["SAMPLE_BUFFER_OVER_TOTAL"]


def test_total_sample_cap_matches_the_java_processor():
    import re
    java = os.path.join(_SCRIPTS_DIR, "..", "..", "modules", "flink", "src", "main", "java", "com", "cms",
                        "telemetry", "FWTelemetryProcessor.java")
    m = re.search(r"static final int FULL_SAMPLE_TOTAL_CAP\s*=\s*(\d+)\s*;", open(java, encoding="utf-8").read())
    assert m, "FULL_SAMPLE_TOTAL_CAP not found in FWTelemetryProcessor.java"
    assert int(m.group(1)) == cc.FULL_SAMPLE_TOTAL_CAP


def test_history_formula_edges():
    assert cc.history_ms(["signal(1) > 2"]) == 0
    assert cc.max_sample_count(0, 100) == 1
    # Epoch-aligned engine windows (review g6a cycle 2 W2): last_window_* 2W, prev_last_window_* 3W.
    assert cc.history_ms(["last_window_max(signal(1), 5000) > 1 AND prev_last_window_min(signal(2), 3000) < 1"]) == 10000
    assert cc.history_ms(["prev_last_window_min(signal(2), 4000) < 1"]) == 12000
    # A windowed car condition fires up to its own window (prev_: two) after the cloud's could first match.
    assert cc.car_lag_ms("signal(1) > 2") == 0
    assert cc.car_lag_ms("last_window_max(signal(1), 3000) < 1 OR prev_last_window_min(signal(2), 1000) > 0") == 3000
    row = {"condition": "last_window_avg(signal(1), 2000) > 1",
           "car_form": {"condition": "last_window_max(signal(1), 3000) < 100"}}
    assert cc.row_history_ms(row) == 4000 + 3000
    assert cc.max_sample_count(6001, 1000) == 8


def test_unknown_sample_interval_refused():
    row = _tire_row()
    del row["car_form"]["sample_interval_ms"]
    _c, _s, refusals = cc.compile_rows([row], MODELS, CATALOG)
    assert [r.code for r in refusals] == ["SAMPLE_INTERVAL_UNKNOWN"]


def test_p0_post_trigger_duration_defaults_to_zero():
    """Mutant (d): a non-zero default/forced postTriggerCollectionDuration for P0 fails here."""
    campaigns, _, _ = cc.compile_rows([_stall_row(), _tire_row()], MODELS, CATALOG, FRAMES)
    assert campaigns and all(c["collectionScheme"]["postTriggerCollectionDuration"] == 0 for c in campaigns)


@pytest.mark.parametrize("post", [10001, 600000, -1, 1.5, True, "5000", None])
def test_p0_post_trigger_over_the_longest_cloud_window_refused(tmp_path, post):
    """T7.1d: a P0 row's P is bounded by its longest cloud window (``_stall_row``: 10 000 ms). Mutant (b), the bound
    removed, fails here."""
    rc, out = _run([_stall_row(postTriggerCollectionDuration=post)], tmp_path)
    assert rc == 2 and not out.exists()
    assert [r.code for r in cc.compile_rows([_stall_row(postTriggerCollectionDuration=post)], MODELS, CATALOG)[2]] \
        == ["P0_POST_TRIGGER_OVER_WINDOW"]


def test_p0_post_trigger_bound_is_zero_without_a_cloud_window():
    row = _stall_row(postTriggerCollectionDuration=1)
    row["condition"] = "signal(56) < 100 AND signal(66) > 5"
    assert [r.code for r in cc.compile_rows([row], MODELS, CATALOG)[2]] == ["P0_POST_TRIGGER_OVER_WINDOW"]


def test_p0_post_trigger_within_the_window_compiles_and_sizes_the_buffer():
    """P ≤ W compiles, and the buffer holds history + P (FWE uploads the last maxSampleCount at trigger + P)."""
    (base,), _, _ = cc.compile_rows([_stall_row()], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG)
    (c,), _, refusals = cc.compile_rows([_stall_row(postTriggerCollectionDuration=10000)],
                                        {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG)
    assert refusals == [] and c["collectionScheme"]["postTriggerCollectionDuration"] == 10000
    for sid, o in c["collectionScheme"]["signalOptions"].items():
        b = base["collectionScheme"]["signalOptions"][sid]
        rate = 30000 / (b["maxSampleCount"] - 1)
        assert o["maxSampleCount"] == cc.max_sample_count(40000, round(rate)) > b["maxSampleCount"]
    assert cc.buffer_ms({**_stall_row(postTriggerCollectionDuration=10000)}) == 40000


def test_p0_post_trigger_buffer_still_capped():
    """T6.4's per-record cap applies to the history + P buffer: 1501 + 1501 = 3002 passes at P 0 (above), and
    P = 10 000 makes it 2001 + 2001 = 4002 > 4000."""
    row = _stall_row(postTriggerCollectionDuration=10000, sample_interval_ms={"56": 20, "66": 20})
    codes = [r.code for r in cc.compile_rows([row], MODELS, CATALOG, {56: 5, 66: 5})[2]]
    assert codes == ["SAMPLE_BUFFER_OVER_TOTAL"]


def test_non_p0_keeps_its_post_trigger_duration():
    row = _stall_row(postTriggerCollectionDuration=5000)
    row["severity_hint"] = "NOTICE"
    del row["car_form"]["minimumIntervalMs"]  # a NOTICE row's floor is its history (the P0 fixture's 1000 is refused)
    (c,), _, _ = cc.compile_rows([row], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG)
    assert c["collectionScheme"]["postTriggerCollectionDuration"] == 5000


def test_car_condition_reading_a_non_input_refused():
    row = _stall_row(condition="signal(56) < 100 AND signal(67) > 5")
    assert [r.code for r in cc.compile_rows([row], MODELS, CATALOG)[2]] == ["CAR_CONDITION_SIGNAL_NOT_INPUT"]


# ---------------------------------------------------------------------------
# VSS review p243 c1 W4 (T6.5a): input units checked against the catalog, as seed_critical_events.check_units
# ---------------------------------------------------------------------------

def _speed_row(unit: str) -> dict:
    """A car_form row reading speed 66 (catalog km/h) at 66 in the input's unit."""
    row = _stall_row(condition="signal(66) > 66")
    row["condition"] = "signal(66) > 66"
    row["inputs"] = [{"signal_id": 66, "unit": unit}]
    return row


def test_input_in_mph_against_a_kmh_catalog_is_refused_unit_mismatch(tmp_path, mvn, capsys):
    """Mutant M1 (check not called) compiles this row; M2 (``!=`` → ``==``) refuses the km/h one below."""
    refusals = cc.compile_rows([_speed_row("mph")], MODELS, CATALOG)[2]
    assert [r.code for r in refusals] == [cc.UNIT_MISMATCH]
    assert "signal 66 unit mismatch (catalog='km/h', row='mph')" in refusals[0].message
    rc, out = _run([_speed_row("mph")], tmp_path)
    assert rc == 2 and not out.exists() and mvn.calls == []
    assert f"REFUSED critical_event.engine_stalled_moving {cc.UNIT_MISMATCH}" in capsys.readouterr().out


def test_input_in_the_catalog_unit_compiles():
    (c,), _skips, refusals = cc.compile_rows([_speed_row("km/h")], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG)
    assert refusals == [] and c["signalsToCollect"] == [66]


@pytest.mark.parametrize("inputs,catalog_extra", [
    ([{"signal_id": 66}], {}),                                  # no unit on the input
    ([{"signal_id": 66, "unit": "km/h"}, {"signal_id": 98, "unit": "V"}], {}),   # 98 not in the catalog
    ([{"signal_id": 66, "unit": "km/h"}], {66: {"cycle_ms": 1000, "string": False, "unit": None}}),  # no catalog
    # unit: the row's unit is 66's VSS unit, so defaulting a missing catalog unit to it would compile (review g6a S6)
])
def test_missing_unit_or_signal_is_refused_unit_mismatch(inputs, catalog_extra):
    row = _speed_row("km/h")
    row["inputs"] = inputs
    assert [r.code for r in cc.compile_rows([row], MODELS, {**CATALOG, **catalog_extra})[2]] == [cc.UNIT_MISMATCH]


def test_form_input_unit_is_checked_too():
    row = _forms_row()
    row["forms"][1]["inputs"] = [{"signal_id": 66, "unit": "mph"}]
    assert [r.code for r in cc.compile_rows([row], MODELS, CATALOG)[2]] == [cc.UNIT_MISMATCH]


_BOOL_CATALOG = {**CATALOG, 70: {"cycle_ms": 100, "string": False, "unit": "bool"}}
_BOOL_MODELS = {"MODEL-BOOL": {"ref": "model-bool-v1", "signal_ids": frozenset({66, 70})}}


def _bool_row(**inp) -> dict:
    row = _stall_row(condition="signal(70) == 1 AND signal(66) > 5")
    row["condition"] = "signal(70) == 1 AND signal(66) > 5"
    row["inputs"] = [{"signal_id": 66, "unit": "km/h"},
                     {"signal_id": 70, "unit": "bool", "valid_min": 0, "valid_max": 1, **inp}]
    return row


def test_bool_input_compiles():
    (c,), _skips, refusals = cc.compile_rows([_bool_row()], _BOOL_MODELS, _BOOL_CATALOG)
    assert refusals == [] and c["signalsToCollect"] == [66, 70]


@pytest.mark.parametrize("inp", [{"valid_max": 2}, {"unit": "Bool"}, {"valid_min": None}])
def test_bool_input_outside_the_bool_rule_is_refused(inp):
    """EventRuleValidator BOOL_UNIT: unit exactly "bool" and range within [0, 1]; otherwise no measurable unit."""
    assert [r.code for r in cc.compile_rows([_bool_row(**inp)], _BOOL_MODELS, _BOOL_CATALOG)[2]] \
        == [cc.UNIT_MISMATCH]


def test_catalog_index_carries_the_seed_unit():
    idx = cc.catalog_index(cc.load_catalog())
    assert idx[66]["unit"] == "km/h" and idx[56]["unit"] == "rpm"


# ---------------------------------------------------------------------------
# W2 (review g6 cycle 1): rows whose rule lives in ``forms`` (most real P0 rows)
# ---------------------------------------------------------------------------

def _forms_row() -> dict:
    """Seed-shaped forms row: no row-level condition or inputs; the longest window is in form 2's any_of."""
    return {
        "event_id": "critical_event.drive_overheat_fixture",
        "severity_hint": "P0",
        "rule_type": "condition",
        "forms": [
            {
                "name": "engine",
                "condition": "last_window_avg(signal(56), 10000) - prev_last_window_avg(signal(56), 10000) >= 4",
                "clear": {"condition": "signal(56) < 50", "hold_ms": 300000},
                "inputs": [{"signal_id": 56, "unit": "rpm"}],
            },
            {
                "name": "speed",
                "any_of": [
                    {"label": "A", "condition": "prev_last_window_avg(signal(66), 30000) > 5"},
                    {"label": "B", "condition": "last_window_max(signal(66), 1000) > 90"},
                ],
                # A form-level clear window (1 h) must not size the buffers: counted, 56 would need 36 001 samples.
                "clear": {"condition": "last_window_avg(signal(66), 3600000) < 1", "hold_ms": 300000},
                "inputs": [{"signal_id": 66, "unit": "km/h"}],
            },
        ],
        "car_form": {"condition": "signal(56) > 6000 OR signal(66) > 5"},
    }


def test_forms_windows_size_max_sample_count_and_form_clear_is_ignored():
    """Mutant M5 (form windows not counted) gives history 0 and maxSampleCount 1 here."""
    (c,), _skips, refusals = cc.compile_rows([_forms_row()], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG)
    assert refusals == []
    # history = 3 * 30 000 (form 2's prev_ window) = 90 000; 56 at 100 ms → 901, 66 at 1000 ms → 91
    assert c["collectionScheme"]["signalOptions"] == {
        "56": {"maxSampleCount": 901, "minimumSamplingIntervalMs": 100},
        "66": {"maxSampleCount": 91, "minimumSamplingIntervalMs": 1000},
    }
    assert cc.row_history_ms(_forms_row()) == 90000


def test_forms_inputs_are_signals_to_collect_and_drive_the_model_skip(tmp_path, capsys):
    """Mutant M6 (form inputs not unioned) drops 66 from signalsToCollect and from the coverage check."""
    campaigns, skips, refusals = cc.compile_rows([_forms_row()], MODELS, CATALOG)
    assert refusals == []
    assert [(c["campaignId"], c["signalsToCollect"]) for c in campaigns] == \
        [("cms-critical-drive_overheat_fixture#model-full-v1", [56, 66])]
    assert skips == [("cms-critical-drive_overheat_fixture", "MODEL-NO-66", [66])]

    # Row-level inputs plus a form input that only a form reads: the union is collected, the skip still fires.
    row = _forms_row()
    row["inputs"] = [{"signal_id": 56, "unit": "rpm"}]
    row["car_form"] = {"condition": "signal(56) > 6000"}
    campaigns, skips, refusals = cc.compile_rows([row], MODELS, CATALOG)
    assert refusals == []
    assert [c["signalsToCollect"] for c in campaigns] == [[56, 66]]
    assert skips == [("cms-critical-drive_overheat_fixture", "MODEL-NO-66", [66])]

    rc, out = _run([_forms_row()], tmp_path)
    assert rc == 0
    assert "SKIP cms-critical-drive_overheat_fixture MODEL-NO-66: manifest does not decode inputs [66]" \
        in capsys.readouterr().out
    assert [c["restrictToDecoderManifest"] for c in json.loads((out / "campaigns.json").read_text())["campaigns"]] \
        == ["model-full-v1"]


# ---------------------------------------------------------------------------
# Suggestion 2: a car_form row that compiles to zero campaigns is a refusal
# ---------------------------------------------------------------------------

def test_row_no_model_can_run_is_refused(mvn, tmp_path, capsys):
    row = _stall_row(condition="signal(56) < 100 AND signal(99) > 5")
    row["inputs"] = [{"signal_id": 56, "unit": "rpm"}, {"signal_id": 99, "unit": "V"}]  # 99: decoded by no model
    catalog = {**CATALOG, 99: {"cycle_ms": 100, "string": False, "unit": "V"}}
    out = tmp_path / "out"
    rc = cc.run([row, _tire_row()], MODELS, catalog, out_dir=str(out), frame_cycles=FRAMES)
    text = capsys.readouterr().out
    assert rc == 2 and not out.exists() and mvn.calls == []
    assert f"REFUSED critical_event.engine_stalled_moving {cc.NO_MODEL_DECODES_INPUTS}" in text
    assert "SKIP cms-critical-engine_stalled_moving MODEL-FULL: manifest does not decode inputs [99]" in text
    assert "ok " not in text
    assert cc.run([row], MODELS, catalog) == 2  # without --out-dir too


# ---------------------------------------------------------------------------
# MUST 3: validator runs on every row; any error → exit 2, no "ok", no files
# ---------------------------------------------------------------------------

def test_validator_error_exits_nonzero_prints_no_ok_writes_nothing(tmp_path, capsys):
    """Mutant (a): with the validator call removed this over-cap row compiles and exits 0."""
    # 160 s prev_ window (320 s history) at 100 ms → 3201 samples for 56, over the CMS per-signal cap (3000) but
    # with 66's 321 under the record total (4000, decision 52): only the validator knows the per-signal cap.
    row = _stall_row(condition="signal(56) < 100 AND prev_last_window_avg(signal(56), 160000) > 5")
    # at the P0 floor (1000 ms, prompt 460), so only the validator refuses it
    rc, out = _run([row, _tire_row()], tmp_path)
    text = capsys.readouterr().out
    assert rc == 2
    assert "SAMPLE_BUFFER_OVER_CAP" in text
    assert "ok " not in text
    assert not out.exists()


def test_validator_called_once_per_compiled_row(monkeypatch, tmp_path):
    seen = []
    real = cc.campaign_validation.validate_campaign_content

    def spy(content, **kw):
        seen.append((kw["campaign_name"], frozenset(kw["manifest_signal_ids"])))
        return real(content, **kw)

    monkeypatch.setattr(cc.campaign_validation, "validate_campaign_content", spy)
    rc, _out = _run([_stall_row(), _tire_row()], tmp_path)
    assert rc == 0
    assert sorted(seen, key=str) == sorted([
        ("cms-critical-engine_stalled_moving", MODELS["MODEL-FULL"]["signal_ids"]),
        ("cms-critical-tire_blowout", MODELS["MODEL-FULL"]["signal_ids"]),
        ("cms-critical-tire_blowout", MODELS["MODEL-NO-66"]["signal_ids"]),
    ], key=str)


# ---------------------------------------------------------------------------
# MUST 4: cloud-only rule types and over-depth conditions refused
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("rule_type", ["hold", "sequence", "absence"])
def test_cloud_only_rule_types_refused(rule_type, tmp_path, capsys):
    """Mutant (b): compiling a hold row fails here."""
    row = _stall_row()
    row["rule_type"] = rule_type
    rc, out = _run([row, _tire_row()], tmp_path)
    text = capsys.readouterr().out
    assert rc == 2 and not out.exists()
    assert f"REFUSED critical_event.engine_stalled_moving {cc.NOT_CAR_EXPRESSIBLE}" in text
    assert "ok " not in text


def test_over_depth_car_condition_refused_at_the_shared_limit():
    over = "!" * (cc.FWE_MAX_EXPRESSION_DEPTH - 1) + "(signal(56) < 100)"   # built depth = limit + 1
    at = "!" * (cc.FWE_MAX_EXPRESSION_DEPTH - 2) + "(signal(56) < 100)"     # built depth = limit
    assert [r.code for r in cc.compile_rows([_stall_row(condition=over)], MODELS, CATALOG)[2]] \
        == [cc.NOT_CAR_EXPRESSIBLE]
    assert cc.compile_rows([_stall_row(condition=at)], MODELS, CATALOG)[2] == []


def test_depth_limit_is_campaign_validations_constant():
    import condition_grammar

    assert cc.FWE_MAX_EXPRESSION_DEPTH is condition_grammar._MAX_DEPTH
    assert cc.campaign_validation.parse_condition_tree is condition_grammar.parse_condition_tree


# ---------------------------------------------------------------------------
# MUST 5/6: offline, deterministic files, Java wire format and command
# ---------------------------------------------------------------------------

def _read_tree(root):
    out = {}
    for d, _subdirs, files in os.walk(root):
        for f in files:
            p = os.path.join(d, f)
            with open(p, "rb") as fh:
                out[os.path.relpath(p, root)] = fh.read()
    return out


def test_output_is_byte_identical_across_runs_and_input_order(tmp_path):
    rows = [_stall_row(), _tire_row()]
    assert cc.run(rows, MODELS, CATALOG, out_dir=str(tmp_path / "a"), frame_cycles=FRAMES) == 0
    assert cc.run(list(reversed(copy.deepcopy(rows))), MODELS, CATALOG, out_dir=str(tmp_path / "b"),
                  frame_cycles=FRAMES) == 0
    a, b = _read_tree(tmp_path / "a"), _read_tree(tmp_path / "b")
    assert sorted(a) == sorted([
        "campaigns.json",
        *(os.path.join("java", ref, f) for ref in ("model-full-v1", "model-no66-v1")
          for f in ("rows.json", "manifest_ids.txt", "string_ids.txt", "features.json")),
    ])
    assert a == b


def test_java_files_use_preflight_wire_format(tmp_path, capsys):
    rc, out = _run([_stall_row()], tmp_path)
    assert rc == 0
    rows = json.loads((out / "java" / "model-full-v1" / "rows.json").read_text())["Items"]
    assert len(rows) == 1
    item = rows[0]
    assert item["campaignName"] == {"S": "cms-critical-engine_stalled_moving"}
    assert item["targetArn"] == {"S": "template"}
    assert item["signalsToCollect"] == {"L": [{"N": "56"}, {"N": "66"}]}
    assert item["collectionScheme"]["M"]["postTriggerCollectionDuration"] == {"N": "0"}
    ids = (out / "java" / "model-full-v1" / "manifest_ids.txt").read_text().split()
    assert ids[0] == "model-full-v1" and ids[1:] == ["56", "66", "67", "69"]
    text = capsys.readouterr().out
    assert "mvn -o -q test -Dtest=CampaignSchemeValidatorLiveRowsTest#noRunningRowOrTemplateIsRefused " \
        "-DfailIfNoTests=false" in text
    assert "LIVE_ROWS_FILE=" in text and "LIVE_FEATURES_FILE=" in text


def test_java_check_runs_by_default_with_out_dir_per_model(mvn, tmp_path, capsys):
    rc, out = _run([_tire_row()], tmp_path)
    assert rc == 0
    assert len(mvn.calls) == 2
    assert all(c[0][:4] == ["mvn", "-o", "-q", "test"] and c[1] == cc.FLINK_DIR for c in mvn.calls)
    assert all(mvn.seen_files), "the Java check must read the compiled files, so they exist when mvn runs"
    doc = json.loads((out / "campaigns.json").read_text())
    assert doc["metadata"] == {"java_validated": True, "validators": ["campaign_validation", "CampaignSchemeValidator"]}
    text = capsys.readouterr().out
    assert cc.NOT_JAVA_VALIDATED not in text
    assert f"LIVE_ROWS_FILE={out}{os.sep}java{os.sep}model-full-v1{os.sep}rows.json" in text  # final, not temp, paths


def test_java_refusal_leaves_nothing_in_out_dir(mvn, tmp_path, capsys):
    """W1: a Java refusal exits 2 and leaves no campaigns.json, no java files and no temp dir behind."""
    mvn.fail_refs = {"model-no66-v1"}
    rc, out = _run([_tire_row()], tmp_path)
    text = capsys.readouterr().out
    assert rc == 2
    assert len(mvn.calls) == 2
    assert "Java validator refused rows for ['model-no66-v1']; nothing written" in text
    assert "ok " not in text
    assert not out.exists()
    assert os.listdir(tmp_path) == []


def test_java_refusal_into_an_existing_empty_out_dir_leaves_it_empty(mvn, tmp_path):
    mvn.fail_refs = {"model-full-v1"}
    out = tmp_path / "out"
    out.mkdir()
    rc, _ = _run([_stall_row()], tmp_path)
    assert rc == 2
    assert out.is_dir() and os.listdir(out) == []
    assert os.listdir(tmp_path) == ["out"]


def test_mvn_not_runnable_is_a_refusal(mvn, tmp_path):
    mvn.raise_exc = FileNotFoundError("mvn")
    rc, out = _run([_stall_row()], tmp_path)
    assert rc == 2 and not out.exists() and os.listdir(tmp_path) == []


def test_no_java_check_labels_the_output(mvn, tmp_path, capsys):
    rc, out = _run([_stall_row()], tmp_path, java_check=False)
    assert rc == 0
    assert mvn.calls == []
    doc = json.loads((out / "campaigns.json").read_text())
    assert doc["metadata"] == {"java_validated": False, "validators": ["campaign_validation"],
                               "warning": "not Java-validated"}
    assert [c["campaignId"] for c in doc["campaigns"]] == ["cms-critical-engine_stalled_moving#model-full-v1"]
    text = capsys.readouterr().out
    assert "WARNING: --no-java-check: output is not Java-validated" in text
    assert "(not Java-validated)" in text.splitlines()[-1]


def test_without_out_dir_says_python_only(mvn, capsys):
    assert cc.run([_stall_row()], MODELS, CATALOG) == 0
    assert mvn.calls == []
    assert "not Java-validated" in capsys.readouterr().out


def test_non_empty_out_dir_refused_before_anything(mvn, tmp_path, capsys):
    out = tmp_path / "out"
    out.mkdir()
    (out / "old.txt").write_text("keep")
    rc, _ = _run([_stall_row()], tmp_path)
    assert rc == 2
    assert mvn.calls == []
    assert os.listdir(out) == ["old.txt"] and (out / "old.txt").read_text() == "keep"
    assert "is not an empty directory" in capsys.readouterr().out


def test_symlink_to_empty_dir_out_dir_refused(mvn, tmp_path, capsys):
    """review g6 cycle 2 S1: a symlink to an empty dir is refused before compile, and the target stays empty."""
    target = tmp_path / "target"
    target.mkdir()
    (tmp_path / "out").symlink_to(target, target_is_directory=True)
    rc, out = _run([_stall_row()], tmp_path)
    assert rc == 2
    assert mvn.calls == []
    assert out.is_symlink() and os.listdir(target) == []
    assert "is not an empty directory" in capsys.readouterr().out


def test_cli_no_java_check_flag(monkeypatch, mvn, tmp_path):
    monkeypatch.setitem(sys.modules, "seed_critical_events", types.SimpleNamespace(ROWS=[_stall_row()]))
    out = tmp_path / "cli"
    assert cc.main(["--out-dir", str(out), "--no-java-check"]) == 0
    assert mvn.calls == []
    assert json.loads((out / "campaigns.json").read_text())["metadata"]["java_validated"] is False


def test_cli_offline_with_real_manifests_and_lazy_rows(monkeypatch, tmp_path, capsys):
    """main() reads the checked-in manifests/catalog and the seed's ROWS lazily, with every AWS constructor broken."""
    import boto3

    def no_aws(*_a, **_k):
        raise AssertionError("compile_critical_campaigns must not construct AWS clients")

    monkeypatch.setattr(boto3, "client", no_aws)
    monkeypatch.setattr(boto3, "resource", no_aws)
    monkeypatch.setattr(boto3, "Session", no_aws)
    monkeypatch.setitem(sys.modules, "seed_critical_events", types.SimpleNamespace(ROWS=[_stall_row()]))
    out = tmp_path / "cli"
    assert cc.main(["--out-dir", str(out)]) == 0
    text = capsys.readouterr().out
    doc = json.loads((out / "campaigns.json").read_text())
    assert doc["metadata"]["java_validated"] is True  # mvn stubbed (autouse fixture)
    campaigns = doc["campaigns"]
    # every real model decodes engine speed (56) and speed (66): one row per model in the yaml
    assert {c["restrictToDecoderManifest"] for c in campaigns} == \
        {m["ref"] for m in cc.load_model_signals(cc.load_catalog()).values()}
    assert len(campaigns) == len(cc.load_model_signals(cc.load_catalog())) > 0
    assert text.count("ok cms-critical-engine_stalled_moving#") == len(campaigns)


def test_rows_file_input(tmp_path):
    p = tmp_path / "rows.json"
    p.write_text(json.dumps([_stall_row()]))
    assert cc.load_rule_rows(str(p))[0]["event_id"] == "critical_event.engine_stalled_moving"
    p.write_text(json.dumps({"not": "a list"}))
    with pytest.raises(ValueError):
        cc.load_rule_rows(str(p))


# ---------------------------------------------------------------------------
# Security review g6 T6.2/T6.3 cycle 1 W2: trigger interval floor (S14); prompt 460: P0 floor 1000, cap 2000
# ---------------------------------------------------------------------------

def _notice(row: dict) -> dict:
    row["severity_hint"] = "NOTICE"
    return row


@pytest.mark.parametrize("interval", [0, 1, 999, 1000, 29999])
def test_notice_interval_below_the_history_floor_is_refused(interval, tmp_path, mvn):
    """A NOTICE row keeps max(1000, history): the stall fixture reads 30 s of history, so anything under 30 000 ms
    is refused, nothing written. Mutants M-FLOOR-REMOVED (no check) and M-FLOOR-1000-ONLY (floor ignores the
    window) fail here."""
    row = _notice(_stall_row(minimumIntervalMs=interval))
    assert [r.code for r in cc.compile_rows([row], MODELS, CATALOG)[2]] == [cc.TRIGGER_INTERVAL_TOO_SHORT]
    rc, out = _run([row], tmp_path)
    assert rc == 2 and not out.exists() and mvn.calls == []


@pytest.mark.parametrize("severity", ["P0", "NOTICE"])
@pytest.mark.parametrize("interval", [0, 999])
def test_interval_below_one_second_is_refused(severity, interval, tmp_path, mvn):
    """Every row has the 1000 ms floor (S14: at most one trigger a second), the P0 30 s-history fixture included.
    Mutant M-FLOOR-HIST-ONLY (no-window NOTICE row) and M-P0-FLOOR-0 (P0 floor dropped) fail here."""
    row = _stall_row(minimumIntervalMs=interval)
    row["severity_hint"] = severity
    assert [r.code for r in cc.compile_rows([row], MODELS, CATALOG)[2]] == [cc.TRIGGER_INTERVAL_TOO_SHORT]
    nowin = _stall_row(condition="signal(56) < 100", minimumIntervalMs=interval)
    nowin["condition"] = "signal(56) < 100"
    nowin["severity_hint"] = severity
    assert cc.history_ms(cc._rule_conditions(nowin)) == 0
    assert [r.code for r in cc.compile_rows([nowin], MODELS, CATALOG)[2]] == [cc.TRIGGER_INTERVAL_TOO_SHORT]
    rc, out = _run([row], tmp_path)
    assert rc == 2 and not out.exists() and mvn.calls == []


def test_interval_at_the_floor_is_accepted():
    row = _notice(_stall_row(minimumIntervalMs=30000))
    (c,), _, refusals = cc.compile_rows([row], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG)
    assert refusals == [] and c["collectionScheme"]["minimumIntervalMs"] == 30000
    for severity in ("P0", "NOTICE"):
        nowin = _stall_row(condition="signal(56) < 100", minimumIntervalMs=1000)
        nowin["condition"] = "signal(56) < 100"
        nowin["severity_hint"] = severity
        (c,), _, refusals = cc.compile_rows([nowin], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG)
        assert refusals == [] and c["collectionScheme"]["minimumIntervalMs"] == 1000


def test_default_interval_is_one_second_for_p0_and_the_history_for_notice():
    """No minimumIntervalMs: 1000 for every P0 row whatever its history (the P0 tire fixture reads 180 s), and
    max(1000, history) for a NOTICE row (the same tire row as NOTICE gets 180 000). Mutant M-P0-FLOOR-HIST (P0
    floor back to the history) fails here."""
    for severity, want in (("P0", 1000), ("NOTICE", 30000)):
        row = _stall_row()
        row["severity_hint"] = severity
        del row["car_form"]["minimumIntervalMs"]
        (c,), _, refusals = cc.compile_rows([row], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG)
        assert refusals == [] and c["collectionScheme"]["minimumIntervalMs"] == want, severity
    tire = cc.compile_rows([_tire_row()], MODELS, CATALOG, FRAMES)[0]
    assert tire and all(t["collectionScheme"]["minimumIntervalMs"] == 1000 for t in tire)
    assert cc.validate_campaigns(tire, MODELS, CATALOG)[1] == []
    notice = cc.compile_rows([_notice(_tire_row())], MODELS, CATALOG, FRAMES)[0]
    assert notice and all(t["collectionScheme"]["minimumIntervalMs"] == 180000 for t in notice)


def test_p0_interval_floor_default_and_cap():
    """Prompt 460: FWE holds every condition for minimumIntervalMs after it loads the car's campaigns
    (CollectionInspectionEngine.cpp:278-279), so a P0 row's floor and default are 1000 and its cap 2000."""
    assert cc.MIN_TRIGGER_INTERVAL_MS == 1000
    assert cc.P0_MAX_TRIGGER_INTERVAL_MS == 2000
    for hist in (0, 1000, 9000, 30000, 120000):
        assert cc.min_interval_floor(hist, "P0") == 1000
    assert cc.min_interval_floor(120000, "NOTICE") == 120000
    assert cc.min_interval_floor(0, "NOTICE") == 1000


@pytest.mark.parametrize("interval,codes", [(1000, []), (1500, []), (2000, []),
                                            (2001, ["P0_TRIGGER_INTERVAL_INVALID"]),
                                            (9000, ["P0_TRIGGER_INTERVAL_INVALID"]),
                                            (45000, ["P0_TRIGGER_INTERVAL_INVALID"]),
                                            (120000, ["P0_TRIGGER_INTERVAL_INVALID"])])
def test_p0_explicit_interval_over_the_cap_is_refused(interval, codes, tmp_path, mvn):
    """Mutant M-P0-OVER-CHECK-REMOVED fails the 2001+ cases; M-P0-CAP-GE (>= instead of >) fails 2000; a cap
    back at 45 000 fails 2001/9000."""
    row = _stall_row(minimumIntervalMs=interval)
    assert [r.code for r in cc.compile_rows([row], MODELS, CATALOG)[2]] == codes
    if codes:
        rc, out = _run([row], tmp_path)
        assert rc == 2 and not out.exists() and mvn.calls == []


def test_notice_explicit_interval_over_the_cap_is_accepted():
    row = _notice(_stall_row(minimumIntervalMs=120000))
    (c,), _, refusals = cc.compile_rows([row], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG)
    assert refusals == [] and c["collectionScheme"]["minimumIntervalMs"] == 120000


def test_seed_p0_car_rows_compile_at_one_second():
    """Prompt 460 live target: every P0 seed row with a car_form compiles, from the checked-in manifests, catalog and
    DBC, at 1000 ms on every model it runs on (was tire 9 s, stall 9 s, vibration 30 s, crash 1 s). Mutant "seed
    row carries the old interval" (run/mutate.py) fails here."""
    import seed_critical_events
    rows = [r for r in seed_critical_events.ROWS if "car_form" in r and r.get("severity_hint") == "P0"]
    assert {r["event_id"] for r in rows} >= {
        "critical_event.crash_stopped", "critical_event.tire_blowout", "critical_event.wheel_vibration_severe",
        "critical_event.engine_stalled_moving"}
    catalog = cc.load_catalog()
    campaigns, _skips, refusals = cc.compile_rows(rows, cc.load_model_signals(catalog), cc.catalog_index(catalog),
                                                  cc.load_frame_cycles(catalog))
    assert refusals == []
    assert {c["campaignName"] for c in campaigns} == {cc.event_name(r["event_id"]) for r in rows}
    assert {c["collectionScheme"]["minimumIntervalMs"] for c in campaigns} == {1000}


def test_freshness_cutoff_matches_the_java_engine():
    import re
    java = os.path.join(_SCRIPTS_DIR, "..", "..", "modules", "flink", "src", "main", "java", "com", "cms",
                        "telemetry", "criticalevents", "CriticalEventEngine.java")
    m = re.search(r"static final long FRESHNESS_CUTOFF_MS\s*=\s*([\d_]+)L\s*;", open(java, encoding="utf-8").read())
    assert m, "FRESHNESS_CUTOFF_MS not found in CriticalEventEngine.java"
    assert int(m.group(1).replace("_", "")) == cc.ENGINE_FRESHNESS_CUTOFF_MS


@pytest.mark.parametrize("hold,codes", [(59999, ["CLEAR_HOLD_TOO_SHORT"]), (60000, []), (300000, [])])
def test_row_clear_hold_below_the_freshness_cutoff_is_refused(hold, codes, tmp_path, mvn):
    """Review t71 c2 S1. Mutant "clear-hold guard removed" fails the 59 999 case."""
    row = _stall_row()
    row["clear"] = {"condition": "signal(56) > 500", "hold_ms": hold, "max_open_ms": 43200000}
    assert [r.code for r in cc.compile_rows([row], MODELS, CATALOG)[2]] == codes
    if codes:
        rc, out = _run([row], tmp_path)
        assert rc == 2 and not out.exists() and mvn.calls == []


def test_form_clear_hold_below_the_freshness_cutoff_is_refused():
    row = _forms_row()
    row["forms"][1]["clear"]["hold_ms"] = 30000
    refusals = cc.compile_rows([row], MODELS, CATALOG)[2]
    assert [r.code for r in refusals] == ["CLEAR_HOLD_TOO_SHORT"]
    assert "form 'speed'" in refusals[0].message


def test_every_seeded_car_form_row_clears_the_hold_check():
    import seed_critical_events
    rows = [r for r in seed_critical_events.ROWS if "car_form" in r]
    assert len(rows) >= 4  # the 2b rows; T7.5d removed the 2a car_forms
    for row in rows:
        cc._check_clear_holds(row["event_id"], row)  # raises Refusal on a short hold


@pytest.mark.parametrize("bad", ["20000", 20000.0, True, None])
def test_non_integer_interval_is_refused(bad):
    assert [r.code for r in cc.compile_rows([_stall_row(minimumIntervalMs=bad)], MODELS, CATALOG)[2]] \
        == ["CAR_FORM_INVALID"]


# ---------------------------------------------------------------------------
# Security review g6 T6.2/T6.3 cycle 1 suggestions: names, duplicates, severity, mvn flags
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("event_id", [
    "dup", "critical_event.", "critical_event.a@b", "critical_event.x y\u202e", "critical_event.Stall",
    "critical_event.a-b", "critical_event.a\n", "xcritical_event.a", None, 7,
])
def test_event_id_outside_the_pattern_is_refused(event_id):
    """Mutant M-EVENT-ID (no pattern check) compiles these (or crashes on the non-strings)."""
    row = _stall_row()
    row["event_id"] = event_id
    assert [r.code for r in cc.compile_rows([row], MODELS, CATALOG)[2]] == ["EVENT_ID_INVALID"]


def test_over_length_compiled_name_is_refused():
    """create_name_error's 128-unit check on the compiled name. Mutant M-NAME-CHECK fails here."""
    ok = _stall_row()
    ok["event_id"] = "critical_event." + "a" * (128 - len(cc.NAME_PREFIX))   # name exactly 128
    assert cc.compile_rows([ok], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG)[2] == []
    over = _stall_row()
    over["event_id"] = "critical_event." + "a" * (129 - len(cc.NAME_PREFIX))
    assert [r.code for r in cc.compile_rows([over], MODELS, CATALOG)[2]] == ["CAMPAIGN_NAME_INVALID"]


def test_name_check_uses_campaign_names_rule():
    import campaign_names

    assert cc.create_name_error is campaign_names.create_name_error
    assert cc._CRITICAL_REFUSAL == campaign_names._CRITICAL_REFUSAL


def test_duplicate_campaign_ids_are_refused(tmp_path, mvn):
    """Two rows with the same event_id compile to the same campaignId per model. Mutant M-DUP fails here."""
    a, b = _stall_row(), _stall_row(condition="signal(56) < 50 AND signal(66) > 5")
    refusals = cc.compile_rows([a, b], MODELS, CATALOG)[2]
    assert [r.code for r in refusals] == ["DUPLICATE_CAMPAIGN_ID"]
    assert "cms-critical-engine_stalled_moving#model-full-v1" in refusals[0].message
    rc, out = _run([a, b], tmp_path)
    assert rc == 2 and not out.exists() and mvn.calls == []


@pytest.mark.parametrize("severity", ["p0", "P0 ", "P1", "CRITICAL", "", None, 0, ["P0"]])
def test_unknown_severity_is_refused(severity):
    """Fail closed: "p0" used to skip the P0 post-trigger bound. Mutant M-SEVERITY fails here."""
    row = _stall_row(postTriggerCollectionDuration=600000)
    row["severity_hint"] = severity
    assert [r.code for r in cc.compile_rows([row], MODELS, CATALOG)[2]] == ["SEVERITY_UNKNOWN"]
    row = _stall_row()
    del row["severity_hint"]
    assert [r.code for r in cc.compile_rows([row], MODELS, CATALOG)[2]] == ["SEVERITY_UNKNOWN"]


def test_known_severities_are_the_seeds():
    import seed_critical_events

    # Geofence family rows (geofencing spec T3.6) carry `severity`, not `severity_hint`; only vehicle_moved has a
    # `car_form` (T7.2), read through GEOFENCE_SEVERITY_CLASS. Every other row must use a known hint.
    rows = [r for r in seed_critical_events.ROWS if r.get("family") != "geofence"]
    gf_car = [r for r in seed_critical_events.ROWS if r.get("family") == "geofence" and "car_form" in r]
    assert [r["event_id"] for r in gf_car] == sorted(cc.GEOFENCE_CAR_TRIGGER_EVENTS)
    assert all(cc.row_severity(r) in cc.KNOWN_SEVERITY_HINTS and "severity_hint" not in r for r in gf_car)
    assert {r["severity_hint"] for r in rows} == cc.KNOWN_SEVERITY_HINTS


def test_mvn_argv_forces_tests_to_run(mvn, tmp_path):
    """MAVEN_OPTS=-DskipTests would make mvn exit 0 with no test run. Mutant M-MVN-SKIP-FLAGS fails here."""
    rc, _out = _run([_stall_row()], tmp_path)
    assert rc == 0 and mvn.calls
    for argv, _cwd, _env in mvn.calls:
        assert argv == ["mvn", "-o", "-q", "test",
                        "-Dtest=CampaignSchemeValidatorLiveRowsTest#noRunningRowOrTemplateIsRefused",
                        "-DfailIfNoTests=false", "-DskipTests=false", "-Dmaven.test.skip=false"]


def test_java_command_names_the_rows_method_only(tmp_path):
    """The class's noSyncIdDrift needs LIVE_CAR_MANIFESTS_FILE and fails on template rows. Mutant M2 fails here."""
    _env, argv = cc.java_command(str(tmp_path))
    assert [a for a in argv if a.startswith("-Dtest=")] == \
        ["-Dtest=CampaignSchemeValidatorLiveRowsTest#noRunningRowOrTemplateIsRefused"]


def test_java_test_method_exists_in_the_class():
    src = os.path.join(cc.FLINK_DIR, "src", "test", "java", "com", "cms", "telemetry",
                       "CampaignSchemeValidatorLiveRowsTest.java")
    cls, method = cc.JAVA_TEST.split("#")
    with open(src, encoding="utf-8") as fh:
        text = fh.read()
    assert f"class {cls}" in text and f"public void {method}()" in text


# ---------------------------------------------------------------------------
# Powertrain gate (spec D5)
# ---------------------------------------------------------------------------

_PT_MODELS = {
    "MODEL-EV": {"ref": "model-ev-v1", "signal_ids": frozenset({56, 66}), "powertrain": "EV"},
    "MODEL-GAS": {"ref": "model-gas-v1", "signal_ids": frozenset({56, 66}), "powertrain": "ICE"},
    "MODEL-HYB": {"ref": "model-hyb-v1", "signal_ids": frozenset({56, 66}), "powertrain": "HYBRID"},
}


def _gated(**fields) -> dict:
    return {**_stall_row(), **fields}


def test_powertrains_row_compiles_only_onto_matching_models(capsys):
    """Mutant M1 (gate removed) puts cms-critical-engine_stalled_moving on MODEL-EV."""
    campaigns, skips, refusals = cc.compile_rows([_gated(powertrains=["ICE"])], _PT_MODELS, CATALOG)
    assert refusals == []
    assert [c["campaignId"] for c in campaigns] == ["cms-critical-engine_stalled_moving#model-gas-v1"]
    assert skips == [("cms-critical-engine_stalled_moving", "MODEL-EV", "powertrain EV not in [ICE]"),
                     ("cms-critical-engine_stalled_moving", "MODEL-HYB", "powertrain HYBRID not in [ICE]")]
    assert cc.run([_gated(powertrains=["ICE"])], _PT_MODELS, CATALOG) == 0
    assert "SKIP cms-critical-engine_stalled_moving MODEL-EV: powertrain EV not in [ICE]" in capsys.readouterr().out


def test_requires_engine_without_powertrains_means_ice_and_hybrid():
    campaigns, skips, refusals = cc.compile_rows([_gated(requires_engine=True)], _PT_MODELS, CATALOG)
    assert refusals == []
    assert {c["restrictToDecoderManifest"] for c in campaigns} == {"model-gas-v1", "model-hyb-v1"}
    assert [s[1] for s in skips] == ["MODEL-EV"]


def test_ungated_row_ignores_powertrain_even_when_unknown():
    models = {**_PT_MODELS, "MODEL-X": {"ref": "model-x-v1", "signal_ids": frozenset({56, 66}), "powertrain": None}}
    campaigns, skips, refusals = cc.compile_rows([_stall_row()], models, CATALOG)
    assert refusals == [] and skips == [] and len(campaigns) == 4


@pytest.mark.parametrize("unknown", [None, "missing"])
def test_gated_row_with_an_unknown_model_powertrain_is_refused(unknown, tmp_path, mvn):
    x = {"ref": "model-x-v1", "signal_ids": frozenset({56, 66})}
    if unknown is None:
        x["powertrain"] = None
    models = {**_PT_MODELS, "MODEL-X": x}
    campaigns, _skips, refusals = cc.compile_rows([_gated(powertrains=["ICE"])], models, CATALOG)
    assert [r.code for r in refusals] == [cc.POWERTRAIN_UNKNOWN] and campaigns == []
    assert "MODEL-X" in refusals[0].message
    out = tmp_path / "out"
    assert cc.run([_gated(powertrains=["ICE"])], models, CATALOG, out_dir=str(out)) == 2
    assert not out.exists() and mvn.calls == []


def test_every_model_skipped_by_powertrain_is_no_model_decodes_inputs():
    models = {"MODEL-EV": _PT_MODELS["MODEL-EV"]}
    _c, skips, refusals = cc.compile_rows([_gated(powertrains=["ICE"])], models, CATALOG)
    assert [r.code for r in refusals] == [cc.NO_MODEL_DECODES_INPUTS] and len(skips) == 1


def test_manifest_powertrain_mapping_matches_powertrain_lookup():
    """PowertrainLookup maps ICE_GASOLINE/ICE_DIESEL → ICE and keeps HYBRID/EV."""
    assert cc.MANIFEST_POWERTRAINS == {"EV": "EV", "ICE_GASOLINE": "ICE", "ICE_DIESEL": "ICE", "HYBRID": "HYBRID"}
    assert cc.ENGINE_POWERTRAINS == ("ICE", "HYBRID")


def test_real_manifests_carry_a_known_powertrain_and_engine_stall_lands_on_ice_only():
    models = cc.load_model_signals(cc.load_catalog())
    assert all(m["powertrain"] in {"EV", "ICE", "HYBRID"} for m in models.values())
    import seed_critical_events
    row = next(r for r in seed_critical_events.ROWS if r["event_id"] == "critical_event.engine_stalled_moving")
    campaigns, _skips, refusals = cc.compile_rows([row], models, cc.catalog_index(cc.load_catalog()))
    assert refusals == []
    assert {c["restrictToDecoderManifest"] for c in campaigns} == {"meridian-mistral-v1", "meridian-sirocco-v1"}


# ---------------------------------------------------------------------------
# Review g6a cycle 2 S5: a gate naming no known powertrain is POWERTRAIN_UNKNOWN, not NO_MODEL_DECODES_INPUTS
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("gate,bad", [(["ice"], "ice"), (["ELECTRIC"], "ELECTRIC"), (["ICE", "ICE_GASOLINE"],
                                                                                     "ICE_GASOLINE")])
def test_gate_value_outside_the_manifest_mapping_is_powertrain_unknown(gate, bad, tmp_path, mvn, capsys):
    """Mutant MS5 (value check removed) refuses ["ice"] as NO_MODEL_DECODES_INPUTS and compiles
    ["ICE", "ICE_GASOLINE"] onto MODEL-GAS."""
    campaigns, _skips, refusals = cc.compile_rows([_gated(powertrains=gate)], _PT_MODELS, CATALOG)
    assert [r.code for r in refusals] == [cc.POWERTRAIN_UNKNOWN] and campaigns == []
    assert repr(bad) in refusals[0].message and "['EV', 'HYBRID', 'ICE']" in refusals[0].message
    out = tmp_path / "out"
    assert cc.run([_gated(powertrains=gate)], _PT_MODELS, CATALOG, out_dir=str(out)) == 2
    assert not out.exists() and mvn.calls == []
    assert f"REFUSED critical_event.engine_stalled_moving {cc.POWERTRAIN_UNKNOWN}" in capsys.readouterr().out

# ---------------------------------------------------------------------------
# Review g6a cycle 2 W1 / cycle 3 W1, S2: car_form.sample_interval_ms between a 10 ms floor and the catalog
# cycle_ms, below the DBC frame cycle allowed, the count sized at max(interval, frame cycle)
# ---------------------------------------------------------------------------

_FRAMES = FRAMES


def _codes(row, frames=_FRAMES, catalog=CATALOG):
    return [r.code for r in cc.compile_rows([row], {"MODEL-FULL": MODELS["MODEL-FULL"]}, catalog, frames)[2]]


@pytest.mark.parametrize("override,codes", [
    ({"56": 50, "66": 1000}, []),                           # half the frame cycle; 66 at the catalog cycle_ms
    ({"56": 100}, [cc.SAMPLE_INTERVAL_INVALID]),            # at the frame cycle: half-cycle rule (t71 c1 W2)
    ({"56": 51}, [cc.SAMPLE_INTERVAL_INVALID]),             # just above half the frame cycle
    ({"56": 50}, []),                                       # below the frame cycle: keeps every frame (cycle 3 W1)
    ({"56": 10}, []),                                       # at the floor
    ({"56": 9}, [cc.SAMPLE_INTERVAL_INVALID]),              # below the 10 ms floor
    ({"66": 1001}, [cc.SAMPLE_INTERVAL_INVALID]),           # slower than the catalog cycle_ms
    ({"56": 0}, [cc.SAMPLE_INTERVAL_INVALID]),
    ({"56": "100"}, [cc.SAMPLE_INTERVAL_INVALID]),
    ({"67": 1000}, [cc.SAMPLE_INTERVAL_INVALID]),           # not an input of the stall row
])
def test_sample_interval_bounds(override, codes):
    """Mutants MFL (floor removed) and MC (catalog check removed) fail the 9 and 1001 cases."""
    assert _codes(_stall_row(sample_interval_ms=override)) == codes


def test_interval_below_the_frame_cycle_is_sized_at_the_frame_cycle():
    """Mutant MRATE (count from the interval, not max(interval, frame)) doubles the 50 ms input's buffer."""
    (c,), _, refusals = cc.compile_rows([_stall_row(sample_interval_ms={"56": 50})],
                                        {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG, FRAMES)
    assert refusals == []
    assert c["collectionScheme"]["signalOptions"]["56"] == {"maxSampleCount": 301, "minimumSamplingIntervalMs": 50}


@pytest.mark.parametrize("frames", [None, {}, {56: 100}])
def test_sample_interval_without_a_known_frame_cycle_is_refused(frames):
    """Review g6a cycle 3 S2: no silent skip when the caller passes no frame cycles or lacks the input's. Mutant
    MS2 (the frame-cycle presence check removed) compiles these."""
    row = _stall_row(sample_interval_ms={"56": 50, "66": 1000})
    refusals = cc.compile_rows([row], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG, frames)[2]
    assert [r.code for r in refusals] == [cc.SAMPLE_INTERVAL_INVALID]
    assert "no DBC frame cycle known" in refusals[0].message
    assert _codes(_stall_row()) == []  # no override, no frame cycle needed


def test_sample_interval_without_a_catalog_cycle_is_unbounded_above():
    """The tire fixture's 67/69 have no catalog cycle_ms: only the floor bounds them, and the count follows the
    1000 ms frame cycle (3 * 60 000 / 1000 + 1)."""
    assert _codes(_tire_row()) == []
    row = _tire_row()
    row["car_form"]["sample_interval_ms"] = {"67": 400, "69": 5000}
    (c,), _, refusals = cc.compile_rows([row], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG, FRAMES)
    assert refusals == []
    assert c["collectionScheme"]["signalOptions"]["67"]["maxSampleCount"] == 181
    assert c["collectionScheme"]["signalOptions"]["69"]["maxSampleCount"] == 37


def test_real_frame_cycles_bound_the_seeded_tire_row():
    """The CLI's frame cycles come from the DBC: TPMS frame 449 is 1000 ms; the seeded tire row samples at 500 ms
    (every frame kept on a jittery bus) and its buffer is sized at the 1000 ms frame rate."""
    catalog = cc.load_catalog()
    frames = cc.load_frame_cycles(catalog)
    assert {sid: frames[sid] for sid in (196, 199, 202, 205, 1401, 66, 56, 60, 1407)} == {
        196: 1000, 199: 1000, 202: 1000, 205: 1000, 1401: 100, 66: 100, 56: 100, 60: 100, 1407: 100}
    import seed_critical_events
    tire = copy.deepcopy(next(r for r in seed_critical_events.ROWS if r["event_id"] == "critical_event.tire_blowout"))
    models, idx = cc.load_model_signals(catalog), cc.catalog_index(catalog)
    campaigns, _skips, refusals = cc.compile_rows([tire], models, idx, frames)
    assert refusals == [] and campaigns
    assert campaigns[0]["collectionScheme"]["signalOptions"]["196"] == {
        "maxSampleCount": 10, "minimumSamplingIntervalMs": 500}
    # Half-cycle rule (t71 c1 W2): 1401's 100 ms catalog default on its 100 ms frame compiles at 50 ms, same buffer.
    assert campaigns[0]["collectionScheme"]["signalOptions"]["1401"] == {
        "maxSampleCount": 91, "minimumSamplingIntervalMs": 50}
    tire["car_form"]["sample_interval_ms"]["196"] = 9
    assert [r.code for r in cc.compile_rows([tire], models, idx, frames)[2]] == [cc.SAMPLE_INTERVAL_INVALID]
    assert [r.code for r in cc.compile_rows([tire], models, idx)[2]] == [cc.SAMPLE_INTERVAL_INVALID]


def test_half_cycle_rule_halves_a_catalog_default_and_keeps_its_buffer():
    """Review t71 c1 W2: an input keeping every frame samples at most every frame_cycle // 2. 56's catalog 100 ms on
    its 100 ms frame compiles at 50 ms with the 100 ms buffer (301); 66's catalog 1000 ms on a 100 ms frame decimates
    and stays at 1000 ms (31). Mutant MHALF (default_sample_interval returns the catalog cycle) fails here."""
    (c,), _, refusals = cc.compile_rows([_stall_row()], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG, FRAMES)
    assert refusals == []
    assert c["collectionScheme"]["signalOptions"] == {
        "56": {"maxSampleCount": 301, "minimumSamplingIntervalMs": 50},
        "66": {"maxSampleCount": 31, "minimumSamplingIntervalMs": 1000},
    }
    assert [cc.default_sample_interval(c, f) for c, f in ((100, 100), (51, 100), (50, 100), (1000, 100), (100, None))] \
        == [50, 50, 50, 1000, 100]


# ---------------------------------------------------------------------------
# Geofencing T7.2 (spec 2026-12-12-geofencing D7): the vehicle_moved car trigger
#
# Mutants (each caught):
#   G1 the geofence-family check dropped (any family row with car_form compiles) -> test_moved_other_geofence_rows_refused
#   G2 GEOFENCE_SEVERITY_CLASS read from severity_hint (the row has none)        -> test_moved_row_compiles
#   G3 "p0" mapped to NOTICE                                                     -> test_moved_severity_refusals
#   G4 post-trigger lower bound dropped (P 0 compiles)                           -> test_moved_post_trigger_bounds[0]
#   G5 upper bound dropped                                                       -> test_moved_post_trigger_bounds[90001]
#   G6 interval floor from history (1000) instead of the buffer                  -> test_moved_interval_floor_is_the_buffer
#   G7 the coverage plan takes the geofence row in                              -> test_moved_row_left_out_of_the_coverage_plan
# ---------------------------------------------------------------------------

MOVED_MODELS = {"MODEL-FULL": {"ref": "model-full-v1", "signal_ids": frozenset({56, 60, 66})},
                "MODEL-NO-60": {"ref": "model-no60-v1", "signal_ids": frozenset({56, 66})}}
MOVED_CATALOG = {**CATALOG, 60: {"cycle_ms": 100, "string": False, "unit": "bool"},
                 66: {"cycle_ms": 100, "string": False, "unit": "km/h"}}
MOVED_FRAMES = {**FRAMES, 60: 100}


def _moved_row(**car_overrides) -> dict:
    car = {"condition": "signal(60) == 0 AND signal(66) > 8.05", "minimumIntervalMs": 1000,
           "postTriggerCollectionDuration": 62000}
    car.update(car_overrides)
    return {
        "event_id": "critical_event.vehicle_moved",
        "family": "geofence",
        "severity": "high",
        "delivery": "notice",
        "addressee": "owner_or_fleet",
        "fence_rule": None,
        "inputs": [{"signal_id": 60, "unit": "bool", "valid_min": 0, "valid_max": 1},
                   {"signal_id": 66, "unit": "km/h", "valid_min": 0, "valid_max": 400}],
        "car_form": {k: v for k, v in car.items() if v is not None},
    }


def _moved_compile(row):
    return cc.compile_rows([row], MOVED_MODELS, MOVED_CATALOG, MOVED_FRAMES)


def test_moved_row_compiles():
    campaigns, skips, refusals = _moved_compile(_moved_row())
    assert refusals == []
    assert [c["campaignId"] for c in campaigns] == ["cms-critical-vehicle_moved#model-full-v1"]
    assert skips == [("cms-critical-vehicle_moved", "MODEL-NO-60", [60])]
    scheme = campaigns[0]["collectionScheme"]
    assert scheme["type"] == "CONDITION_BASED" and scheme["triggerMode"] == "RISING_EDGE"
    assert scheme["conditionExpression"] == "signal(60) == 0 AND signal(66) > 8.05"
    assert scheme["postTriggerCollectionDuration"] == 62000 and scheme["minimumIntervalMs"] == 1000
    # buffer = the post-trigger collection alone (no cloud windows): ceil(62000 / 100) + 1
    assert scheme["signalOptions"] == {"60": {"maxSampleCount": 621, "minimumSamplingIntervalMs": 50},
                                       "66": {"maxSampleCount": 621, "minimumSamplingIntervalMs": 50}}
    assert campaigns[0]["signalsToCollect"] == [60, 66]


@pytest.mark.parametrize("event_id", ["critical_event.geofence_enter", "critical_event.geofence_speed",
                                      "critical_event.geofence_missed_arrival"])
def test_moved_other_geofence_rows_refused(event_id):
    _c, _s, refusals = _moved_compile({**_moved_row(), "event_id": event_id})
    assert [r.code for r in refusals] == [cc.NOT_CAR_EXPRESSIBLE]


@pytest.mark.parametrize("severity", ["p0", "P0", "", None, "NOTICE"])
def test_moved_severity_refusals(severity):
    row = _moved_row()
    if severity is None:
        del row["severity"]
    else:
        row["severity"] = severity
    _c, _s, refusals = _moved_compile(row)
    assert [r.code for r in refusals] == ["SEVERITY_UNKNOWN"]


def test_moved_severity_hint_is_not_read():
    """A geofence row's severity_hint is ignored: severity "p0" with severity_hint NOTICE is still refused."""
    _c, _s, refusals = _moved_compile({**_moved_row(), "severity": "p0", "severity_hint": "NOTICE"})
    assert [r.code for r in refusals] == ["SEVERITY_UNKNOWN"]


@pytest.mark.parametrize("post, ok", [(0, False), (60000, False), (61999, False), (62000, True), (90000, True),
                                      (90001, False), ("62000", False), (True, False), (62000.0, False)])
def test_moved_post_trigger_bounds(post, ok):
    _c, _s, refusals = _moved_compile(_moved_row(postTriggerCollectionDuration=post))
    assert [r.code for r in refusals] == ([] if ok else [cc.MOVED_POST_TRIGGER_INVALID])


def test_moved_post_trigger_absent_refused():
    row = _moved_row()
    del row["car_form"]["postTriggerCollectionDuration"]
    _c, _s, refusals = _moved_compile(row)
    assert [r.code for r in refusals] == [cc.MOVED_POST_TRIGGER_INVALID]


@pytest.mark.parametrize("interval, code", [(999, cc.TRIGGER_INTERVAL_TOO_SHORT), (1000, None), (5000, None),
                                            (5001, cc.MOVED_TRIGGER_INTERVAL_INVALID),
                                            (62000, cc.MOVED_TRIGGER_INTERVAL_INVALID),
                                            (90000, cc.MOVED_TRIGGER_INTERVAL_INVALID)])
def test_moved_interval_bounds(interval, code):
    """Prompt 453: FWE evaluates no trigger for minimumIntervalMs after it loads the car's campaigns
    (CollectionInspectionEngine.cpp:279), so 90 s held a tow starting soon after an agent start until after the feed
    had opened the episode (T7.6 runs 1-3; the p453 runs fired at the bus onset with 1000 and 90 s after the load
    with 90000). The floor is the base 1000 ms; above MOVED_MAX_TRIGGER_INTERVAL_MS is refused."""
    _c, _s, refusals = _moved_compile(_moved_row(minimumIntervalMs=interval))
    assert [r.code for r in refusals] == ([] if code is None else [code])
    if code is None:
        assert _c[0]["collectionScheme"]["minimumIntervalMs"] == interval


def test_moved_interval_default_is_the_base_floor():
    assert cc.row_min_interval_floor(_moved_row()) == cc.MIN_TRIGGER_INTERVAL_MS == 1000
    assert cc.MOVED_MAX_TRIGGER_INTERVAL_MS == 5000
    _c, _s, refusals = _moved_compile(_moved_row(minimumIntervalMs=None))  # default = the floor
    assert refusals == [] and _c[0]["collectionScheme"]["minimumIntervalMs"] == 1000


def test_moved_interval_cap_is_geofence_only():
    """A non-geofence NOTICE row keeps its own bounds: an interval above 5 s still compiles there."""
    row = _stall_row(minimumIntervalMs=30000)  # its 30 s history floor, above the 5 s geofence cap
    row["severity_hint"] = "NOTICE"
    (c,), _, refusals = cc.compile_rows([row], {"MODEL-FULL": MODELS["MODEL-FULL"]}, CATALOG)
    assert refusals == [] and c["collectionScheme"]["minimumIntervalMs"] == 30000


def test_moved_car_condition_reads_inputs_only():
    _c, _s, refusals = _moved_compile(_moved_row(condition="signal(60) == 0 AND signal(56) > 0"))
    assert [r.code for r in refusals] == ["CAR_CONDITION_SIGNAL_NOT_INPUT"]


def test_moved_unit_mismatch_refused():
    row = _moved_row()
    row["inputs"][1]["unit"] = "mph"
    _c, _s, refusals = _moved_compile(row)
    assert [r.code for r in refusals] == [cc.UNIT_MISMATCH]


def test_moved_row_left_out_of_the_coverage_plan():
    plan = cc.coverage_plan([_moved_row(), _stall_row()], MOVED_MODELS, MOVED_CATALOG, {}, MOVED_FRAMES)
    assert set(plan["events"]) == {"critical_event.engine_stalled_moving"}


def test_seeded_moved_row_compiles_on_every_model_with_its_inputs():
    """The checked-in row, catalog and manifests: one cms-critical-vehicle_moved row per model."""
    import seed_critical_events

    catalog = cc.load_catalog()
    models = cc.load_model_signals(catalog)
    row = next(r for r in seed_critical_events.ROWS if r["event_id"] == "critical_event.vehicle_moved")
    campaigns, skips, refusals = cc.compile_rows([row], models, cc.catalog_index(catalog),
                                                 cc.load_frame_cycles(catalog))
    assert refusals == [] and skips == []
    assert sorted(c["restrictToDecoderManifest"] for c in campaigns) == sorted(m["ref"] for m in models.values())
    assert {c["campaignName"] for c in campaigns} == {"cms-critical-vehicle_moved"}
