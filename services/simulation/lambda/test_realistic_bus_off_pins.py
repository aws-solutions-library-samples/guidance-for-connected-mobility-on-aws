"""T3.1c — golden off-pin tests (spec 2026-12-07-fwe-realistic-bus-switch).

Verifies that the A1b code:
- Reproduces each of the five non-_off golden call logs (strip_settings) for every
  settings state that resolves off: no item, item with no settings, enabled:false,
  fleet-wide expired, outside its only window, invalid JSON, read error.  (M16a, M16c)
- Does NOT read the settings table on a live-tier drive even when fleet-wide is ON (M6).
- Adds exactly {status:skipped, reason:request_off} to the run-row put_item for the
  _off cases, with no settings call.
- Returns 400 realistic_bus_not_fwe for mqtt_direct + realistic_bus:on (and no run_task).
- Returns 400 realistic_bus_invalid for mqtt_direct + realistic_bus:bogus.

Mutants proved by this file: M16a, M16c, M6.

Run from worktree root::

    services/simulation/.venv/bin/python -m pytest -q \\
        services/simulation/lambda/test_realistic_bus_off_pins.py \\
        services/simulation/lambda/fixtures/a1b_off_golden/test_record_goldens.py
"""
from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
_HERE = Path(__file__).parent
_WORKTREE = _HERE.parents[2]           # cms-wt-fwe-a1b/  (lambda/ → simulation/ → services/ → worktree)
_GOLDEN_DIR = _HERE / "fixtures" / "a1b_off_golden"

# Add the recorder to path
sys.path.insert(0, str(_GOLDEN_DIR))
from record_start_goldens import record, strip_settings_calls  # noqa: E402

# ---------------------------------------------------------------------------
# Lambda import (for the two direct-call tests at the bottom)
# ---------------------------------------------------------------------------
os.environ.setdefault("ECS_CLUSTER", "test-cluster")
os.environ.setdefault(
    "WORKER_TASK_DEF",
    "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-worker:1",
)
os.environ.setdefault("WORKER_SUBNETS", "subnet-aaa,subnet-bbb")
os.environ.setdefault("WORKER_SECURITY_GROUP", "sg-zzz")
os.environ.setdefault("SIMULATIONS_TABLE", "cms-test-simulations")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("FWE_TASK_DEF", "cms-test-fwe-agent")
os.environ.setdefault("FWE_SIM_TASK_DEF", "cms-test-fwe-simulator")

_LAMBDA_DIR = str(_HERE)
if _LAMBDA_DIR not in sys.path:
    sys.path.insert(0, _LAMBDA_DIR)

import simulation_lambda as sl  # noqa: E402

# ---------------------------------------------------------------------------
# Shared module (for building valid settings docs)
# ---------------------------------------------------------------------------
_SVC_ROOT = _HERE.parents[2]
_SHARED_PATH = str(_SVC_ROOT / "services" / "_shared")
if _SHARED_PATH not in sys.path:
    sys.path.insert(0, _SHARED_PATH)

import sim_realistic_bus as _srb  # noqa: E402

# ---------------------------------------------------------------------------
# Goldens (from main — never re-serialized)
# ---------------------------------------------------------------------------
_NON_OFF_CASES = ["fresh_sidecar", "warm_agent", "live_tier", "multi_car_trip_task", "mqtt_direct"]

def _load_golden(name: str) -> list:
    with open(_GOLDEN_DIR / f"{name}.json", encoding="utf-8") as fh:
        return json.load(fh)

_GOLDENS = {c: _load_golden(c) for c in _NON_OFF_CASES + ["fresh_sidecar_off", "warm_agent_off"]}

# ---------------------------------------------------------------------------
# Settings-state helpers
# ---------------------------------------------------------------------------
# Fixed clock in the child: 2024-01-01T00:00:00Z.
# All settings docs pass parse() (no write_time rule).
_ENABLED_FALSE_JSON = json.dumps({"schemaVersion": 1, "fleetWide": {"enabled": False}})
_EXPIRED_JSON = json.dumps({"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": "2023-12-31T23:59:59Z"}})
# Window 01:00-02:00 every day; at 00:00 the car is outside.
_OUTSIDE_WINDOW_JSON = json.dumps({"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": "2025-01-01T00:00:00Z", "windows": [{"start": "01:00", "end": "02:00"}]}})
_INVALID_JSON_STR = "not-valid-json"

# Verify our valid docs pass parse()
_srb.parse(_ENABLED_FALSE_JSON)
_srb.parse(_EXPIRED_JSON)
_srb.parse(_OUTSIDE_WINDOW_JSON)

_SETTINGS_STATES = [
    # (state_name, kwargs_to_record)
    ("no_item",          {"settings_env": True}),
    ("item_no_settings", {"settings_item": {"version": 1}}),
    ("enabled_false",    {"settings_item": {"version": 1, "settings": _ENABLED_FALSE_JSON}}),
    ("expired",          {"settings_item": {"version": 1, "settings": _EXPIRED_JSON}}),
    ("outside_window",   {"settings_item": {"version": 1, "settings": _OUTSIDE_WINDOW_JSON}}),
    ("invalid_json",     {"settings_item": {"version": 1, "settings": _INVALID_JSON_STR}}),
    ("read_error",       {"settings_error": True}),
]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _drop_edge_path_writes(calls: list) -> list:
    """Drop the vehicle-row `edgePath` writes (spec 2026-12-10-one-cloud-connection-per-car
    D12, fix F3.2), which postdate these goldens; they are pinned by
    test_agent_edge_path_marker.py, not here."""
    return [c for c in calls
            if not (c.get("op") == "update_item"
                    and c.get("resource") == "cms-test-storage-vehicles"
                    and "edgePath" in str(c.get("kwargs", {}).get("UpdateExpression", "")))]


def _record(*args, **kwargs) -> dict:
    return {case: _drop_edge_path_writes(calls)
            for case, calls in record(*args, **kwargs).items()}


def _settings_calls_in(calls: list) -> list:
    return [c for c in calls if c.get("settings")]


def _remove_realistic_bus(calls: list) -> list:
    """Return a copy of calls with realisticBus removed from any simulations put_item."""
    result = []
    for call in calls:
        if (call.get("op") == "put_item"
                and call.get("resource") == "cms-test-simulations"
                and "realisticBus" in call.get("kwargs", {}).get("Item", {})):
            new_kwargs = dict(call["kwargs"])
            new_item = dict(new_kwargs["Item"])
            del new_item["realisticBus"]
            new_kwargs = dict(new_kwargs, Item=new_item)
            call = dict(call, kwargs=new_kwargs)
        result.append(call)
    return result


# ===========================================================================
# Part 1: five non-_off cases × 7 settings states → strip == golden (M16a, M16c)
# ===========================================================================

@pytest.mark.parametrize("state,kwargs", _SETTINGS_STATES, ids=[s for s, _ in _SETTINGS_STATES])
def test_non_off_cases_match_golden_through_settings_states(state, kwargs):
    """strip_settings_calls(a1b) == golden for each of 5 non-off cases × 7 settings states.

    Catches M16a (off case writes realisticBus to the row) and M16c (settings-off case
    passes realistic_bus_until_ms=0 to the intent): either mutant inserts a field absent
    from the golden, so the stripped calls differ.
    """
    calls_by_case = _record(_WORKTREE, cases=_NON_OFF_CASES, **kwargs)
    for case in _NON_OFF_CASES:
        calls = calls_by_case[case]
        sc = _settings_calls_in(calls)

        # At most one settings call per case; must be a consistent-read get_item.
        assert len(sc) <= 1, f"{case}/{state}: expected ≤1 settings call, got {len(sc)}"
        if sc:
            assert sc[0]["op"] == "get_item", f"{case}/{state}: settings call must be get_item"
            assert sc[0]["kwargs"].get("ConsistentRead") is True, (
                f"{case}/{state}: settings get_item must have ConsistentRead=True"
            )

        stripped = strip_settings_calls(calls)
        golden = _GOLDENS[case]
        assert stripped == golden, (
            f"{case}/{state}: stripped calls differ from golden.\n"
            f"First diff at index {next((i for i, (a, b) in enumerate(zip(stripped, golden)) if a != b), len(golden))}"
        )


# ===========================================================================
# Part 2: live_tier with fleet-wide ON → zero settings calls, calls == golden (M6)
# ===========================================================================

def test_live_tier_no_settings_call_fleet_wide_on():
    """M6: live-tier drive must not read the settings even when fleet-wide is ON.

    SIM_SETTINGS_TABLE is set (fleet-wide enabled, active at 2024-01-01T00:00:00Z).
    Rule 1 fires before any settings read; zero settings calls and calls == live_tier golden.
    """
    # Fleet-wide ON, active at the child's fixed clock (2024-01-01T00:00:00Z).
    fw_on_json = json.dumps({
        "schemaVersion": 1,
        "fleetWide": {"enabled": True, "expiresAt": "2024-12-31T23:59:59Z"},
    })
    _srb.parse(fw_on_json)  # sanity-check the doc is valid

    settings_item = {"version": 1, "settings": fw_on_json}
    calls_by_case = _record(_WORKTREE, cases=["live_tier"], settings_item=settings_item)
    calls = calls_by_case["live_tier"]

    sc = _settings_calls_in(calls)
    assert sc == [], (
        "M6: live-tier drive must have zero settings calls even when fleet-wide is ON; "
        f"got {len(sc)} settings call(s)"
    )

    golden = _GOLDENS["live_tier"]
    assert calls == golden, (
        "live_tier/fleet_wide_on: calls must equal the live_tier golden exactly.\n"
        f"First diff at index {next((i for i, (a, b) in enumerate(zip(calls, golden)) if a != b), len(golden))}"
    )


# ===========================================================================
# Part 3: fresh_sidecar_off and warm_agent_off — realisticBus in run row (M16a)
# ===========================================================================

def _assert_off_case(case_name: str):
    """Record an _off case; assert realisticBus present+correct; removing it == golden."""
    calls_by_case = _record(_WORKTREE, cases=[case_name])
    calls = calls_by_case[case_name]
    golden = _GOLDENS[case_name]

    # No settings calls for explicit off.
    sc = _settings_calls_in(calls)
    assert sc == [], f"{case_name}: expected 0 settings calls for explicit off, got {len(sc)}"

    # Find the simulations put_item (last put_item on cms-test-simulations).
    sim_puts = [
        c for c in calls
        if c.get("op") == "put_item" and c.get("resource") == "cms-test-simulations"
    ]
    assert sim_puts, f"{case_name}: no put_item on cms-test-simulations found in calls"
    put_call = sim_puts[-1]
    item = put_call["kwargs"]["Item"]

    # realisticBus must be present with status=skipped, reason=request_off.
    assert "realisticBus" in item, (
        f"{case_name}: realisticBus key missing from run-row put_item Item.\n"
        f"Item keys: {sorted(item.keys())}"
    )
    rb = item["realisticBus"]
    assert rb.get("status") == "skipped", (
        f"{case_name}: realisticBus.status must be 'skipped', got {rb.get('status')!r}"
    )
    assert rb.get("reason") == "request_off", (
        f"{case_name}: realisticBus.reason must be 'request_off', got {rb.get('reason')!r}"
    )

    # Removing realisticBus from the Item must make calls identical to golden.
    stripped_calls = _remove_realistic_bus(calls)
    assert stripped_calls == golden, (
        f"{case_name}: after removing realisticBus from put_item, calls must equal golden.\n"
        f"First diff at index {next((i for i, (a, b) in enumerate(zip(stripped_calls, golden)) if a != b), len(golden))}"
    )


def test_fresh_sidecar_off_realisticbus_field():
    """fresh_sidecar_off: run-row has realisticBus={status:skipped,reason:request_off}.

    Removing it makes the calls byte-identical to the fresh_sidecar_off golden.
    No settings call.
    """
    _assert_off_case("fresh_sidecar_off")


def test_warm_agent_off_realisticbus_field():
    """warm_agent_off: run-row has realisticBus={status:skipped,reason:request_off}.

    Removing it makes the calls byte-identical to the warm_agent_off golden.
    No settings call.
    """
    _assert_off_case("warm_agent_off")


# ===========================================================================
# Part 4: mqtt_direct + on → 400 not_fwe; + bogus → 400 invalid (M6, D5)
# ===========================================================================

_ADMIN_CALLER = {
    "is_admin": True,
    "is_operator": False,
    "is_driver_self": False,
    "user_email": "admin@example.com",
    "user_groups": ["platform-admin"],
    "claims": {"name": "admin@example.com"},
}

_BASE_CONFIG_MQTT = {
    "mode": "mqtt_direct",
    "trips": 1,
    "vehicles": [{"vehicleId": "MRDN0000000000014", "vin": "VINTEST0001"}],
}


def test_mqtt_direct_on_refused_not_fwe(monkeypatch):
    """mqtt_direct + realistic_bus:on (admin caller) → 400 realistic_bus_not_fwe; no run_task.

    Rule 6 (D5): mode != fwe with on is refused before any ECS/DDB writes.
    """
    mock_ecs = MagicMock()
    monkeypatch.setattr(sl, "ecs", mock_ecs)
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)

    config = dict(_BASE_CONFIG_MQTT, realistic_bus="on")
    resp = sl._start(config, caller=_ADMIN_CALLER)

    assert resp["statusCode"] == 400, f"expected 400, got {resp['statusCode']}"
    body = json.loads(resp["body"])
    assert body["reason"] == "realistic_bus_not_fwe", (
        f"expected realistic_bus_not_fwe, got {body.get('reason')!r}"
    )
    mock_ecs.run_task.assert_not_called()


def test_mqtt_direct_bogus_refused_invalid(monkeypatch):
    """mqtt_direct + realistic_bus:bogus → 400 realistic_bus_invalid; no run_task.

    Rule 2: unrecognised field value refused before any ECS/DDB writes.
    """
    mock_ecs = MagicMock()
    monkeypatch.setattr(sl, "ecs", mock_ecs)
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)

    config = dict(_BASE_CONFIG_MQTT, realistic_bus="bogus")
    resp = sl._start(config, caller=_ADMIN_CALLER)

    assert resp["statusCode"] == 400, f"expected 400, got {resp['statusCode']}"
    body = json.loads(resp["body"])
    assert body["reason"] == "realistic_bus_invalid", (
        f"expected realistic_bus_invalid, got {body.get('reason')!r}"
    )
    mock_ecs.run_task.assert_not_called()
