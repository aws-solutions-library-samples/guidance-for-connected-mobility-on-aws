"""Tests for the live_tier keyword argument on _start and _agent_start.

Tasks 6.3/6.4:
  - _handle with live_tier in the HTTP body never passes it to _start/_agent_start
  - _start(live_tier=...) adds cms:tier and LivePlanItem tags + validated extra_args
  - disallowed extra_args flag → 400, no RunTask
  - _agent_start(live_tier=...) writes the simulations row (agentTaskArn)
  - without live_tier, no row written and no extra tags
  - AST invariant: _handle never passes live_tier to _start or _agent_start

Run:
    cd services/simulation
    ../../.venv/bin/python -m pytest lambda/test_live_tier_start_kwarg.py -v
"""
from __future__ import annotations

import ast
import json
import os
import sys
from unittest.mock import MagicMock, call

import pytest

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

LIVE_TIER = {"plan_item": "plan-abc-123"}
TASK_ARN = "arn:aws:ecs:us-west-2:111:task/cl/worker-live"
AGENT_TASK_ARN = "arn:aws:ecs:us-west-2:111:task/cl/agent-live"


# ── Fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture
def fake_ecs(monkeypatch):
    mock = MagicMock()
    mock.run_task.return_value = {"tasks": [{"taskArn": TASK_ARN}]}
    monkeypatch.setattr(sl, "ecs", mock)
    return mock


@pytest.fixture
def fake_sim_table(monkeypatch):
    table = MagicMock()
    monkeypatch.setattr(sl, "SIM_TABLE", table)
    return table


def _wire_fargate(monkeypatch, fake_ecs, fake_sim_table):
    """Wire the minimal mocks for the FARGATE / mqtt_direct _start path."""
    fake_ecs.run_task.return_value = {"tasks": [{"taskArn": TASK_ARN}]}
    # resolve_vins_to_fleets is called by _authorize_per_vin, but we call _start directly
    monkeypatch.setattr(sl, "_resolve_assigned_driver", lambda vid: None)
    # Stub DDB Table factory so vehicle lookups return empty (no fuelType needed)
    original = sl.ddb.Table
    monkeypatch.setattr(
        sl.ddb, "Table",
        lambda name: MagicMock(**{"get_item.return_value": {"Item": {}}})
    )


def _wire_agent_start(monkeypatch, mock_ecs):
    """Wire minimal mocks for _agent_start (Fargate / fwe-agent path)."""
    mock_ecs.run_task.return_value = {"tasks": [{"taskArn": AGENT_TASK_ARN}]}
    mock_ecs.list_tasks.return_value = {"taskArns": []}
    mock_ecs.list_container_instances.return_value = {"containerInstanceArns": ["arn:ci"]}
    mock_ecs.describe_container_instances.return_value = {
        "containerInstances": [{"agentConnected": True, "containerInstanceArn": "arn:ci",
                                 "ec2InstanceId": "i-aabbccdd"}]
    }
    iot_mock = MagicMock()
    iot_mock.describe_endpoint.return_value = {"endpointAddress": "ep.iot.test"}
    monkeypatch.setattr(sl, "iot", iot_mock)

    cert_row = {
        "vehicleId": "VEH-TEST-001",
        "vin": "VINTEST0001",
        "thingName": "cms-test-thing",
        "certificateId": "certabc",
        "certificateArn": "arn:aws:iot:us-west-2:111:cert/certabc",
        "certSecretArn": "arn:aws:secretsmanager:us-west-2:111:secret:cms/test/cert/VEH-TEST-001-AbCd",
        "certSecretCertificateId": "certabc",
    }
    cert_table = MagicMock()
    cert_table.get_item.return_value = {"Item": cert_row}

    def _table(name):
        if "vehicle-certificates" in name:
            return cert_table
        if name.endswith("-storage-vehicles"):
            # A vehicle with a location: _agent_start refuses a start without one when
            # the request carries no coordinates (issues/2026-11-04-hand-started-agent-
            # idles-in-new-york/).
            return MagicMock(**{"get_item.return_value": {"Item": {
                "fleetId": "fleet-test", "locationId": "loc-test"}}})
        if name.endswith("-storage-fleet-locations"):
            return MagicMock(**{"get_item.return_value": {"Item": {
                "latitude": 45.49, "longitude": -122.66}}})
        return MagicMock(**{"get_item.return_value": {"Item": {}}})

    monkeypatch.setattr(sl.ddb, "Table", _table)


# ── 1. _handle with live_tier in HTTP body: no cms:tier tag, no extra_args ──


class TestHandleDoesNotPassLiveTier:
    """_handle parses the HTTP body but must never forward live_tier to _start."""

    def test_http_post_start_with_live_tier_body_produces_no_cms_tier_tag(
        self, fake_ecs, fake_sim_table, monkeypatch
    ):
        monkeypatch.setattr(sl, "_resolve_assigned_driver", lambda vid: None)
        monkeypatch.setattr(sl, "_authorize_per_vin", lambda *a, **kw: None)
        monkeypatch.setattr(sl.ddb, "Table",
                            lambda name: MagicMock(**{"get_item.return_value": {"Item": {}}}))

        body = json.dumps({
            "vehicles": [{"vehicleId": "MRDN0000000000014", "vin": "VIN001"}],
            "live_tier": {"plan_item": "plan-xyz"},
            "extra_args": ["--min-soc", "20"],
        })
        event = {
            "path": "/api/simulation/start",
            "httpMethod": "POST",
            "body": body,
            "requestContext": {"authorizer": {"claims": {"cognito:groups": "platform-admin"}}},
        }
        resp = sl._handle(event)
        # Should succeed (200) without the cms:tier tag
        assert resp["statusCode"] == 200

        all_tags = []
        for c in fake_ecs.run_task.call_args_list:
            all_tags.extend(c.kwargs.get("tags") or c[1].get("tags", []))
        cms_tier_tags = [t for t in all_tags if t.get("key") == "cms:tier"]
        assert cms_tier_tags == [], (
            "_handle must not pass live_tier to _start; found cms:tier tag"
        )
        # Confirm --min-soc is NOT in any command args either
        for c in fake_ecs.run_task.call_args_list:
            for co in (c.kwargs.get("overrides") or {}).get("containerOverrides", []):
                cmd = co.get("command") or []
                assert "--min-soc" not in cmd, (
                    "_handle must not pass extra_args from the body to _start"
                )


# ── 2. _start with live_tier: Fargate path tags + extra_args ────────────────


class TestStartWithLiveTierFargate:

    def test_live_tier_adds_cms_tier_and_plan_item_tags(
        self, fake_ecs, fake_sim_table, monkeypatch
    ):
        _wire_fargate(monkeypatch, fake_ecs, fake_sim_table)
        config = {"vehicles": [{"vehicleId": "MRDN0000000000014", "vin": "VIN001"}],
                  "mode": "mqtt_direct"}
        resp = sl._start(config, live_tier={"plan_item": "plan-001", "extra_args": []})
        assert resp["statusCode"] == 200

        tags = fake_ecs.run_task.call_args.kwargs.get("tags") or []
        keys = {t["key"]: t["value"] for t in tags}
        assert keys.get("cms:tier") == "live", "Expected cms:tier=live tag"
        assert keys.get("LivePlanItem") == "plan-001", "Expected LivePlanItem tag"

    def test_live_tier_appends_extra_args_to_command(
        self, fake_ecs, fake_sim_table, monkeypatch
    ):
        _wire_fargate(monkeypatch, fake_ecs, fake_sim_table)
        config = {"vehicles": [{"vehicleId": "MRDN0000000000014", "vin": "VIN001"}],
                  "mode": "mqtt_direct"}
        lt = {"plan_item": "p1", "extra_args": ["--min-soc", "25", "--no-progressive-degradation"]}
        resp = sl._start(config, live_tier=lt)
        assert resp["statusCode"] == 200

        cmd = None
        for co in fake_ecs.run_task.call_args.kwargs["overrides"]["containerOverrides"]:
            if co.get("command"):
                cmd = co["command"]
        assert cmd is not None
        assert "--min-soc" in cmd
        assert "25" in cmd
        assert "--no-progressive-degradation" in cmd

    def test_live_tier_simulations_row_has_source_and_plan_item(
        self, fake_ecs, fake_sim_table, monkeypatch
    ):
        _wire_fargate(monkeypatch, fake_ecs, fake_sim_table)
        config = {"vehicles": [{"vehicleId": "MRDN0000000000014", "vin": "VIN001"}],
                  "mode": "mqtt_direct"}
        resp = sl._start(config, live_tier={"plan_item": "plan-row-test", "extra_args": []})
        assert resp["statusCode"] == 200

        item = fake_sim_table.put_item.call_args.kwargs["Item"]
        assert item.get("source") == "live-tier"
        assert item.get("planItem") == "plan-row-test"

    def test_without_live_tier_no_extra_tags_or_source(
        self, fake_ecs, fake_sim_table, monkeypatch
    ):
        _wire_fargate(monkeypatch, fake_ecs, fake_sim_table)
        config = {"vehicles": [{"vehicleId": "MRDN0000000000014", "vin": "VIN001"}],
                  "mode": "mqtt_direct"}
        resp = sl._start(config)
        assert resp["statusCode"] == 200

        tags = fake_ecs.run_task.call_args.kwargs.get("tags") or []
        keys = {t["key"] for t in tags}
        assert "cms:tier" not in keys
        assert "LivePlanItem" not in keys

        item = fake_sim_table.put_item.call_args.kwargs["Item"]
        assert "source" not in item
        assert "planItem" not in item


# ── 3. Disallowed flag → 400, no RunTask ─────────────────────────────────────


class TestValidateLiveTierExtraArgs:

    def test_disallowed_flag_returns_400_before_any_run_task(
        self, fake_ecs, fake_sim_table, monkeypatch
    ):
        _wire_fargate(monkeypatch, fake_ecs, fake_sim_table)
        config = {"vehicles": [{"vehicleId": "MRDN0000000000014", "vin": "VIN001"}],
                  "mode": "mqtt_direct"}
        lt = {"plan_item": "p1", "extra_args": ["--rm", "-rf", "/"]}
        resp = sl._start(config, live_tier=lt)
        assert resp["statusCode"] == 400
        fake_ecs.run_task.assert_not_called()

    def test_double_dash_wildcard_disallowed(
        self, fake_ecs, fake_sim_table, monkeypatch
    ):
        """Any '--' prefixed flag not in the allowlist is refused."""
        _wire_fargate(monkeypatch, fake_ecs, fake_sim_table)
        config = {"mode": "mqtt_direct"}
        lt = {"plan_item": "p1", "extra_args": ["--some-new-flag", "value"]}
        resp = sl._start(config, live_tier=lt)
        assert resp["statusCode"] == 400
        fake_ecs.run_task.assert_not_called()

    def test_min_soc_out_of_range_returns_400(
        self, fake_ecs, fake_sim_table, monkeypatch
    ):
        _wire_fargate(monkeypatch, fake_ecs, fake_sim_table)
        config = {"mode": "mqtt_direct"}
        lt = {"plan_item": "p1", "extra_args": ["--min-soc", "5"]}
        resp = sl._start(config, live_tier=lt)
        assert resp["statusCode"] == 400
        fake_ecs.run_task.assert_not_called()

    def test_valid_extra_args_accepted(
        self, fake_ecs, fake_sim_table, monkeypatch
    ):
        _wire_fargate(monkeypatch, fake_ecs, fake_sim_table)
        config = {"mode": "mqtt_direct"}
        lt = {"plan_item": "p1",
              "extra_args": ["--min-soc", "20", "--start-soc", "80",
                             "--no-progressive-degradation"]}
        resp = sl._start(config, live_tier=lt)
        assert resp["statusCode"] == 200


# ── 4. _agent_start with live_tier: writes simulations row with agentTaskArn ─


class TestAgentStartWithLiveTier:

    def test_live_tier_writes_simulations_row_with_agent_task_arn(
        self, fake_ecs, fake_sim_table, monkeypatch
    ):
        _wire_agent_start(monkeypatch, fake_ecs)
        config = {"vin": "VINTEST0001", "vehicleId": "VEH-TEST-001"}
        resp = sl._agent_start(config, live_tier={"plan_item": "plan-agent"})
        assert resp["statusCode"] == 200

        fake_sim_table.put_item.assert_called_once()
        item = fake_sim_table.put_item.call_args.kwargs["Item"]
        assert item["agentTaskArn"] == AGENT_TASK_ARN
        assert item["taskArn"] == AGENT_TASK_ARN
        assert item["source"] == "live-tier"
        assert item["planItem"] == "plan-agent"
        assert item["status"] == "running"
        assert item["simulationId"].startswith("live-agent-VINTEST0001-")

    def test_live_tier_adds_tags_to_agent_run_task(
        self, fake_ecs, fake_sim_table, monkeypatch
    ):
        _wire_agent_start(monkeypatch, fake_ecs)
        config = {"vin": "VINTEST0001", "vehicleId": "VEH-TEST-001"}
        sl._agent_start(config, live_tier={"plan_item": "plan-tag-test"})

        tags = fake_ecs.run_task.call_args.kwargs.get("tags") or []
        keys = {t["key"]: t["value"] for t in tags}
        assert keys.get("cms:tier") == "live"
        assert keys.get("LivePlanItem") == "plan-tag-test"

    def test_without_live_tier_no_simulations_row_written(
        self, fake_ecs, fake_sim_table, monkeypatch
    ):
        _wire_agent_start(monkeypatch, fake_ecs)
        config = {"vin": "VINTEST0001", "vehicleId": "VEH-TEST-001"}
        resp = sl._agent_start(config)
        assert resp["statusCode"] == 200
        fake_sim_table.put_item.assert_not_called()

    def test_without_live_tier_no_cms_tier_tag(
        self, fake_ecs, fake_sim_table, monkeypatch
    ):
        _wire_agent_start(monkeypatch, fake_ecs)
        config = {"vin": "VINTEST0001", "vehicleId": "VEH-TEST-001"}
        sl._agent_start(config)
        tags = fake_ecs.run_task.call_args.kwargs.get("tags") or []
        assert not any(t.get("key") == "cms:tier" for t in tags)


# ── 5. AST invariant: _handle never passes live_tier to _start/_agent_start ──


class TestHandleNeverPassesLiveTierViaAST:
    """Static proof that _handle's call sites for _start and _agent_start
    never pass live_tier as a keyword argument.

    Mutation M-handle: inject `live_tier=...` into _handle's call → AST test fails.
    """

    def test_no_live_tier_kwarg_in_handle_dispatch_calls(self):
        src_path = os.path.join(HERE, "simulation_lambda.py")
        tree = ast.parse(open(src_path).read())

        handle_fn = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_handle":
                handle_fn = node
                break
        assert handle_fn is not None, "_handle function not found in AST"

        forbidden = {"_start", "_agent_start"}
        for node in ast.walk(handle_fn):
            if not isinstance(node, (ast.Call,)):
                continue
            fn_name = None
            if isinstance(node.func, ast.Name):
                fn_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                fn_name = node.func.attr
            if fn_name not in forbidden:
                continue
            kw_names = [kw.arg for kw in node.keywords]
            assert "live_tier" not in kw_names, (
                f"_handle calls {fn_name}(..., live_tier=...) at line {node.lineno}; "
                "the HTTP path must never pass live_tier"
            )



# ── 5. FWE warm-agent with live_tier: intent written, no 409 ─────────────────

class TestFweWarmAgentLiveTierRefused:
    """B-C3 fixed: the FWE warm-agent reuse path now carries per-trip live fields
    (safety rate, SoC floor, charge plan, city coords) in the tripIntent.  A
    running agent + live_tier returns 200 (intent written).
    A live_tier drive with NO running agent returns 503 (retryable).
    Without live_tier the warm path still returns 200 unchanged."""

    VIN = "1FMCU0GD0JUC99999"
    VEHICLE_ID = "VEH-WARM-LT-001"
    AGENT_ARN = "arn:aws:ecs:us-west-2:111:task/cl/agent-warm-001"

    def _wire(self, monkeypatch, fake_ecs, fake_sim_table):
        iot_mock = MagicMock()
        iot_mock.describe_endpoint.return_value = {"endpointAddress": "ep.iot.test"}
        monkeypatch.setattr(sl, "iot", iot_mock)

        camp = MagicMock()
        camp.query.return_value = {"Items": [{"status": "RUNNING", "targetArn": "vehicle:STUB-VIN", "signalsToCollect": [1]}]}
        cert_row = {
            "certificateId": "cert-warm-001",
            "certificateArn": "arn:aws:iot:us-west-2:111:cert/cert-warm-001",
            "certSecretArn": "arn:aws:secretsmanager:us-west-2:111:secret:cms/test/cert/VEH-WARM-LT-001-AbCd",
            "certSecretCertificateId": "cert-warm-001",
            "vin": self.VIN,
        }
        cert = MagicMock()
        cert.get_item.return_value = {"Item": cert_row}
        veh = MagicMock()
        veh.get_item.return_value = {"Item": {}}

        def _table(name):
            if name.endswith("-campaigns"):
                return camp
            if "vehicle-certificates" in name:
                return cert
            return veh

        monkeypatch.setattr(sl.ddb, "Table", _table)

        fake_ecs.list_tasks.return_value = {"taskArns": [self.AGENT_ARN]}
        fake_ecs.describe_tasks.return_value = {
            "tasks": [{
                "taskArn": self.AGENT_ARN,
                "taskDefinitionArn": "arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:1",
                "lastStatus": "RUNNING",
                "overrides": {"containerOverrides": [
                    {"name": "fwe-agent", "environment": [
                        {"name": "VEHICLE_NAME", "value": self.VIN},
                        {"name": "CAN_BUS0", "value": "vcan2"},
                    ]},
                ]},
            }]
        }
        return veh

    def test_live_tier_with_running_agent_writes_intent_and_returns_200(
        self, monkeypatch, fake_ecs, fake_sim_table
    ):
        """Fix Group L1 / S-C1: running agent + live_tier now writes the tripIntent
        (every per-drive field) and returns 200. The 409 guard is removed."""
        veh = self._wire(monkeypatch, fake_ecs, fake_sim_table)
        fake_sim_table.put_item.return_value = {}
        config = {
            "mode": "fwe",
            "vehicles": [{"vin": self.VIN, "vehicleId": self.VEHICLE_ID}],
            # Per-drive fields that live_tier_handlers.start_drive puts in config:
            "safetyRate": 0.05,
            "startSocPct": 72.0,
            "startOdometerMi": 41350.0,
            "tripMiles": 18.2,
            "minSocPct": 20.0,
        }
        live_tier = {
            "plan_item": "2026-10-24#VEH-WARM-LT-001#001",
            "extra_args": [
                "--city-lat", "37.3382",
                "--city-lng", "-121.8863",
                "--random-maintenance-rate", "0",
                "--no-progressive-degradation",
                "--exit-after-trips",
            ],
        }
        resp = sl._start(config, live_tier=live_tier)
        assert resp["statusCode"] == 200, (
            f"Expected 200 for live_tier + running agent; got {resp['statusCode']}: "
            f"{resp.get('body')}"
        )
        # Intent must be written on the vehicles table (update_item)
        assert veh.update_item.called, "tripIntent must be written to the vehicles table"
        # Agent must not be (re-)launched
        fake_ecs.run_task.assert_not_called()
        # SIM_TABLE row must be created
        fake_sim_table.put_item.assert_called_once()
        # Check that the intent map contains every per-drive field, by value.
        update_kwargs = veh.update_item.call_args.kwargs
        intent_map = (
            update_kwargs.get("ExpressionAttributeValues", {}).get(":i", {})
        )
        assert intent_map, f"Expected :i in ExpressionAttributeValues, got {update_kwargs}"
        from decimal import Decimal
        # Core per-drive fields written from config
        assert intent_map.get("safetyRate") == Decimal("0.05"), intent_map.get("safetyRate")
        assert intent_map.get("startSocPct") == Decimal("72.0"), intent_map.get("startSocPct")
        assert intent_map.get("startOdometerMi") == Decimal("41350.0"), intent_map.get("startOdometerMi")
        assert intent_map.get("tripMiles") == Decimal("18.2"), intent_map.get("tripMiles")
        assert intent_map.get("minSocPct") == Decimal("20.0"), intent_map.get("minSocPct")
        # Fields extracted from live_tier.extra_args
        assert intent_map.get("cityLat") is not None, "cityLat must be in intent"
        assert abs(float(intent_map.get("cityLat", 0)) - 37.3382) < 0.001, intent_map.get("cityLat")
        assert intent_map.get("cityLng") is not None, "cityLng must be in intent"
        assert intent_map.get("randomMaintenanceRate") == Decimal("0"), intent_map.get("randomMaintenanceRate")
        assert intent_map.get("progressiveDegradation") == False, intent_map.get("progressiveDegradation")

    def test_live_tier_with_no_running_agent_returns_503(
        self, monkeypatch, fake_ecs, fake_sim_table
    ):
        """Fix Group L1 / S-C1: live_tier + mode=fwe + no running agent → 503 (retryable).
        The dispatcher should call ensure_agent before the drive; if no agent is found
        the drive must not start an uncounted agent."""
        # Wire WITHOUT an agent task (empty taskArns)
        self._wire(monkeypatch, fake_ecs, fake_sim_table)
        fake_ecs.list_tasks.return_value = {"taskArns": []}  # no running agent
        fake_ecs.describe_tasks.return_value = {"tasks": []}
        config = {
            "mode": "fwe",
            "vehicles": [{"vin": self.VIN, "vehicleId": self.VEHICLE_ID}],
        }
        live_tier = {"plan_item": "2026-10-24#VEH-WARM-LT-001#001", "extra_args": []}
        resp = sl._start(config, live_tier=live_tier)
        assert resp["statusCode"] == 503, (
            f"Expected 503 for live_tier + no agent; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "live_tier_fwe_agent_not_running"
        assert body.get("retryable") is True
        # No agent must be launched and no intent written
        fake_ecs.run_task.assert_not_called()
        fake_sim_table.put_item.assert_not_called()

    def test_without_live_tier_warm_path_still_returns_200(
        self, monkeypatch, fake_ecs, fake_sim_table
    ):
        """Without live_tier the warm-agent path is unchanged → 200."""
        self._wire(monkeypatch, fake_ecs, fake_sim_table)
        fake_sim_table.put_item.return_value = {}
        config = {
            "mode": "fwe",
            "vehicles": [{"vin": self.VIN, "vehicleId": self.VEHICLE_ID}],
        }
        resp = sl._start(config)
        assert resp["statusCode"] == 200, (
            f"Without live_tier the warm path must still return 200; got {resp['statusCode']}"
        )
        fake_sim_table.put_item.assert_called_once()


# ── 6. LIVE_TIER_STARTED_BY constant equality ─────────────────────────────────

def test_started_by_constants_are_equal():
    """simulation_lambda.LIVE_TIER_STARTED_BY must equal planner.LIVE_TIER_STARTED_BY.

    The planner counts running agents as n_non_live_tier only when their
    startedBy field differs from this value, so the two constants being equal
    is a correctness requirement: if they diverge, the planner double-counts
    its own live-tier agents against tomorrow's cluster quota.

    Pins both sides by value so a rename in either file breaks this test.
    """
    import sys, os
    # Import the planner from the live_tier package
    live_tier_path = os.path.join(
        os.path.dirname(__file__), '..', 'live_tier'
    )
    if live_tier_path not in sys.path:
        sys.path.insert(0, live_tier_path)
    import planner as _planner
    assert sl.LIVE_TIER_STARTED_BY == "cms-live-tier"
    assert sl.LIVE_TIER_STARTED_BY == _planner.LIVE_TIER_STARTED_BY, (
        f"simulation_lambda.LIVE_TIER_STARTED_BY={sl.LIVE_TIER_STARTED_BY!r} "
        f"!= planner.LIVE_TIER_STARTED_BY={_planner.LIVE_TIER_STARTED_BY!r}"
    )
