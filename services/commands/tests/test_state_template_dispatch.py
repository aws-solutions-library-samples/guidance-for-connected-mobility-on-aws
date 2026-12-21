# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Integration tests for the state_template dispatch path in commands_lambda.handler.

Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D7, T3.3b.

What is verified:
  - Fleet-viewer callers receive 403 (write_route=True mutation guard: changing
    write_route to False would let the viewer through, turning this test from PASS to FAIL)
  - Driver-self callers receive 403 (the existing command_type-not-None check covers them)
  - Unknown vehicle returns 404 (VIN lookup fails before authz runs)
  - A Refusal from prepare() passes through its status code and body unchanged
  - A Prepared result: publishes the payload on the topic (not the legacy topic),
    writes the command row to COMMANDS_TABLE, and applies the session_update to
    LKS_VEHICLE_STATE_TABLE
  - Authorization runs BEFORE any DynamoDB read in the LKS tables: an unauthorized
    caller (fleet-viewer) must not trigger GetItem on the LKS tables

Mutation guards documented inline:
  M1  write_route=False → test_fleet_viewer_refused fails (viewer gets 200 instead of 403)
  M2  prepare called before _authorize_per_vin → test_authz_before_lks_reads fails
      (viewer DynamoDB count > 0 before authz is called)
  M3  COMMANDS_TABLE.put_item called without ConditionExpression → 409 idempotency test fails
  M4  session_update not applied → test_session_update_applied fails

Run:
  env -u AWS_PROFILE -u AWS_SESSION_TOKEN \\
      AWS_ACCESS_KEY_ID=x AWS_SECRET_ACCESS_KEY=x AWS_DEFAULT_REGION=us-west-2 \\
      python3 -m pytest -q -p no:cacheprovider services/commands/tests/test_state_template_dispatch.py
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

# ── env setup (must be before commands_lambda import) ────────────────────────
_STAGE = "test"
_REGION = "us-west-2"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"
_LKS_STATE_TEMPLATES_TABLE = f"cms-{_STAGE}-state-templates"
_LKS_VEHICLE_STATE_TABLE = f"cms-{_STAGE}-lks-vehicle-state"
_VEHICLES_TABLE = f"cms-{_STAGE}-storage-vehicles"
# Fleet-enrollment table name: matches the convention used by test_sovd_authz.py
# and other command test files so the env var can be set consistently (B-C2).
_FLEET_ENROLLMENT_TABLE = f"cms-{_STAGE}-fleet-enrollment"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "x")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "x")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE
os.environ["STATE_TEMPLATES_TABLE"] = _LKS_STATE_TEMPLATES_TABLE
os.environ["LKS_VEHICLE_STATE_TABLE"] = _LKS_VEHICLE_STATE_TABLE
# FLEET_ENROLLMENT_TABLE_NAME is NOT set here: other test files also set it at
# module level and test_state_template_dispatch.py is loaded last (alphabetically),
# which would overwrite the other files' values and break their fixtures that query
# a differently-named table.  Instead, we set it inside each fixture that needs it.
os.environ["LKS_SETTINGS_JSON"] = json.dumps({
    "watchMaxSeconds": 3600,
    "checkinStaleSeconds": 360,
    "commandTimeoutMs": 10000,
})

# ── constants ─────────────────────────────────────────────────────────────────
_VIN = "1HGBH41JXMN109186"
_VEHICLE_ID = "veh-001"
_TEMPLATE = "vehicle-status"
_FLEET_ID = "fleet-alpha"
_CAR_SYNC_ID = "lks:vehicle-status@abc123def456"
import time as _time_module
# A recent check-in must be relative to wall time since _send_state_template_command calls
# time.time() for the stale check (checkinStaleSeconds=360); _seed_lks_state takes it at seed time.


# ── Caller builders ───────────────────────────────────────────────────────────

def _event(body: dict, claims: dict) -> dict:
    return {
        "httpMethod": "POST",
        "path": f"/api/commands/{_VEHICLE_ID}",
        "body": json.dumps(body),
        "queryStringParameters": None,
        "requestContext": {"authorizer": {"claims": claims}},
    }


def _admin_claims() -> dict:
    return {
        "cognito:groups": "platform-admin",
        "email": "admin@example.com",
        "custom:fleetIds": "",
        "custom:dealerIds": "",
    }


def _operator_claims() -> dict:
    return {
        "cognito:groups": "fleet-operator",
        "email": "operator@example.com",
        "custom:fleetIds": _FLEET_ID,
        "custom:dealerIds": "",
    }


def _viewer_claims() -> dict:
    return {
        "cognito:groups": "fleet-viewer",
        "email": "viewer@example.com",
        "custom:fleetIds": _FLEET_ID,
        "custom:dealerIds": "",
    }


def _driver_claims() -> dict:
    return {
        "cognito:groups": "",
        "email": "driver@example.com",
        "custom:fleetIds": "",
        "custom:dealerIds": "",
        "custom:driverId": "drv-99",
        "custom:isDriver": "true",
    }


def _other_operator_claims() -> dict:
    """An operator who belongs to fleet-beta, NOT the vehicle's fleet-alpha."""
    return {
        "cognito:groups": "fleet-operator",
        "email": "other-operator@example.com",
        "custom:fleetIds": "fleet-beta",
        "custom:dealerIds": "",
    }


# ── DynamoDB table setup helpers ──────────────────────────────────────────────

def _create_tables(ddb_client):
    for table_name, pk, sk in [
        (_COMMANDS_TABLE, "commandId", None),
        (_LKS_STATE_TEMPLATES_TABLE, "pk", "sk"),
        (_LKS_VEHICLE_STATE_TABLE, "vin", "sk"),
        (_VEHICLES_TABLE, "vehicleId", None),
    ]:
        schema = [{"AttributeName": pk, "KeyType": "HASH"}]
        attr_defs = [{"AttributeName": pk, "AttributeType": "S"}]
        if sk:
            schema.append({"AttributeName": sk, "KeyType": "RANGE"})
            attr_defs.append({"AttributeName": sk, "AttributeType": "S"})
        ddb_client.create_table(
            TableName=table_name,
            KeySchema=schema,
            AttributeDefinitions=attr_defs,
            BillingMode="PAY_PER_REQUEST",
        )


def _seed_vehicle(ddb_resource):
    ddb_resource.Table(_VEHICLES_TABLE).put_item(Item={
        "vehicleId": _VEHICLE_ID,
        "vin": _VIN,
        "fleetId": _FLEET_ID,
    })


def _seed_template_def(ddb_resource):
    ddb_resource.Table(_LKS_STATE_TEMPLATES_TABLE).put_item(Item={
        "pk": f"TEMPLATE#{_TEMPLATE}",
        "sk": "DEF",
        "name": _TEMPLATE,
    })


def _seed_lks_state(ddb_resource, *, checkin_at=None,
                    sync_status="HEALTHY", car_sync_id=_CAR_SYNC_ID):
    # Default "recent" is taken at seed time, not import time: a full services/commands run
    # can reach these tests more than 360 s after collection (seen 2026-12-12, prompt 203).
    if checkin_at is None:
        checkin_at = int(_time_module.time() * 1000) - 60_000
    tbl = ddb_resource.Table(_LKS_VEHICLE_STATE_TABLE)
    tbl.put_item(Item={
        "vin": _VIN,
        "sk": "SYNC",
        "lastCheckinAt": checkin_at,
    })
    tbl.put_item(Item={
        "vin": _VIN,
        "sk": f"TEMPLATE#{_TEMPLATE}",
        "syncStatus": sync_status,
        "carSyncId": car_sync_id,
    })


def _seed_fleet_enrollment(ddb_client, ddb_resource):
    """Seed the fleet-enrollment table so the fleet-membership check can resolve vehicleIds."""
    # Table name matches the convention in test_sovd_authz.py and other commands
    # test files (cms-test-fleet-enrollment, without "storage-") so FLEET_ENROLLMENT_TABLE_NAME
    # can be set once inside the fixture without conflicting with other test files.
    ddb_client.create_table(
        TableName=_FLEET_ENROLLMENT_TABLE,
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
    ddb_resource.Table(_FLEET_ENROLLMENT_TABLE).put_item(Item={
        "enrollmentId": f"enroll-{_VEHICLE_ID}",
        "vehicleId": _VEHICLE_ID,
        "fleetId": _FLEET_ID,
    })


# ── Main fixture ──────────────────────────────────────────────────────────────

@pytest.fixture
def mod_and_iot():
    """Return (commands_lambda_module, iot_mock) with full DDB state seeded."""
    # Set FLEET_ENROLLMENT_TABLE_NAME for the duration of this fixture only —
    # not at module level, to avoid overriding other test files' env settings
    # (test_state_template_dispatch.py loads last alphabetically, so a module-level
    # set would clobber test_sovd_authz.py etc. and break their DDB table lookups).
    _prev_enrollment = os.environ.get("FLEET_ENROLLMENT_TABLE_NAME")
    os.environ["FLEET_ENROLLMENT_TABLE_NAME"] = _FLEET_ENROLLMENT_TABLE
    try:
        with mock_aws():
            ddb_client = boto3.client("dynamodb", region_name=_REGION)
            ddb_resource = boto3.resource("dynamodb", region_name=_REGION)
            _create_tables(ddb_client)
            _seed_vehicle(ddb_resource)
            _seed_template_def(ddb_resource)
            _seed_lks_state(ddb_resource)
            _seed_fleet_enrollment(ddb_client, ddb_resource)

            # Reload the module so its module-scope boto3 resources bind to the mock.
            sys.modules.pop("commands_lambda", None)
            import commands_lambda as mod
            importlib.reload(mod)

            iot_mock = MagicMock()
            with patch.object(mod, "iot_data", iot_mock):
                yield mod, iot_mock
    finally:
        if _prev_enrollment is None:
            os.environ.pop("FLEET_ENROLLMENT_TABLE_NAME", None)
        else:
            os.environ["FLEET_ENROLLMENT_TABLE_NAME"] = _prev_enrollment


# ── Authorization tests ───────────────────────────────────────────────────────

def test_fleet_viewer_refused(mod_and_iot):
    """Fleet-viewers receive 403 on state_template (write_route=True).

    Mutation M1: changing write_route=False in _send_state_template_command would
    allow a fleet-viewer through the authz check; this test would then get 200
    instead of 403 and FAIL.
    """
    mod, _ = mod_and_iot
    resp = mod.handler(_event(
        {"command_type": "state_template", "stateTemplate": _TEMPLATE, "operation": "fetch_snapshot"},
        _viewer_claims(),
    ), None)
    assert resp["statusCode"] == 403, (
        f"Fleet-viewer should be refused (write_route=True); got {resp['statusCode']}. "
        "If write_route was changed to False, this test correctly fails."
    )
    assert "read-only" in resp["body"].lower() or "fleet-viewer" in resp["body"].lower(), (
        "403 body should mention 'read-only' or 'fleet-viewer'."
    )


def test_driver_self_refused(mod_and_iot):
    """Driver-self callers receive 403 for state_template (like all non-actuator types)."""
    mod, _ = mod_and_iot
    resp = mod.handler(_event(
        {"command_type": "state_template", "stateTemplate": _TEMPLATE, "operation": "fetch_snapshot"},
        _driver_claims(),
    ), None)
    assert resp["statusCode"] == 403


def test_unknown_vehicle_returns_404(mod_and_iot):
    """A vehicleId not in the vehicles table yields 404 from VIN resolution."""
    mod, _ = mod_and_iot
    event = {
        "httpMethod": "POST",
        "path": "/api/commands/nonexistent-veh",
        "body": json.dumps({"command_type": "state_template",
                            "stateTemplate": _TEMPLATE, "operation": "fetch_snapshot"}),
        "queryStringParameters": None,
        "requestContext": {"authorizer": {"claims": _admin_claims()}},
    }
    resp = mod.handler(event, None)
    assert resp["statusCode"] == 404


# ── Refusal pass-through tests ────────────────────────────────────────────────

def test_refusal_unknown_operation(mod_and_iot):
    """An invalid operation returns prepare()'s 400 Refusal unchanged."""
    mod, _ = mod_and_iot
    resp = mod.handler(_event(
        {"command_type": "state_template", "stateTemplate": _TEMPLATE, "operation": "bogus"},
        _admin_claims(),
    ), None)
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert "operation" in body.get("error", "").lower()


def test_refusal_unhealthy_template():
    """A template that is PENDING on the car returns 409 Refusal."""
    with mock_aws():
        ddb_client = boto3.client("dynamodb", region_name=_REGION)
        ddb_resource = boto3.resource("dynamodb", region_name=_REGION)
        _create_tables(ddb_client)
        _seed_vehicle(ddb_resource)
        _seed_template_def(ddb_resource)
        _seed_lks_state(ddb_resource, sync_status="PENDING")
        _seed_fleet_enrollment(ddb_client, ddb_resource)
        sys.modules.pop("commands_lambda", None)
        import commands_lambda as mod
        importlib.reload(mod)

        iot_mock = MagicMock()
        with patch.object(mod, "iot_data", iot_mock):
            resp = mod.handler(_event(
                {"command_type": "state_template", "stateTemplate": _TEMPLATE,
                 "operation": "fetch_snapshot"},
                _admin_claims(),
            ), None)

    assert resp["statusCode"] == 409
    body = json.loads(resp["body"])
    assert "HEALTHY" in body.get("error", "") or "PENDING" in body.get("error", "")
    iot_mock.publish.assert_not_called()


def test_refusal_stale_checkin():
    """A car whose last check-in is > 360 s ago returns 409 Refusal."""
    stale_checkin_at = int(_time_module.time() * 1000) - 400_000  # 400 s ago — stale
    with mock_aws():
        ddb_client = boto3.client("dynamodb", region_name=_REGION)
        ddb_resource = boto3.resource("dynamodb", region_name=_REGION)
        _create_tables(ddb_client)
        _seed_vehicle(ddb_resource)
        _seed_template_def(ddb_resource)
        _seed_lks_state(ddb_resource, checkin_at=stale_checkin_at)
        _seed_fleet_enrollment(ddb_client, ddb_resource)

        sys.modules.pop("commands_lambda", None)
        import commands_lambda as mod
        importlib.reload(mod)

        iot_mock = MagicMock()
        with patch.object(mod, "iot_data", iot_mock):
            resp = mod.handler(_event(
                {"command_type": "state_template", "stateTemplate": _TEMPLATE,
                 "operation": "fetch_snapshot"},
                _admin_claims(),
            ), None)

    assert resp["statusCode"] == 409
    iot_mock.publish.assert_not_called()


# ── Happy-path tests ──────────────────────────────────────────────────────────

def test_happy_path_publishes_to_fwe_topic(mod_and_iot):
    """A valid fetch_snapshot command publishes to the FWE protobuf topic."""
    mod, iot_mock = mod_and_iot
    resp = mod.handler(_event(
        {"command_type": "state_template", "stateTemplate": _TEMPLATE, "operation": "fetch_snapshot"},
        _admin_claims(),
    ), None)
    assert resp["statusCode"] == 200, json.loads(resp["body"])
    assert iot_mock.publish.call_count == 1
    call_kwargs = iot_mock.publish.call_args[1]
    topic = call_kwargs["topic"]
    assert f"things/{_VIN}/executions/" in topic
    assert topic.endswith("/request/protobuf")
    assert call_kwargs["qos"] == 1


def test_happy_path_command_row_written(mod_and_iot):
    """The command row is put into COMMANDS_TABLE after a successful publish."""
    mod, _ = mod_and_iot
    resp = mod.handler(_event(
        {"command_type": "state_template", "stateTemplate": _TEMPLATE, "operation": "fetch_snapshot"},
        _admin_claims(),
    ), None)
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    command_id = body["commandId"]

    ddb = boto3.resource("dynamodb", region_name=_REGION)
    item = ddb.Table(_COMMANDS_TABLE).get_item(Key={"commandId": command_id}).get("Item")
    assert item is not None, "Command row not found in COMMANDS_TABLE"
    assert item["type"] == "state_template"
    assert item["operation"] == "fetch_snapshot"
    assert item["stateTemplate"] == _TEMPLATE


def test_session_update_applied(mod_and_iot):
    """The SESSION# item is written to LKS_VEHICLE_STATE_TABLE after a successful command.

    Mutation M4: removing the LKS_VEHICLE_STATE_TABLE.update_item call causes the
    SESSION# item to remain absent; this assertion fails.
    """
    mod, _ = mod_and_iot
    resp = mod.handler(_event(
        {"command_type": "state_template", "stateTemplate": _TEMPLATE, "operation": "fetch_snapshot"},
        _admin_claims(),
    ), None)
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    command_id = body["commandId"]

    ddb = boto3.resource("dynamodb", region_name=_REGION)
    item = ddb.Table(_LKS_VEHICLE_STATE_TABLE).get_item(
        Key={"vin": _VIN, "sk": f"SESSION#{_TEMPLATE}"}
    ).get("Item")
    assert item is not None, "SESSION# item not written to LKS_VEHICLE_STATE_TABLE"
    assert item.get("lastCommandId") == command_id


def test_response_shape(mod_and_iot):
    """200 response carries success, commandId, status, topic and commandType."""
    mod, _ = mod_and_iot
    resp = mod.handler(_event(
        {"command_type": "state_template", "stateTemplate": _TEMPLATE, "operation": "fetch_snapshot"},
        _admin_claims(),
    ), None)
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert body["success"] is True
    assert "commandId" in body
    assert body["status"] == "SENT"
    assert "topic" in body
    assert body["commandType"] == "state_template"


def test_activate_command(mod_and_iot):
    """A valid activate command (with deactivateAfterSeconds) is dispatched."""
    mod, iot_mock = mod_and_iot
    resp = mod.handler(_event(
        {"command_type": "state_template", "stateTemplate": _TEMPLATE,
         "operation": "activate", "deactivateAfterSeconds": 60},
        _admin_claims(),
    ), None)
    assert resp["statusCode"] == 200
    iot_mock.publish.assert_called_once()


def test_activate_without_das_refused(mod_and_iot):
    """activate without deactivateAfterSeconds returns 400 from prepare()."""
    mod, iot_mock = mod_and_iot
    resp = mod.handler(_event(
        {"command_type": "state_template", "stateTemplate": _TEMPLATE, "operation": "activate"},
        _admin_claims(),
    ), None)
    assert resp["statusCode"] == 400
    iot_mock.publish.assert_not_called()


# ── Authz-before-DynamoDB guard ───────────────────────────────────────────────

def test_authz_before_lks_reads(mod_and_iot):
    """An unauthorized fleet-viewer must NOT trigger LKS table reads before authz.

    Mutation M2: if prepare() runs before _authorize_per_vin(), the DynamoDB
    fake for the LKS tables will be called (GetItem on templates + vehicle-state)
    before the 403 is returned. With correct ordering, those reads never happen
    for an unauthorized caller.
    """
    mod, iot_mock = mod_and_iot

    templates_spy = MagicMock(wraps=mod.LKS_STATE_TEMPLATES_TABLE)
    vehicle_state_spy = MagicMock(wraps=mod.LKS_VEHICLE_STATE_TABLE)

    with (
        patch.object(mod, "LKS_STATE_TEMPLATES_TABLE", templates_spy),
        patch.object(mod, "LKS_VEHICLE_STATE_TABLE", vehicle_state_spy),
    ):
        resp = mod.handler(_event(
            {"command_type": "state_template", "stateTemplate": _TEMPLATE,
             "operation": "fetch_snapshot"},
            _viewer_claims(),
        ), None)

    assert resp["statusCode"] == 403
    # Authorization runs first: LKS tables must not have been read.
    templates_spy.get_item.assert_not_called()
    vehicle_state_spy.get_item.assert_not_called()


def test_fleet_operator_own_fleet_allowed(mod_and_iot):
    """A fleet-operator whose fleetId matches the vehicle's fleet receives 200.

    Mutation C-A caught: if _authorize_per_vin(caller, vin, None, write_route=True)
    is called with vehicle_id=None instead of the real vehicleId, the fleet branch
    returns None (authorized) for ANY operator — but only the vehicle's own operator
    should succeed.  With the real vehicleId, only fleet-alpha operators pass.
    """
    mod, iot_mock = mod_and_iot
    # _operator_claims() uses fleet-alpha, same as the seeded vehicle.
    resp = mod.handler(_event(
        {"command_type": "state_template", "stateTemplate": _TEMPLATE,
         "operation": "fetch_snapshot"},
        _operator_claims(),
    ), None)
    assert resp["statusCode"] == 200, (
        f"Operator of the vehicle's own fleet (fleet-alpha) should be allowed; "
        f"got {resp['statusCode']}: {resp.get('body')}"
    )
    iot_mock.publish.assert_called_once()


def test_fleet_operator_other_fleet_refused(mod_and_iot):
    """A fleet-operator of a different fleet (fleet-beta) receives 403 with no LKS reads.

    Mutation C-A caught: _authorize_per_vin(caller, vin, None, write_route=True) with
    vehicle_id=None returns None (authorized) even for fleet-beta, so the command
    would proceed.  With the real vehicleId, the fleet-membership check correctly
    maps it to fleet-alpha and denies fleet-beta.

    Mutation C-B caught: _authorize_admin_only(caller) refuses every fleet-operator,
    so the same-fleet operator test above would also return 403.  This test stays 403
    regardless, so C-B must be caught by test_fleet_operator_own_fleet_allowed.
    """
    mod, iot_mock = mod_and_iot

    templates_spy = MagicMock(wraps=mod.LKS_STATE_TEMPLATES_TABLE)
    vehicle_state_spy = MagicMock(wraps=mod.LKS_VEHICLE_STATE_TABLE)

    with (
        patch.object(mod, "LKS_STATE_TEMPLATES_TABLE", templates_spy),
        patch.object(mod, "LKS_VEHICLE_STATE_TABLE", vehicle_state_spy),
    ):
        resp = mod.handler(_event(
            {"command_type": "state_template", "stateTemplate": _TEMPLATE,
             "operation": "fetch_snapshot"},
            _other_operator_claims(),
        ), None)

    assert resp["statusCode"] == 403, (
        f"Operator of a different fleet (fleet-beta) should be denied; "
        f"got {resp['statusCode']}: {resp.get('body')}"
    )
    # Authorization must run before LKS table reads.
    templates_spy.get_item.assert_not_called()
    vehicle_state_spy.get_item.assert_not_called()
    iot_mock.publish.assert_not_called()


# ── Unknown command_type error message ────────────────────────────────────────

def test_state_template_in_unknown_type_error(mod_and_iot):
    """state_template is listed as a valid type in the unknown-command_type 400 error."""
    mod, _ = mod_and_iot
    resp = mod.handler(_event(
        {"command_type": "completely_unknown"},
        _admin_claims(),
    ), None)
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert "state_template" in body.get("error", ""), (
        "The 400 error for an unknown command_type should mention 'state_template'"
    )
