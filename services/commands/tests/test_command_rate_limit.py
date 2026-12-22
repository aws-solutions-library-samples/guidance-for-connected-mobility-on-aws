"""Tests for command_rate_limit.py and its integration with commands_lambda.

Design (brief § Tests):
  consume: limit-th call allowed, limit+1 refused with right retry_after;
           new window resets; expiresAt written; non-conditional ClientError
           raises RateLimitUnavailable.
  handler (real moto table): for each of the four send paths — control succeeds,
           over per-car limit → 429 vehicle; driver-self leg; off-fleet caller
           spends no car budget; per-caller limit across different cars;
           count-once for request_stored_data_upload; table unset → 503;
           DynamoDB error → 503.

Run:
  cd services/commands
  env -u AWS_PROFILE -u AWS_SESSION_TOKEN \\
      AWS_ACCESS_KEY_ID=testing AWS_SECRET_ACCESS_KEY=testing \\
      AWS_DEFAULT_REGION=us-west-2 PYTHONDONTWRITEBYTECODE=1 \\
      ../../deployment/.venv/bin/python \\
      -m pytest tests/test_command_rate_limit.py -q -p no:cacheprovider
"""
from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
import time
from decimal import Decimal
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

# ── Region / stage ────────────────────────────────────────────────────────────
_STAGE = "test"
_REGION = "us-west-2"
_RL_TABLE_NAME = "cms-test-command-rate-limit"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"
_VEHICLES_TABLE = f"cms-{_STAGE}-storage-vehicles"
_DRIVERS_TABLE = f"cms-{_STAGE}-storage-drivers"
_ENROLLMENT_TABLE = f"cms-{_STAGE}-fleet-enrollment"
_LKS_STATE_TEMPLATES_TABLE = f"cms-{_STAGE}-state-templates"
_LKS_VEHICLE_STATE_TABLE = f"cms-{_STAGE}-lks-vehicle-state"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE
os.environ.setdefault("FLEET_ENROLLMENT_TABLE_NAME", _ENROLLMENT_TABLE)

# Vehicle / VIN constants
_VIN = "1HGBH41JXMN109186"
_VIN2 = "2HGBH41JXMN109187"
_VEHICLE_ID = "veh-rl-001"
_VEHICLE_ID2 = "veh-rl-002"
_DRIVER_ID = "DRV-RL-001"

# Fixed mid-window timestamp for time-sensitive tests.  Window size = 60 s;
# window starting at 1_000_020, mid-point at 1_000_030.  Using a fixed value
# avoids ~0.4% flakiness when a window boundary falls between warm-up calls
# and the asserted call.
_FIXED_NOW = 1_000_030.0

# ── real_limiter marker fixture ───────────────────────────────────────────────
# Declaring this in a test's fixtures causes conftest.py's autouse
# _bypass_rate_limiter to yield without patching — the real code runs.

@pytest.fixture
def real_limiter():
    """Opt-out marker: conftest detects this name and skips the bypass patch."""
    pass


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_rl_table(ddb_client):
    ddb_client.create_table(
        TableName=_RL_TABLE_NAME,
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    return boto3.resource("dynamodb", region_name=_REGION).Table(_RL_TABLE_NAME)


def _make_commands_table(ddb_client):
    ddb_client.create_table(
        TableName=_COMMANDS_TABLE,
        KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "commandId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )


def _make_vehicles_table(ddb_client, ddb_resource, items):
    try:
        ddb_client.create_table(
            TableName=_VEHICLES_TABLE,
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
    except Exception:
        pass
    tbl = ddb_resource.Table(_VEHICLES_TABLE)
    for item in items:
        tbl.put_item(Item=item)


def _make_drivers_table(ddb_client, ddb_resource, items):
    ddb_client.create_table(
        TableName=_DRIVERS_TABLE,
        KeySchema=[{"AttributeName": "driverId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "driverId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    tbl = ddb_resource.Table(_DRIVERS_TABLE)
    for item in items:
        tbl.put_item(Item=item)


def _make_fleet_enrollment_table(ddb_client):
    """Create fleet enrollment table so resolve_vins_to_fleets doesn't raise."""
    try:
        ddb_client.create_table(
            TableName=_ENROLLMENT_TABLE,
            KeySchema=[{"AttributeName": "enrollmentId", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "enrollmentId", "AttributeType": "S"},
                {"AttributeName": "vehicleId", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "vehicleId-index",
                "KeySchema": [{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            }],
            BillingMode="PAY_PER_REQUEST",
        )
    except Exception:
        pass


def _enroll_vehicle(ddb_resource, vehicle_id: str, fleet_id: str) -> None:
    """Add an enrollment record linking *vehicle_id* to *fleet_id*.

    Required so that _authorize_per_vin can resolve the fleet for fleet-operator
    callers — without it, the operator gets 404 (unresolved) instead of 403
    (off-fleet), which makes the status assertion loose.
    """
    ddb_resource.Table(_ENROLLMENT_TABLE).put_item(Item={
        "enrollmentId": f"enroll-{vehicle_id}",
        "vehicleId": vehicle_id,
        "fleetId": fleet_id,
    })


def _make_lks_tables(ddb_client):
    for name, pk, sk in [
        (_LKS_STATE_TEMPLATES_TABLE, "pk", "sk"),
        (_LKS_VEHICLE_STATE_TABLE, "vin", "sk"),
    ]:
        try:
            schema = [{"AttributeName": pk, "KeyType": "HASH"}]
            attr = [{"AttributeName": pk, "AttributeType": "S"}]
            if sk:
                schema.append({"AttributeName": sk, "KeyType": "RANGE"})
                attr.append({"AttributeName": sk, "AttributeType": "S"})
            ddb_client.create_table(
                TableName=name,
                KeySchema=schema,
                AttributeDefinitions=attr,
                BillingMode="PAY_PER_REQUEST",
            )
        except Exception:
            pass


def _reload_lambda():
    sys.modules.pop("commands_lambda", None)
    import commands_lambda as mod
    importlib.reload(mod)
    mod.iot_data = MagicMock()
    return mod


def _admin_claims(sub="sub-admin-001"):
    return {
        "cognito:groups": "platform-admin",
        "email": "admin@example.com",
        "custom:fleetIds": "",
        "sub": sub,
    }


def _op_claims(fleet_id="fleet-rl-01", sub="sub-op-001"):
    return {
        "cognito:groups": "fleet-operator",
        "email": "op@example.com",
        "custom:fleetIds": fleet_id,
        "sub": sub,
    }


def _op2_claims(fleet_id="fleet-other", sub="sub-op-002"):
    return {
        "cognito:groups": "fleet-operator",
        "email": "op2@example.com",
        "custom:fleetIds": fleet_id,
        "sub": sub,
    }


def _driver_claims(driver_id=_DRIVER_ID):
    return {
        "custom:driverId": driver_id,
        "custom:isDriver": "true",
        "email": "driver@example.com",
    }


def _post_event(vehicle_id, body, claims):
    return {
        "httpMethod": "POST",
        "path": f"/api/commands/{vehicle_id}",
        "body": json.dumps(body),
        "queryStringParameters": None,
        "requestContext": {"authorizer": {"claims": claims}},
    }


def _cmd_count(ddb_resource):
    """Return number of rows in COMMANDS_TABLE (scan)."""
    resp = ddb_resource.Table(_COMMANDS_TABLE).scan()
    return resp.get("Count", 0)


def _counter_value(rl_table, key, window_s, now_s):
    """Read the current counter from the rate-limit table for introspection."""
    window_start = int(now_s) // window_s * window_s
    pk = f"{key}#{window_start}"
    item = rl_table.get_item(Key={"pk": pk}).get("Item") or {}
    v = item.get("count", 0)
    return int(v)


# ═══════════════════════════════════════════════════════════════════════════════
# Section 1: command_rate_limit.consume() unit tests (moto)
# ═══════════════════════════════════════════════════════════════════════════════

class TestConsume:
    @pytest.fixture
    def rl_table(self, real_limiter):
        with mock_aws():
            ddb_client = boto3.client("dynamodb", region_name=_REGION)
            table = _make_rl_table(ddb_client)
            yield table

    def test_limit_th_call_allowed(self, rl_table):
        import command_rate_limit as rl
        limit = 3
        window_s = 60
        now_s = 1_000_000.0
        for i in range(limit):
            allowed, retry = rl.consume(rl_table, "caller#sub#x", limit, window_s, now_s)
            assert allowed is True, f"call {i+1} should be allowed"
            assert retry == 0

    def test_limit_plus_one_refused_with_correct_retry_after(self, rl_table):
        import command_rate_limit as rl
        limit = 3
        window_s = 60
        now_s = 1_000_030.5  # 30.5s into a 60s window
        for _ in range(limit):
            rl.consume(rl_table, "vehicle#VIN1", limit, window_s, now_s)
        allowed, retry = rl.consume(rl_table, "vehicle#VIN1", limit, window_s, now_s)
        assert allowed is False, "call after limit should be refused"
        # window_start = 1_000_020; end = 1_000_080; floor(now_s) = 1_000_030 → 50 s left
        assert retry == 50, f"retry_after should be 50 s to end of window, got {retry}"
        assert retry >= 1

    def test_new_window_resets_counter(self, rl_table):
        import command_rate_limit as rl
        limit = 2
        window_s = 60
        now_s = 1_000_000.0
        # fill window 0
        for _ in range(limit):
            rl.consume(rl_table, "vehicle#VIN2", limit, window_s, now_s)
        # one beyond — refused
        allowed, _ = rl.consume(rl_table, "vehicle#VIN2", limit, window_s, now_s)
        assert allowed is False
        # advance to next window
        now_s2 = now_s + window_s
        allowed2, retry2 = rl.consume(rl_table, "vehicle#VIN2", limit, window_s, now_s2)
        assert allowed2 is True, "new window should reset counter"
        assert retry2 == 0

    def test_expires_at_written(self, rl_table):
        import command_rate_limit as rl
        window_s = 60
        now_s = 1_000_030.0
        rl.consume(rl_table, "caller#sub#y", 10, window_s, now_s)
        window_start = int(now_s) // window_s * window_s
        pk = f"caller#sub#y#{window_start}"
        item = rl_table.get_item(Key={"pk": pk}).get("Item") or {}
        expected = window_start + 2 * window_s
        assert int(item.get("expiresAt", 0)) == expected, \
            f"expiresAt should be {expected}, got {item.get('expiresAt')}"

    def test_non_conditional_client_error_raises_rate_limit_unavailable(self, rl_table):
        import command_rate_limit as rl
        from botocore.exceptions import ClientError
        bad_table = MagicMock()
        bad_table.update_item.side_effect = ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": ""}},
            "UpdateItem",
        )
        with pytest.raises(rl.RateLimitUnavailable):
            rl.consume(bad_table, "vehicle#VIN3", 10, 60, 1_000_000.0)


# ═══════════════════════════════════════════════════════════════════════════════
# Section 2: handler integration tests — four send paths
# All use small limits (per_vehicle=2, per_caller=3) to keep request count low.
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def cl_basic(real_limiter, resolving_manifest_store):
    """commands_lambda + moto DynamoDB with rate-limit table and vehicle tables.

    Enhancements vs original:
    - Enrolls _VEHICLE_ID in fleet-rl-01 so off-fleet callers (fleet-other)
      get a deterministic 403, not a 404 (unresolved vehicle).
    - Freezes commands_lambda.time.time to _FIXED_NOW (mid-window) so window
      boundary flakiness cannot occur.
    """
    old_env = {}
    env_vars = {
        "COMMAND_RATE_LIMIT_TABLE": _RL_TABLE_NAME,
        "COMMAND_RATE_LIMIT_PER_VEHICLE": "2",
        "COMMAND_RATE_LIMIT_PER_CALLER": "3",
        "COMMAND_RATE_LIMIT_WINDOW_SECONDS": "60",
        "DRIVERS_TABLE": _DRIVERS_TABLE,
        "STATE_TEMPLATES_TABLE": _LKS_STATE_TEMPLATES_TABLE,
        "LKS_VEHICLE_STATE_TABLE": _LKS_VEHICLE_STATE_TABLE,
        "LKS_SETTINGS_JSON": json.dumps({
            "watchMaxSeconds": 3600, "checkinStaleSeconds": 360, "commandTimeoutMs": 10000
        }),
    }
    for k, v in env_vars.items():
        old_env[k] = os.environ.get(k)
        os.environ[k] = v

    with mock_aws():
        ddb_client = boto3.client("dynamodb", region_name=_REGION)
        ddb_resource = boto3.resource("dynamodb", region_name=_REGION)

        _make_rl_table(ddb_client)
        _make_commands_table(ddb_client)
        _make_vehicles_table(ddb_client, ddb_resource, [
            {"vehicleId": _VEHICLE_ID, "vin": _VIN,
             "dataSource": "vehicle-telemetry", "fuelType": "gasoline"},
            {"vehicleId": _VEHICLE_ID2, "vin": _VIN2,
             "dataSource": "vehicle-telemetry", "fuelType": "gasoline"},
        ])
        _make_drivers_table(ddb_client, ddb_resource, [
            {"driverId": _DRIVER_ID, "assignedVehicleId": _VEHICLE_ID, "status": "ACTIVE",
             "fleetId": "fleet-rl-01"},
        ])
        _make_lks_tables(ddb_client)
        _make_fleet_enrollment_table(ddb_client)
        # Enroll _VEHICLE_ID in fleet-rl-01 so off-fleet operators (fleet-other)
        # get 403 Forbidden, not 404 (unresolved).
        _enroll_vehicle(ddb_resource, _VEHICLE_ID, "fleet-rl-01")

        mod = _reload_lambda()
        # Every car resolves to a published manifest (D3: unresolved → 409, tested elsewhere).
        mod._manifest_store = resolving_manifest_store
        # Freeze time to a fixed mid-window value to avoid ~0.4% boundary flakiness.
        with patch.object(mod.time, "time", return_value=_FIXED_NOW):
            yield mod, ddb_resource

    for k, v in old_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


# ── _send_command path (actuator, non-driver-self) ────────────────────────────

class TestSendCommandPerCarLimit:
    def test_control_under_limit_publishes_once(self, cl_basic):
        mod, ddb_resource = cl_basic
        resp = mod.handler(_post_event(
            _VEHICLE_ID,
            {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
            _admin_claims(),
        ), None)
        assert resp["statusCode"] == 200, resp
        assert mod.iot_data.publish.call_count >= 1

    def test_over_per_car_limit_returns_429_vehicle(self, cl_basic):
        mod, ddb_resource = cl_basic
        # exhaust limit (per_vehicle=2)
        for _ in range(2):
            mod.handler(_post_event(
                _VEHICLE_ID,
                {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
                _admin_claims(),
            ), None)
        mod.iot_data.reset_mock()
        before_count = _cmd_count(ddb_resource)

        resp = mod.handler(_post_event(
            _VEHICLE_ID,
            {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
            _admin_claims(),
        ), None)

        assert resp["statusCode"] == 429, resp
        body = json.loads(resp["body"])
        assert body["scope"] == "vehicle"
        assert "retry_after_s" in body
        assert int(body["retry_after_s"]) >= 1
        assert "Retry-After" in resp["headers"]
        assert resp["headers"]["Retry-After"] == str(body["retry_after_s"])
        assert resp["headers"].get("Access-Control-Allow-Origin") == "*", \
            "429 must include CORS headers so the browser can read the response"
        # publish not called, no new command row
        mod.iot_data.publish.assert_not_called()
        assert _cmd_count(ddb_resource) == before_count


# ── _send_sovd_command path ───────────────────────────────────────────────────

class TestSendSovdPerCarLimit:
    def test_control_under_limit_publishes(self, cl_basic):
        mod, _ = cl_basic
        resp = mod.handler(_post_event(
            _VEHICLE_ID,
            {"command_type": "read_dtcs", "components": ["ECM"]},
            _admin_claims(),
        ), None)
        assert resp["statusCode"] == 200, resp
        assert mod.iot_data.publish.call_count == 1

    def test_over_per_car_limit_returns_429_vehicle(self, cl_basic):
        mod, ddb_resource = cl_basic
        for _ in range(2):
            mod.handler(_post_event(
                _VEHICLE_ID,
                {"command_type": "read_dtcs", "components": ["ECM"]},
                _admin_claims(),
            ), None)
        mod.iot_data.reset_mock()
        before_count = _cmd_count(ddb_resource)

        resp = mod.handler(_post_event(
            _VEHICLE_ID,
            {"command_type": "read_dtcs", "components": ["ECM"]},
            _admin_claims(),
        ), None)

        assert resp["statusCode"] == 429, resp
        body = json.loads(resp["body"])
        assert body["scope"] == "vehicle"
        assert "Retry-After" in resp["headers"]
        mod.iot_data.publish.assert_not_called()
        assert _cmd_count(ddb_resource) == before_count


# ── _send_state_template_command path (mocked prepare) ───────────────────────

class TestSendStateTemplatePerCarLimit:
    @pytest.fixture
    def _prepared_result(self):
        import state_template_command as stc
        return stc.Prepared(
            payload=b"\x00\x01\x02",
            topic=f"cms/commands/things/{_VIN}/executions/cmd-abc/request/protobuf",
            command_row={
                "commandId": "cmd-abc",
                "vehicleId": _VEHICLE_ID,
                "commandType": "state_template",
            },
            session_update={
                "Key": {"vin": _VIN, "sk": "SESSION#vehicle-status"},
                "UpdateExpression": "SET #s = :s",
                "ExpressionAttributeNames": {"#s": "status"},
                "ExpressionAttributeValues": {":s": "ACTIVE"},
            },
        )

    def test_control_under_limit_publishes(self, cl_basic, _prepared_result):
        mod, ddb_resource = cl_basic
        with patch("state_template_command.prepare", return_value=_prepared_result):
            resp = mod.handler(_post_event(
                _VEHICLE_ID,
                {"command_type": "state_template", "operation": "fetch_snapshot",
                 "template_name": "vehicle-status"},
                _admin_claims(),
            ), None)
        assert resp["statusCode"] == 200, resp
        assert mod.iot_data.publish.call_count == 1

    def test_over_per_car_limit_returns_429_vehicle(self, cl_basic, _prepared_result):
        mod, ddb_resource = cl_basic
        with patch("state_template_command.prepare", return_value=_prepared_result):
            for _ in range(2):
                mod.handler(_post_event(
                    _VEHICLE_ID,
                    {"command_type": "state_template", "operation": "fetch_snapshot",
                     "template_name": "vehicle-status"},
                    _admin_claims(),
                ), None)
        mod.iot_data.reset_mock()
        before_count = _cmd_count(ddb_resource)

        with patch("state_template_command.prepare", return_value=_prepared_result):
            resp = mod.handler(_post_event(
                _VEHICLE_ID,
                {"command_type": "state_template", "operation": "fetch_snapshot",
                 "template_name": "vehicle-status"},
                _admin_claims(),
            ), None)

        assert resp["statusCode"] == 429, resp
        body = json.loads(resp["body"])
        assert body["scope"] == "vehicle"
        assert "Retry-After" in resp["headers"]
        mod.iot_data.publish.assert_not_called()
        assert _cmd_count(ddb_resource) == before_count


# ── _send_request_stored_data_upload path ────────────────────────────────────

_FWE_SETTINGS_ON = {
    "features": {"store_and_forward": True, "upload_on_request": True},
    "upload_on_request": {"default_hold_seconds": 600, "max_hold_seconds": 3600},
}


class TestRequestStoredDataUploadPerCarLimit:
    def _fwe_patch(self, mod):
        return patch.object(mod, "_load_fwe_agent_settings", return_value=_FWE_SETTINGS_ON)

    def test_control_under_limit_publishes(self, cl_basic):
        mod, _ = cl_basic
        with self._fwe_patch(mod):
            resp = mod.handler(_post_event(
                _VEHICLE_ID,
                {"commandName": "request_stored_data_upload"},
                _admin_claims(),
            ), None)
        assert resp["statusCode"] == 200, resp
        assert mod.iot_data.publish.call_count >= 1

    def test_over_per_car_limit_returns_429_vehicle(self, cl_basic):
        mod, ddb_resource = cl_basic
        with self._fwe_patch(mod):
            for _ in range(2):
                mod.handler(_post_event(
                    _VEHICLE_ID,
                    {"commandName": "request_stored_data_upload"},
                    _admin_claims(),
                ), None)
        mod.iot_data.reset_mock()
        before_count = _cmd_count(ddb_resource)

        with self._fwe_patch(mod):
            resp = mod.handler(_post_event(
                _VEHICLE_ID,
                {"commandName": "request_stored_data_upload"},
                _admin_claims(),
            ), None)

        assert resp["statusCode"] == 429, resp
        body = json.loads(resp["body"])
        assert body["scope"] == "vehicle"
        assert "Retry-After" in resp["headers"]
        mod.iot_data.publish.assert_not_called()
        assert _cmd_count(ddb_resource) == before_count

    def test_counts_once_per_request(self, cl_basic):
        """request_stored_data_upload routes through _send_command → _send_request_stored_data_upload.
        The vehicle counter must increment by exactly 1, not 2."""
        import command_rate_limit as rl
        mod, ddb_resource = cl_basic
        rl_table = ddb_resource.Table(_RL_TABLE_NAME)
        window_s = int(os.environ.get("COMMAND_RATE_LIMIT_WINDOW_SECONDS", "60"))
        now_s = time.time()
        with self._fwe_patch(mod):
            resp = mod.handler(_post_event(
                _VEHICLE_ID,
                {"commandName": "request_stored_data_upload"},
                _admin_claims(),
            ), None)
        assert resp["statusCode"] == 200, resp
        # Counter should be exactly 1
        count = _counter_value(rl_table, rl.vehicle_key(_VIN), window_s, now_s)
        assert count == 1, f"counter should be 1 (counted once), got {count}"


# ── Driver-self _send_command path ────────────────────────────────────────────

class TestDriverSelfPerCarLimit:
    def test_over_per_car_limit_returns_429_vehicle(self, cl_basic):
        mod, ddb_resource = cl_basic
        for _ in range(2):
            mod.handler(_post_event(
                _VEHICLE_ID,
                {"commandName": "lock_all_doors", "value": "1"},
                _driver_claims(),
            ), None)
        mod.iot_data.reset_mock()
        before_count = _cmd_count(ddb_resource)

        resp = mod.handler(_post_event(
            _VEHICLE_ID,
            {"commandName": "lock_all_doors", "value": "1"},
            _driver_claims(),
        ), None)

        assert resp["statusCode"] == 429, resp
        body = json.loads(resp["body"])
        assert body["scope"] == "vehicle"
        assert "Retry-After" in resp["headers"]
        mod.iot_data.publish.assert_not_called()
        assert _cmd_count(ddb_resource) == before_count


# ═══════════════════════════════════════════════════════════════════════════════
# Section 3: off-fleet caller (403) spends no car budget
# ═══════════════════════════════════════════════════════════════════════════════

class TestOffFleetSpendNoBudget:
    def test_refused_requests_do_not_consume_car_budget(self, cl_basic):
        """An off-fleet caller 403 should not consume the per-car budget."""
        import command_rate_limit as rl
        mod, ddb_resource = cl_basic
        rl_table = ddb_resource.Table(_RL_TABLE_NAME)
        window_s = int(os.environ.get("COMMAND_RATE_LIMIT_WINDOW_SECONDS", "60"))
        # per_vehicle=2; send 3 refused requests (off-fleet operator, fleet-other)
        # _VEHICLE_ID is enrolled in fleet-rl-01, so fleet-other is 403 Forbidden.
        offfleet_claims = _op2_claims(fleet_id="fleet-other")
        for _ in range(3):
            resp = mod.handler(_post_event(
                _VEHICLE_ID,
                {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
                offfleet_claims,
            ), None)
            assert resp["statusCode"] == 403, (
                f"off-fleet caller on enrolled vehicle should be 403, got {resp}"
            )

        # An authorized caller should still succeed (budget not consumed by refused calls)
        resp = mod.handler(_post_event(
            _VEHICLE_ID,
            {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
            _admin_claims(),
        ), None)
        assert resp["statusCode"] == 200, (
            f"authorized caller should succeed after refused requests; got {resp}"
        )


class TestUnresolvedManifestSpendsNoBudget:
    def test_unresolved_car_409_does_not_consume_car_budget(self, cl_basic):
        """A car with no model is refused 409 MANIFEST_UNRESOLVED before the per-car budget is spent."""
        import command_rate_limit as rl
        mod, ddb_resource = cl_basic

        class _NoModelStore:
            def vehicle(self, vin):
                return {"vehicleId": vin}

            def model_rows(self):
                return []

            def pointer(self, base):
                return None

        mod._manifest_store = _NoModelStore()
        rl_table = ddb_resource.Table(_RL_TABLE_NAME)
        before = _counter_value(rl_table, rl.vehicle_key(_VIN), 60, _FIXED_NOW)
        for _ in range(3):
            resp = mod.handler(_post_event(
                _VEHICLE_ID,
                {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
                _admin_claims(),
            ), None)
            assert resp["statusCode"] == 409, resp
            assert json.loads(resp["body"])["code"] == "MANIFEST_UNRESOLVED", resp
        assert _counter_value(rl_table, rl.vehicle_key(_VIN), 60, _FIXED_NOW) == before
        mod.iot_data.publish.assert_not_called()


# ═══════════════════════════════════════════════════════════════════════════════
# Section 4: per-caller limit
# ═══════════════════════════════════════════════════════════════════════════════

class TestPerCallerLimit:
    def test_over_caller_limit_across_different_cars_returns_429_caller(self, cl_basic):
        """One caller exceeds the per-caller limit sending to DIFFERENT cars."""
        mod, ddb_resource = cl_basic
        claims = _admin_claims(sub="sub-caller-unique")
        # per_caller=3; send 3 requests to different vehicles
        for vid in [_VEHICLE_ID, _VEHICLE_ID2, _VEHICLE_ID]:
            resp = mod.handler(_post_event(
                vid,
                {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
                claims,
            ), None)
            assert resp["statusCode"] == 200, f"request {vid} should succeed: {resp}"

        # 4th request → 429 caller
        resp = mod.handler(_post_event(
            _VEHICLE_ID,
            {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
            claims,
        ), None)
        assert resp["statusCode"] == 429, resp
        body = json.loads(resp["body"])
        assert body["scope"] == "caller", body
        assert "retry_after_s" in body
        assert "Retry-After" in resp["headers"]
        assert resp["headers"].get("Access-Control-Allow-Origin") == "*", \
            "429 caller must include CORS headers"

    def test_another_caller_unaffected_by_first_callers_limit(self, cl_basic):
        """A second distinct caller is not affected by the first's exhausted budget."""
        mod, _ = cl_basic
        claims1 = _admin_claims(sub="sub-caller-A")
        claims2 = _admin_claims(sub="sub-caller-B")

        # exhaust caller A
        for _ in range(3):
            mod.handler(_post_event(
                _VEHICLE_ID,
                {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
                claims1,
            ), None)
        resp_a = mod.handler(_post_event(
            _VEHICLE_ID,
            {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
            claims1,
        ), None)
        assert resp_a["statusCode"] == 429, resp_a

        # caller B uses a DIFFERENT vehicle so the per-vehicle counter is fresh
        resp_b = mod.handler(_post_event(
            _VEHICLE_ID2,
            {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
            claims2,
        ), None)
        assert resp_b["statusCode"] == 200, (
            f"caller B should be unaffected by caller A's limit; got {resp_b}"
        )

    def test_refused_request_counts_toward_caller_limit(self, cl_basic):
        """A per-car-refused (429 vehicle) request still burns the caller's budget."""
        import command_rate_limit as rl
        mod, ddb_resource = cl_basic
        rl_table = ddb_resource.Table(_RL_TABLE_NAME)
        window_s = int(os.environ.get("COMMAND_RATE_LIMIT_WINDOW_SECONDS", "60"))
        claims = _admin_claims(sub="sub-caller-RL")
        # exhaust per-car limit on vehicle 1 first
        for _ in range(2):
            mod.handler(_post_event(
                _VEHICLE_ID,
                {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
                claims,
            ), None)
        # This request is refused at vehicle level, but should still count for caller
        resp_per_car = mod.handler(_post_event(
            _VEHICLE_ID,
            {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
            claims,
        ), None)
        assert resp_per_car["statusCode"] == 429
        assert json.loads(resp_per_car["body"])["scope"] == "vehicle"
        # Caller budget should have been decremented
        sub = "sub-caller-RL"
        ck = rl.caller_key({"claims": {"sub": sub}})
        count = _counter_value(rl_table, ck, window_s, time.time())
        assert count == 3, f"3 POST requests should have consumed 3 caller budget units, got {count}"


# ═══════════════════════════════════════════════════════════════════════════════
# Section 5: fail closed — table unset, DynamoDB error
# ═══════════════════════════════════════════════════════════════════════════════

class TestFailClosed:
    def test_table_env_unset_returns_503_no_publish(self, real_limiter):
        old = os.environ.pop("COMMAND_RATE_LIMIT_TABLE", None)
        with mock_aws():
            ddb_client = boto3.client("dynamodb", region_name=_REGION)
            _make_commands_table(ddb_client)
            ddb_resource = boto3.resource("dynamodb", region_name=_REGION)
            _make_vehicles_table(ddb_client, ddb_resource, [
                {"vehicleId": _VEHICLE_ID, "vin": _VIN},
            ])
            mod = _reload_lambda()

            resp = mod.handler(_post_event(
                _VEHICLE_ID,
                {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
                _admin_claims(),
            ), None)

        if old is not None:
            os.environ["COMMAND_RATE_LIMIT_TABLE"] = old

        assert resp["statusCode"] == 503, resp
        body = json.loads(resp["body"])
        assert "unavailable" in body["error"].lower()
        mod.iot_data.publish.assert_not_called()

    def test_dynamodb_error_returns_503_no_publish(self, real_limiter):
        os.environ["COMMAND_RATE_LIMIT_TABLE"] = _RL_TABLE_NAME
        try:
            with mock_aws():
                ddb_client = boto3.client("dynamodb", region_name=_REGION)
                _make_commands_table(ddb_client)
                ddb_resource = boto3.resource("dynamodb", region_name=_REGION)
                _make_vehicles_table(ddb_client, ddb_resource, [
                    {"vehicleId": _VEHICLE_ID, "vin": _VIN},
                ])
                # NOTE: do NOT create the rate-limit table so it doesn't exist
                # but env var IS set — table.update_item will raise
                mod = _reload_lambda()

                resp = mod.handler(_post_event(
                    _VEHICLE_ID,
                    {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
                    _admin_claims(),
                ), None)
        finally:
            os.environ.pop("COMMAND_RATE_LIMIT_TABLE", None)

        assert resp["statusCode"] == 503, resp
        body = json.loads(resp["body"])
        assert "unavailable" in body["error"].lower()
        mod.iot_data.publish.assert_not_called()


# ═══════════════════════════════════════════════════════════════════════════════
# Section 7 (W1): per-vehicle fail-closed — caller succeeds, vehicle raises
# ═══════════════════════════════════════════════════════════════════════════════

class TestPerVehicleFailClosed:
    """W1: when _consume_vehicle_budget raises (DDB error on vehicle# pk) while the
    caller consume succeeds, the handler must return 503, not publish, not write a
    command row.  Mutant MD (helper returns None instead of 503) is caught here.
    """

    def test_vehicle_consume_raises_returns_503_no_publish_no_row(self, cl_basic):
        from botocore.exceptions import ClientError
        mod, ddb_resource = cl_basic
        rl_table = ddb_resource.Table(_RL_TABLE_NAME)

        # Stub: caller# pk succeeds via real moto table; vehicle# pk raises.
        class _VehicleFails:
            def update_item(self, Key, **kwargs):
                if Key.get("pk", "").startswith("vehicle#"):
                    raise ClientError(
                        {"Error": {"Code": "ResourceNotFoundException",
                                   "Message": "Table not found"}},
                        "UpdateItem",
                    )
                return rl_table.update_item(Key=Key, **kwargs)

        before_count = _cmd_count(ddb_resource)
        with patch.object(mod, "_get_rate_limit_table", return_value=_VehicleFails()):
            resp = mod.handler(_post_event(
                _VEHICLE_ID,
                {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
                _admin_claims(),
            ), None)

        assert resp["statusCode"] == 503, resp
        assert "unavailable" in json.loads(resp["body"])["error"].lower()
        mod.iot_data.publish.assert_not_called()
        assert _cmd_count(ddb_resource) == before_count, \
            "no command row should be written when vehicle budget is unavailable"


# ═══════════════════════════════════════════════════════════════════════════════
# Section 8 (W2): non-POST routes leave the caller counter at 0
# ═══════════════════════════════════════════════════════════════════════════════

class TestNonPostRoutesDoNotConsumeCallerBudget:
    """W2: GET history/catalog/routines, OPTIONS, and geofence routes must not
    consume the per-caller rate-limit budget.  Mutant MB (caller consume moved above
    the OPTIONS check) would increment the counter on these routes and is caught here
    by reading the moto rate-limit table.
    """

    def _counter(self, rl_table, sub):
        import command_rate_limit as rl
        window_s = 60
        return _counter_value(rl_table, f"caller#sub#{sub}", window_s, _FIXED_NOW)

    def test_options_leaves_caller_counter_at_0(self, cl_basic):
        mod, ddb_resource = cl_basic
        rl_table = ddb_resource.Table(_RL_TABLE_NAME)
        sub = "sub-nh-opts"
        mod.handler({
            "httpMethod": "OPTIONS",
            "path": f"/api/commands/{_VEHICLE_ID}",
            "queryStringParameters": None,
            "requestContext": {"authorizer": {"claims": _admin_claims(sub=sub)}},
        }, None)
        assert self._counter(rl_table, sub) == 0, "OPTIONS must not spend caller budget"

    def test_get_history_leaves_caller_counter_at_0(self, cl_basic):
        mod, ddb_resource = cl_basic
        rl_table = ddb_resource.Table(_RL_TABLE_NAME)
        sub = "sub-nh-hist"
        mod.handler({
            "httpMethod": "GET",
            "path": f"/api/commands/{_VEHICLE_ID}",
            "queryStringParameters": {},
            "requestContext": {"authorizer": {"claims": _admin_claims(sub=sub)}},
        }, None)
        assert self._counter(rl_table, sub) == 0, "GET history must not spend caller budget"

    def test_get_catalog_leaves_caller_counter_at_0(self, cl_basic):
        mod, ddb_resource = cl_basic
        rl_table = ddb_resource.Table(_RL_TABLE_NAME)
        sub = "sub-nh-cat"
        mod.handler({
            "httpMethod": "GET",
            "path": "/api/commands/catalog",
            "queryStringParameters": {},
            "requestContext": {"authorizer": {"claims": _admin_claims(sub=sub)}},
        }, None)
        assert self._counter(rl_table, sub) == 0, "GET catalog must not spend caller budget"

    def test_get_routines_leaves_caller_counter_at_0(self, cl_basic):
        mod, ddb_resource = cl_basic
        rl_table = ddb_resource.Table(_RL_TABLE_NAME)
        sub = "sub-nh-rtn"
        mod.handler({
            "httpMethod": "GET",
            "path": f"/api/commands/{_VEHICLE_ID}/routines",
            "queryStringParameters": {},
            "requestContext": {"authorizer": {"claims": _admin_claims(sub=sub)}},
        }, None)
        assert self._counter(rl_table, sub) == 0, "GET routines must not spend caller budget"

    def test_geofence_post_leaves_caller_counter_at_0(self, cl_basic):
        mod, ddb_resource = cl_basic
        rl_table = ddb_resource.Table(_RL_TABLE_NAME)
        sub = "sub-nh-gfpost"
        mod.handler({
            "httpMethod": "POST",
            "path": "/api/geofences",
            "body": json.dumps({"vehicleId": _VEHICLE_ID, "name": "test-gf",
                                "radius": 100, "lat": 37.0, "lon": -122.0}),
            "queryStringParameters": None,
            "requestContext": {"authorizer": {"claims": _admin_claims(sub=sub)}},
        }, None)
        assert self._counter(rl_table, sub) == 0, "geofence POST must not spend caller budget"

    def test_geofence_get_leaves_caller_counter_at_0(self, cl_basic):
        mod, ddb_resource = cl_basic
        rl_table = ddb_resource.Table(_RL_TABLE_NAME)
        sub = "sub-nh-gfget"
        mod.handler({
            "httpMethod": "GET",
            "path": f"/api/geofences/{_VEHICLE_ID}",
            "queryStringParameters": None,
            "requestContext": {"authorizer": {"claims": _admin_claims(sub=sub)}},
        }, None)
        assert self._counter(rl_table, sub) == 0, "geofence GET must not spend caller budget"

    def test_geofence_delete_leaves_caller_counter_at_0(self, cl_basic):
        mod, ddb_resource = cl_basic
        rl_table = ddb_resource.Table(_RL_TABLE_NAME)
        sub = "sub-nh-gfdel"
        mod.handler({
            "httpMethod": "DELETE",
            "path": f"/api/geofences/gf-nonexistent",
            "queryStringParameters": None,
            "requestContext": {"authorizer": {"claims": _admin_claims(sub=sub)}},
        }, None)
        assert self._counter(rl_table, sub) == 0, "geofence DELETE must not spend caller budget"


# ═══════════════════════════════════════════════════════════════════════════════
# Section 9 (W3): refused/400 requests on all four paths spend no car budget
# ═══════════════════════════════════════════════════════════════════════════════

# (path_name, body_for_403_offfleet, body_for_400, expected_400_status)
_W3_PATHS = [
    # sovd: off-fleet 403; clear_dtcs without attestation 400
    ("sovd",
     {"command_type": "read_dtcs", "components": ["ECM"]},
     {"command_type": "clear_dtcs", "components": ["ECM"]},  # missing attestation → 400
     400),
    # actuator: off-fleet 403; missing commandName 400
    ("actuator",
     {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
     {"value": "1"},  # missing commandName → 400
     400),
    # state_template: off-fleet 403; bad operation → Refusal 400
    ("state_template",
     {"command_type": "state_template", "operation": "fetch_snapshot",
      "template_name": "vehicle-status"},
     {"command_type": "state_template", "operation": "bad_op",
      "template_name": "vehicle-status"},  # unknown operation → 400
     400),
    # request_stored_data_upload: off-fleet 403; bad durationSeconds 400
    ("request_stored_data_upload",
     {"commandName": "request_stored_data_upload"},
     {"commandName": "request_stored_data_upload", "durationSeconds": 0},  # < 60 → 400
     400),
]

_FWE_SETTINGS_W3 = {
    "features": {"store_and_forward": True, "upload_on_request": True},
    "upload_on_request": {"default_hold_seconds": 600, "max_hold_seconds": 3600},
}


class TestAllPathsRefusalSpendNoBudget:
    """W3: refused (403 off-fleet) and invalid (400) requests on every command path
    must not consume the per-vehicle rate budget.  Mutant MC (SOVD consume before
    _authorize_per_vin) is caught by the SOVD 403 case; the 400 cases catch analogous
    mutants on the other three paths.
    """

    def _vehicle_counter(self, ddb_resource):
        import command_rate_limit as rl
        rl_table = ddb_resource.Table(_RL_TABLE_NAME)
        return _counter_value(rl_table, rl.vehicle_key(_VIN), 60, _FIXED_NOW)

    @pytest.mark.parametrize("path_name,body_403,body_400,exp_400", _W3_PATHS,
                             ids=[p[0] for p in _W3_PATHS])
    def test_offfleet_403_spends_no_car_budget(self, cl_basic, path_name,
                                               body_403, body_400, exp_400):
        """403 off-fleet refusal must not increment the vehicle counter."""
        mod, ddb_resource = cl_basic
        offfleet = _op2_claims(fleet_id="fleet-other")
        with patch.object(mod, "_load_fwe_agent_settings",
                          return_value=_FWE_SETTINGS_W3, create=True):
            resp = mod.handler(_post_event(_VEHICLE_ID, body_403, offfleet), None)
        assert resp["statusCode"] == 403, (
            f"[{path_name}] off-fleet caller on enrolled vehicle must be 403, got {resp}"
        )
        assert self._vehicle_counter(ddb_resource) == 0, (
            f"[{path_name}] 403 refusal must not consume vehicle budget"
        )

    @pytest.mark.parametrize("path_name,body_403,body_400,exp_400", _W3_PATHS,
                             ids=[p[0] for p in _W3_PATHS])
    def test_400_body_spends_no_car_budget(self, cl_basic, path_name,
                                           body_403, body_400, exp_400):
        """400 (invalid request) must not increment the vehicle counter."""
        mod, ddb_resource = cl_basic
        with patch.object(mod, "_load_fwe_agent_settings",
                          return_value=_FWE_SETTINGS_W3, create=True):
            resp = mod.handler(_post_event(_VEHICLE_ID, body_400, _admin_claims()), None)
        assert resp["statusCode"] == exp_400, (
            f"[{path_name}] expected {exp_400}, got {resp}"
        )
        assert self._vehicle_counter(ddb_resource) == 0, (
            f"[{path_name}] {exp_400} invalid-body must not consume vehicle budget"
        )


# ═══════════════════════════════════════════════════════════════════════════════
# Section 10 (W4): 503 log line names scope + cause + code
# ═══════════════════════════════════════════════════════════════════════════════

class TestFailClosedLogsCause:
    """W4: when the rate-limit table is misconfigured (env set, table missing),
    the 503 log line must include scope=, cause=, and code= so an operator can
    distinguish a missing IAM grant (ResourceNotFoundException) from throttling.
    """

    def test_missing_table_logs_resource_not_found_cause(self, capsys, real_limiter):
        os.environ["COMMAND_RATE_LIMIT_TABLE"] = _RL_TABLE_NAME
        try:
            with mock_aws():
                ddb_client = boto3.client("dynamodb", region_name=_REGION)
                _make_commands_table(ddb_client)
                ddb_resource = boto3.resource("dynamodb", region_name=_REGION)
                _make_vehicles_table(ddb_client, ddb_resource, [
                    {"vehicleId": _VEHICLE_ID, "vin": _VIN,
                     "dataSource": "vehicle-telemetry", "fuelType": "gasoline"},
                ])
                # Rate-limit table intentionally NOT created; env var IS set.
                mod = _reload_lambda()
                resp = mod.handler(_post_event(
                    _VEHICLE_ID,
                    {"commandName": "lock_all_doors", "value": "1", "signalId": 42},
                    _admin_claims(),
                ), None)
        finally:
            os.environ.pop("COMMAND_RATE_LIMIT_TABLE", None)

        assert resp["statusCode"] == 503, resp
        captured = capsys.readouterr()
        log = captured.out
        assert "COMMAND_RATE_LIMIT_UNAVAILABLE" in log, f"log line missing: {log!r}"
        assert "cause=ResourceNotFoundException" in log, (
            f"log line must name ResourceNotFoundException so operator can tell a "
            f"missing IAM grant from throttling: {log!r}"
        )
        assert "scope=" in log, f"log line must include scope=: {log!r}"


# ═══════════════════════════════════════════════════════════════════════════════
# Section 6: key helpers
# ═══════════════════════════════════════════════════════════════════════════════

class TestKeyHelpers:
    def test_caller_key_prefers_sub(self):
        import command_rate_limit as rl
        caller = {"claims": {"sub": "abc", "cognito:username": "user1", "email": "a@b.com"}}
        assert rl.caller_key(caller) == "caller#sub#abc"

    def test_caller_key_falls_back_to_username(self):
        import command_rate_limit as rl
        caller = {"claims": {"cognito:username": "user1", "email": "a@b.com"}}
        assert rl.caller_key(caller) == "caller#user#user1"

    def test_caller_key_falls_back_to_email(self):
        import command_rate_limit as rl
        caller = {"claims": {"email": "a@b.com"}}
        assert rl.caller_key(caller) == "caller#user#a@b.com"

    def test_caller_key_anonymous_fallback(self):
        import command_rate_limit as rl
        caller = {"claims": {}}
        assert rl.caller_key(caller) == "caller#anonymous"

    def test_vehicle_key(self):
        import command_rate_limit as rl
        assert rl.vehicle_key("VIN123") == "vehicle#VIN123"
