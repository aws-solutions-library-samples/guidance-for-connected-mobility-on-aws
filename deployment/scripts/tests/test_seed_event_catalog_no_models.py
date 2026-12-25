# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T2.3 guard: seed_event_catalog.py no longer writes applicableModels or applicableModelsUpdatedAt.

Covers each MUST from brief-t23.md:
  MUST 1 — No item in EVENTS or OEM1_EVENTS carries applicableModels or applicableModelsUpdatedAt.
  MUST 2 — Every other seeded field is unchanged: current EVENTS == base commit bd791a909 minus
            those two keys (same event IDs, same order, same values).
  MUST 4 — Write shapes preserved: seed() uses unconditional put_item; seed_oem1_events() uses
            conditional put_item with ConditionExpression='attribute_not_exists(event_id)'.

Mutants each test must turn RED (per brief-t23.md):
  M1  one item keeps applicableModels           → test_no_applicable_models fails
  M2  one item keeps applicableModelsUpdatedAt  → test_no_applicable_models fails
  M3  one other field of one item changed       → test_events_match_base_minus_model_keys fails
  M4  one item dropped                          → test_events_match_base_minus_model_keys fails

Stubber notes (docs/tech.md § "botocore.stub.Stubber for conditional writes"):
  stub table.meta.client; write expected_params in the high-level form the Table method was called
  with (Key={"pk": "a"}), not the typed wire form ({"S": "a"}).

Run from deployment/:
    env -u AWS_PROFILE -u AWS_SESSION_TOKEN AWS_ACCESS_KEY_ID=testing \
        AWS_SECRET_ACCESS_KEY=testing AWS_ENDPOINT_URL=http://127.0.0.1:1 AWS_MAX_ATTEMPTS=1 \
        ../.venv/bin/python -m pytest scripts/tests/test_seed_event_catalog_no_models.py -q
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
from decimal import Decimal

import boto3
import pytest
from unittest.mock import MagicMock
from botocore.stub import Stubber

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import readonly_guard  # noqa: E402
import seed_event_catalog as sec  # noqa: E402


def _nuke_readonly_guard_from_default_session() -> None:
    """Remove any readonly_guard event handler from the boto3 default session.

    `readonly_guard._uninstall_process_guard_for_tests` restores `_make_api_call`
    but does not deregister the `before-call.*.*` event handler that
    `install_process_guard` registered on `boto3.DEFAULT_SESSION`. Any later
    test that calls `boto3.client(...)` without an explicit session gets a
    client whose event system still invokes the handler, raising
    ReadOnlyViolation on the first non-read API call. We deregister it here
    at setup and teardown (review-g2-cycle1 W4 fix; PO follow-on tracked by
    decisions.md 2026-12-09 21:33Z).
    """
    import boto3  # noqa: PLC0415
    readonly_guard._uninstall_process_guard_for_tests()
    if boto3.DEFAULT_SESSION is not None:
        try:
            boto3.DEFAULT_SESSION.events.unregister(
                "before-call.*.*", readonly_guard._handler,
                unique_id="readonly-guard",
            )
        except Exception:
            pass


@pytest.fixture(autouse=True)
def _cleanup_guard():
    _nuke_readonly_guard_from_default_session()
    yield
    _nuke_readonly_guard_from_default_session()

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
# The last commit whose seed still wrote applicableModels (spec 2026-12-07-retire-cms-fleet-model T2.3). A checkout
# without it (a squashed mirror, a shallow clone) skips the field-by-field comparison.
BASE_COMMIT = "0740ef99a"  # main as merged in T10.3 (was bd791a909; main changed engine-temp rows since)
_RETIRED_KEYS = {"applicableModels", "applicableModelsUpdatedAt"}
# Changes made after the base on purpose: spec 2026-12-07-vss-6-1-signal-alignment 3D.2c (D-2) drops
# the retired FWE-side json_fields a rule watched next to the ID's emitted field. The base's rows are
# compared with these names removed from their json_fields lists; nothing else is forgiven.
_VSS61_DROPPED_JSON_FIELDS = {
    "driverPhoneUsage",
    "tiresFLPressure", "tiresFRPressure", "tiresRLPressure", "tiresRRPressure",
}

# 3D.3a (T3.11, research § 7.9 item 3): the two lateral rules' conditions[0] read lateralG (signal 127, m/s^2)
# instead of the unproduced lateral_g / LateralG; thresholds unchanged (1 and 3, now stated as m/s^2).
# {event_id: {condition index: replacement keys}}.
_VSS61_3D3_CONDITION_PATCHES = {
    "safety.drowsy_driving": {0: {"json_fields": ["lateralG"], "signal": "lateralG"}},
    "safety.unsafe_lane_change": {0: {"json_fields": ["lateralG"], "signal": "lateralG"}},
    # 3D.3a Section A (T3.11, research § 7.5 option a): tailgating reads 1406's seconds only (following_distance).
    "safety.tailgating": {0: {"json_fields": ["following_distance"]}},
}

# Review g3d3a W1: SafetyProcessor.evaluateRule needs a top-level json_fields entry present before it reads
# composite_condition, so each composite safety row lists every condition's fields at the top level. The
# GATE_HELD_CLOSED rows (drowsy_driving) list none (security review g3d3a cycle 1 W). seatbelt_unfastened is armed
# on its violation-polarity fields since p474 item 2 (issues/2026-12-11-seatbelt-violation-polarity).
_VSS61_3D3_TOP_LEVEL_FIELDS = {
    "safety.phone_usage": ["phone_use", "speed"],
    "safety.seatbelt_unfastened": ["seatbelt_violation", "SeatbeltViolation", "speed"],
    "safety.tailgating": ["following_distance", "speed"],
    "safety.unsafe_lane_change": ["lateralG", "turn_signal", "TurnSignalActive", "speed"],
}


# 3D.4 (D11, units-3d4.md § 1): thresholds on a converted ID restated in VSS units, each rounded outward for its
# operator (review g3d4a W4); high_engine_temp's 110 restated as the 230 °F it meant on ID 57 (U4a); and U4c's
# `abs>` on unsafe_lane_change's signed lateralG. Each entry is (base value, current value): the base must still
# carry the old one, so a patch can't hide a second change. Guard on the values: tests/test_vss_thresholds_units.py.
# {event_id: {"threshold_value": (old, new), condition index: {key: (old, new)}}}.
_VSS61_3D4_PATCHES = {
    "safety.speeding": {"threshold_value": (Decimal("65"), Decimal("104.61"))},           # mph -> km/h
    "safety.drowsy_driving": {1: {"value": (Decimal("60"), Decimal("96.57"))}},
    "safety.phone_usage": {1: {"value": (Decimal("5"), Decimal("8.05"))}},
    "safety.seatbelt_unfastened": {1: {"value": (Decimal("5"), Decimal("8.05"))}},
    "safety.tailgating": {"threshold_value": (Decimal("2"), Decimal("2000")),              # s -> ms
                          0: {"value": (Decimal("2"), Decimal("2000"))},
                          1: {"value": (Decimal("30"), Decimal("48.29"))}},
    "safety.unsafe_lane_change": {0: {"operator": (">", "abs>")},
                                  2: {"value": (Decimal("40"), Decimal("64.38"))}},
    "maintenance.coolant_critical_overheat": {"threshold_value": (Decimal("257"), Decimal("125"))},  # °F -> °C
    # high_engine_temp's 110 -> 230 °F (ID 57, U4a) is in the base since BASE_COMMIT moved to 0740ef99a.
    "maintenance.low_oil_pressure": {"threshold_value": (Decimal("20"), Decimal("137.89"))},         # PSI -> kPa
    "maintenance.thermal_runaway": {"threshold_value": (Decimal("280"), Decimal("137.78"))},         # °F -> °C
    # PSI -> kPa, and 28 -> 25 PSI (user decision 2026-12-10, main 0ec826556): 25 x 6.894757 = 172.3689,
    # rounded outward for "<" (review g3d4a W4).
    "maintenance.tire_pressure": {"threshold_value": (Decimal("28"), Decimal("172.36"))},
}


# Keys main added after the base (merged into the VSS branch in prompt 185): high_engine_temp's row got its
# json_fields (issues/2026-12-09-high-engine-temp-rule-units/). Added keys only; the base must lack each one.
# Empty since BASE_COMMIT moved to 0740ef99a, which carries high_engine_temp's json_fields.
_MAIN_ADDED_KEYS: dict = {}


# Held closed after the base (prompt 185, _lib/event_gate_holds.py): the seed drops these rows' json_fields.
_HELD_DROPPED_JSON_FIELDS = {"safety.collision_detected"}


def _with_main_added_keys(event: dict) -> dict:
    if event.get("event_id") in _HELD_DROPPED_JSON_FIELDS:
        assert "json_fields" in event, f"{event.get('event_id')}: base has no json_fields to drop"
        event = {k: v for k, v in event.items() if k != "json_fields"}
    added = _MAIN_ADDED_KEYS.get(event.get("event_id"), {})
    for k in added:
        assert k not in event, f"{event.get('event_id')}: base already has {k!r}; drop it from _MAIN_ADDED_KEYS"
    return {**event, **added}


# Threshold restatements after VSS 6.1, one per issue: (old, new). Each checks that the earlier layers carried the old
# value, so a second edit to the same row fails here until it is recorded.
_LATER_THRESHOLD_PATCHES: dict = {
    # Issue 2026-12-15-harsh-cornering-threshold-unit (prompt 340, option A): harsh_turn is signal 120's yaw rate in
    # deg/s, so 4.4 (an m/s^2 number) becomes 45 deg/s. Guard: test_harsh_cornering_threshold_unit.py.
    "safety.harsh_cornering": (Decimal("4.4"), Decimal("45")),
}


def _with_later_threshold_patches(event: dict) -> dict:
    patch_ = _LATER_THRESHOLD_PATCHES.get(event.get("event_id"))
    if not patch_:
        return event
    old, new = patch_
    assert event.get("threshold_value") == old, (event["event_id"], event.get("threshold_value"), old)
    return {**event, "threshold_value": new}


def _with_3d4_patches(event: dict) -> dict:
    """The base row with _VSS61_3D4_PATCHES applied. Fails if the base doesn't carry a patch's old value."""
    patches = _VSS61_3D4_PATCHES.get(event.get("event_id"))
    if not patches:
        return event
    eid = event["event_id"]
    out = dict(event)
    if "threshold_value" in patches:
        old, new = patches["threshold_value"]
        assert out.get("threshold_value") == old, (eid, "threshold_value", out.get("threshold_value"), old)
        out["threshold_value"] = new
    conds = {i: p for i, p in patches.items() if isinstance(i, int)}
    if conds:
        cc = dict(out["composite_condition"])
        rows = [dict(c) for c in cc["conditions"]]
        for i, keys in conds.items():
            for k, (old, new) in keys.items():
                assert rows[i].get(k) == old, (eid, i, k, rows[i].get(k), old)
                rows[i][k] = new
        cc["conditions"] = rows
        out["composite_condition"] = cc
    return out


def _with_3d3_patches(event: dict) -> dict:
    """The base row with _VSS61_3D3_CONDITION_PATCHES applied to its composite conditions and
    _VSS61_3D3_TOP_LEVEL_FIELDS as its top-level json_fields."""
    patches = _VSS61_3D3_CONDITION_PATCHES.get(event.get("event_id"))
    top = _VSS61_3D3_TOP_LEVEL_FIELDS.get(event.get("event_id"))
    if not patches and not top:
        return event
    out = dict(event)
    if top:
        out["json_fields"] = top
    if not patches:
        return out
    cc = dict(out["composite_condition"])
    cc["conditions"] = [{**c, **patches.get(i, {})} for i, c in enumerate(cc["conditions"])]
    out["composite_condition"] = cc
    return out


def _without_vss61_drops(event: dict) -> dict:
    """The base row as 3D.2c leaves it: the dropped names removed from every json_fields list."""
    def _drop(fields):
        return [f for f in fields if f not in _VSS61_DROPPED_JSON_FIELDS]

    out = dict(event)
    if "json_fields" in out:
        out["json_fields"] = _drop(out["json_fields"])
    if "composite_condition" in out:
        cc = dict(out["composite_condition"])
        cc["conditions"] = [
            {**c, "json_fields": _drop(c["json_fields"])} if "json_fields" in c else c
            for c in cc.get("conditions", [])
        ]
        out["composite_condition"] = cc
    return out


# ── Must 1: no retired keys in any emitted item ───────────────────────────────

@pytest.mark.parametrize("event", sec.EVENTS, ids=lambda e: e["event_id"])
def test_no_applicable_models_in_events(event):
    """M1/M2: EVENTS items must not carry applicableModels or applicableModelsUpdatedAt."""
    for key in _RETIRED_KEYS:
        assert key not in event, (
            f"event {event['event_id']!r} still carries {key!r}; "
            f"remove it from seed_event_catalog.py"
        )


@pytest.mark.parametrize("event", sec.OEM1_EVENTS, ids=lambda e: e["event_id"])
def test_no_applicable_models_in_oem1_events(event):
    """M1/M2: OEM1_EVENTS items must not carry applicableModels or applicableModelsUpdatedAt."""
    for key in _RETIRED_KEYS:
        assert key not in event, (
            f"OEM1 event {event['event_id']!r} still carries {key!r}"
        )


# ── Must 2: every other seeded field unchanged vs base commit ─────────────────

def _load_base_module():
    """Return the EVENTS and OEM1_EVENTS lists from base commit bd791a909."""
    result = subprocess.run(
        ["git", "-C", REPO_ROOT, "show",
         f"{BASE_COMMIT}:deployment/scripts/seed_event_catalog.py"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        pytest.skip(f"base commit {BASE_COMMIT} not in this checkout")
    with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False,
                                     prefix="seed_ec_base_") as tf:
        tf.write(result.stdout)
        tmp_path = tf.name
    try:
        spec = importlib.util.spec_from_file_location("seed_event_catalog_base", tmp_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
    finally:
        os.unlink(tmp_path)
    return mod


def test_events_match_base_minus_model_keys():
    """M3/M4: current EVENTS == bd791a909 EVENTS minus the two retired keys (and minus the
    3D.2c json_field drops, _VSS61_DROPPED_JSON_FIELDS; with the 3D.3 and 3D.4 patches applied).

    Same length, same order, same event_id values, all other fields equal.
    """
    base = _load_base_module()

    assert len(sec.EVENTS) == len(base.EVENTS), (
        f"EVENTS length changed: current {len(sec.EVENTS)}, base {len(base.EVENTS)}; "
        f"a row was added or dropped (M4)"
    )

    for i, (cur, base_ev) in enumerate(zip(sec.EVENTS, base.EVENTS)):
        expected = _with_later_threshold_patches(_with_main_added_keys(_with_3d4_patches(_with_3d3_patches(
            _without_vss61_drops({k: v for k, v in base_ev.items() if k not in _RETIRED_KEYS})))))
        assert cur == expected, (
            f"EVENTS[{i}] (event_id={cur.get('event_id')!r}) differs from base minus "
            f"retired keys.\n"
            f"  current : {cur}\n"
            f"  expected: {expected}"
        )


def test_oem1_events_match_base_exactly():
    """OEM1_EVENTS had no retired keys in the base; they must be byte-identical."""
    base = _load_base_module()

    assert len(sec.OEM1_EVENTS) == len(base.OEM1_EVENTS), (
        f"OEM1_EVENTS length changed: current {len(sec.OEM1_EVENTS)}, "
        f"base {len(base.OEM1_EVENTS)}"
    )
    for i, (cur, base_ev) in enumerate(zip(sec.OEM1_EVENTS, base.OEM1_EVENTS)):
        assert cur == base_ev, (
            f"OEM1_EVENTS[{i}] (event_id={cur.get('event_id')!r}) differs from base"
        )


# ── Must 4: write shapes via botocore Stubber ─────────────────────────────────

def _make_resource_with_stubber():
    """Return (resource, stubber) using fake credentials; stubber is on the resource's client."""
    resource = boto3.resource(
        "dynamodb",
        region_name="us-east-1",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
        endpoint_url=None,
    )
    stubber = Stubber(resource.meta.client)
    return resource, stubber


def test_seed_writes_no_retired_keys(monkeypatch):
    """Every row seed() creates carries no retired model key (retire spec D5), through main's create-only path.

    Replaces three put-shape tests of the old seed()/seed_oem1_events() API, which main rewrote to
    seed_table() (create-only, ``attribute_not_exists(event_id)``) before the T10.3 merge.
    Mutant: put ``applicableModels`` back on any EVENTS or OEM1_EVENTS row → this test fails.
    """
    table = MagicMock()
    table.get_item.return_value = {}
    table.scan.return_value = {"Items": []}  # --apply's units-switch scan (review g3d4a cycle 2 W1): empty proceeds
    rc = sec.seed("t", "us-west-2", dry_run=False, _resource=MagicMock(Table=lambda name: table))
    assert rc == 0
    puts = [c.kwargs for c in table.put_item.call_args_list]
    assert len(puts) == len(sec.EVENTS) + len(sec.OEM1_EVENTS)
    for kw in puts:
        assert kw["ConditionExpression"] == "attribute_not_exists(event_id)"
        for key in _RETIRED_KEYS:
            assert key not in kw["Item"], (kw["Item"]["event_id"], key)
