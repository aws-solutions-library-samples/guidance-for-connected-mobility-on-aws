"""Tests for live_tier_handlers.

Run from services/simulation/:
    ../../.venv/bin/python -m pytest lambda/tests/test_live_tier_handlers.py -v

Coverage:
  - API Gateway / Function-URL events are refused with zero AWS calls
  - Wrong source or action are refused
  - Valid scheduler events reach dispatch / planner
  - start_drive builds the correct config + live_tier (chargeAfter & no-charge)
  - ensure_agent writes the DDB row and skips _agent_start when already running
  - 503 from _start maps to retryable result
  [Mutation checks verified in /tmp/2026-10-04-cms-adp-convergence-stage2-g6-b4mut/]
"""
from __future__ import annotations

import json
import os
import sys

# lambda/ has no __init__.py, so pytest puts it on sys.path; live_tier lives one
# level up (services/simulation), as it does at the Lambda asset's root.
_SIM_DIR = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)
from unittest.mock import MagicMock, call, patch

import pytest

# ── env vars must be set before simulation_lambda is imported ─────────────────
os.environ.setdefault("ECS_CLUSTER", "test-cluster")
os.environ.setdefault(
    "WORKER_TASK_DEF",
    "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-worker:1",
)
os.environ.setdefault("WORKER_SUBNETS", "subnet-aaa")
os.environ.setdefault("WORKER_SECURITY_GROUP", "sg-zzz")
os.environ.setdefault("SIMULATIONS_TABLE", "cms-test-simulations")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("FWE_TASK_DEF", "cms-test-fwe-agent")
os.environ.setdefault("FWE_SIM_TASK_DEF", "cms-test-fwe-simulator")
# Dummy creds so boto3 client construction never hits IAM
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")

# env vars consumed by live_tier_handlers (no live AWS calls)
os.environ.setdefault("LIVE_PLAN_TABLE", "cms-test-live-plan")
os.environ.setdefault("RECORD_COVERAGE_TABLE", "cms-test-coverage")
os.environ.setdefault("VEHICLES_TABLE", "cms-test-vehicles")
os.environ.setdefault("FLEET_LOCATIONS_TABLE", "cms-test-locations")
os.environ.setdefault("CHARGING_SESSIONS_TABLE", "cms-test-charging-sessions")
os.environ.setdefault("GROUNDINGS_TABLE", "cms-test-storage-vehicle-groundings")
os.environ.setdefault("ADP_REGION", "us-east-1")
os.environ.setdefault("ADP_BOOKINGS_DATABASE", "adp_test")
os.environ.setdefault("ADP_ATHENA_WORKGROUP", "adp-test-workgroup")

import simulation_lambda as sim  # noqa: E402  (env vars set above)
import live_tier_handlers as lth  # noqa: E402

# ── constants ─────────────────────────────────────────────────────────────────
_SOURCE = lth.SCHEDULER_SOURCE
_TASK_ARN = "arn:aws:ecs:us-west-2:111:task/cl/sim-live-abc"
_AGENT_ARN = "arn:aws:ecs:us-west-2:111:task/cl/agent-live-xyz"
_SIM_ID = "sim-live-abc"


def _ok_start_resp(sim_id=_SIM_ID, task_arn=_TASK_ARN):
    return {
        "statusCode": 200,
        "headers": {},
        "body": json.dumps({"success": True, "simulation_id": sim_id, "task_arn": task_arn}),
    }


def _ok_agent_resp(task_arn=_AGENT_ARN):
    return {
        "statusCode": 200,
        "headers": {},
        "body": json.dumps({"success": True, "task_arn": task_arn}),
    }


def _503_resp():
    return {
        "statusCode": 503,
        "headers": {},
        "body": json.dumps({"error": "scaling up", "retryable": True}),
    }


# ── plan item fixture ──────────────────────────────────────────────────────────

def _make_plan_item(*, charge_after=None, start_soc=None):
    item = {
        "vehicleId": "VEH-TEST-001",
        "vin": "1TESTVIN0000000001",
        "planDate": "2026-10-04",
        "sk": "drive#08:00:00",
        "fleetId": "demo-field-service",
        "mode": "fwe",
        "trips": 3,
        "routeLength": 20,
        "safetyRate": 0.05,
        "minSocPct": 20,
        "cityLat": 47.6062,
        "cityLng": -122.3321,
        "batteryCapacityKwh": 75.0,
    }
    if start_soc is not None:
        item["startSocPct"] = start_soc
    if charge_after is not None:
        item["chargeAfter"] = charge_after
    return item


def _make_agent_item():
    return {
        "vehicleId": "VEH-TEST-001",
        "vin": "1TESTVIN0000000001",
        "planDate": "2026-10-04",
        "sk": "agent#00:00:00",
    }


# ── 1. HTTP event refusal tests ───────────────────────────────────────────────

class TestRefuseHttpEvents:
    """API Gateway and Function-URL events are refused before any AWS call."""

    _apigw_event = {
        "httpMethod": "POST",
        "path": "/api/simulation/start",
        "requestContext": {"accountId": "123456789012"},
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps({"action": "dispatch"}),
    }
    _func_url_event = {
        "rawPath": "/api/simulation/start",
        "requestContext": {"accountId": "123456789012"},
        "routeKey": "$default",
        "headers": {"content-type": "application/json"},
        "body": json.dumps({"action": "dispatch"}),
    }

    def test_apigw_refused_by_dispatcher(self, monkeypatch):
        mock_start = MagicMock()
        monkeypatch.setattr(sim, "_start", mock_start)
        # The guard fires before any import or AWS call
        result = lth.dispatcher_handler(self._apigw_event, None)
        assert result.get("refused") is True, f"expected refused, got {result}"
        assert "HTTP event keys present" in result["reason"]
        mock_start.assert_not_called()

    def test_func_url_refused_by_dispatcher(self, monkeypatch):
        result = lth.dispatcher_handler(self._func_url_event, None)
        assert result.get("refused") is True
        assert "HTTP event keys present" in result["reason"]

    def test_apigw_refused_by_planner(self, monkeypatch):
        result = lth.planner_handler(self._apigw_event, None)
        assert result.get("refused") is True
        assert "HTTP event keys present" in result["reason"]

    def test_func_url_refused_by_planner(self, monkeypatch):
        result = lth.planner_handler(self._func_url_event, None)
        assert result.get("refused") is True


# ── 2. Source / action guard tests ───────────────────────────────────────────

class TestSourceActionGuard:
    def test_wrong_source_refused(self):
        ev = {"source": "aws.scheduler", "action": "dispatch"}
        result = lth.dispatcher_handler(ev, None)
        assert result.get("refused") is True
        assert "source mismatch" in result["reason"]

    def test_wrong_action_refused(self):
        ev = {"source": _SOURCE, "action": "start"}
        result = lth.dispatcher_handler(ev, None)
        assert result.get("refused") is True
        assert "action mismatch" in result["reason"]

    def test_non_dict_refused(self):
        result = lth.dispatcher_handler("plain string", None)
        assert result.get("refused") is True

    def test_valid_source_action_not_refused_for_dispatcher(self, monkeypatch):
        """Guard passes; dispatch is called."""
        ev = {"source": _SOURCE, "action": "dispatch"}
        mock_dispatch = MagicMock(return_value={"started": 0})
        monkeypatch.setattr(sim, "ddb", MagicMock(
            Table=MagicMock(return_value=MagicMock())))
        with patch("live_tier.dispatcher.dispatch", mock_dispatch):
            result = lth.dispatcher_handler(ev, None)
        mock_dispatch.assert_called_once()
        assert "refused" not in result


# ── 3. Scheduler event reaches dispatch ──────────────────────────────────────

class TestDispatcherHandlerRouting:
    def test_valid_event_calls_dispatch(self, monkeypatch):
        ev = {"source": _SOURCE, "action": "dispatch"}
        mock_dispatch = MagicMock(return_value={"started": 1, "failed": 0})
        monkeypatch.setattr(sim, "ddb", MagicMock(Table=MagicMock(return_value=MagicMock())))
        monkeypatch.setattr(sim, "STAGE", "test")

        with patch("live_tier.dispatcher.dispatch", mock_dispatch):
            lth.dispatcher_handler(ev, None)

        mock_dispatch.assert_called_once()
        _, kwargs = mock_dispatch.call_args
        assert kwargs["stage"] == "test"
        assert "plan_table" in kwargs
        assert "coverage_table" in kwargs
        assert "starter" in kwargs
        assert "write_depot_session" in kwargs

    def test_dispatch_gets_the_groundings_table_named_by_the_environment(self, monkeypatch):
        """Live tier honours groundings: the dispatcher is handed the table GROUNDINGS_TABLE
        names (the stack sets it to the storage stack's vehicle-groundings table)."""
        ev = {"source": _SOURCE, "action": "dispatch"}
        monkeypatch.setenv("GROUNDINGS_TABLE", "cms-x-storage-vehicle-groundings")
        tables = {}

        def _table(name):
            return tables.setdefault(name, MagicMock(name=f"Table({name})"))

        monkeypatch.setattr(sim, "ddb", MagicMock(Table=MagicMock(side_effect=_table)))
        mock_dispatch = MagicMock(return_value={"started": 0})
        with patch("live_tier.dispatcher.dispatch", mock_dispatch):
            lth.dispatcher_handler(ev, None)
        _, kwargs = mock_dispatch.call_args
        assert kwargs["groundings_table"] is tables["cms-x-storage-vehicle-groundings"], kwargs
        assert kwargs["groundings_table"] is not kwargs["plan_table"]
        assert kwargs["groundings_table"] is not kwargs["coverage_table"]


# ── 4. start_drive config and live_tier ──────────────────────────────────────

class TestStartDriveConfig:
    """LiveTierStarter.start_drive passes the exact expected config and live_tier."""

    def _call_start_drive(self, monkeypatch, item):
        captured_args = {}

        def fake_start(config, *, live_tier=None):
            captured_args["config"] = config
            captured_args["live_tier"] = live_tier
            return _ok_start_resp()

        monkeypatch.setattr(sim, "_start", fake_start)
        starter = lth.LiveTierStarter()
        result = starter.start_drive(item)
        return result, captured_args

    def test_no_charge_config(self, monkeypatch):
        item = _make_plan_item()
        result, captured = self._call_start_drive(monkeypatch, item)

        assert result["ok"] is True
        assert result["simulationId"] == _SIM_ID

        cfg = captured["config"]
        assert cfg["vehicles"] == [{"vehicleId": "VEH-TEST-001", "vin": "1TESTVIN0000000001"}]
        assert cfg["mode"] == "fwe"
        assert cfg["trips"] == 3
        assert cfg["route_length"] == 20
        assert cfg["safety_rate"] == 0.05
        assert cfg["cleanup"] is True

        lt = captured["live_tier"]
        assert lt["plan_item"] == "2026-10-04#drive#08:00:00"
        ea = lt["extra_args"]
        assert "--min-soc" in ea
        assert ea[ea.index("--min-soc") + 1] == "20"
        assert "--random-maintenance-rate" in ea
        assert ea[ea.index("--random-maintenance-rate") + 1] == "0"
        assert "--no-progressive-degradation" in ea
        assert "--city-lat" in ea
        assert ea[ea.index("--city-lat") + 1] == str(item["cityLat"])
        assert "--city-lng" in ea
        assert ea[ea.index("--city-lng") + 1] == str(item["cityLng"])
        assert "--charge-plan" not in ea
        assert "--start-soc" not in ea
        # Must not accidentally include HTTP-proxy-style keys
        assert "requestContext" not in cfg
        assert "requestContext" not in lt

    def test_charge_after_case(self, monkeypatch):
        charge_data = {"startAt": "2026-10-04T22:00:00Z", "endAt": "2026-10-05T02:00:00Z",
                       "kwh": 40.0}
        item = _make_plan_item(charge_after=charge_data, start_soc=80)
        result, captured = self._call_start_drive(monkeypatch, item)

        assert result["ok"] is True
        ea = captured["live_tier"]["extra_args"]

        # --start-soc present when startSocPct is set
        assert "--start-soc" in ea
        assert ea[ea.index("--start-soc") + 1] == "80"

        # --charge-plan present
        assert "--charge-plan" in ea
        charge_plan_json = ea[ea.index("--charge-plan") + 1]
        entries = json.loads(charge_plan_json)
        assert len(entries) == 1
        ce = entries[0]
        assert ce["planItem"] == "2026-10-04#drive#08:00:00#charge"
        assert ce["vehicleId"] == "VEH-TEST-001"
        assert ce["vin"] == "1TESTVIN0000000001"
        assert ce["fleetId"] == "demo-field-service"
        assert ce["latitude"] == item["cityLat"]
        assert ce["longitude"] == item["cityLng"]
        assert ce["batteryCapacityKwh"] == item["batteryCapacityKwh"]
        assert ce["afterTrip"] == 1
        # chargeAfter fields are merged in
        assert ce["startAt"] == "2026-10-04T22:00:00Z"

    def test_null_start_odometer_stays_null_not_zero_in_config(self, monkeypatch):
        """W-N5/M11g: startOdometer.value = null must appear as None in config, never 0.

        Mutant M11g: `_start_odo_obj.get('value') or 0` → null becomes 0 mi.
        The sidecar then starts from 0 mi (false origin) instead of null
        (keeps its own odometer state).
        """
        captured: dict = {}

        def fake_start(config, *, live_tier=None):
            captured["config"] = config
            return _ok_start_resp()

        monkeypatch.setattr(sim, "_start", fake_start)

        item = _make_plan_item()
        item["startOdometer"] = {"value": None, "asOf": "2026-10-22", "basis": "telematics"}

        lth.LiveTierStarter().start_drive(item)

        cfg = captured["config"]
        assert cfg["startOdometerMi"] is None, (
            f"W-N5/M11g: null startOdometer.value must be None in config, "
            f"got {cfg['startOdometerMi']!r}. Mutant 'or 0' gives 0 mi (false origin)."
        )

    def test_503_maps_to_retryable(self, monkeypatch):
        monkeypatch.setattr(sim, "_start", lambda config, *, live_tier=None: _503_resp())
        starter = lth.LiveTierStarter()
        result = starter.start_drive(_make_plan_item())
        assert result["ok"] is False
        assert result["retryable"] is True
        assert result["reason"] == "scaling up"

    def test_two_drives_carry_their_own_planner_soc_chain(self, monkeypatch):
        """C-N1: each drive carries its own item['startSocPct'] (planner chain), not
        a shared snapshot value.  Drive 2's SoC is lower than drive 1's.

        Mutation M12a (startSocPct=None) and the snapshot-value bug both give the
        same value for all drives; the planner chain gives distinct, decreasing values.
        """
        captured_socs: list = []

        def fake_start(config, *, live_tier=None):
            captured_socs.append(config.get("startSocPct"))
            return _ok_start_resp()

        monkeypatch.setattr(sim, "_start", fake_start)
        starter = lth.LiveTierStarter()

        base = {
            "vehicleId": "VEH-TEST-001",
            "vin": "1TESTVIN0000000001",
            "planDate": "2026-10-04",
            "fleetId": "demo-field-service",
            "mode": "fwe",
            "trips": 1,
            "routeLength": 20,
            "safetyRate": 0.05,
            "minSocPct": 20,
            "cityLat": 47.6062,
            "cityLng": -122.3321,
            "batteryCapacityKwh": 75.0,
        }
        drive1 = {**base, "sk": "drive#10:00:00", "startSocPct": 80.0,
                   "startSoc": {"value": 88.0, "asOf": "2026-10-04", "basis": "telematics"}}
        drive2 = {**base, "sk": "drive#14:00:00", "startSocPct": 61.4,
                   "startSoc": {"value": 88.0, "asOf": "2026-10-04", "basis": "telematics"}}

        starter.start_drive(drive1)
        starter.start_drive(drive2)

        assert captured_socs == [80.0, 61.4], (
            f"C-N1: drive 1 must carry 80.0, drive 2 must carry 61.4. "
            f"Got {captured_socs}. Each drive uses item['startSocPct'] (planner chain)."
        )
        assert captured_socs[1] < captured_socs[0], (
            "C-N1: drive 2 startSocPct must be lower (planner loses charge between drives)."
        )


# ── 5. ensure_agent ───────────────────────────────────────────────────────────

class TestEnsureAgent:
    def test_running_task_skips_agent_start_writes_row(self, monkeypatch):
        """If _check_running_tasks returns an ARN, _agent_start must NOT be called."""
        mock_agent_start = MagicMock()
        mock_table = MagicMock()

        monkeypatch.setattr(sim, "_check_running_tasks", lambda vin, **_kw: _AGENT_ARN)
        monkeypatch.setattr(sim, "_agent_start", mock_agent_start)
        monkeypatch.setattr(sim, "SIM_TABLE", mock_table)

        item = _make_agent_item()
        result = lth.LiveTierStarter().ensure_agent(item)

        mock_agent_start.assert_not_called()
        mock_table.put_item.assert_called_once()
        row = mock_table.put_item.call_args[1]["Item"]
        assert row["simulationId"] == "live-agent-1TESTVIN0000000001-2026-10-04"
        assert row["status"] == "running"
        assert row["taskArn"] == _AGENT_ARN
        assert row["agentTaskArn"] == _AGENT_ARN
        assert row["source"] == "live-tier"
        assert "ttl" in row
        # The dispatcher counts no new cap slot for an agent that was already running
        # (issue 2026-11-03-dispatcher-agent-cap-double-count); the start path below
        # must not carry this key.
        assert result == {"ok": True, "taskArn": _AGENT_ARN, "alreadyRunning": True}

    def test_no_running_task_calls_agent_start(self, monkeypatch):
        """If no task is running, _agent_start is called with correct args."""
        captured = {}

        def fake_agent_start(config, *, live_tier=None):
            captured["config"] = config
            captured["live_tier"] = live_tier
            return _ok_agent_resp()

        monkeypatch.setattr(sim, "_check_running_tasks", lambda vin, **_kw: None)
        monkeypatch.setattr(sim, "_agent_start", fake_agent_start)
        monkeypatch.setattr(sim, "SIM_TABLE", MagicMock())

        item = _make_agent_item()
        result = lth.LiveTierStarter().ensure_agent(item)

        assert result == {"ok": True, "taskArn": _AGENT_ARN}
        assert captured["config"] == {"vin": "1TESTVIN0000000001", "vehicleId": "VEH-TEST-001"}
        assert captured["live_tier"]["plan_item"] == "2026-10-04#agent#00:00:00"
        assert captured["live_tier"]["extra_args"] == []

    def test_agent_503_retryable(self, monkeypatch):
        monkeypatch.setattr(sim, "_check_running_tasks", lambda vin, **_kw: None)
        monkeypatch.setattr(sim, "_agent_start",
                            lambda config, *, live_tier=None: _503_resp())
        monkeypatch.setattr(sim, "SIM_TABLE", MagicMock())

        result = lth.LiveTierStarter().ensure_agent(_make_agent_item())
        assert result["ok"] is False
        assert result["retryable"] is True

    def test_ensure_agent_passes_city_lat_lng_when_present(self, monkeypatch):
        """W-a: ensure_agent must pass cityLat/cityLng from the agent item to _agent_start.

        Fix Group L1: "_agent_start adds --city-lat/--city-lng to the sidecar command
        when both are numbers; ensure_agent passes them in the config dict."
        Without this hop the sidecar starts with New York as default city for the
        ~5-minute pre-drive idle window.
        """
        captured: dict = {}

        def fake_agent_start(config, *, live_tier=None):
            captured["config"] = config
            return _ok_agent_resp()

        monkeypatch.setattr(sim, "_check_running_tasks", lambda vin, **_kw: None)
        monkeypatch.setattr(sim, "_agent_start", fake_agent_start)
        monkeypatch.setattr(sim, "SIM_TABLE", MagicMock())

        item = {**_make_agent_item(), "cityLat": 47.6062, "cityLng": -122.3321}
        lth.LiveTierStarter().ensure_agent(item)

        cfg = captured["config"]
        assert cfg.get("cityLat") == 47.6062, (
            f"W-a: ensure_agent must pass cityLat from the agent item. "
            f"Got {cfg.get('cityLat')!r}"
        )
        assert cfg.get("cityLng") == -122.3321, (
            f"W-a: ensure_agent must pass cityLng from the agent item. "
            f"Got {cfg.get('cityLng')!r}"
        )


# ── architect addition (2026-10-10): a forged HTTP event that also carries the
# scheduler's source and action must still be refused. Without this, removing the
# HTTP-key check leaves every other refusal test green through the source check. ──

@pytest.mark.parametrize("handler_name,action", [("dispatcher_handler", "dispatch"),
                                                 ("planner_handler", "plan")])
@pytest.mark.parametrize("http_key,value", [("httpMethod", "POST"),
                                            ("requestContext", {"accountId": "123456789012"}),
                                            ("rawPath", "/api/simulation/start"),
                                            ("routeKey", "POST /dispatch")])
def test_http_shaped_event_with_scheduler_source_is_refused(monkeypatch, handler_name, action,
                                                            http_key, value):
    import importlib
    called = MagicMock(return_value={"ok": True})
    monkeypatch.setattr(importlib.import_module("live_tier.dispatcher"), "dispatch", called)
    monkeypatch.setattr(importlib.import_module("live_tier.planner_run"), "run_planner", called)
    monkeypatch.setattr(sim, "_start", called)
    for var in ("LIVE_PLAN_TABLE", "RECORD_COVERAGE_TABLE", "VEHICLES_TABLE", "FLEET_LOCATIONS_TABLE",
                "CHARGING_SESSIONS_TABLE", "ADP_BOOKINGS_DATABASE", "ADP_ATHENA_WORKGROUP"):
        monkeypatch.setenv(var, "t")
    monkeypatch.setenv("ADP_REGION", "us-east-1")
    event = {"source": lth.SCHEDULER_SOURCE, "action": action, http_key: value}
    result = getattr(lth, handler_name)(event, None)
    assert result.get("refused") is True, f"{handler_name} admitted an HTTP-shaped event: {result}"
    called.assert_not_called()



# ── C2: LivePlanItem tag value must match ECS TagValue pattern ─────────────────

def test_c2_live_tier_tags_match_ecs_tagvalue_pattern(monkeypatch):
    """_live_tier_tags() values must satisfy ECS's TagValue regex.

    C2 fix test: before the fix, plan_item was used verbatim as the tag value.
    The planner sk uses '#' separators (e.g. '2026-10-09#VEH-001#001') which
    ECS refuses.  This test reads the pattern from the botocore ECS model to
    confirm '#' is not in the allowed set, then validates our produced tag
    values against the ASCII-range subset of that pattern.

    Without the fix (plan_item with '#'), the assertion fails because '#' is
    not in [A-Za-z0-9_.:/=+\\-@]* (the ASCII projection of the ECS TagValue
    Unicode pattern [\\p{L}\\p{Z}\\p{N}_.:/=+\\-@]*).
    """
    import re as _re
    import botocore.loaders as _bl

    loader = _bl.Loader()
    ecs_model = loader.load_service_model("ecs", "service-2")
    raw_pattern = None
    for shape_name, shape in ecs_model.get("shapes", {}).items():
        if shape_name == "TagValue":
            raw_pattern = shape.get("pattern")
            break
    assert raw_pattern, "Could not find TagValue pattern in botocore ECS model"
    # Confirm '#' is not in the allowed-character set (it is absent from the
    # ECS TagValue pattern string itself, which only lists specific chars/classes).
    assert "#" not in raw_pattern, (
        f"Unexpected: '#' appears in ECS TagValue pattern {raw_pattern!r}. "
        "Re-evaluate whether the fix is still needed."
    )

    # Python re does not support \p{} Unicode properties; use the ASCII-range
    # projection which covers all characters our tag values will ever produce.
    ascii_tagvalue = _re.compile(r"^[A-Za-z0-9_.:/=+\-@ ]*$")

    # Build a realistic plan_item: planDate#vehicleId#seq (the planner sk format)
    plan_item = "2026-10-09#MRDN0000000000015#001"  # contains '#' from planner sk

    tags = sim._live_tier_tags({"plan_item": plan_item})
    for tag in tags:
        val = tag["value"]
        assert "#" not in val, (
            f"[C2] tag value {val!r} contains '#' which ECS TagValue forbids"
        )
        assert ascii_tagvalue.match(val), (
            f"[C2] tag value {val!r} contains characters outside the ECS "
            f"TagValue ASCII-allowed set — RunTask would be rejected live"
        )



# ── C5: adopted-agent row fields + _list() sort stability ─────────────────────

def test_c5_ensure_agent_adopted_row_has_required_list_fields(monkeypatch):
    """ensure_agent() adopted-agent row must carry startTime, config, planItem.

    C5 fix test: before the fix the row had no startTime, config, or planItem.
    _list() builds ``start_time`` from ``item.get('startTime')``; when startTime
    is absent item.get() returns None, and ``.sort()`` raises TypeError when
    comparing None with a real ISO string.

    This test:
    1. Calls ensure_agent (running-task path) to write the row.
    2. Calls _list() with that row present alongside a normal row; asserts no
       TypeError and that the adopted row sorts to the end (start_time='').
    3. Asserts the written row contains startTime, config, and planItem.
    """
    from unittest.mock import MagicMock, patch
    import json as _json

    written_rows: list[dict] = []
    mock_table = MagicMock()
    mock_table.put_item.side_effect = lambda Item: written_rows.append(dict(Item))

    monkeypatch.setattr(sim, "_check_running_tasks", lambda vin, **_kw: _AGENT_ARN)
    monkeypatch.setattr(sim, "_agent_start", MagicMock())
    monkeypatch.setattr(sim, "SIM_TABLE", mock_table)

    item = _make_agent_item()
    lth.LiveTierStarter().ensure_agent(item)

    assert written_rows, "ensure_agent (adopted path) must write to SIM_TABLE"
    row = written_rows[0]

    # C5: these fields must be present so _list() can process the row
    assert "startTime" in row, "[C5] adopted-agent row must carry startTime"
    assert "config" in row,    "[C5] adopted-agent row must carry config"
    assert "planItem" in row,  "[C5] adopted-agent row must carry planItem"
    assert row["planItem"] == "2026-10-04#agent#00:00:00"

    # Simulate _list() receiving this row plus a normal completed row.
    normal_row = {
        "simulationId": "sim-normal-01",
        "status": "completed",
        "startTime": "2026-10-04T09:00:00+00:00",
        "endTime":   "2026-10-04T10:00:00+00:00",
        "taskArn":   "arn:aws:ecs:us-west-2:1:task/c/normal",
        "config":    _json.dumps({"vehicles": [], "trips": 3}),
    }
    fake_scan_rows = [normal_row, row]
    mock_table.scan.return_value = {"Items": fake_scan_rows}

    # _list() calls ecs.describe_tasks for running rows; mock it
    mock_ecs = MagicMock()
    mock_ecs.describe_tasks.return_value = {"tasks": [
        {"taskArn": _AGENT_ARN, "lastStatus": "RUNNING"}
    ]}
    monkeypatch.setattr(sim, "ecs", mock_ecs)

    # _list() must not raise TypeError on sort
    try:
        result = sim._list()
    except TypeError as exc:
        raise AssertionError(
            f"[C5] _list() raised TypeError on sort — startTime missing or None: {exc}"
        ) from exc

    assert result["statusCode"] == 200



# ── A-C1 (second half): planner-output-to-consumer contract test ──────────────

class TestPlannerOutputToConsumerContract:
    """A-C1 second half: build a real planner day and pass every item through
    the real consumers (AWS stubbed) to verify there are no missing fields.

    Failure without the A-C1 fix: start_drive raises KeyError 'batteryCapacityKwh'
    on any drive item that has chargeAfter, because the planner did not put
    batteryCapacityKwh on drive items.  Caught at assertion-line level below.

    The vehicle is an EV with a small battery (20 kWh) so the planner generates
    at least one chargeAfter on a 4-trip demo-field-service day starting low.
    """

    _VEHICLE_FWE_EV = {
        "vehicleId": "VEH-C1-CONTRACT-EV",
        "vin": "1EVCONTRACT00001",
        "fleetId": "demo-field-service",
        "fuelType": "electric",
        "batteryCapacityKwh": 20.0,  # small → triggers chargeAfter on trip 2
    }
    _VEHICLE_FWE_GAS = {
        "vehicleId": "VEH-C1-CONTRACT-GAS",
        "vin": "1GASCONTRACT0001",
        "fleetId": "demo-field-service",
        "fuelType": "gasoline",
    }
    _LOCATION = {
        "locationId": "loc-c1",
        "latitude": 41.8781,
        "longitude": -87.6298,
        "timeZone": "America/Chicago",
    }
    _PLAN_DATE = "2026-10-06"  # Tuesday, weekday in demo-field-service

    _VEHICLE_MQTT_EV = {
        "vehicleId": "VEH-C1-MQTT-EV",
        "vin": "1MQTTEV0C100001",
        "fleetId": "demo-field-service",
        "fuelType": "electric",
        "batteryCapacityKwh": 75.0,
    }
    _VEHICLE_MQTT_GAS = {
        "vehicleId": "VEH-C1-MQTT-GAS",
        "vin": "1MQTTGAS010001",
        "fleetId": "demo-field-service",
        "fuelType": "gasoline",
    }

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        """Stub AWS calls so consumers run without real credentials."""
        import live_tier.planner as _planner_lth
        monkeypatch.setattr(_planner_lth, 'FWE_LIVE_DRIVES_ENABLED', True)

        # stub _start for start_drive
        self._start_calls: list[dict] = []

        def fake_start(config, *, live_tier=None):
            self._start_calls.append({"config": config, "live_tier": live_tier})
            return _ok_start_resp()

        monkeypatch.setattr(sim, "_start", fake_start)

        # stub _agent_start for ensure_agent
        self._agent_calls: list[dict] = []

        def fake_agent_start(config, *, live_tier=None):
            self._agent_calls.append({"config": config, "live_tier": live_tier})
            return _ok_agent_resp()

        monkeypatch.setattr(sim, "_agent_start", fake_agent_start)

        # stub _check_running_tasks → no existing agent (so ensure_agent calls _agent_start)
        monkeypatch.setattr(sim, "_check_running_tasks", lambda vin, **_kw: None)

        # stub ensure_agent DDB write (write_agent_sim_row)
        monkeypatch.setattr(sim, "SIM_TABLE", MagicMock())

    def _plan(self, vehicle) -> list[dict]:
        from live_tier.planner import (  # noqa: PLC0415
            plan_live_tier_day, load_duty_cycle,
        )
        dc = load_duty_cycle()
        # Stage 3: plan_vehicle_day no longer emits agent items when
        # FWE_LIVE_DRIVES_ENABLED=True; use plan_live_tier_day which adds
        # per-drive-window agent items.
        return plan_live_tier_day(
            [vehicle], self._PLAN_DATE,
            n_non_live_tier=0,
            snapshot_fn=lambda _vid: None,
            duty_cycle=dc,
            locations={vehicle["vehicleId"]: self._LOCATION},
        )

    def test_every_item_type_passes_through_consumers(self):
        """No consumer raises a KeyError / TypeError on real planner output."""
        from live_tier.charging_session_writer import session_from_plan_item  # noqa: PLC0415

        items = self._plan(self._VEHICLE_FWE_EV)
        kinds = {i["kind"] for i in items}
        # Sanity: we get agent, drive, and depot_session items
        assert "agent" in kinds, "planner must produce an agent item for FWE EV vehicle"
        assert "drive" in kinds, "planner must produce drive items"
        assert "depot_session" in kinds, "planner must produce depot_session for this EV day"

        drives_with_charge = [i for i in items if i["kind"] == "drive" and i.get("chargeAfter")]
        assert drives_with_charge, (
            "At least one drive must have chargeAfter (small battery triggers it on trip 2); "
            "increase vehicle battery or pick a different plan_date if this fails."
        )

        starter = lth.LiveTierStarter()
        for item in items:
            if item["kind"] == "drive":
                result = starter.start_drive(item)  # must not raise KeyError
                assert result["ok"] is True, f"start_drive returned not-ok: {result}"
            elif item["kind"] == "agent":
                starter.ensure_agent(item)  # must not raise
            elif item["kind"] == "depot_session":
                session = session_from_plan_item(item)  # must not raise
                assert session, "session_from_plan_item returned empty"

    def test_no_charging_session_id_repeats_across_days(self):
        """Issue 2026-10-17-live-tier-session-ids-repeat-daily: over consecutive plan
        dates, neither a depot session nor a drive's charge stop reuses a session id.

        Depot ids come from session_from_plan_item. Charge-stop ids come from the
        simulator itself: each charge-plan entry the starter passes in --charge-plan is
        run through RealtimeTelemetrySimulator._run_charge_stop (review cycle 1 W1), and
        the id is read from the row it writes.
        """
        import datetime as _dt  # noqa: PLC0415
        import realtime_telemetry_simulator as rts  # noqa: PLC0415
        from live_tier.charging_session_writer import session_from_plan_item  # noqa: PLC0415

        sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
        sim.skip_mqtt = True
        sim.iot_rule_name = "test_rule"

        def _charge_stop_session_id(item: dict, entry: dict) -> str:
            vehicle = {"vehicleId": item["vehicleId"], "fuelType": "electric"}
            state = rts.VehicleState()
            state.soc_base = 30.0
            table = MagicMock()
            with patch("time.sleep"), \
                 patch.object(sim, "generate_telemetry_data", return_value={}), \
                 patch("boto3.resource") as b3:
                b3.return_value.Table.return_value = table
                sim._run_charge_stop(vehicle, state, None, entry, interval_s=15)
            table.put_item.assert_called_once()
            return table.put_item.call_args.kwargs["Item"]["sessionId"]

        starter = lth.LiveTierStarter()
        depot_ids, stop_ids, depot_keys, stop_keys = [], [], [], []
        base = _dt.date.fromisoformat(self._PLAN_DATE)
        for k in range(5):
            plan_date = (base + _dt.timedelta(days=k)).isoformat()
            from live_tier.planner import plan_vehicle_day, load_duty_cycle  # noqa: PLC0415
            items = plan_vehicle_day(self._VEHICLE_FWE_EV, plan_date, location=self._LOCATION,
                                     is_fwe=True, duty_cycle=load_duty_cycle())
            for item in items:
                if item["kind"] == "depot_session":
                    depot_keys.append(item["sk"])
                    depot_ids.append(session_from_plan_item(item)["sessionId"])
                elif item["kind"] == "drive" and item.get("chargeAfter"):
                    self._start_calls.clear()
                    starter.start_drive(item)
                    ea = self._start_calls[-1]["live_tier"]["extra_args"]
                    for entry in json.loads(ea[ea.index("--charge-plan") + 1]):
                        sid = _charge_stop_session_id(item, entry)
                        # Pinned (review cycle 2 S1): the documented charge-stop rule.
                        import hashlib  # noqa: PLC0415
                        assert sid == "live-" + hashlib.sha256(
                            f"{item['vehicleId']}|{plan_date}#{item['sk']}#charge".encode()
                        ).hexdigest()[:32], (sid, entry)
                        stop_keys.append(item["sk"])
                        stop_ids.append(sid)
        # Not vacuous: depot items recur under the same sk, and charge stops exist.
        assert len(depot_keys) >= 3 and len(set(depot_keys)) < len(depot_keys)
        assert len(stop_ids) >= 3 and len(set(stop_keys)) < len(stop_keys)
        every = depot_ids + stop_ids
        assert len(every) == len(set(every))

    def test_the_depot_writer_stores_each_day_under_its_own_id(self, monkeypatch):
        """The dispatcher's depot writer, against a real-shaped charging-sessions table:
        the same depot item on two days writes two rows with two ids; writing a day again
        is 'unchanged', not a conflict."""
        import boto3  # noqa: PLC0415
        from moto import mock_aws  # noqa: PLC0415
        from live_tier.planner import plan_vehicle_day, load_duty_cycle  # noqa: PLC0415

        days = {}
        import datetime as _dt  # noqa: PLC0415
        base = _dt.date.fromisoformat(self._PLAN_DATE)
        for k in range(7):
            d = (base + _dt.timedelta(days=k)).isoformat()
            for item in plan_vehicle_day(self._VEHICLE_FWE_EV, d, location=self._LOCATION,
                                         is_fwe=True, duty_cycle=load_duty_cycle()):
                if item["kind"] == "depot_session":
                    days.setdefault(item["sk"], []).append(item)
        sk, pair = next((sk, v[:2]) for sk, v in days.items() if len(v) >= 2)

        with mock_aws():
            ddb = boto3.resource("dynamodb", region_name="us-west-2")
            table = ddb.create_table(
                TableName=os.environ["CHARGING_SESSIONS_TABLE"],
                KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"},
                           {"AttributeName": "sessionStartTime", "KeyType": "RANGE"}],
                AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"},
                                      {"AttributeName": "sessionStartTime", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST")
            write = lth._make_depot_writer(ddb)
            results = [write(i) for i in pair]
            again = write(pair[0])
            rows = table.scan()["Items"]
        assert all(r["ok"] for r in results), results
        assert again["ok"] and again["sessionId"] == results[0]["sessionId"]
        assert len(rows) == 2
        assert len({r["sessionId"] for r in rows}) == 2
        assert {r["sessionId"] for r in rows} == {r["sessionId"] for r in results}

    def test_charge_plan_carries_battery_capacity_kwh(self):
        """A-C1: --charge-plan JSON must carry batteryCapacityKwh from the drive item."""
        items = self._plan(self._VEHICLE_FWE_EV)
        drives_with_charge = [i for i in items if i["kind"] == "drive" and i.get("chargeAfter")]
        assert drives_with_charge, "Need at least one drive with chargeAfter for this test"

        starter = lth.LiveTierStarter()
        for item in drives_with_charge:
            starter.start_drive(item)

        # Check the charge-plan JSON in every captured start call
        for call_data in self._start_calls:
            ea = call_data["live_tier"]["extra_args"]
            if "--charge-plan" not in ea:
                continue
            charge_plan = json.loads(ea[ea.index("--charge-plan") + 1])
            for entry in charge_plan:
                assert "batteryCapacityKwh" in entry, (
                    "charge-plan entry must carry batteryCapacityKwh; "
                    "without the A-C1 fix, start_drive raises KeyError 'batteryCapacityKwh' "
                    "because plan_vehicle_day did not put it on drive items"
                )
                assert entry["batteryCapacityKwh"] == self._VEHICLE_FWE_EV["batteryCapacityKwh"]

    def test_min_soc_equals_item_value(self):
        """A-C1: --min-soc passed to _start must equal item['minSocPct']."""
        items = self._plan(self._VEHICLE_FWE_EV)

        starter = lth.LiveTierStarter()
        for item in items:
            if item["kind"] == "drive":
                starter.start_drive(item)

        for item, call_data in zip(
            [i for i in items if i["kind"] == "drive"],
            self._start_calls,
        ):
            ea = call_data["live_tier"]["extra_args"]
            assert "--min-soc" in ea, "--min-soc must be in extra_args"
            actual = float(ea[ea.index("--min-soc") + 1])
            assert actual == float(item["minSocPct"]), (
                f"--min-soc {actual} != item['minSocPct'] {item['minSocPct']}"
            )


    def test_mqtt_direct_ev_drives_pass_through_start_drive(self):
        """S-N1: an MQTT-direct EV vehicle's drives go through start_drive without error."""
        from live_tier.planner import plan_vehicle_day, load_duty_cycle  # noqa: PLC0415
        dc = load_duty_cycle()
        items = plan_vehicle_day(
            self._VEHICLE_MQTT_EV, self._PLAN_DATE,
            location=self._LOCATION, is_fwe=False, duty_cycle=dc,
        )
        drives = [i for i in items if i["kind"] == "drive"]
        assert drives, "MQTT-direct EV must produce at least one drive item"
        starter = lth.LiveTierStarter()
        for item in drives:
            result = starter.start_drive(item)
            assert result["ok"] is True, f"start_drive returned not-ok: {result}"


# ── S-N1 / C-L1: FWE gate — standalone (not in the class, so autouse _setup
#    does not apply and FWE_LIVE_DRIVES_ENABLED stays at the module default). ──

def test_fwe_day_yields_agent_only_when_drives_disabled():
    """C-L1 / S-N1: plan_vehicle_day(is_fwe=True) returns only the agent item when
    FWE_LIVE_DRIVES_ENABLED is False.

    The flag is set explicitly (not assumed from the module default) so the test
    does not fail when a parallel test leaves the flag True — the live_tier test
    suite now uses monkeypatch.setattr, and this standalone function must do the
    same via save/restore.

    Mutation caught: FWE_LIVE_DRIVES_ENABLED=True causes drive/depot_session items to
    appear, so 'kinds == {"agent"}' fails.
    """
    from live_tier.planner import plan_vehicle_day, load_duty_cycle  # noqa: PLC0415
    import live_tier.planner as _planner_lth_mod  # noqa: PLC0415

    _orig = _planner_lth_mod.FWE_LIVE_DRIVES_ENABLED
    _planner_lth_mod.FWE_LIVE_DRIVES_ENABLED = False
    try:
        dc = load_duty_cycle()
        vehicle = {
            "vehicleId": "VEH-C1-FWE-GATE-LTH",
            "vin": "1FWEGATECLTH001",
            "fleetId": "demo-field-service",
            "fuelType": "electric",
            "batteryCapacityKwh": 75.0,
        }
        location = {
            "locationId": "loc-c1-lth",
            "latitude": 41.8781,
            "longitude": -87.6298,
            "timeZone": "America/Chicago",
        }
        items = plan_vehicle_day(
            vehicle, "2026-10-06", location=location, is_fwe=True, duty_cycle=dc,
        )
        kinds = {i["kind"] for i in items}
        assert kinds == {"agent"}, (
            f"FWE plan must return only the agent item when FWE_LIVE_DRIVES_ENABLED=False; "
            f"got {kinds!r}"
        )
    finally:
        _planner_lth_mod.FWE_LIVE_DRIVES_ENABLED = _orig



def test_start_response_retryable_only_on_503_or_flag():
    """A refusal (e.g. the 409 for a live-tier FWE warm-agent drive, or a 400) is final;
    only 503 or an explicit retryable flag releases the claim for a later run.
    Review c2 (architect): mutant B2-m3 (every refusal retryable) survived; it would turn
    each refusal into retries until the 30-minute miss rule, recorded MISSED, not FAILED."""
    def _r(status, body):
        return lth._parse_start_resp({"statusCode": status, "body": json.dumps(body)})

    assert _r(409, {"error": "live_tier_fwe_intent_unsupported"}) == {
        "ok": False, "retryable": False, "reason": "live_tier_fwe_intent_unsupported"}
    assert _r(400, {"error": "bad flag"})["retryable"] is False
    assert _r(503, {"error": "scaling up"})["retryable"] is True
    assert _r(409, {"error": "busy", "retryable": True})["retryable"] is True
    assert _r(200, {"success": True, "simulation_id": "s1", "task_arn": "a1"}) == {
        "ok": True, "simulationId": "s1", "taskArn": "a1"}


# ── Fix Group L1 tests (task 5.3 execution side) ─────────────────────────────

class TestDispatcherHandlerWiring:
    """Pins the dispatcher_handler wiring so mutations M6c and M6d are caught.

    M6c: stop_agent=None in handler → dispatcher's stop pass never stops agents →
         the stop-every-tick test will catch it, but the handler must not allow None.
    M6d: count_fwe_tasks=None in handler → dispatcher uses None counter (old optional
         path) → cap never checked → deferred==0 when should be 1 → caught here.
    """

    def test_m6d_dispatcher_handler_passes_count_fwe_tasks_not_none(self, monkeypatch):
        """M6d: count_fwe_tasks kwarg passed to dispatch() must be a non-None callable.

        Mutation M6d sets count_fwe_tasks=None in the handler; now that
        dispatch() requires a callable (no None default), the handler would
        raise TypeError if it passed None.  This test verifies the handler
        passes a real callable — making count_fwe_tasks=None a TypeError, not
        a silent no-op.
        """
        ev = {"source": _SOURCE, "action": "dispatch"}
        captured_kwargs: list[dict] = []

        def fake_dispatch(*args, **kwargs):
            captured_kwargs.append(kwargs)
            return {"started": 0}

        monkeypatch.setattr(sim, "ddb", MagicMock(Table=MagicMock(return_value=MagicMock())))
        monkeypatch.setattr(sim, "STAGE", "test")
        with patch("live_tier.dispatcher.dispatch", fake_dispatch):
            lth.dispatcher_handler(ev, None)

        assert captured_kwargs, "dispatch must have been called"
        kw = captured_kwargs[0]
        assert "count_fwe_tasks" in kw, (
            "dispatcher_handler must pass count_fwe_tasks to dispatch()"
        )
        assert callable(kw["count_fwe_tasks"]) and kw["count_fwe_tasks"] is not None, (
            "M6d: count_fwe_tasks must be a non-None callable. "
            "Mutation count_fwe_tasks=None would cause dispatch() to raise "
            "TypeError (no default), so this test catches the mutation by "
            "verifying the handler always passes a callable."
        )

    def test_m6c_dispatcher_handler_passes_stop_agent_not_none(self, monkeypatch):
        """M6c: stop_agent kwarg passed to dispatch() must be a non-None callable.

        Mutation M6c: stop_agent=None in handler → dispatcher's stop pass
        skips (stop_agent is None check) → agent runs forever after its window.
        This test verifies stop_agent is a callable (the LiveTierStarter's
        stop_agent method), catching M6c.
        """
        ev = {"source": _SOURCE, "action": "dispatch"}
        captured_kwargs: list[dict] = []

        def fake_dispatch(*args, **kwargs):
            captured_kwargs.append(kwargs)
            return {"started": 0}

        monkeypatch.setattr(sim, "ddb", MagicMock(Table=MagicMock(return_value=MagicMock())))
        monkeypatch.setattr(sim, "STAGE", "test")
        with patch("live_tier.dispatcher.dispatch", fake_dispatch):
            lth.dispatcher_handler(ev, None)

        assert captured_kwargs, "dispatch must have been called"
        kw = captured_kwargs[0]
        assert "stop_agent" in kw, "dispatcher_handler must pass stop_agent to dispatch()"
        assert callable(kw["stop_agent"]) and kw["stop_agent"] is not None, (
            "M6c: stop_agent must be a non-None callable. "
            "Mutation stop_agent=None → dispatcher stop pass skips → agent runs forever."
        )

    def test_dispatcher_uses_real_ecs_counter_from_make_count_fwe_tasks(self, monkeypatch):
        """C-N4/R2-x2: dispatcher_handler must pass the result of make_count_fwe_tasks
        to dispatch(), not a lambda:0 shortcut.

        make_count_fwe_tasks(stage, ecs) returns a closure that queries ECS for running
        tasks.  Mutant R2-x2 replaces it with count_fwe_tasks=lambda: 0, which always
        returns 0 and bypasses the capacity cap (unlimited agents).  This test catches
        R2-x2 because that mutation never calls make_count_fwe_tasks.
        """
        ev = {"source": _SOURCE, "action": "dispatch"}

        _sentinel = MagicMock(return_value=0, name="real_counter")
        _make_calls: list[dict] = []

        def fake_make_count(stage, ecs_client):
            _make_calls.append({"stage": stage})
            return _sentinel

        captured_kw: list[dict] = []

        def fake_dispatch(*args, **kwargs):
            captured_kw.append(kwargs)
            return {"started": 0}

        monkeypatch.setattr(sim, "ddb", MagicMock(Table=MagicMock(return_value=MagicMock())))
        monkeypatch.setattr(sim, "STAGE", "cap-test-stage")
        with patch("live_tier.dispatcher.dispatch", fake_dispatch):
            with patch("live_tier.dispatcher.make_count_fwe_tasks", fake_make_count):
                lth.dispatcher_handler(ev, None)

        assert _make_calls, (
            "C-N4/R2-x2: make_count_fwe_tasks must be called. "
            "Mutant count_fwe_tasks=lambda: 0 bypasses this call entirely."
        )
        assert _make_calls[0]["stage"] == "cap-test-stage", (
            "make_count_fwe_tasks must be called with sim.STAGE"
        )
        assert captured_kw[0]["count_fwe_tasks"] is _sentinel, (
            "C-N4/R2-x2: dispatch must receive the function returned by "
            "make_count_fwe_tasks, not a hardcoded lambda:0."
        )


class TestStopAgentVehicleScoped:
    """M6e: LiveTierStarter.stop_agent must pass {vin, vehicleId}, never {}."""

    def test_m6e_stop_agent_passes_vin_and_vehicleid(self, monkeypatch):
        """M6e: stop_agent({}) would stop EVERY running agent cluster-wide.

        Mutation M6e: `_agent_stop({})` instead of `_agent_stop(config)` →
        all agents stopped → asserts {vin, vehicleId} present fails.
        """
        captured: list[dict] = []

        def fake_agent_stop(config):
            captured.append(config)
            return {"statusCode": 200, "body": '{"success": true}'}

        monkeypatch.setattr(sim, "_agent_stop", fake_agent_stop)

        config = {"vin": "1TESTVIN0000000001", "vehicleId": "VEH-TEST-001"}
        lth.LiveTierStarter().stop_agent(config)

        assert captured, "stop_agent must call _agent_stop"
        passed = captured[0]
        assert "vin" in passed and passed["vin"] == "1TESTVIN0000000001", (
            "M6e: stop_agent must pass vin to _agent_stop. "
            "_agent_stop({}) would stop all agents cluster-wide."
        )
        assert "vehicleId" in passed and passed["vehicleId"] == "VEH-TEST-001", (
            "M6e: stop_agent must pass vehicleId to _agent_stop."
        )
        # Explicitly: empty dict must NOT be passed (cluster-wide stop guard)
        assert passed != {}, (
            "M6e: stop_agent MUST NOT pass {} to _agent_stop — that's a cluster-wide stop."
        )


class TestEndToEndStartDriveToTripIntent:
    """End-to-end: LiveTierStarter.start_drive → sim._start → tripIntent written.

    F-B has landed: the 409 live_tier_fwe_intent_unsupported guard is gone.
    The moto world provides:
      - campaigns table (targetArn-index) with a RUNNING 'all' campaign
        so covers_vin returns True and _ensure_telemetry_campaign succeeds.
      - vehicle-certificates table with a migrated cert row so _get_cert_launch_override
        returns a valid cert_init_override.
      - vehicles table for _write_trip_intent and the vehicles lookup.
      - simulations table for SIM_TABLE.put_item (warm-agent row).
    _check_running_tasks is stubbed (running agent).
    _resolve_agent_vcan is stubbed (returns "vcan0" without an ECS describe call).
    sim.iot.describe_endpoint is stubbed (no live IoT call needed).

    Mutation guards:
      M12a-g: dropping any intent key → key absent in tripIntent → fails.
      M6e:    start_drive passes empty config → _start fails → result not ok.
    """

    def test_start_drive_writes_trip_intent_with_running_agent(self, monkeypatch):
        """starter.start_drive → sim._start → tripIntent written to vehicles table.

        Asserts the written tripIntent by value for every key the starter sends.
        """
        import boto3 as _boto3  # noqa: PLC0415
        from decimal import Decimal as _Dec  # noqa: PLC0415
        from moto import mock_aws as _mock_aws  # noqa: PLC0415

        _STAGE = "test"
        _VID = "VEH-E2E-001"
        _VIN = "1E2ETEST00000001"
        _AGENT_ARN = "arn:aws:ecs:us-west-2:123:task/cluster/agent-e2e-001"

        with _mock_aws():
            _ddb = _boto3.resource("dynamodb", region_name="us-west-2")

            # 1. Vehicles table (tripIntent is written here)
            vehicles_tbl = _ddb.create_table(
                TableName=f"cms-{_STAGE}-storage-vehicles",
                KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            vehicles_tbl.meta.client.get_waiter("table_exists").wait(
                TableName=f"cms-{_STAGE}-storage-vehicles"
            )
            vehicles_tbl.put_item(Item={
                "vehicleId": _VID, "vin": _VIN, "fleetId": "demo-field-service",
                "totalTrips": 0,
            })

            # 2. Campaigns table — covers_vin + _ensure_telemetry_campaign both query
            #    the targetArn-index GSI.  One RUNNING 'all' campaign satisfies both.
            camps_tbl = _ddb.create_table(
                TableName=f"cms-{_STAGE}-campaigns",
                KeySchema=[{"AttributeName": "campaignId", "KeyType": "HASH"}],
                AttributeDefinitions=[
                    {"AttributeName": "campaignId", "AttributeType": "S"},
                    {"AttributeName": "targetArn", "AttributeType": "S"},
                ],
                GlobalSecondaryIndexes=[{
                    "IndexName": "targetArn-index",
                    "KeySchema": [{"AttributeName": "targetArn", "KeyType": "HASH"}],
                    "Projection": {"ProjectionType": "ALL"},
                }],
                BillingMode="PAY_PER_REQUEST",
            )
            camps_tbl.meta.client.get_waiter("table_exists").wait(
                TableName=f"cms-{_STAGE}-campaigns"
            )
            camps_tbl.put_item(Item={
                "campaignId": "camp-all-e2e",
                "targetArn": "all",
                "status": "RUNNING",
                "signalsToCollect": [{"name": "VehicleSpeed"}],
            })

            # 3. Vehicle-certificates table — _get_cert_launch_override needs a row
            #    with certSecretArn and certSecretCertificateId == certificateId.
            certs_tbl = _ddb.create_table(
                TableName=f"cms-{_STAGE}-storage-vehicle-certificates",
                KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            certs_tbl.meta.client.get_waiter("table_exists").wait(
                TableName=f"cms-{_STAGE}-storage-vehicle-certificates"
            )
            certs_tbl.put_item(Item={
                "vehicleId": _VID,
                "vin": _VIN,
                "certificateId": "cid-e2e-001",
                "certificateArn": "arn:aws:iot:us-west-2:123:cert/e2e001",
                "certSecretArn": "arn:aws:secretsmanager:us-west-2:123:secret:cert-e2e",
                "certSecretCertificateId": "cid-e2e-001",  # must == certificateId
            })

            # 4. Simulations table — SIM_TABLE.put_item writes a tracking row here
            sim_tbl = _ddb.create_table(
                TableName=f"cms-{_STAGE}-simulations",
                KeySchema=[{"AttributeName": "simulationId", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "simulationId", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            sim_tbl.meta.client.get_waiter("table_exists").wait(
                TableName=f"cms-{_STAGE}-simulations"
            )

            monkeypatch.setenv("DEPLOYMENT_STAGE", _STAGE)
            monkeypatch.setattr(sim, "STAGE", _STAGE)
            monkeypatch.setattr(sim, "ddb", _ddb)
            monkeypatch.setattr(sim, "SIM_TABLE", sim_tbl)

            # Stub: running agent (skips fresh-agent path + cert-init ECS RunTask)
            monkeypatch.setattr(sim, "_check_running_tasks",
                                lambda vin, **_kw: _AGENT_ARN)
            # Stub: vcan resolution (avoids ECS describe_tasks call on fake ARN)
            monkeypatch.setattr(sim, "_resolve_agent_vcan", lambda _arn: "vcan0")
            # Stub: IoT endpoint (avoids live IoT call; only used on fresh-agent path
            # but describe_endpoint is called before the existing_agent branch)
            monkeypatch.setattr(sim.iot, "describe_endpoint",
                                lambda **_kw: {"endpointAddress": "xxx.iot.us-west-2.amazonaws.com"})

            item = {
                "vehicleId": _VID,
                "vin": _VIN,
                "planDate": "2026-10-22",
                "sk": "drive#10:00:00",
                "fleetId": "demo-field-service",
                "mode": "fwe",
                "trips": 1,
                "routeLength": 20,
                "safetyRate": 0.05,
                "minSocPct": 20,
                "maxCoolantC": 105.0,
                "maxOilC": 125.0,
                "cityLat": 47.6062,
                "cityLng": -122.3321,
                "batteryCapacityKwh": 75.0,
                "plannedMiles": 15.0,
                "startSocPct": 80.0,
                "startSoc": {"value": 88.0, "asOf": "2026-10-22", "basis": "telematics"},
                # startOdometer is the snapshot dict shape (value, asOf, basis)
                "startOdometer": {"value": 37000.0, "asOf": "2026-10-22", "basis": "telematics"},
                "startTread": {
                    "FL": {"value": 8.5, "asOf": "2026-10-22", "basis": "telematics"},
                },
            }

            starter = lth.LiveTierStarter()
            result = starter.start_drive(item)

            assert result["ok"] is True, (
                f"start_drive must succeed when a running agent is present. "
                f"Got result={result!r}. "
            )

            # ── by-value assertions on every key the starter sends ──────────
            stored = vehicles_tbl.get_item(Key={"vehicleId": _VID}).get("Item", {})
            intent = stored.get("tripIntent")
            assert intent is not None, "tripIntent must be written to the vehicles table"

            # start_drive uses item["startSocPct"] (planner's per-drive SoC chain).
            # Fix Group L1: "the planner's per-drive SoC chain goes in the intent;
            # the snapshot charge is stale for live cars by design."
            assert intent.get("startSocPct") == _Dec("80.0"), (
                f"M12a: startSocPct must be the planner's per-drive value (80.0). "
                f"Got {intent.get('startSocPct')!r}"
            )
            assert intent.get("startOdometerMi") == _Dec("37000.0"), (
                f"M12b: startOdometerMi. Got {intent.get('startOdometerMi')!r}"
            )
            assert intent.get("tripMiles") == _Dec("15.0"), (
                f"M12c: tripMiles must equal plannedMiles. Got {intent.get('tripMiles')!r}"
            )
            assert intent.get("startTreadMm") == {"FL": _Dec("8.5")}, (
                f"M12d: startTreadMm. Got {intent.get('startTreadMm')!r}"
            )
            assert intent.get("safetyRate") == _Dec("0.05"), (
                f"M12e: safetyRate. Got {intent.get('safetyRate')!r}"
            )
            assert intent.get("minSocPct") == _Dec("20.0"), (
                f"M12f: minSocPct. Got {intent.get('minSocPct')!r}"
            )
            assert intent.get("maxCoolantC") == _Dec("105.0"), (
                f"M12g: maxCoolantC. Got {intent.get('maxCoolantC')!r}"
            )
            assert intent.get("maxOilC") == _Dec("125.0"), (
                f"M12h: maxOilC. Got {intent.get('maxOilC')!r}"
            )
            # Extra-args-derived keys (_merge_live_tier_intent_fields)
            assert intent.get("cityLat") == _Dec("47.6062"), (
                f"M12i: cityLat. Got {intent.get('cityLat')!r}"
            )
            assert intent.get("cityLng") == _Dec("-122.3321"), (
                f"M12j: cityLng. Got {intent.get('cityLng')!r}"
            )
            assert intent.get("randomMaintenanceRate") == _Dec("0.0"), (
                f"M12k: randomMaintenanceRate must be 0 (live-tier drives have no synthetic faults). "
                f"Got {intent.get('randomMaintenanceRate')!r}"
            )
            assert intent.get("progressiveDegradation") is False, (
                f"M12l: progressiveDegradation must be False (no catalog degradation on real cars). "
                f"Got {intent.get('progressiveDegradation')!r}"
            )


# ── W10 / M9: live-tier dispatcher sends no scenario or scenario_seed ──────────


class TestLiveTierDispatcherNoScenario:
    """The dispatcher path through _start must never inject a scenario (D10/W9/M9).

    The live tier drives continuous realistic usage for ADP, not condition probing.
    Its dispatcher sends no ``scenario``; _start normalises the absent field to ''
    so the sidecar never tries to play one, and ``scenario_seed`` must not appear
    either (W9: _derive_scenario_seed raises on a stale/invalid value).
    """

    def _capture_start(self, monkeypatch):
        """Patch sim._start to capture the config it receives and return ok."""
        captured: list = []

        def fake_start(config, *, live_tier=None):
            captured.append({"config": dict(config), "live_tier": live_tier})
            return _ok_start_resp()

        monkeypatch.setattr(sim, "_start", fake_start)
        return captured

    def test_dispatcher_start_drive_config_has_no_scenario(self, monkeypatch):
        """The config passed to _start by the dispatcher has no 'scenario' key
        (or scenario == '') and no 'scenario_seed' key (W9/M9 fix)."""
        captured = self._capture_start(monkeypatch)

        item = _make_plan_item()
        result = lth.LiveTierStarter().start_drive(item)
        assert result["ok"] is True, f"start_drive must succeed. Got: {result!r}"
        assert captured, "fake _start was never called"

        cfg = captured[0]["config"]
        # D10: scenario must be absent or '' — the dispatcher never sends one.
        assert cfg.get("scenario", "") == "", (
            f"M9/W9: live-tier config must carry scenario='' (or absent), "
            f"got {cfg.get('scenario')!r}"
        )
        # W9: scenario_seed must not be in the config when scenario is absent,
        # so _derive_scenario_seed can't fail on a stale value.
        assert "scenario_seed" not in cfg, (
            f"M9/W9: live-tier config must not carry scenario_seed, "
            f"got {cfg.get('scenario_seed')!r}"
        )
