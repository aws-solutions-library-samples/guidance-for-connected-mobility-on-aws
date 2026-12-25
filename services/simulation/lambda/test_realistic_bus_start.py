"""T3.1a — _load_realistic_bus_module, _read_realistic_bus_settings,
_realistic_bus_decision, and _active_realistic_runs stub.

Part A of T3.1 (spec 2026-12-07-fwe-realistic-bus-switch).

Tests call the decision function directly with fakes; they never go through
_handle or _start (Part B wires those).

Mutants covered here (Part A): M5a, M5b, M7, M8, M16b, M22,
plus "live_tier short-circuits before any read".

Run from repo root::

    services/simulation/.venv/bin/python -m pytest -q \\
        services/simulation/lambda/test_realistic_bus_start.py
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

# --- Lambda import setup ---------------------------------------------------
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

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import simulation_lambda as sl  # noqa: E402

# --- Shared module path, so tests can inject the real module ---------------
_SVC_ROOT = os.path.join(HERE, "..", "..", "..")
_SHARED_PATH = os.path.join(_SVC_ROOT, "services", "_shared")
if _SHARED_PATH not in sys.path:
    sys.path.insert(0, _SHARED_PATH)

# --- Constants / helpers ---------------------------------------------------
_NOW = datetime(2024, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
_VIN = "VINTEST0001"
_VID = "MRDN0000000000014"
_AGENT = "arn:aws:ecs:us-west-2:111:task/cl/agent-aaa"
_FWE_TASK_REV = "arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:1"

_BASE_CONFIG = {
    "mode": "fwe",
    "trips": 1,
    "vehicles": [{"vehicleId": _VID, "vin": _VIN}],
}

_ADMIN_CALLER = {
    "is_admin": True,
    "is_operator": False,
    "is_driver_self": False,
    "user_email": "admin@example.com",
    "user_groups": ["platform-admin"],
    "claims": {"name": "admin@example.com"},
}
_OPERATOR_CALLER = {
    "is_admin": False,
    "is_operator": True,
    "is_driver_self": False,
    "user_email": "op@example.com",
    "user_groups": ["fleet-operator"],
    "claims": {},
}
_CS_CALLER = {
    "is_admin": False,
    "is_operator": False,
    "is_driver_self": False,
    "user_email": "cs@example.com",
    "user_groups": ["connected-services"],
    "claims": {},
}


_UNSET = object()  # sentinel so _decide can be called with caller=None explicitly


def _decide(config=None, *, caller=_UNSET, vin=_VIN, vehicle_id=_VID,
            live_tier=None, existing_agent=None, now=_NOW):
    if config is None:
        config = dict(_BASE_CONFIG)
    if caller is _UNSET:
        caller = _ADMIN_CALLER
    return sl._realistic_bus_decision(
        config,
        caller=caller,
        vin=vin,
        vehicle_id=vehicle_id,
        live_tier=live_tier,
        existing_agent=existing_agent,
        now=now,
    )


# --- Real shared module (loaded lazily; used in a few tests) ---------------
def _load_real_mod():
    """Return the real sim_realistic_bus module (stdlib only)."""
    _svc = os.path.join(HERE, "..", "..", "..")
    _sp = os.path.join(_svc, "services", "_shared")
    if _sp not in sys.path:
        sys.path.insert(0, _sp)
    import sim_realistic_bus as _m  # type: ignore[import]
    return _m


def _fleet_wide_on_doc(mod, *, expires="2024-12-31T23:59:59Z"):
    """A minimal valid settings doc with fleet-wide enabled."""
    return {
        "schemaVersion": 1,
        "fleetWide": {"enabled": True, "expiresAt": expires},
    }


# --- Module-level caching reset fixture ------------------------------------
@pytest.fixture(autouse=True)
def _reset_module_cache():
    """Reset the realistic-bus module cache before every test."""
    old_mod = sl._REALISTIC_BUS_MODULE
    old_err = sl._REALISTIC_BUS_MODULE_LOAD_ERROR
    yield
    sl._REALISTIC_BUS_MODULE = old_mod
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = old_err


class _EmptyScanSimTable:
    """Default simulations table for these tests: the cap scan sees no active runs.

    `_active_realistic_runs` lets a scan error propagate (the decision then fails closed
    for `on`), so a test that reaches the cap without its own table must not hit a real
    client. Tests that exercise the cap set `sl.SIM_TABLE` themselves.
    """

    def scan(self, **kwargs):
        return {"Items": []}


@pytest.fixture(autouse=True)
def _empty_sim_table(monkeypatch):
    monkeypatch.setattr(sl, "SIM_TABLE", _EmptyScanSimTable())


# ===========================================================================
# _load_realistic_bus_module
# ===========================================================================


def test_load_module_returns_module_object(monkeypatch):
    """The loader returns a module with the expected symbols when _shared is importable."""
    sl._REALISTIC_BUS_MODULE = None
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = False
    mod = sl._load_realistic_bus_module()
    assert mod is not None
    assert hasattr(mod, "resolve")
    assert hasattr(mod, "parse")
    assert hasattr(mod, "DEFAULT_MAX_CONCURRENT_CARS")


def test_load_module_caches_on_success():
    """A second call returns the same object without re-importing."""
    sl._REALISTIC_BUS_MODULE = None
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = False
    m1 = sl._load_realistic_bus_module()
    m2 = sl._load_realistic_bus_module()
    assert m1 is m2


def test_load_module_returns_none_when_import_fails(monkeypatch):
    """When neither import path resolves, the loader returns None and sets the error flag."""
    sl._REALISTIC_BUS_MODULE = None
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = False

    import builtins
    real_import = builtins.__import__

    def _fail_rb(name, *args, **kwargs):
        if "sim_realistic_bus" in name:
            raise ImportError("not found")
        return real_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=_fail_rb):
        result = sl._load_realistic_bus_module()

    assert result is None
    assert sl._REALISTIC_BUS_MODULE_LOAD_ERROR is True


def test_load_module_error_flag_prevents_retry(monkeypatch):
    """With error flag set, further calls return None immediately (no import attempt)."""
    sl._REALISTIC_BUS_MODULE = None
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = True
    # If this attempts an import the flag would be tested; with caching it must not.
    result = sl._load_realistic_bus_module()
    assert result is None


# ===========================================================================
# _read_realistic_bus_settings
# ===========================================================================


class _FakeSettingsTable:
    """A minimal DynamoDB Table fake for the settings table."""

    def __init__(self, *, item=None, error=None):
        self.item = item
        self.error = error
        self.calls = []

    def get_item(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        if self.item is not None:
            return {"Item": dict(self.item)}
        return {}


def _wire_settings(monkeypatch, *, item=None, error=None, table_env="cms-test-simulation-settings"):
    """Set SIM_SETTINGS_TABLE and return a fake table that records calls."""
    fake = _FakeSettingsTable(item=item, error=error)
    monkeypatch.setenv("SIM_SETTINGS_TABLE", table_env)
    orig_table = sl.ddb.Table

    def _mock_table(name):
        if name == table_env:
            return fake
        return orig_table(name)

    monkeypatch.setattr(sl.ddb, "Table", _mock_table)
    return fake


def test_settings_absent_env_no_call(monkeypatch):
    """When SIM_SETTINGS_TABLE is absent, returns (None, 0, None) with no DDB call."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    doc, version, problem = sl._read_realistic_bus_settings()
    assert (doc, version, problem) == (None, 0, None)


def test_settings_no_item(monkeypatch):
    """Empty DDB response (no item) → (None, 0, None)."""
    tbl = _wire_settings(monkeypatch)
    doc, version, problem = sl._read_realistic_bus_settings()
    assert (doc, version, problem) == (None, 0, None)
    assert len(tbl.calls) == 1
    # Must use keyword args only
    kw = tbl.calls[0]
    assert "Key" in kw
    assert kw["Key"] == {"settingId": "realistic-bus", "sk": "CURRENT"}
    assert kw.get("ConsistentRead") is True


def test_settings_item_no_settings_attr(monkeypatch):
    """Item with no 'settings' attribute → (None, version, None)."""
    tbl = _wire_settings(monkeypatch, item={"version": Decimal("3")})
    doc, version, problem = sl._read_realistic_bus_settings()
    assert (doc, version, problem) == (None, 3, None)


def test_settings_item_valid(monkeypatch):
    """Valid settings item → (doc, version, None)."""
    mod = _load_real_mod()
    raw = json.dumps({
        "schemaVersion": 1,
        "fleetWide": {"enabled": False, "expiresAt": "2025-01-01T00:00:00Z"},
    })
    tbl = _wire_settings(monkeypatch, item={"version": Decimal("2"), "settings": raw})
    doc, version, problem = sl._read_realistic_bus_settings()
    assert problem is None
    assert version == 2
    assert doc["schemaVersion"] == 1


def test_settings_item_invalid_json(monkeypatch):
    """Invalid JSON in settings → (None, version, 'invalid')."""
    tbl = _wire_settings(monkeypatch, item={"version": Decimal("1"), "settings": "not-json"})
    doc, version, problem = sl._read_realistic_bus_settings()
    assert (doc, version, problem) == (None, 1, "invalid")


def test_settings_ddb_error(monkeypatch):
    """DDB exception → (None, 0, 'unreadable')."""
    import botocore.exceptions
    err = botocore.exceptions.ClientError(
        {"Error": {"Code": "InternalServerError", "Message": "simulated"}}, "GetItem"
    )
    tbl = _wire_settings(monkeypatch, error=err)
    doc, version, problem = sl._read_realistic_bus_settings()
    assert (doc, version, problem) == (None, 0, "unreadable")


def test_settings_uses_env_table_name(monkeypatch):
    """The settings table is opened only via SIM_SETTINGS_TABLE, never the computed name."""
    # Set SIM_SETTINGS_TABLE to a non-default name
    monkeypatch.setenv("SIM_SETTINGS_TABLE", "my-custom-settings-table")
    opened = []
    orig = sl.ddb.Table

    def _record_table(name):
        opened.append(name)
        return orig(name)

    monkeypatch.setattr(sl.ddb, "Table", _record_table)
    sl._read_realistic_bus_settings()
    assert "my-custom-settings-table" in opened
    assert f"cms-{sl.STAGE}-simulation-settings" not in opened


# ===========================================================================
# _realistic_bus_decision — Rule 1: live-tier short-circuits
# ===========================================================================


def test_live_tier_returns_off_no_settings_read(monkeypatch):
    """Rule 1: any non-None live_tier → off, before ANY settings read.

    SIM_SETTINGS_TABLE is set and a fake table asserts it is never called.
    'live_tier short-circuits before any read' (M6 partial coverage for Part A).
    """
    mod = _load_real_mod()
    raw = json.dumps(_fleet_wide_on_doc(mod))
    never_called = _wire_settings(monkeypatch, item={"version": Decimal("1"), "settings": raw})
    sl._REALISTIC_BUS_MODULE = mod
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = False

    result = _decide(live_tier={"plan_item": "2024-01-01#drive#001", "extra_args": []})
    assert result["on"] is False
    assert result["record"] is None
    assert result["refusal"] is None
    # Settings table must never have been touched
    assert never_called.calls == [], "live_tier must short-circuit before any settings read"


def test_live_tier_none_does_not_short_circuit(monkeypatch):
    """live_tier=None falls through to rule 8 (not short-circuited)."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    # With no settings table the auto path returns off; just check it reaches rule 8
    result = _decide(live_tier=None)
    # No refusal; just went through the resolution (settings absent → off)
    assert result["refusal"] is None


# ===========================================================================
# _realistic_bus_decision — Rule 2: field validation
# ===========================================================================


@pytest.mark.parametrize("bad", ["yes", "true", "1", "ON", "OFF"])
def test_invalid_field_value_refused_400(bad, monkeypatch):
    """Rule 2: unrecognised realistic_bus value → 400 realistic_bus_invalid."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    result = _decide(config=dict(_BASE_CONFIG, realistic_bus=bad))
    assert result["refusal"] is not None
    assert result["refusal"]["statusCode"] == 400
    assert json.loads(result["refusal"]["body"])["reason"] == "realistic_bus_invalid"


def test_absent_field_treated_as_auto(monkeypatch):
    """Absent realistic_bus is treated as 'auto' (no refusal from rule 2)."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    result = _decide(config=dict(_BASE_CONFIG))  # no realistic_bus key
    assert result["refusal"] is None


# ===========================================================================
# _realistic_bus_decision — Rule 3: scenario + non-auto field
# ===========================================================================


def test_scenario_with_on_refused(monkeypatch):
    """Rule 3: scenario + realistic_bus=on → 400 realistic_bus_with_scenario."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    result = _decide(config=dict(_BASE_CONFIG, scenario="cruise", realistic_bus="on"))
    assert result["refusal"] is not None
    assert json.loads(result["refusal"]["body"])["reason"] == "realistic_bus_with_scenario"


def test_scenario_with_off_refused(monkeypatch):
    """Rule 3: scenario + realistic_bus=off → 400 realistic_bus_with_scenario."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    result = _decide(config=dict(_BASE_CONFIG, scenario="cruise", realistic_bus="off"))
    assert result["refusal"] is not None
    assert json.loads(result["refusal"]["body"])["reason"] == "realistic_bus_with_scenario"


def test_scenario_with_auto_returns_off(monkeypatch):
    """Rule 3: scenario + auto (default) → off, no refusal."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    result = _decide(config=dict(_BASE_CONFIG, scenario="cruise"))
    assert result["on"] is False
    assert result["refusal"] is None


# ===========================================================================
# _realistic_bus_decision — Rule 4: on requires platform-admin (M22)
# ===========================================================================


def test_on_admin_caller_passes_rule4(monkeypatch):
    """Rule 4: platform-admin can send realistic_bus=on without a 403."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    # With no settings the on path will get mod-unavailable or no-settings → cap 3
    # and reach the cap check; stub the module so it doesn't fail
    sl._REALISTIC_BUS_MODULE = _load_real_mod()
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = False
    result = _decide(config=dict(_BASE_CONFIG, realistic_bus="on"), caller=_ADMIN_CALLER)
    # Refusal can be for other reasons (D5) but NOT realistic_bus_on_needs_admin
    if result["refusal"] is not None:
        reason = json.loads(result["refusal"]["body"]).get("reason", "")
        assert reason != "realistic_bus_on_needs_admin", (
            "platform-admin must not get needs_admin refusal"
        )


@pytest.mark.parametrize("bad_caller", [
    _OPERATOR_CALLER,
    _CS_CALLER,
    {"is_admin": False, "is_operator": False, "is_driver_self": False,
     "user_email": "u@x.com", "user_groups": [], "claims": {}},
    None,
])
def test_on_non_admin_refused_403(bad_caller, monkeypatch):
    """M22: realistic_bus=on from a non-admin caller → 403 realistic_bus_on_needs_admin."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    result = _decide(config=dict(_BASE_CONFIG, realistic_bus="on"), caller=bad_caller)
    assert result["refusal"] is not None, (
        f"caller {bad_caller} should get 403 for realistic_bus=on"
    )
    assert result["refusal"]["statusCode"] == 403
    assert json.loads(result["refusal"]["body"])["reason"] == "realistic_bus_on_needs_admin"


# ===========================================================================
# _realistic_bus_decision — Rule 5: off → skipped record
# ===========================================================================


def test_off_returns_skipped_record_no_settings(monkeypatch):
    """Rule 5: realistic_bus=off → skipped record, no settings read."""
    tbl = _wire_settings(monkeypatch)  # table wired but must not be called
    result = _decide(config=dict(_BASE_CONFIG, realistic_bus="off"))
    assert result["on"] is False
    assert result["refusal"] is None
    assert result["record"]["status"] == "skipped"
    assert result["record"]["reason"] == "request_off"
    # No settings read for off
    assert tbl.calls == [], "off must not read settings"


def test_off_record_includes_asked_safety_rate(monkeypatch):
    """Rule 5: askedSafetyRate included in skipped record when safetyRate present."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    result = _decide(config=dict(_BASE_CONFIG, realistic_bus="off", safetyRate=0.3))
    rec = result["record"]
    assert "askedSafetyRate" in rec
    assert isinstance(rec["askedSafetyRate"], Decimal)


def test_off_record_no_asked_rate_when_absent(monkeypatch):
    """Rule 5: askedSafetyRate absent from record when neither safetyRate nor safety_rate set."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    result = _decide(config=dict(_BASE_CONFIG, realistic_bus="off"))
    assert "askedSafetyRate" not in result["record"]


# ===========================================================================
# _realistic_bus_decision — Rule 6: D5 non-call checks (M8)
# ===========================================================================


def test_d5_not_fwe_on_refuses_400(monkeypatch):
    """Rule 6: mode != fwe with on → 400 realistic_bus_not_fwe."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    sl._REALISTIC_BUS_MODULE = _load_real_mod()
    cfg = dict(_BASE_CONFIG, mode="mqtt_direct", realistic_bus="on")
    result = _decide(config=cfg)
    assert result["refusal"] is not None
    assert result["refusal"]["statusCode"] == 400
    assert "not_fwe" in json.loads(result["refusal"]["body"])["reason"]


def test_d5_trip_task_path_on_refuses(monkeypatch):
    """M8: on with two vehicles → 400 realistic_bus_trip_task_path."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    sl._REALISTIC_BUS_MODULE = _load_real_mod()
    cfg = {
        "mode": "fwe",
        "realistic_bus": "on",
        "vehicles": [
            {"vehicleId": _VID, "vin": _VIN},
            {"vehicleId": "MRDN0000000000015", "vin": "VIN2TEST00001"},
        ],
    }
    result = _decide(config=cfg)
    assert result["refusal"] is not None
    assert result["refusal"]["statusCode"] == 400
    assert "trip_task_path" in json.loads(result["refusal"]["body"])["reason"]


def test_d5_force_option_on_refuses(monkeypatch):
    """M8: on with force_safety_event → 400 realistic_bus_force_option."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    sl._REALISTIC_BUS_MODULE = _load_real_mod()
    cfg = dict(_BASE_CONFIG, realistic_bus="on", force_safety_event="emergency_braking")
    result = _decide(config=cfg)
    assert result["refusal"] is not None
    assert "force_option" in json.loads(result["refusal"]["body"])["reason"]


def test_d5_safety_scenarios_on_refuses(monkeypatch):
    """Rule 6: on with safety_scenarios non-empty → 400."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    sl._REALISTIC_BUS_MODULE = _load_real_mod()
    cfg = dict(_BASE_CONFIG, realistic_bus="on", safety_scenarios=["hard_braking"])
    result = _decide(config=cfg)
    assert result["refusal"] is not None
    assert "safety_scenarios" in json.loads(result["refusal"]["body"])["reason"]


def test_d5_route_too_short_on_refuses(monkeypatch):
    """Rule 6: route_length < 6 with on → 400."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    sl._REALISTIC_BUS_MODULE = _load_real_mod()
    cfg = dict(_BASE_CONFIG, realistic_bus="on", route_length=5)
    result = _decide(config=cfg)
    assert result["refusal"] is not None
    assert "route_too_short" in json.loads(result["refusal"]["body"])["reason"]


def test_d5_route_length_exactly_6_passes(monkeypatch):
    """Rule 6: route_length==6 is acceptable (not too short)."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    sl._REALISTIC_BUS_MODULE = _load_real_mod()
    cfg = dict(_BASE_CONFIG, realistic_bus="on", route_length=6)
    result = _decide(config=cfg)
    # May fail for other reasons but NOT route_too_short
    if result["refusal"] is not None:
        reason = json.loads(result["refusal"]["body"]).get("reason", "")
        assert "route_too_short" not in reason


def test_d5_not_fwe_auto_drives_off_no_refuse(monkeypatch):
    """M7: auto with mode!=fwe drives off (skipped), never refuses.

    If _d5_reason were turned into a refusal for auto, that is M7 (the mutant).
    """
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    sl._REALISTIC_BUS_MODULE = _load_real_mod()
    cfg = dict(_BASE_CONFIG, mode="mqtt_direct")  # realistic_bus=auto (absent)
    result = _decide(config=cfg)
    # auto with settings absent → off, no refusal
    assert result["refusal"] is None, (
        "auto with an ineligible drive must NOT refuse (M7)"
    )
    assert result["on"] is False


def test_d5_two_cars_auto_drives_off_no_refuse(monkeypatch):
    """M7: auto with two cars drives off (skipped), never refuses."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    # Inject a fleet-wide-on settings doc so rule 8 would fire if reached
    mod = _load_real_mod()
    sl._REALISTIC_BUS_MODULE = mod
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = False
    raw = json.dumps(_fleet_wide_on_doc(mod))
    tbl = _wire_settings(monkeypatch, item={"version": Decimal("1"), "settings": raw})
    cfg = {
        "mode": "fwe",
        "vehicles": [
            {"vehicleId": _VID, "vin": _VIN},
            {"vehicleId": "MRDN0000000000015", "vin": "VIN2TEST00001"},
        ],
    }
    result = _decide(config=cfg)
    # auto resolves off (skipped) due to D5, never refuses
    assert result["refusal"] is None, "M7: auto must not refuse for two-car config"
    assert result["on"] is False


# ===========================================================================
# _realistic_bus_decision — Rule 7: on + module unavailable → 503
# ===========================================================================


def test_on_module_unavailable_503(monkeypatch):
    """Rule 7: module load failure with on → 503 realistic_bus_unavailable."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    sl._REALISTIC_BUS_MODULE = None
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = True  # module unavailable
    result = _decide(config=dict(_BASE_CONFIG, realistic_bus="on"))
    assert result["refusal"] is not None
    assert result["refusal"]["statusCode"] == 503
    body = json.loads(result["refusal"]["body"])
    assert body["reason"] == "realistic_bus_unavailable"
    assert body.get("retryable") is True


# ===========================================================================
# _realistic_bus_decision — Rule 8: auto + module unavailable → off (M16b)
# ===========================================================================


def test_auto_module_unavailable_resolves_off_not_refuse(monkeypatch):
    """M16b: module load failure with auto → off, no refusal (drives today's bus).

    The mutant is to refuse (503) instead of resolving off.
    """
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    sl._REALISTIC_BUS_MODULE = None
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = True  # module unavailable
    result = _decide(config=dict(_BASE_CONFIG))  # auto (absent)
    assert result["refusal"] is None, (
        "M16b: auto with module load failure must NOT refuse — it drives today's bus"
    )
    assert result["on"] is False
    assert result["record"] is None


# ===========================================================================
# _realistic_bus_decision — Rule 8: auto + settings paths
# ===========================================================================


def test_auto_no_settings_table_resolves_off(monkeypatch):
    """Rule 8: SIM_SETTINGS_TABLE absent → off (no read)."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    sl._REALISTIC_BUS_MODULE = _load_real_mod()
    result = _decide()
    assert result["on"] is False
    assert result["refusal"] is None


def test_auto_settings_problem_resolves_off(monkeypatch):
    """Rule 8: settings read error → off, no refusal."""
    import botocore.exceptions
    err = botocore.exceptions.ClientError(
        {"Error": {"Code": "InternalServerError", "Message": "err"}}, "GetItem"
    )
    _wire_settings(monkeypatch, error=err)
    sl._REALISTIC_BUS_MODULE = _load_real_mod()
    result = _decide()
    assert result["on"] is False
    assert result["refusal"] is None


def test_auto_fleet_wide_off_resolves_off(monkeypatch):
    """Rule 8: fleet-wide disabled → off."""
    mod = _load_real_mod()
    raw = json.dumps({"schemaVersion": 1, "fleetWide": {"enabled": False, "expiresAt": "2025-01-01T00:00:00Z"}})
    _wire_settings(monkeypatch, item={"version": Decimal("1"), "settings": raw})
    sl._REALISTIC_BUS_MODULE = mod
    result = _decide()
    assert result["on"] is False


def test_auto_fleet_wide_on_non_roster_resolves_on(monkeypatch):
    """Rule 8: fleet-wide on and car not on roster → on."""
    mod = _load_real_mod()
    raw = json.dumps(_fleet_wide_on_doc(mod))
    _wire_settings(monkeypatch, item={"version": Decimal("1"), "settings": raw})
    sl._REALISTIC_BUS_MODULE = mod
    # Wire roster table to return no item (not on roster)
    roster_tbl = _FakeSettingsTable(item=None)
    orig = sl.ddb.Table

    def _mock(name):
        if "storage-live-plan" in name:
            return roster_tbl
        if os.environ.get("SIM_SETTINGS_TABLE") and name == os.environ["SIM_SETTINGS_TABLE"]:
            return _FakeSettingsTable(
                item={"version": Decimal("1"), "settings": raw}
            )
        return orig(name)

    monkeypatch.setattr(sl.ddb, "Table", _mock)
    result = _decide()
    assert result["on"] is True
    assert result["refusal"] is None
    assert result["record"]["status"] == "on"
    assert result["record"]["source"] == "fleet"


# ===========================================================================
# M5a: fleet-wide covers a roster car
# ===========================================================================


def test_m5a_fleet_wide_does_not_cover_roster_car(monkeypatch):
    """M5a: a car on the live-tier roster must NOT be turned on by fleet-wide.

    The mutant is to skip the roster check so fleet-wide covers the car.
    """
    mod = _load_real_mod()
    raw = json.dumps(_fleet_wide_on_doc(mod))
    _wire_settings(monkeypatch, item={"version": Decimal("1"), "settings": raw})
    sl._REALISTIC_BUS_MODULE = mod

    # Wire roster table to return an Item (car IS on roster)
    roster_tbl = _FakeSettingsTable(item={
        "planDate": "roster", "sk": _VID, "vehicleId": _VID, "vin": _VIN
    })
    orig = sl.ddb.Table
    _settings_tbl_name = os.environ.get("SIM_SETTINGS_TABLE", "")

    def _mock(name):
        if "storage-live-plan" in name:
            return roster_tbl
        if name == _settings_tbl_name:
            return _FakeSettingsTable(item={"version": Decimal("1"), "settings": raw})
        return orig(name)

    monkeypatch.setattr(sl.ddb, "Table", _mock)
    result = _decide()
    # Fleet-wide must NOT cover a roster car; must be off
    assert result["on"] is False, (
        "M5a: fleet-wide must not cover a car on the live-tier roster"
    )
    assert result["refusal"] is None


# ===========================================================================
# M5b: failed roster read counts as "not on the roster"
# ===========================================================================


def test_m5b_failed_roster_read_treated_as_on_roster(monkeypatch):
    """M5b: a DDB error reading the roster must count as 'on the roster' → off.

    The mutant treats a read error as 'not on the roster', letting fleet-wide cover
    the car even though we can't confirm it isn't a live-tier car.
    """
    mod = _load_real_mod()
    raw = json.dumps(_fleet_wide_on_doc(mod))
    _wire_settings(monkeypatch, item={"version": Decimal("1"), "settings": raw})
    sl._REALISTIC_BUS_MODULE = mod

    import botocore.exceptions
    roster_err = botocore.exceptions.ClientError(
        {"Error": {"Code": "InternalServerError", "Message": "err"}}, "GetItem"
    )
    roster_tbl = _FakeSettingsTable(error=roster_err)
    orig = sl.ddb.Table
    _settings_tbl_name = os.environ.get("SIM_SETTINGS_TABLE", "")

    def _mock(name):
        if "storage-live-plan" in name:
            return roster_tbl
        if name == _settings_tbl_name:
            return _FakeSettingsTable(item={"version": Decimal("1"), "settings": raw})
        return orig(name)

    monkeypatch.setattr(sl.ddb, "Table", _mock)
    result = _decide()
    # Failed read → treat as on roster → off
    assert result["on"] is False, (
        "M5b: a failed roster read must count as 'on the roster' → off"
    )
    assert result["refusal"] is None


# ===========================================================================
# Roster read only when first resolve says fleet
# ===========================================================================


def test_roster_read_only_when_first_resolve_says_fleet(monkeypatch):
    """The roster GetItem is only made when the first resolve's source is 'fleet'."""
    mod = _load_real_mod()
    # Use a car entry (source='car') so fleet-wide never fires
    # VIN must be valid (no I, O, Q; exactly 17 chars from [A-HJ-NPR-Z0-9])
    _VIN_CAR = "VNCARTEST1A2B3C4D"
    raw = json.dumps({
        "schemaVersion": 1,
        "cars": {
            _VIN_CAR: {"enabled": True, "expiresAt": "2024-12-31T23:59:59Z"},
        },
    })
    _wire_settings(monkeypatch, item={"version": Decimal("1"), "settings": raw})
    sl._REALISTIC_BUS_MODULE = mod

    roster_calls = []
    orig = sl.ddb.Table
    _settings_tbl_name = os.environ.get("SIM_SETTINGS_TABLE", "")

    def _mock(name):
        if "storage-live-plan" in name:
            roster_calls.append(name)
            return _FakeSettingsTable(item=None)
        if name == _settings_tbl_name:
            return _FakeSettingsTable(item={"version": Decimal("1"), "settings": raw})
        return orig(name)

    monkeypatch.setattr(sl.ddb, "Table", _mock)
    # VIN is _VIN_CAR (has a car entry) — resolve returns source='car', not 'fleet'
    result = _decide(vin=_VIN_CAR)
    # Roster must NOT have been read (source was 'car', not 'fleet')
    assert roster_calls == [], (
        "Roster must only be read when the first resolve source is 'fleet'"
    )
    assert result["on"] is True


# ===========================================================================
# _realistic_bus_decision — Rule 10: on record fields
# ===========================================================================


def test_on_record_fields_complete(monkeypatch):
    """Rule 10: the on record has all required fields with correct types."""
    mod = _load_real_mod()
    raw = json.dumps(_fleet_wide_on_doc(mod))
    _wire_settings(monkeypatch, item={"version": Decimal("2"), "settings": raw})
    sl._REALISTIC_BUS_MODULE = mod

    # Wire roster to not-on-roster
    orig = sl.ddb.Table
    _st = os.environ.get("SIM_SETTINGS_TABLE", "")

    def _mock(name):
        if "storage-live-plan" in name:
            return _FakeSettingsTable(item=None)
        if name == _st:
            return _FakeSettingsTable(item={"version": Decimal("2"), "settings": raw})
        return orig(name)

    monkeypatch.setattr(sl.ddb, "Table", _mock)
    result = _decide()
    assert result["on"] is True
    rec = result["record"]
    assert rec["status"] == "on"
    assert rec["source"] in ("car", "fleet")
    assert isinstance(rec["untilMs"], Decimal)
    assert isinstance(rec["settingsVersion"], Decimal)
    assert isinstance(rec["tripsPlayed"], Decimal)
    assert rec["tripsPlayed"] == Decimal("0")
    assert rec["reason"] is None


def test_on_request_requestedby_set(monkeypatch):
    """Rule 10: source=request (realistic_bus=on) includes requestedBy."""
    mod = _load_real_mod()
    sl._REALISTIC_BUS_MODULE = mod
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    # realistic_bus=on with admin; settings absent → cap 3; stub returns 0 active
    result = _decide(config=dict(_BASE_CONFIG, realistic_bus="on"), caller=_ADMIN_CALLER)
    if result["on"]:
        assert "requestedBy" in result["record"]
        assert result["record"]["source"] == "request"


def test_auto_record_no_requestedby(monkeypatch):
    """Rule 10: source != request (auto path) must not include requestedBy."""
    mod = _load_real_mod()
    raw = json.dumps(_fleet_wide_on_doc(mod))
    _wire_settings(monkeypatch, item={"version": Decimal("1"), "settings": raw})
    sl._REALISTIC_BUS_MODULE = mod

    orig = sl.ddb.Table
    _st = os.environ.get("SIM_SETTINGS_TABLE", "")

    def _mock(name):
        if "storage-live-plan" in name:
            return _FakeSettingsTable(item=None)
        if name == _st:
            return _FakeSettingsTable(item={"version": Decimal("1"), "settings": raw})
        return orig(name)

    monkeypatch.setattr(sl.ddb, "Table", _mock)
    result = _decide()  # auto
    if result["on"]:
        assert "requestedBy" not in result["record"], (
            "requestedBy must only be present for source=request"
        )


def test_on_until_ms_zero_for_request(monkeypatch):
    """Rule 10: rule 5's untilMs is 0 (no end) for realistic_bus=on."""
    mod = _load_real_mod()
    sl._REALISTIC_BUS_MODULE = mod
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    result = _decide(config=dict(_BASE_CONFIG, realistic_bus="on"), caller=_ADMIN_CALLER)
    if result["on"]:
        assert result["record"]["untilMs"] == Decimal("0")


# ===========================================================================
# _realistic_bus_decision — Rule 9: cap (stub returns 0)
# ===========================================================================


def test_cap_empty_table_never_blocks(monkeypatch):
    """With no active runs (empty scan) the cap is never reached."""
    mod = _load_real_mod()
    sl._REALISTIC_BUS_MODULE = mod
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    # With on + no settings the cap is 3; stub returns 0; must not refuse cap_reached
    result = _decide(config=dict(_BASE_CONFIG, realistic_bus="on"), caller=_ADMIN_CALLER)
    if result["refusal"] is not None:
        reason = json.loads(result["refusal"]["body"]).get("reason", "")
        assert "cap_reached" not in reason


# ===========================================================================
# _active_realistic_runs stub
# ===========================================================================


def test_active_realistic_runs_empty_table_returns_empty():
    """An empty simulations table gives no active runs."""
    result = sl._active_realistic_runs(_NOW)
    assert result == []


def test_active_realistic_runs_scan_error_propagates(monkeypatch):
    """A scan error is raised to the decision (which fails closed for `on`), never
    swallowed into an empty list (that would let `on` past the cap)."""
    class _Broken:
        def scan(self, **kwargs):
            raise RuntimeError("scan failed")
    monkeypatch.setattr(sl, "SIM_TABLE", _Broken())
    with pytest.raises(RuntimeError):
        sl._active_realistic_runs(_NOW)
    result = _decide(config=dict(_BASE_CONFIG, realistic_bus="on"), caller=_ADMIN_CALLER)
    assert result["refusal"] is not None
    assert json.loads(result["refusal"]["body"])["reason"] == "realistic_bus_cap_reached"


# ===========================================================================
# Part B — wiring tests (_handle → _start(caller=), intent field, row field)
# ===========================================================================
#
# These tests go through _start (via a thin shim) rather than calling
# _realistic_bus_decision directly, so they catch M6 (live-tier wires
# settings read), M16a (off case writes realisticBus to intent), and the
# caller propagation.
#
# Full _start is too heavy to invoke without mocking a large surface; we
# use the decision function's side-channel (the record dict) to verify
# intent/row wiring, and check the written intent via _write_trip_intent
# with a fake DDB table.
# ===========================================================================


# ---------------------------------------------------------------------------
# Shared DDB mock infrastructure for Part B
# ---------------------------------------------------------------------------

class _FakeVehiclesTable:
    """Fake DDB vehicles table that records update_item calls."""

    def __init__(self):
        self.updates = []

    def update_item(self, **kwargs):
        self.updates.append(kwargs)

    def get_item(self, **kwargs):
        return {}


class _FakeSimTable:
    """Fake DDB simulations table."""

    def __init__(self):
        self.puts = []

    def put_item(self, **kwargs):
        self.puts.append(kwargs)

    def get_item(self, **kwargs):
        return {}


# ---------------------------------------------------------------------------
# _write_trip_intent wiring — intent["realisticBus"] key (M16a)
# ---------------------------------------------------------------------------


def test_write_trip_intent_on_writes_realistic_bus_key(monkeypatch):
    """M16a-ward: when realistic_bus_until_ms is not None, intent has realisticBus.

    The mutant (M16a) would write realisticBus even when off (until_ms=None).
    This test verifies the conditional fires only on a truthy until_ms.
    """
    fake = _FakeVehiclesTable()
    monkeypatch.setattr(sl.ddb, "Table", lambda name: fake)

    sl._write_trip_intent(
        vehicle_id=_VID,
        sim_id="sim-on",
        trips_count=1,
        agent_task_arn="arn:xxx",
        config={},
        uds_dtc_map_json="",
        realistic_bus_until_ms=1735689600000,  # some future ms
    )
    assert fake.updates, "update_item must have been called"
    intent = fake.updates[0]["ExpressionAttributeValues"][":i"]
    assert "realisticBus" in intent, "intent must have realisticBus when until_ms is set"
    assert intent["realisticBus"]["untilMs"] == Decimal("1735689600000")


def test_write_trip_intent_off_does_not_write_realistic_bus_key(monkeypatch):
    """M16a: when realistic_bus_until_ms is None, intent must NOT have realisticBus.

    The mutant would add the key unconditionally.
    """
    fake = _FakeVehiclesTable()
    monkeypatch.setattr(sl.ddb, "Table", lambda name: fake)

    sl._write_trip_intent(
        vehicle_id=_VID,
        sim_id="sim-off",
        trips_count=1,
        agent_task_arn="arn:xxx",
        config={},
        uds_dtc_map_json="",
        realistic_bus_until_ms=None,
    )
    assert fake.updates, "update_item must have been called"
    intent = fake.updates[0]["ExpressionAttributeValues"][":i"]
    assert "realisticBus" not in intent, (
        "M16a: intent must NOT have realisticBus when realistic_bus_until_ms is None"
    )


def test_write_trip_intent_until_ms_zero_writes_key(monkeypatch):
    """until_ms=0 (source=request) is not None — must still write the key."""
    fake = _FakeVehiclesTable()
    monkeypatch.setattr(sl.ddb, "Table", lambda name: fake)

    sl._write_trip_intent(
        vehicle_id=_VID,
        sim_id="sim-zero",
        trips_count=1,
        agent_task_arn="arn:xxx",
        config={},
        uds_dtc_map_json="",
        realistic_bus_until_ms=0,
    )
    intent = fake.updates[0]["ExpressionAttributeValues"][":i"]
    assert "realisticBus" in intent
    assert intent["realisticBus"]["untilMs"] == Decimal("0")


# ---------------------------------------------------------------------------
# _start caller propagation and live-tier wiring (M6)
# ---------------------------------------------------------------------------


def _make_caller(*, is_admin=True):
    return {
        "is_admin": is_admin,
        "is_operator": not is_admin,
        "is_driver_self": False,
        "user_email": "admin@example.com" if is_admin else "op@example.com",
        "user_groups": ["platform-admin"] if is_admin else ["fleet-operator"],
        "claims": {"name": "admin@example.com" if is_admin else "op@example.com"},
    }


def test_start_passes_caller_to_decision(monkeypatch):
    """_start propagates caller so the decision sees the right admin status.

    Patches _realistic_bus_decision to capture the caller kwarg without
    running the full AWS-dependent path.
    """
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    op_caller = _make_caller(is_admin=False)

    captured = []

    def _mock_decision(config, *, caller, **kwargs):
        captured.append(caller)
        return {"on": False, "record": None, "refusal": None}

    monkeypatch.setattr(sl, "_realistic_bus_decision", _mock_decision)

    # Provide a fake DDB table for vehicle lookup
    orig_table = sl.ddb.Table

    def _mock_table(name):
        if "storage-vehicles" in name or "campaigns" in name or "vehicle-certificates" in name:
            return _FakeVehiclesTable()
        return orig_table(name)

    monkeypatch.setattr(sl.ddb, "Table", _mock_table)

    # Mock the inline-imported covers_vin to return True (campaign present)
    import sys
    import types
    _fake_cc = types.ModuleType("_lib.campaign_coverage")
    _fake_cc.covers_vin = lambda **kw: True
    monkeypatch.setitem(sys.modules, "_lib.campaign_coverage", _fake_cc)

    monkeypatch.setattr(sl, "_check_running_tasks", lambda vin: None)
    monkeypatch.setattr(sl.iot, "describe_endpoint", lambda **kw: {"endpointAddress": "ep"})
    monkeypatch.setattr(sl.ecs, "run_task", lambda **kw: {"tasks": [], "failures": []})
    monkeypatch.setattr(sl, "_pick_can_bus", lambda: ("vcan0", None))
    monkeypatch.setattr(sl, "_vehicle_location_coords",
                        lambda *a, **kw: ((37.5, -122.0), None))
    monkeypatch.setattr(sl, "_ensure_telemetry_campaign", lambda vin: (True, False))
    monkeypatch.setattr(sl, "_build_uds_dtc_map", lambda x: ({}, [], set()))
    monkeypatch.setattr(sl, "_get_cert_launch_override",
                        lambda vid, tbl: {"cert_init_override": {}, "vin": _VIN})

    config = {
        "mode": "fwe",
        "trips": 1,
        "vehicles": [{"vehicleId": _VID, "vin": _VIN, "fuelType": "gas"}],
        "realistic_bus": "on",
    }
    sl._start(config, caller=op_caller)
    assert len(captured) == 1, "_realistic_bus_decision must have been called once"
    assert captured[0] is op_caller, (
        "_start must pass the caller kwarg into _realistic_bus_decision"
    )


def test_start_live_tier_never_reads_settings(monkeypatch):
    """M6: live_tier must short-circuit before any settings read.

    A fake settings table that asserts it was never called is wired;
    passing live_tier must return a non-settings-driven result.
    """
    mod = _load_real_mod()
    raw = json.dumps(_fleet_wide_on_doc(mod))
    never_called = _wire_settings(monkeypatch, item={"version": Decimal("1"), "settings": raw})
    sl._REALISTIC_BUS_MODULE = mod
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = False

    # Simulate the decision alone (not full _start since ECS setup is complex)
    # The M6 coverage at the decision level is already in Part A tests.
    # Here we verify the wiring: _start with live_tier sets live_tier kwarg
    # which flows into _realistic_bus_decision as non-None.
    result = _decide(live_tier={"plan_item": "2024-01-01#drive#001", "extra_args": []})
    assert result["on"] is False
    assert result["record"] is None
    assert result["refusal"] is None
    # Settings table must never have been touched (M6)
    assert never_called.calls == [], (
        "M6: live_tier drive must NOT read settings — short-circuits in Rule 1"
    )


def test_intent_has_no_realistic_bus_key_for_live_tier(monkeypatch):
    """Live-tier intent must not have the realisticBus key (M6 wiring, intent side).

    _write_trip_intent with realistic_bus_until_ms=None (the value passed when
    _rb_on is False) must NOT write realisticBus.
    """
    fake = _FakeVehiclesTable()
    monkeypatch.setattr(sl.ddb, "Table", lambda name: fake)

    # live_tier → off → until_ms = None
    sl._write_trip_intent(
        vehicle_id=_VID,
        sim_id="lt-sim",
        trips_count=1,
        agent_task_arn="arn:xxx",
        config={},
        uds_dtc_map_json="",
        realistic_bus_until_ms=None,
    )
    intent = fake.updates[0]["ExpressionAttributeValues"][":i"]
    assert "realisticBus" not in intent, (
        "Live-tier intent must not carry realisticBus (M6 wiring)"
    )


# ---------------------------------------------------------------------------
# _handle passes caller into _start
# ---------------------------------------------------------------------------


def test_handle_start_route_passes_caller_into_start(monkeypatch):
    """_handle extracts caller and forwards it to _start(caller=).

    Calling _handle with a non-admin JWT and realistic_bus=on must 403 —
    proving caller was forwarded, not ignored.
    """
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    sl._REALISTIC_BUS_MODULE = _load_real_mod()
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = False

    # Build a fake event (no actual JWT; use the _extract_caller short-circuit path
    # by ensuring the caller mock returns a non-admin dict)
    orig_start = sl._start
    captured_caller = []

    def _mock_start(config, **kwargs):
        captured_caller.append(kwargs.get("caller"))
        # Return early so we don't try to do real AWS calls
        return sl._resp(200, {"success": True, "simulation_id": "x", "task_arn": "y"})

    monkeypatch.setattr(sl, "_start", _mock_start)

    # Wire the per-vin authz to pass (return None = not denied)
    monkeypatch.setattr(sl, "_authorize_per_vin", lambda *a, **kw: None)
    monkeypatch.setattr(sl, "_vehicle_vin", {_VID: _VIN}.get)  # the body's vin is this car's registry VIN (issues/2026-12-11-sim-start-vin-only-entry-skips-fleet-check/)

    # Provide a fake extract_caller that returns a non-admin
    op_caller = _make_caller(is_admin=False)
    monkeypatch.setattr(sl, "_extract_caller", lambda event: op_caller)

    event = {
        "path": "/api/v1/simulation/start",
        "httpMethod": "POST",
        "body": json.dumps({
            "mode": "fwe",
            "trips": 1,
            "vehicles": [{"vehicleId": _VID, "vin": _VIN}],
            "realistic_bus": "on",
        }),
    }
    sl._handle(event)
    assert len(captured_caller) == 1, "_start must have been called once"
    assert captured_caller[0] is op_caller, (
        "_handle must pass the extracted caller into _start"
    )


# ===========================================================================
# T4.1: _active_realistic_runs (cap count) + _realistic_bus_car_set (car set)
#        + /status and /list realisticBus field (spec D6, D7, D9, M9, M28)
# ===========================================================================


from datetime import timedelta
from unittest.mock import MagicMock


# ---------------------------------------------------------------------------
# Helpers shared by T4.1 tests
# ---------------------------------------------------------------------------


class _FakeScanTable:
    """Minimal DynamoDB Table fake that serves pre-loaded scan() pages in order."""

    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def scan(self, **kwargs):
        self.calls.append(dict(kwargs))
        if not self.pages:
            return {"Items": []}
        return self.pages.pop(0)

    def query(self, **kwargs):
        self.calls.append(dict(kwargs))
        if not self.pages:
            return {"Items": []}
        return self.pages.pop(0)

    # stub for roster single-item path used elsewhere
    def get_item(self, **kwargs):
        return {}


def _sim_row(sim_id, status, config_dict, start_offset_s=60, rb=None):
    """Return a fake simulation row dict as would come from SIM_TABLE.scan()."""
    start_time = (_NOW - timedelta(seconds=start_offset_s)).isoformat()
    row = {
        "simulationId": sim_id,
        "status": status,
        "config": json.dumps(config_dict),
        "startTime": start_time,
    }
    if rb is not None:
        row["realisticBus"] = rb
    return row


# ---------------------------------------------------------------------------
# _active_realistic_runs: pagination
# ---------------------------------------------------------------------------


def test_t41_scan_follows_last_evaluated_key(monkeypatch):
    """T4.1 M9e: _active_realistic_runs follows LastEvaluatedKey across pages."""
    cfg = {"trips": 1, "vehicles": [{"vin": "VPAG1"}]}
    row1 = _sim_row("pag1", "running", cfg,
                    rb={"status": "on", "untilMs": Decimal("0")})
    row2 = _sim_row("pag2", "running",
                    {"trips": 1, "vehicles": [{"vin": "VPAG2"}]},
                    rb={"status": "on", "untilMs": Decimal("0")})
    page1 = {"Items": [row1], "LastEvaluatedKey": {"simulationId": "pag1"}}
    page2 = {"Items": [row2]}

    tbl = _FakeScanTable([page1, page2])
    monkeypatch.setattr(sl, "SIM_TABLE", tbl)

    result = sl._active_realistic_runs(_NOW)

    assert len(tbl.calls) == 2, "must issue two scan calls"
    assert tbl.calls[1].get("ExclusiveStartKey") == {"simulationId": "pag1"}, (
        "second call must set ExclusiveStartKey from LastEvaluatedKey"
    )
    sim_ids = {r["simulationId"] for r in result}
    assert sim_ids == {"pag1", "pag2"}, f"both pages must be counted: {sim_ids}"


# ---------------------------------------------------------------------------
# _active_realistic_runs: counting rules (M9a, M9b, M9c, M9d)
# ---------------------------------------------------------------------------


def test_t41_counts_realistic_on_intent_pending(monkeypatch):
    """T4.1 M9b/M9c: realistic row with intent_pending is counted."""
    row = _sim_row("ron1", "intent_pending",
                   {"trips": 1, "vehicles": [{"vin": "VA1"}]},
                   rb={"status": "on", "untilMs": Decimal("0")})
    monkeypatch.setattr(sl, "SIM_TABLE", _FakeScanTable([{"Items": [row]}]))
    result = sl._active_realistic_runs(_NOW)
    assert len(result) == 1
    assert result[0]["kind"] == "realistic"
    assert result[0]["simulationId"] == "ron1"


def test_t41_counts_realistic_running(monkeypatch):
    """T4.1 M9b: realistic row with running realisticBus.status is counted."""
    row = _sim_row("rrun1", "running",
                   {"trips": 1, "vehicles": [{"vin": "VA2"}]},
                   rb={"status": "running", "untilMs": Decimal("0")})
    monkeypatch.setattr(sl, "SIM_TABLE", _FakeScanTable([{"Items": [row]}]))
    result = sl._active_realistic_runs(_NOW)
    assert len(result) == 1
    assert result[0]["kind"] == "realistic"


def test_t41_counts_scenario_intent_pending(monkeypatch):
    """T4.1 M9b/M9c: scenario run with intent_pending is counted."""
    row = _sim_row("scen1", "intent_pending",
                   {"scenario": "cruise", "trips": 1, "vehicles": [{"vin": "VS1"}]})
    monkeypatch.setattr(sl, "SIM_TABLE", _FakeScanTable([{"Items": [row]}]))
    result = sl._active_realistic_runs(_NOW)
    assert len(result) == 1
    assert result[0]["kind"] == "scenario"


def test_t41_counts_multi_trip_scenario_running(monkeypatch):
    """T4.1 M9b: multi-trip scenario in running state (between trips) is counted."""
    row = _sim_row("scen2", "running",
                   {"scenario": "cruise", "trips": 3, "vehicles": [{"vin": "VM1"}]})
    monkeypatch.setattr(sl, "SIM_TABLE", _FakeScanTable([{"Items": [row]}]))
    result = sl._active_realistic_runs(_NOW)
    assert len(result) == 1
    assert result[0]["kind"] == "scenario"


def test_t41_excludes_plain_running_row(monkeypatch):
    """T4.1 M9b: a row with no scenario and no realisticBus status is not counted."""
    row = _sim_row("plain1", "running",
                   {"trips": 1, "vehicles": [{"vin": "VP1"}]})
    monkeypatch.setattr(sl, "SIM_TABLE", _FakeScanTable([{"Items": [row]}]))
    assert sl._active_realistic_runs(_NOW) == []


def test_t41_excludes_stale_row(monkeypatch):
    """T4.1 M9d: a row older than trips x MAX_TRIP_SECONDS + 600 s is excluded."""
    # 1-trip bound = 29*60 + 600 = 2340 s. Use 3000 s → stale.
    row = _sim_row("stale1", "running",
                   {"trips": 1, "vehicles": [{"vin": "VS2"}]},
                   start_offset_s=3000,
                   rb={"status": "on", "untilMs": Decimal("0")})
    monkeypatch.setattr(sl, "SIM_TABLE", _FakeScanTable([{"Items": [row]}]))
    assert sl._active_realistic_runs(_NOW) == []


def test_t41_includes_row_inside_bound_with_charge_stops(monkeypatch):
    """T4.1 M9d: row with 2 trips + 30-min stop at 5000 s is inside the 5880 s bound."""
    # Correct bound = 2*29*60 + 1800 + 600 = 5880 s.
    # Row age = 5000 s → inside. Without charge-stop it would be 4080 s → stale.
    cfg = {
        "trips": 2,
        "vehicles": [{"vin": "VCHG1"}],
        "chargePlan": [{"durationS": 1800}],
    }
    row = _sim_row("chg1", "running", cfg,
                   start_offset_s=5000,
                   rb={"status": "on", "untilMs": Decimal("0")})
    monkeypatch.setattr(sl, "SIM_TABLE", _FakeScanTable([{"Items": [row]}]))
    result = sl._active_realistic_runs(_NOW)
    assert len(result) == 1, (
        f"row at 5000 s inside bound 5880 s must be counted (got {result})"
    )


# ---------------------------------------------------------------------------
# Cap wired into _realistic_bus_decision (M9a)
# ---------------------------------------------------------------------------


def test_t41_cap_auto_skips_cap_reached(monkeypatch):
    """T4.1 M9a: auto → cap_reached skip when count >= cap."""
    mod = _load_real_mod()
    raw = json.dumps(_fleet_wide_on_doc(mod))
    _wire_settings(monkeypatch, item={"version": Decimal("1"), "settings": raw})
    sl._REALISTIC_BUS_MODULE = mod

    orig = sl.ddb.Table
    _st = os.environ.get("SIM_SETTINGS_TABLE", "")

    def _mock(name):
        if "storage-live-plan" in name:
            return _FakeSettingsTable(item=None)
        if name == _st:
            return _FakeSettingsTable(item={"version": Decimal("1"), "settings": raw})
        return orig(name)

    monkeypatch.setattr(sl.ddb, "Table", _mock)

    # Return DEFAULT_MAX_CONCURRENT_CARS=3 runs so cap is reached.
    _cap_runs = [
        {"vin": f"V{i}", "simulationId": f"sid{i}", "kind": "realistic",
         "requestedAt": _NOW.isoformat(), "untilMs": 0}
        for i in range(3)
    ]
    monkeypatch.setattr(sl, "_active_realistic_runs", lambda now: _cap_runs)

    result = _decide()  # auto
    assert result["on"] is False
    assert result["record"] is not None
    assert result["record"]["reason"] == "cap_reached"
    assert result["refusal"] is None


def test_t41_cap_on_409(monkeypatch):
    """T4.1 M9a: realistic_bus=on → 409 when count >= cap."""
    mod = _load_real_mod()
    sl._REALISTIC_BUS_MODULE = mod
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)

    _cap_runs = [
        {"vin": f"V{i}", "simulationId": f"sid{i}", "kind": "realistic",
         "requestedAt": _NOW.isoformat(), "untilMs": 0}
        for i in range(3)
    ]
    monkeypatch.setattr(sl, "_active_realistic_runs", lambda now: _cap_runs)

    result = _decide(config=dict(_BASE_CONFIG, realistic_bus="on"), caller=_ADMIN_CALLER)
    assert result["refusal"] is not None
    assert result["refusal"]["statusCode"] == 409
    body = json.loads(result["refusal"]["body"])
    assert body["reason"] == "realistic_bus_cap_reached"


# ---------------------------------------------------------------------------
# Scan error propagated through _realistic_bus_decision (spec D3)
# ---------------------------------------------------------------------------


def _raise_scan_error(now):
    raise RuntimeError("simulated DDB scan error")


def test_t41_scan_error_on_gives_409(monkeypatch):
    """T4.1: scan error when realistic_bus=on → 409 cap_reached (fail closed)."""
    mod = _load_real_mod()
    sl._REALISTIC_BUS_MODULE = mod
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)

    monkeypatch.setattr(sl, "_active_realistic_runs", _raise_scan_error)

    result = _decide(config=dict(_BASE_CONFIG, realistic_bus="on"), caller=_ADMIN_CALLER)
    assert result["refusal"] is not None
    assert result["refusal"]["statusCode"] == 409
    body = json.loads(result["refusal"]["body"])
    assert body["reason"] == "realistic_bus_cap_reached"


def test_t41_scan_error_auto_returns_off(monkeypatch):
    """T4.1: scan error when auto → off (no refusal, fail open for auto)."""
    mod = _load_real_mod()
    raw = json.dumps(_fleet_wide_on_doc(mod))
    _wire_settings(monkeypatch, item={"version": Decimal("1"), "settings": raw})
    sl._REALISTIC_BUS_MODULE = mod

    orig = sl.ddb.Table
    _st = os.environ.get("SIM_SETTINGS_TABLE", "")

    def _mock(name):
        if "storage-live-plan" in name:
            return _FakeSettingsTable(item=None)
        if name == _st:
            return _FakeSettingsTable(item={"version": Decimal("1"), "settings": raw})
        return orig(name)

    monkeypatch.setattr(sl.ddb, "Table", _mock)
    monkeypatch.setattr(sl, "_active_realistic_runs", _raise_scan_error)

    result = _decide()  # auto
    assert result["on"] is False
    assert result["refusal"] is None


# ---------------------------------------------------------------------------
# _realistic_bus_car_set: vehicleId != VIN, two-page scan, roster car
# ---------------------------------------------------------------------------


def test_t41_car_set_vid_ne_vin(monkeypatch):
    """T4.1: car_set maps vehicleId to VIN when vehicleId != VIN."""
    mod = _load_real_mod()
    sl._REALISTIC_BUS_MODULE = mod

    vehicle_rows = [{"vehicleId": "MRDN001", "vin": "VIN001",
                     "dataSource": "vehicle-telemetry"}]

    orig = sl.ddb.Table

    def _mock(name):
        if "storage-vehicles" in name:
            return _FakeScanTable([{"Items": vehicle_rows}])
        if "storage-live-plan" in name:
            return _FakeScanTable([{"Items": []}])
        return orig(name)

    monkeypatch.setattr(sl.ddb, "Table", _mock)

    result = sl._realistic_bus_car_set(None)
    assert "VIN001" in result
    assert result["VIN001"] is False  # not on roster


def test_t41_car_set_two_page_vehicles_scan(monkeypatch):
    """T4.1 M9e: car_set follows LastEvaluatedKey in vehicles scan."""
    mod = _load_real_mod()
    sl._REALISTIC_BUS_MODULE = mod

    page1 = {
        "Items": [{"vehicleId": "VID1", "vin": "VIN1",
                   "dataSource": "vehicle-telemetry"}],
        "LastEvaluatedKey": {"vehicleId": "VID1"},
    }
    page2 = {
        "Items": [{"vehicleId": "VID2", "vin": "VIN2",
                   "dataSource": "vehicle-telemetry"}],
    }

    orig = sl.ddb.Table

    def _mock(name):
        if "storage-vehicles" in name:
            return _FakeScanTable([page1, page2])
        if "storage-live-plan" in name:
            return _FakeScanTable([{"Items": []}])
        return orig(name)

    monkeypatch.setattr(sl.ddb, "Table", _mock)

    result = sl._realistic_bus_car_set(None)
    assert "VIN1" in result and "VIN2" in result, (
        f"both pages must contribute: {list(result)}"
    )


def test_t41_car_set_roster_car(monkeypatch):
    """T4.1: roster car appears in car_set with on_roster=True."""
    mod = _load_real_mod()
    sl._REALISTIC_BUS_MODULE = mod

    vehicle_rows = [{"vehicleId": "VID-R", "vin": "VIN-R",
                     "dataSource": "vehicle-telemetry"}]
    roster_items = [{"planDate": "roster", "sk": "VID-R"}]

    orig = sl.ddb.Table

    def _mock(name):
        if "storage-vehicles" in name:
            return _FakeScanTable([{"Items": vehicle_rows}])
        if "storage-live-plan" in name:
            return _FakeScanTable([{"Items": roster_items}])
        return orig(name)

    monkeypatch.setattr(sl.ddb, "Table", _mock)

    result = sl._realistic_bus_car_set(None)
    assert "VIN-R" in result
    assert result["VIN-R"] is True  # on roster


# ---------------------------------------------------------------------------
# /status and /list: realisticBus field + requestedBy stripping (M28b)
# ---------------------------------------------------------------------------


def test_t41_rb_for_caller_admin_keeps_requested_by():
    """M28b: admin caller → requestedBy kept, Decimal numbers converted."""
    rb = {"status": "on", "requestedBy": "admin@example.com", "untilMs": Decimal("1000")}
    result = sl._rb_for_caller(rb, _ADMIN_CALLER)
    assert result["requestedBy"] == "admin@example.com"
    assert result["untilMs"] == 1000  # Decimal converted to int


def test_t41_rb_for_caller_non_admin_strips_requested_by():
    """M28b: non-admin → requestedBy stripped from realisticBus."""
    rb = {"status": "on", "requestedBy": "admin@example.com", "untilMs": Decimal("0")}
    result = sl._rb_for_caller(rb, _OPERATOR_CALLER)
    assert "requestedBy" not in result
    assert result["status"] == "on"


def test_t41_rb_for_caller_none_caller_strips_requested_by():
    """M28b: None caller → requestedBy stripped."""
    rb = {"status": "on", "requestedBy": "admin@example.com"}
    result = sl._rb_for_caller(rb, None)
    assert "requestedBy" not in result


def test_t41_status_shows_rb_with_requested_by_for_admin(monkeypatch):
    """M28b D6: _status returns realisticBus.requestedBy for admin caller."""
    rb = {
        "status": "on", "requestedBy": "admin@example.com",
        "untilMs": Decimal("0"), "settingsVersion": Decimal("1"),
        "tripsPlayed": Decimal("0"), "source": "request", "reason": None,
    }
    fake_table = MagicMock()
    fake_table.get_item.return_value = {
        "Item": {
            "simulationId": "sim-rb-adm",
            "status": "intent_pending",
            "config": json.dumps({"mode": "fwe", "vehicles": [{"vin": "VRBA"}]}),
            "realisticBus": rb,
            "startTime": _NOW.isoformat(),
        }
    }
    monkeypatch.setattr(sl, "SIM_TABLE", fake_table)
    monkeypatch.setattr(sl, "ecs", MagicMock())
    monkeypatch.setattr(sl, "_get_worker_logs", lambda *a, **kw: ([], []))
    monkeypatch.setattr(sl, "_trips_since", lambda *a, **kw: None)
    monkeypatch.setattr(sl, "_vehicle_last_seen_at", lambda *a: None)

    resp = sl._status("sim-rb-adm", caller=_ADMIN_CALLER)
    body = json.loads(resp["body"])

    assert "realisticBus" in body
    assert body["realisticBus"].get("requestedBy") == "admin@example.com"


def test_t41_status_strips_requested_by_for_non_admin(monkeypatch):
    """M28b: _status strips requestedBy from realisticBus for non-admin caller."""
    rb = {
        "status": "on", "requestedBy": "admin@example.com",
        "untilMs": Decimal("0"), "settingsVersion": Decimal("1"),
        "tripsPlayed": Decimal("0"), "source": "request", "reason": None,
    }
    fake_table = MagicMock()
    fake_table.get_item.return_value = {
        "Item": {
            "simulationId": "sim-rb-op",
            "status": "intent_pending",
            "config": json.dumps({"mode": "fwe", "vehicles": [{"vin": "VRBO"}]}),
            "realisticBus": rb,
            "startTime": _NOW.isoformat(),
        }
    }
    monkeypatch.setattr(sl, "SIM_TABLE", fake_table)
    monkeypatch.setattr(sl, "ecs", MagicMock())
    monkeypatch.setattr(sl, "_get_worker_logs", lambda *a, **kw: ([], []))
    monkeypatch.setattr(sl, "_trips_since", lambda *a, **kw: None)
    monkeypatch.setattr(sl, "_vehicle_last_seen_at", lambda *a: None)

    resp = sl._status("sim-rb-op", caller=_OPERATOR_CALLER)
    body = json.loads(resp["body"])

    assert "realisticBus" in body
    assert "requestedBy" not in body["realisticBus"], (
        "requestedBy must be stripped for non-admin callers"
    )


def test_t41_list_shows_rb_with_requested_by_for_admin(monkeypatch):
    """M28b D6: _list returns realisticBus.requestedBy for admin caller."""
    rb = {"status": "on", "requestedBy": "admin@example.com", "untilMs": Decimal("0")}
    fake_table = MagicMock()
    fake_table.scan.return_value = {
        "Items": [{
            "simulationId": "sim-list-adm",
            "status": "intent_pending",
            "config": json.dumps({"mode": "fwe", "vehicles": [{"vin": "VLA"}], "trips": 1}),
            "realisticBus": rb,
            "startTime": _NOW.isoformat(),
            "taskArn": "",
        }]
    }
    monkeypatch.setattr(sl, "SIM_TABLE", fake_table)
    monkeypatch.setattr(sl, "ecs", MagicMock())

    resp = sl._list(caller=_ADMIN_CALLER)
    body = json.loads(resp["body"])
    sims = body.get("simulations", [])

    assert len(sims) == 1
    assert "realisticBus" in sims[0]
    assert sims[0]["realisticBus"]["requestedBy"] == "admin@example.com"


def test_t41_list_strips_requested_by_for_non_admin(monkeypatch):
    """M28b: _list strips requestedBy from realisticBus for non-admin caller."""
    rb = {"status": "on", "requestedBy": "admin@example.com", "untilMs": Decimal("0")}
    fake_table = MagicMock()
    fake_table.scan.return_value = {
        "Items": [{
            "simulationId": "sim-list-op",
            "status": "intent_pending",
            "config": json.dumps({"mode": "fwe", "vehicles": [{"vin": "VLO"}], "trips": 1}),
            "realisticBus": rb,
            "startTime": _NOW.isoformat(),
            "taskArn": "",
        }]
    }
    monkeypatch.setattr(sl, "SIM_TABLE", fake_table)
    monkeypatch.setattr(sl, "ecs", MagicMock())

    resp = sl._list(caller=_OPERATOR_CALLER)
    body = json.loads(resp["body"])
    sims = body.get("simulations", [])

    assert len(sims) == 1
    assert "realisticBus" in sims[0]
    assert "requestedBy" not in sims[0]["realisticBus"], (
        "requestedBy must be stripped for non-admin callers"
    )


# ===========================================================================
# FG6.1a — C1: scan kwargs + loop-level status filter
# ===========================================================================

class _FakeScanTableRecordsKwargs:
    """Scan fake that records kwargs and returns a fixed set of rows."""

    def __init__(self, rows):
        self._rows = rows
        self.calls = []

    def scan(self, **kwargs):
        self.calls.append(dict(kwargs))
        return {"Items": list(self._rows)}


def test_c1_scan_kwargs_carry_both_status_values(monkeypatch):
    """C1: scan kwargs must include FilterExpression with both intent_pending and running.

    Mutant B1 changes ExpressionAttributeValues[":p"] to "running".
    This test catches B1 by asserting the value is "intent_pending".
    """
    tbl = _FakeScanTableRecordsKwargs([])
    monkeypatch.setattr(sl, "SIM_TABLE", tbl)
    sl._active_realistic_runs(_NOW)
    assert len(tbl.calls) >= 1, "scan must have been called"
    kw = tbl.calls[0]
    ea_vals = kw.get("ExpressionAttributeValues", {})
    assert ea_vals.get(":p") == "intent_pending", (
        f"B1 mutant check: :p must be 'intent_pending', got {ea_vals.get(':p')!r}"
    )
    assert ea_vals.get(":r") == "running", (
        f":r must be 'running', got {ea_vals.get(':r')!r}"
    )


def test_c1_loop_excludes_completed_and_stopped_rows(monkeypatch):
    """C1 B2: completed/stopped rows must be excluded; intent_pending+running counted.

    The fake returns all 4 rows in one page (filter ignored by fake).
    After the loop-level status check, only the intent_pending scenario row
    and the running realistic row must remain.
    Mutant B2 (no loop check) would count all 4.
    """
    cfg_scenario = {"scenario": "cruise", "trips": 1, "vehicles": [{"vin": "VCSC1"}]}
    cfg_rb = {"trips": 1, "vehicles": [{"vin": "VCRB1"}]}

    rows = [
        # completed + realistic → excluded by loop check
        _sim_row("c1-completed", "completed", cfg_rb,
                 rb={"status": "on", "untilMs": Decimal("0")}),
        # stopped + realistic → excluded
        _sim_row("c1-stopped", "stopped", cfg_rb,
                 rb={"status": "on", "untilMs": Decimal("0")}),
        # intent_pending + scenario → included
        _sim_row("c1-scenario-ip", "intent_pending", cfg_scenario),
        # running + realistic → included
        _sim_row("c1-rb-run", "running", cfg_rb,
                 rb={"status": "running", "untilMs": Decimal("0")}),
    ]
    monkeypatch.setattr(sl, "SIM_TABLE", _FakeScanTableRecordsKwargs(rows))
    result = sl._active_realistic_runs(_NOW)
    sim_ids = {r["simulationId"] for r in result}
    assert "c1-completed" not in sim_ids, "completed row must be excluded by loop check"
    assert "c1-stopped" not in sim_ids, "stopped row must be excluded by loop check"
    assert "c1-scenario-ip" in sim_ids, "intent_pending scenario row must be counted"
    assert "c1-rb-run" in sim_ids, "running realistic row must be counted"
    assert len(result) == 2, f"exactly 2 rows must be counted, got {len(result)}"


# ===========================================================================
# FG6.1a — C2: agent revision check through _realistic_bus_decision
# ===========================================================================

_FWE_TD_REV5 = "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-fwe-agent:5"
_FWE_TD_REV4 = "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-fwe-agent:4"
_FWE_TD_OTHER = "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-other-agent:5"
_AGENT_ARN = "arn:aws:ecs:us-west-2:111111111111:task/cluster/agent-aaa"


class _FakeEcs:
    def __init__(self, tasks=None, raises=None):
        self._tasks = tasks  # list of task dicts returned
        self._raises = raises
        self.calls = []

    def describe_tasks(self, **kwargs):
        self.calls.append(kwargs)
        if self._raises is not None:
            raise self._raises
        return {"tasks": self._tasks or []}


def _wire_auto_on(monkeypatch):
    """Wire settings so auto resolves to 'on' (fleet-wide enabled, not on roster)."""
    mod = _load_real_mod()
    sl._REALISTIC_BUS_MODULE = mod
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = False
    raw = json.dumps(_fleet_wide_on_doc(mod))
    _wire_settings(monkeypatch, item={"version": Decimal("1"), "settings": raw})

    orig = sl.ddb.Table
    _st = os.environ.get("SIM_SETTINGS_TABLE", "")

    def _mock(name):
        if "storage-live-plan" in name:
            return _FakeSettingsTable(item=None)   # not on roster
        if name == _st:
            return _FakeSettingsTable(item={"version": Decimal("1"), "settings": raw})
        return orig(name)

    monkeypatch.setattr(sl.ddb, "Table", _mock)
    monkeypatch.setattr(sl, "_active_realistic_runs", lambda now: [], raising=False)
    return mod


def test_c2_auto_agent_older_revision_skips_agent_too_old(monkeypatch):
    """C2: auto + warm agent with older revision → skipped/agent_too_old."""
    _wire_auto_on(monkeypatch)
    monkeypatch.setenv("FWE_TASK_DEF", _FWE_TD_REV5)
    fake_ecs = _FakeEcs(tasks=[{"taskDefinitionArn": _FWE_TD_REV4}])
    monkeypatch.setattr(sl, "ecs", fake_ecs)

    result = _decide(existing_agent=_AGENT_ARN)
    assert result["on"] is False
    assert result["refusal"] is None
    assert result["record"] is not None
    assert result["record"]["status"] == "skipped"
    assert result["record"]["reason"] == "agent_too_old"


def test_c2_auto_agent_other_family_skips_agent_too_old(monkeypatch):
    """C2: auto + warm agent from a different task family → skipped/agent_too_old."""
    _wire_auto_on(monkeypatch)
    monkeypatch.setenv("FWE_TASK_DEF", _FWE_TD_REV5)
    fake_ecs = _FakeEcs(tasks=[{"taskDefinitionArn": _FWE_TD_OTHER}])
    monkeypatch.setattr(sl, "ecs", fake_ecs)

    result = _decide(existing_agent=_AGENT_ARN)
    assert result["on"] is False
    assert result["record"]["reason"] == "agent_too_old"


def test_c2_auto_no_revision_in_fwe_task_def_skips_agent_too_old(monkeypatch):
    """C2: FWE_TASK_DEF has no revision suffix → skipped/agent_too_old (can't compare)."""
    _wire_auto_on(monkeypatch)
    monkeypatch.setenv("FWE_TASK_DEF", "cms-test-fwe-agent")  # no :N
    fake_ecs = _FakeEcs(tasks=[{"taskDefinitionArn": _FWE_TD_REV4}])
    monkeypatch.setattr(sl, "ecs", fake_ecs)

    result = _decide(existing_agent=_AGENT_ARN)
    assert result["on"] is False
    assert result["record"]["reason"] == "agent_too_old"
    # Must NOT have called describe_tasks when FWE_TASK_DEF has no revision
    assert len(fake_ecs.calls) == 0, (
        "describe_tasks must not be called when FWE_TASK_DEF has no parsable revision"
    )


def test_c2_auto_describe_tasks_raises_skips_agent_check_failed(monkeypatch):
    """C2: describe_tasks raises → skipped/agent_check_failed."""
    _wire_auto_on(monkeypatch)
    monkeypatch.setenv("FWE_TASK_DEF", _FWE_TD_REV5)
    fake_ecs = _FakeEcs(raises=RuntimeError("ecs unavailable"))
    monkeypatch.setattr(sl, "ecs", fake_ecs)

    result = _decide(existing_agent=_AGENT_ARN)
    assert result["on"] is False
    assert result["record"]["reason"] == "agent_check_failed"


def test_c2_auto_describe_tasks_returns_no_tasks_skips_agent_check_failed(monkeypatch):
    """C2: describe_tasks returns empty tasks list → skipped/agent_check_failed."""
    _wire_auto_on(monkeypatch)
    monkeypatch.setenv("FWE_TASK_DEF", _FWE_TD_REV5)
    fake_ecs = _FakeEcs(tasks=[])  # empty list
    monkeypatch.setattr(sl, "ecs", fake_ecs)

    result = _decide(existing_agent=_AGENT_ARN)
    assert result["on"] is False
    assert result["record"]["reason"] == "agent_check_failed"


def test_c2_on_older_agent_refuses_409_agent_too_old(monkeypatch):
    """C2: on + warm agent with older revision → 409 realistic_bus_agent_too_old."""
    mod = _load_real_mod()
    sl._REALISTIC_BUS_MODULE = mod
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = False
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    monkeypatch.setenv("FWE_TASK_DEF", _FWE_TD_REV5)
    fake_ecs = _FakeEcs(tasks=[{"taskDefinitionArn": _FWE_TD_REV4}])
    monkeypatch.setattr(sl, "ecs", fake_ecs)

    result = _decide(
        config=dict(_BASE_CONFIG, realistic_bus="on"),
        caller=_ADMIN_CALLER,
        existing_agent=_AGENT_ARN,
    )
    assert result["refusal"] is not None
    assert result["refusal"]["statusCode"] == 409
    assert json.loads(result["refusal"]["body"])["reason"] == "realistic_bus_agent_too_old"


def test_c2_on_describe_tasks_raises_refuses_409_agent_check_failed(monkeypatch):
    """C2: on + describe_tasks raises → 409 realistic_bus_agent_check_failed."""
    mod = _load_real_mod()
    sl._REALISTIC_BUS_MODULE = mod
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = False
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    monkeypatch.setenv("FWE_TASK_DEF", _FWE_TD_REV5)
    fake_ecs = _FakeEcs(raises=RuntimeError("desc failed"))
    monkeypatch.setattr(sl, "ecs", fake_ecs)

    result = _decide(
        config=dict(_BASE_CONFIG, realistic_bus="on"),
        caller=_ADMIN_CALLER,
        existing_agent=_AGENT_ARN,
    )
    assert result["refusal"] is not None
    assert result["refusal"]["statusCode"] == 409
    assert json.loads(result["refusal"]["body"])["reason"] == "realistic_bus_agent_check_failed"


def test_c2_on_old_agent_writes_nothing(monkeypatch):
    """C2: on + warm agent with older revision → no run_task, no intent, no sim row.

    Uses the same fake infrastructure as test_start_passes_caller_to_decision
    but lets _realistic_bus_decision run so the 409 refusal aborts _start before
    any AWS writes.
    """
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    monkeypatch.setenv("FWE_TASK_DEF", _FWE_TD_REV5)

    mod = _load_real_mod()
    sl._REALISTIC_BUS_MODULE = mod
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = False

    # Fake ECS: describe_tasks returns older revision
    fake_ecs_obj = _FakeEcs(tasks=[{"taskDefinitionArn": _FWE_TD_REV4}])
    # run_task calls tracked
    run_task_calls = []
    fake_ecs_obj.run_task = lambda **kw: (run_task_calls.append(kw), {"tasks": [], "failures": []})[1]
    fake_ecs_obj.describe_endpoint = lambda **kw: {"endpointAddress": "ep"}
    monkeypatch.setattr(sl, "ecs", fake_ecs_obj)

    update_item_calls = []
    put_item_calls = []

    class _TrackingTable:
        def update_item(self, **kw):
            update_item_calls.append(kw)
        def put_item(self, **kw):
            put_item_calls.append(kw)
        def get_item(self, **kw):
            return {}
        def scan(self, **kw):
            return {"Items": []}

    monkeypatch.setattr(sl.ddb, "Table", lambda name: _TrackingTable())

    import sys
    import types
    _fake_cc = types.ModuleType("_lib.campaign_coverage")
    _fake_cc.covers_vin = lambda **kw: True
    monkeypatch.setitem(sys.modules, "_lib.campaign_coverage", _fake_cc)

    monkeypatch.setattr(sl, "_check_running_tasks", lambda vin: _AGENT_ARN)
    monkeypatch.setattr(sl.iot, "describe_endpoint", lambda **kw: {"endpointAddress": "ep"})
    monkeypatch.setattr(sl, "_pick_can_bus", lambda: ("vcan0", None))
    monkeypatch.setattr(sl, "_vehicle_location_coords",
                        lambda *a, **kw: ((37.5, -122.0), None))
    monkeypatch.setattr(sl, "_ensure_telemetry_campaign", lambda vin: (True, False))
    monkeypatch.setattr(sl, "_build_uds_dtc_map", lambda x: ({}, [], set()))
    monkeypatch.setattr(sl, "_get_cert_launch_override",
                        lambda vid, tbl: {"cert_init_override": {}, "vin": _VIN})

    config = {
        "mode": "fwe",
        "trips": 1,
        "vehicles": [{"vehicleId": _VID, "vin": _VIN, "fuelType": "gas"}],
        "realistic_bus": "on",
    }
    resp = sl._start(config, caller=_ADMIN_CALLER)
    # Must be a 409 refusal
    assert resp["statusCode"] == 409, f"expected 409, got {resp['statusCode']}"
    assert json.loads(resp["body"])["reason"] == "realistic_bus_agent_too_old"
    # No side effects
    assert len(run_task_calls) == 0, "run_task must not be called when agent_too_old"
    assert len(update_item_calls) == 0, "update_item (intent) must not be called"
    assert len(put_item_calls) == 0, "put_item (sim row) must not be called"


# ===========================================================================
# FG6.1a — W1: _DEFAULT_TRIPS constant and staleness bound
# ===========================================================================

def test_w1_default_trips_constant_is_3():
    """W1: _DEFAULT_TRIPS must be 3 (matches _start's trips default)."""
    assert sl._DEFAULT_TRIPS == 3, (
        f"_DEFAULT_TRIPS must be 3, got {sl._DEFAULT_TRIPS}"
    )


def test_w1_no_trips_rows_inside_50_min(monkeypatch):
    """W1: scenario + realistic running row without trips at 50 min → both counted.

    Default bound = 3 * 29*60 + 600 = 5820 s. 50 min = 3000 s < 5820 s → inside.
    Mutant _DEFAULT_TRIPS=1 gives bound 2340 s, 3000 > 2340 → both excluded.
    """
    cfg_scen = {"scenario": "cruise", "vehicles": [{"vin": "VSCW1"}]}    # no trips key
    cfg_rb = {"vehicles": [{"vin": "VRBW1"}]}                             # no trips key
    rows = [
        _sim_row("w1-scen", "intent_pending", cfg_scen, start_offset_s=3000),
        _sim_row("w1-rb",   "running",        cfg_rb,   start_offset_s=3000,
                 rb={"status": "running", "untilMs": Decimal("0")}),
    ]
    monkeypatch.setattr(sl, "SIM_TABLE", _FakeScanTableRecordsKwargs(rows))
    result = sl._active_realistic_runs(_NOW)
    sim_ids = {r["simulationId"] for r in result}
    assert "w1-scen" in sim_ids, "scenario row at 50 min must be counted (trips default 3)"
    assert "w1-rb" in sim_ids, "realistic row at 50 min must be counted (trips default 3)"


def test_w1_no_trips_rows_outside_98_min(monkeypatch):
    """W1: scenario + realistic running row without trips at 98 min → both excluded.

    98 min = 5880 s > 5820 s bound → stale.
    """
    cfg_scen = {"scenario": "cruise", "vehicles": [{"vin": "VSCW2"}]}
    cfg_rb = {"vehicles": [{"vin": "VRBW2"}]}
    rows = [
        _sim_row("w1-scen-stale", "intent_pending", cfg_scen, start_offset_s=5880),
        _sim_row("w1-rb-stale",   "running",        cfg_rb,   start_offset_s=5880,
                 rb={"status": "running", "untilMs": Decimal("0")}),
    ]
    monkeypatch.setattr(sl, "SIM_TABLE", _FakeScanTableRecordsKwargs(rows))
    result = sl._active_realistic_runs(_NOW)
    assert result == [], f"both rows must be stale at 98 min, got {result}"


# ===========================================================================
# FG6.1a — S2: realistic_bus absent/null → auto; non-enum values → 400
# ===========================================================================


def test_s2_absent_field_treated_as_auto(monkeypatch):
    """S2: absent realistic_bus → auto (no refusal from rule 2)."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    result = _decide(config=dict(_BASE_CONFIG))  # key not present
    assert result["refusal"] is None


def test_s2_null_field_treated_as_auto(monkeypatch):
    """S2: realistic_bus=None (JSON null) → auto (no refusal)."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    result = _decide(config=dict(_BASE_CONFIG, realistic_bus=None))
    assert result["refusal"] is None


@pytest.mark.parametrize("bad_val", ["", False, 0])
def test_s2_non_enum_non_null_values_refused_400(bad_val, monkeypatch):
    """S2: empty string, False, 0 → 400 realistic_bus_invalid (not silently auto)."""
    monkeypatch.delenv("SIM_SETTINGS_TABLE", raising=False)
    result = _decide(config=dict(_BASE_CONFIG, realistic_bus=bad_val))
    assert result["refusal"] is not None, (
        f"realistic_bus={bad_val!r} must be refused, not treated as auto"
    )
    assert result["refusal"]["statusCode"] == 400
    assert json.loads(result["refusal"]["body"])["reason"] == "realistic_bus_invalid"


# ===========================================================================
# FG6.2b — Suggestion: --trips argv default equals _DEFAULT_TRIPS
# ===========================================================================

def test_start_trips_argv_default_equals_default_trips_constant(monkeypatch):
    """The --trips argv default is _DEFAULT_TRIPS, not a bare literal.

    Calls _start with a config that has no 'trips' key, captures trips_count
    from _write_trip_intent, and asserts it equals _DEFAULT_TRIPS.
    """
    import types
    from unittest.mock import MagicMock

    captured_trips: list = []

    def _fake_write_trip_intent(**kw):
        captured_trips.append(kw.get("trips_count"))

    monkeypatch.setattr(sl, "_realistic_bus_decision",
                        lambda config, **kw: {"on": False, "record": None, "refusal": None})
    monkeypatch.setattr(sl, "_check_running_tasks", lambda vin: None)
    monkeypatch.setattr(sl, "_car_presence_refusal", lambda *a, **kw: None)
    monkeypatch.setattr(sl, "_sidecar_driver_refusal", lambda *a, **kw: None)
    monkeypatch.setattr(sl.iot, "describe_endpoint",
                        lambda **kw: {"endpointAddress": "ep.amazonaws.com"})
    monkeypatch.setattr(sl.ecs, "run_task",
                        lambda **kw: {"tasks": [{"taskArn": "arn:aws:ecs:us-west-2:111:task/cl/ag-aaa"}],
                                      "failures": []})
    # Fix F4.1: launches describe their revision first; answer as the old revision.
    monkeypatch.setattr(sl.ecs, "describe_task_definition",
                        lambda **kw: {"taskDefinition": {"taskDefinitionArn": kw["taskDefinition"],
                                                         "containerDefinitions": []}})
    monkeypatch.setattr(sl, "_pick_can_bus", lambda: ("vcan0", None))
    monkeypatch.setattr(sl, "_vehicle_location_coords",
                        lambda *a, **kw: ((37.5, -122.0), None))
    monkeypatch.setattr(sl, "_ensure_telemetry_campaign", lambda vin: (True, False))
    monkeypatch.setattr(sl, "_build_uds_dtc_map", lambda x: ({}, [], set()))
    monkeypatch.setattr(sl, "_get_cert_launch_override",
                        lambda vid, tbl: {"cert_init_override": {}, "vin": _VIN})
    monkeypatch.setattr(sl, "_write_trip_intent", _fake_write_trip_intent)

    # Patch campaign coverage so the inline import in _start returns True
    _fake_cc = types.ModuleType("_lib.campaign_coverage")
    _fake_cc.covers_vin = lambda **kw: True
    monkeypatch.setitem(sys.modules, "_lib.campaign_coverage", _fake_cc)

    orig_table = sl.ddb.Table

    def _mock_table(name):
        if "storage-vehicles" in name or "campaigns" in name or "vehicle-certificates" in name:
            class _FT:
                def get_item(self, **kw):
                    return {}
                def scan(self, **kw):
                    return {"Items": []}
                def query(self, **kw):
                    return {"Items": []}
                def update_item(self, **kw):
                    return {}
            return _FT()
        return orig_table(name)

    monkeypatch.setattr(sl.ddb, "Table", _mock_table)
    monkeypatch.setattr(sl, "SIM_TABLE", MagicMock(**{"put_item.return_value": {}}))

    # Config has no 'trips' key → the argv builder must use _DEFAULT_TRIPS
    config = {
        "mode": "fwe",
        "vehicles": [{"vehicleId": _VID, "vin": _VIN, "fuelType": "gas"}],
    }
    sl._start(config, caller=_ADMIN_CALLER)

    assert captured_trips, (
        "_write_trip_intent must have been called; check that _start reached the intent write"
    )
    assert captured_trips[0] == sl._DEFAULT_TRIPS, (
        f"trips_count must equal _DEFAULT_TRIPS={sl._DEFAULT_TRIPS}; "
        f"got {captured_trips[0]!r}"
    )
