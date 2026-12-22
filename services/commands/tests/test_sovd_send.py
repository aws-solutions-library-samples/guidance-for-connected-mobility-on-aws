# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Task 2.1 — spec 2026-09-01-cms-remote-diagnostics-sovd
# Tests for _send_sovd_command: topic shape, DDB row, dispatcher routing.

import importlib
import json
import os
import sys
from unittest.mock import MagicMock

import boto3
import pytest
from moto import mock_aws

# ── Test environment ──────────────────────────────────────────────────────────
_STAGE = "test"
_REGION = "us-west-2"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"
_VEHICLES_TABLE = f"cms-{_STAGE}-storage-vehicles"
_ENROLLMENT_TABLE = f"cms-{_STAGE}-fleet-enrollment"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE
os.environ["FLEET_ENROLLMENT_TABLE_NAME"] = _ENROLLMENT_TABLE


# ── DDB bootstrap ─────────────────────────────────────────────────────────────

def _bootstrap_tables():
    ddb = boto3.client("dynamodb", region_name=_REGION)
    existing = {t for t in ddb.list_tables().get("TableNames", [])}

    if _COMMANDS_TABLE not in existing:
        ddb.create_table(
            TableName=_COMMANDS_TABLE,
            KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "commandId", "AttributeType": "S"},
                {"AttributeName": "vehicleId", "AttributeType": "S"},
                {"AttributeName": "timestamp", "AttributeType": "N"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "vehicleId-index",
                "KeySchema": [
                    {"AttributeName": "vehicleId", "KeyType": "HASH"},
                    {"AttributeName": "timestamp", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }],
            BillingMode="PAY_PER_REQUEST",
        )

    if _VEHICLES_TABLE not in existing:
        ddb.create_table(
            TableName=_VEHICLES_TABLE,
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )

    if _ENROLLMENT_TABLE not in existing:
        ddb.create_table(
            TableName=_ENROLLMENT_TABLE,
            KeySchema=[
                {"AttributeName": "fleetId", "KeyType": "HASH"},
                {"AttributeName": "vehicleId", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "fleetId", "AttributeType": "S"},
                {"AttributeName": "vehicleId", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "vehicleId-index",
                "KeySchema": [{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            }],
            BillingMode="PAY_PER_REQUEST",
        )


def _seed_vehicle(vehicle_id: str, vin: str):
    table = boto3.resource("dynamodb", region_name=_REGION).Table(_VEHICLES_TABLE)
    table.put_item(Item={"vehicleId": vehicle_id, "vin": vin})


def _seed_enrollment(fleet_id: str, vehicle_id: str):
    """Insert a fleet-enrollment row mapping vehicleId -> fleetId.

    Despite the parameter name at every historical call site ("vin"), this
    table is keyed on vehicleId, NOT VIN --
    cms-{stage}-fleet-enrollment has no `vin` attribute at all, and
    resolve_vins_to_fleets() queries its vehicleId-index GSI. See
    issues/2026-09-18-fleet-membership-resolves-vehicleid-not-vin/.
    """
    table = boto3.resource("dynamodb", region_name=_REGION).Table(_ENROLLMENT_TABLE)
    table.put_item(Item={"fleetId": fleet_id, "vehicleId": vehicle_id})


def _get_commands_item(command_id: str) -> dict:
    table = boto3.resource("dynamodb", region_name=_REGION).Table(_COMMANDS_TABLE)
    return table.get_item(Key={"commandId": command_id}).get("Item", {})


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture
def commands_lambda(resolving_manifest_store):
    with mock_aws():
        _bootstrap_tables()
        sys.modules.pop("commands_lambda", None)
        import commands_lambda as mod
        importlib.reload(mod)
        # Every car resolves to a published manifest (D3: unresolved → 409, tested elsewhere).
        mod._manifest_store = resolving_manifest_store
        yield mod


def _admin_claims():
    return {"cognito:groups": "platform-admin", "email": "admin@example.com", "custom:fleetIds": ""}


def _operator_claims(fleet_id: str):
    return {
        "cognito:groups": "fleet-operator",
        "email": "operator@example.com",
        "custom:fleetIds": fleet_id,
    }


def _event(vehicle_id: str, body: dict, claims: dict | None = None) -> dict:
    used_claims = claims if claims is not None else _admin_claims()
    return {
        "path": f"/api/commands/{vehicle_id}",
        "httpMethod": "POST",
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"claims": used_claims}},
    }


_VEHICLE_ID = "VEH-SEND-001"
_VIN = "1TEST00000SEND0001"
_FLEET_ID = "fleet-send"

_VALID_ATTESTATION = {
    "text": "I have verified the underlying repair is complete",
    "user_email": "operator@example.com",
    "timestamp_ms": 1735000000000,
}


def test_sovd_send_publishes_correct_topic(commands_lambda):
    """D2: _send_sovd_command publishes JSON to cms/commands/things/{vin}/executions/{id}/sovd/request with QoS 1."""
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    _seed_vehicle(_VEHICLE_ID, _VIN)

    body = {
        "command_type": "read_dtcs",
        "components": ["ECU_ENGINE"],
        "include_freeze_frame": False,
    }
    resp = commands_lambda.handler(_event(_VEHICLE_ID, body), None)

    assert resp["statusCode"] == 200, resp
    resp_body = json.loads(resp["body"])
    correlation_id = resp_body["correlationId"]

    # Exactly one IoT publish for SOVD
    mock_iot.publish.assert_called_once()
    call_kwargs = mock_iot.publish.call_args.kwargs
    expected_topic = f"cms/commands/things/{_VIN}/executions/{correlation_id}/sovd/request"
    assert call_kwargs["topic"] == expected_topic, (
        f"SOVD command must be published to the SOVD sub-path topic. "
        f"Expected: {expected_topic!r}, got: {call_kwargs['topic']!r}"
    )
    assert call_kwargs["qos"] == 1, "SOVD publish must use QoS 1"

    # Payload is JSON with the command_type
    published = json.loads(call_kwargs["payload"])
    assert published["command_type"] == "read_dtcs"
    assert published["vin"] == _VIN
    assert published["vehicle_id"] == _VEHICLE_ID


def test_sovd_send_persists_ddb_row_with_type_sovd(commands_lambda):
    """§ Design § 1: initial DDB row has type='sovd', commandType, status='SENT', correlationId, components."""
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    _seed_vehicle(_VEHICLE_ID, _VIN)

    body = {
        "command_type": "read_dtcs",
        "components": ["ECU_ENGINE", "ECU_BRAKE"],
        "include_freeze_frame": True,
    }
    resp = commands_lambda.handler(_event(_VEHICLE_ID, body), None)

    assert resp["statusCode"] == 200, resp
    resp_body = json.loads(resp["body"])
    correlation_id = resp_body["correlationId"]

    item = _get_commands_item(correlation_id)
    assert item, f"Expected DDB row with commandId={correlation_id!r}"
    assert item["type"] == "sovd", (
        f"DDB row must have type='sovd', got: {item.get('type')!r}"
    )
    assert item["commandType"] == "read_dtcs"
    assert item["status"] == "SENT"
    assert item["correlationId"] == correlation_id
    assert set(item["components"]) == {"ECU_ENGINE", "ECU_BRAKE"}
    assert item["vehicleId"] == _VEHICLE_ID


def test_sovd_send_persists_attestation_on_clear_dtcs(commands_lambda):
    """§ Design § 1: clear_dtcs DDB row includes the attestation sub-map."""
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    # Must seed dataSource so the fail-closed gate passes (absent dataSource → 400).
    _seed_vehicle_with_data_source(_VEHICLE_ID, _VIN, "vehicle-telemetry")
    _seed_enrollment(_FLEET_ID, _VEHICLE_ID)

    body = {
        "command_type": "clear_dtcs",
        "components": ["ECU_ENGINE"],
        "attestation": _VALID_ATTESTATION,
    }
    resp = commands_lambda.handler(
        _event(_VEHICLE_ID, body, _operator_claims(_FLEET_ID)), None
    )

    assert resp["statusCode"] == 200, resp
    resp_body = json.loads(resp["body"])
    correlation_id = resp_body["correlationId"]

    item = _get_commands_item(correlation_id)
    assert item, f"Expected DDB row with commandId={correlation_id!r}"
    assert item["type"] == "sovd"
    assert item["commandType"] == "clear_dtcs"
    assert "attestation" in item, "clear_dtcs row must include attestation sub-map"
    assert item["attestation"]["text"] == _VALID_ATTESTATION["text"]
    assert item["attestation"]["user_email"] == _VALID_ATTESTATION["user_email"]


def test_sovd_unknown_command_type_returns_400_before_vin_resolution(commands_lambda):
    """Unknown command_type must return 400 BEFORE VIN resolution is attempted."""
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    # No vehicle seeded — VIN resolution would return 404 if reached.
    body = {"command_type": "not_a_sovd_command", "components": ["*"]}
    resp = commands_lambda.handler(_event("NONEXISTENT-VEH", body), None)

    assert resp["statusCode"] == 400, resp
    body_parsed = json.loads(resp["body"])
    assert "command_type" in body_parsed["error"].lower() or "unknown" in body_parsed["error"].lower()
    mock_iot.publish.assert_not_called()


def test_sovd_full_scan_components_wildcard_accepted(commands_lambda):
    """components=['*'] (full scan) is a valid payload shape — no 400 on the wildcard."""
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    _seed_vehicle(_VEHICLE_ID, _VIN)

    body = {
        "command_type": "read_dtcs",
        "components": ["*"],
        "include_freeze_frame": True,
    }
    resp = commands_lambda.handler(_event(_VEHICLE_ID, body), None)
    assert resp["statusCode"] == 200, resp

    call_kwargs = mock_iot.publish.call_args.kwargs
    published = json.loads(call_kwargs["payload"])
    assert published["components"] == ["*"]


def test_actuator_command_still_routes_to_fwe_path(commands_lambda):
    """Actuator commands (no command_type) must still route to the FWE protobuf path.

    Regression: SOVD dispatcher must NOT break the existing protobuf path.
    """
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot

    _seed_vehicle(_VEHICLE_ID, _VIN)
    _seed_enrollment(_FLEET_ID, _VEHICLE_ID)

    body = {
        "commandName": "SetLockState",
        "value": True,
        "vin": _VIN,
        "signalId": 42,
    }
    resp = commands_lambda.handler(
        _event(_VEHICLE_ID, body, _operator_claims(_FLEET_ID)), None
    )

    assert resp["statusCode"] == 200, resp
    resp_body = json.loads(resp["body"])
    # Actuator path echoes protobuf or legacy topic — neither ends in /sovd/request
    assert "sovd" not in resp_body["topic"], (
        "Actuator command must NOT be routed to the SOVD topic"
    )


# ---------------------------------------------------------------------------
# FG2.3: correlation_id validation + DDB overwrite prevention
# ---------------------------------------------------------------------------

def test_sovd_send_rejects_malformed_correlation_id(commands_lambda):
    """FG2.3: POST with a malformed correlation_id (path-traversal-shaped) returns 400."""
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    _seed_vehicle(_VEHICLE_ID, _VIN)

    body = {
        "command_type": "read_dtcs",
        "components": ["ECU_ENGINE"],
        "correlation_id": "../../etc/passwd",   # path traversal attempt
    }
    resp = commands_lambda.handler(_event(_VEHICLE_ID, body), None)
    assert resp["statusCode"] == 400, resp
    body_parsed = json.loads(resp["body"])
    assert "correlation_id" in body_parsed["error"].lower() or "invalid" in body_parsed["error"].lower(), (
        f"Expected error about invalid correlation_id, got: {body_parsed['error']!r}"
    )
    mock_iot.publish.assert_not_called()


def test_sovd_send_rejects_duplicate_correlation_id(commands_lambda):
    """FG2.3: second POST with the same correlation_id returns 409 (DDB conditional-write protection)."""
    from unittest.mock import patch
    import botocore.exceptions

    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    _seed_vehicle(_VEHICLE_ID, _VIN)

    body = {
        "command_type": "read_dtcs",
        "components": ["ECU_ENGINE"],
        "correlation_id": "test-idempotency-key-001",
    }

    # First POST — should succeed (200)
    resp1 = commands_lambda.handler(_event(_VEHICLE_ID, body), None)
    assert resp1["statusCode"] == 200, f"First POST should succeed: {resp1}"

    # Mock DDB PutItem to raise ConditionalCheckFailedException on the second call
    original_put = commands_lambda.COMMANDS_TABLE.put_item

    def raise_on_second_call(Item, ConditionExpression=None, **kwargs):
        raise botocore.exceptions.ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": "Conditional request failed"}},
            "PutItem",
        )

    with patch.object(commands_lambda.COMMANDS_TABLE, "put_item", side_effect=raise_on_second_call):
        # Second POST — same correlation_id should return 409
        resp2 = commands_lambda.handler(_event(_VEHICLE_ID, body), None)

    assert resp2["statusCode"] == 409, f"Second POST with same correlation_id should return 409: {resp2}"
    body_parsed = json.loads(resp2["body"])
    assert "correlation_id" in body_parsed["error"].lower() or "already" in body_parsed["error"].lower(), (
        f"Expected 409 error about duplicate correlation_id, got: {body_parsed['error']!r}"
    )


def test_sovd_send_generates_server_side_correlation_id_when_absent(commands_lambda):
    """FG2.3: POST without correlation_id generates a UUID4 hex server-side."""
    import re

    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    _seed_vehicle(_VEHICLE_ID, _VIN)

    body = {
        "command_type": "read_dtcs",
        "components": ["ECU_ENGINE"],
        # no correlation_id supplied
    }
    resp = commands_lambda.handler(_event(_VEHICLE_ID, body), None)
    assert resp["statusCode"] == 200, resp
    resp_body = json.loads(resp["body"])

    returned_id = resp_body.get("commandId") or resp_body.get("correlationId")
    assert returned_id, f"Response must include a server-generated commandId/correlationId; got: {resp_body}"
    assert re.fullmatch(r'[a-f0-9]{32}', returned_id), (
        f"Server-generated correlation_id must be a UUID4 hex (32 lowercase hex chars). "
        f"Got: {returned_id!r}"
    )



# ── Task 5.0: data-source gate for clear_dtcs ────────────────────────────────
#
# Spec § D-5 corollary: the gate reads the VEHICLE's dataSource, not the DTC row.
# cloud-telemetry (OEM1) vehicles must be rejected with 400 before any MQTT
# publish or DDB write. Missing dataSource defaults to vehicle-telemetry.

def _seed_vehicle_with_data_source(vehicle_id: str, vin: str, data_source: str | None = None):
    """Seed a vehicle with an optional dataSource attribute."""
    table = boto3.resource("dynamodb", region_name=_REGION).Table(_VEHICLES_TABLE)
    item: dict = {"vehicleId": vehicle_id, "vin": vin}
    if data_source is not None:
        item["dataSource"] = data_source
    table.put_item(Item=item)


_OEM1_VEHICLE_ID = "VEH-OEM1-001"
_OEM1_VIN = "1TEST00000OEM10001"


def test_clear_dtcs_rejected_for_cloud_telemetry_vehicle(commands_lambda):
    """§ D-5: clear_dtcs on a cloud-telemetry vehicle must return 400.

    OEM1 fault status is owned by the upstream feed; an out-of-band clear does
    nothing and will be re-asserted. No MQTT publish and no DDB row on rejection.
    Mutation catch: if the gate is removed, this returns 200 instead of 400.
    """
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    _seed_vehicle_with_data_source(_OEM1_VEHICLE_ID, _OEM1_VIN, "cloud-telemetry")

    body = {
        "command_type": "clear_dtcs",
        "components": ["ECU_ENGINE"],
        "attestation": _VALID_ATTESTATION,
    }
    resp = commands_lambda.handler(_event(_OEM1_VEHICLE_ID, body), None)
    assert resp["statusCode"] == 400, (
        f"clear_dtcs on a cloud-telemetry vehicle must be rejected 400. "
        f"Got: {resp['statusCode']} — {resp.get('body', '')}"
    )
    resp_body = json.loads(resp["body"])
    assert "OEM feed" in resp_body.get("error", ""), (
        f"Error must name the OEM feed as the owner. Got: {resp_body!r}"
    )
    # No MQTT publish on rejection
    mock_iot.publish.assert_not_called()


def test_clear_dtcs_allowed_for_vehicle_telemetry(commands_lambda):
    """§ D-5: clear_dtcs on a vehicle-telemetry vehicle must NOT be blocked.

    Mutation catch: if the gate is widened to block vehicle-telemetry, this
    fails because an FWE vehicle can no longer be cleared.
    """
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    _seed_vehicle_with_data_source(_VEHICLE_ID, _VIN, "vehicle-telemetry")

    body = {
        "command_type": "clear_dtcs",
        "components": ["ECU_ENGINE"],
        "attestation": _VALID_ATTESTATION,
    }
    resp = commands_lambda.handler(_event(_VEHICLE_ID, body), None)
    assert resp["statusCode"] == 200, (
        f"clear_dtcs on a vehicle-telemetry vehicle must be accepted. "
        f"Got: {resp['statusCode']} — {resp.get('body', '')}"
    )
    mock_iot.publish.assert_called_once()


def test_clear_dtcs_refused_when_data_source_absent(commands_lambda):
    """Absent ``dataSource`` (no ``oem_source`` hint) fails closed → 400.

    MUTATION (c): if the classifier is changed to default absent ``dataSource`` to
    ``'vehicle-telemetry'``, the gate allows the clear and this test fails because
    it receives 200 instead of 400.

    This test replaces the old ``test_clear_dtcs_allowed_when_data_source_absent``
    (which asserted 200/allowed).  Fix Group 15 changes the contract: absent
    ``dataSource`` without a legacy ``oem_source`` hint is now fail-closed — the
    gate cannot know the vehicle's classification and refuses the operation rather
    than guessing open.  Zero staging vehicles are affected (all 155 carry a
    ``dataSource`` per the 2026-10-01 pre-build scan).
    """
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    # Vehicle with NO dataSource and NO oem_source (genuinely unclassifiable).
    _seed_vehicle(_VEHICLE_ID, _VIN)

    body = {
        "command_type": "clear_dtcs",
        "components": ["ECU_ENGINE"],
        "attestation": _VALID_ATTESTATION,
    }
    resp = commands_lambda.handler(_event(_VEHICLE_ID, body), None)
    assert resp["statusCode"] == 400, (
        f"clear_dtcs on a vehicle with no dataSource and no oem_source must be "
        f"refused with 400 (fail-closed). "
        f"Got: {resp['statusCode']} — {resp.get('body', '')}"
    )
    resp_body = json.loads(resp["body"])
    assert "could not determine" in resp_body.get("error", "").lower(), (
        f"Error must state that the data source could not be determined. "
        f"Got: {resp_body!r}"
    )
    mock_iot.publish.assert_not_called()


_LEGACY_OEM1_VEHICLE_ID = "VEH-OEM1-LEGACY-001"
_LEGACY_OEM1_VIN = "1TEST00000OEM1LEG1"


def _seed_vehicle_with_oem_source(vehicle_id: str, vin: str, oem_source: str):
    """Seed a legacy vehicle item with ``oem_source`` but no ``dataSource``."""
    table = boto3.resource("dynamodb", region_name=_REGION).Table(_VEHICLES_TABLE)
    table.put_item(Item={"vehicleId": vehicle_id, "vin": vin, "oem_source": oem_source})


def test_clear_dtcs_rejected_for_cloud_oem1_vehicle(commands_lambda):
    """``dataSource: 'cloud-oem1'`` vehicle must be rejected with 400 citing OEM feed.

    MUTATION (a): if ``cloud-oem1`` is dropped from ``CLOUD_DATA_SOURCES``, the
    classifier returns ``None`` (unrecognised), the gate returns 400 with
    "could not determine" instead of "OEM feed", and this assertion fails because
    the error body does not name the OEM feed.

    Seeds ``cloud-oem1`` (NOT ``cloud-telemetry``) so the test guards the presence
    of ``cloud-oem1`` in the cloud set non-vacuously.
    """
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    _seed_vehicle_with_data_source(_OEM1_VEHICLE_ID, _OEM1_VIN, "cloud-oem1")

    body = {
        "command_type": "clear_dtcs",
        "components": ["ECU_ENGINE"],
        "attestation": _VALID_ATTESTATION,
    }
    resp = commands_lambda.handler(_event(_OEM1_VEHICLE_ID, body), None)
    assert resp["statusCode"] == 400, (
        f"clear_dtcs on a cloud-oem1 vehicle must be rejected 400. "
        f"Got: {resp['statusCode']} — {resp.get('body', '')}"
    )
    resp_body = json.loads(resp["body"])
    assert "OEM feed" in resp_body.get("error", ""), (
        f"Error for cloud-oem1 vehicle must name the OEM feed. Got: {resp_body!r}"
    )
    mock_iot.publish.assert_not_called()


def test_clear_dtcs_rejected_for_legacy_oem1_vehicle(commands_lambda):
    """Legacy vehicle with ``oem_source: 'oem1'`` (no ``dataSource``) → rejected 400.

    This exercises the dual-read path: ``dataSource`` is absent, but ``oem_source``
    identifies the vehicle as OEM1.  The gate must refuse with the OEM feed message,
    not the "could not determine" message.

    Seeds ``oem_source: 'oem1'`` (NOT ``dataSource: 'cloud-telemetry'``) to prove
    the dual-read fallback works independently of the primary ``dataSource`` check.
    """
    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    _seed_vehicle_with_oem_source(_LEGACY_OEM1_VEHICLE_ID, _LEGACY_OEM1_VIN, "oem1")

    body = {
        "command_type": "clear_dtcs",
        "components": ["ECU_ENGINE"],
        "attestation": _VALID_ATTESTATION,
    }
    resp = commands_lambda.handler(_event(_LEGACY_OEM1_VEHICLE_ID, body), None)
    assert resp["statusCode"] == 400, (
        f"clear_dtcs on a legacy oem1 vehicle must be rejected 400. "
        f"Got: {resp['statusCode']} — {resp.get('body', '')}"
    )
    resp_body = json.loads(resp["body"])
    assert "OEM feed" in resp_body.get("error", ""), (
        f"Error for legacy oem1 vehicle must name the OEM feed. Got: {resp_body!r}"
    )
    mock_iot.publish.assert_not_called()


def test_clear_dtcs_refused_on_vehicle_table_exception(commands_lambda):
    """A DynamoDB read exception must fail closed → 400 "could not determine".

    MUTATION (b): if the exception handler in ``_get_vehicle_data_source`` is changed
    to return ``'vehicle-telemetry'`` (the old fail-open behaviour), the gate allows
    the clear and this test fails because it receives 200 instead of 400.

    This is the throttle scenario: the vehicles table is temporarily unavailable,
    and the old code opened the clear gate for the duration of the outage.

    Implementation note: ``_get_vehicle_data_source`` creates a new ``ddb.Table()``
    instance on every call, so patching a specific instance's ``get_item`` does not
    reach the newly-created one.  We instead patch ``commands_lambda.classify_vehicle_data_source``
    (the imported binding) to raise, which forces ``_get_vehicle_data_source`` into its
    ``except`` branch and exercises exactly the path mutation (b) guards.
    """
    from unittest.mock import patch as _patch
    import botocore.exceptions

    mock_iot = MagicMock()
    commands_lambda.iot_data = mock_iot
    # Seed the vehicle so _resolve_vehicle_id_to_vin succeeds (VIN resolution is
    # a separate read that runs before _get_vehicle_data_source).
    _seed_vehicle_with_data_source(_VEHICLE_ID, _VIN, "vehicle-telemetry")

    body = {
        "command_type": "clear_dtcs",
        "components": ["ECU_ENGINE"],
        "attestation": _VALID_ATTESTATION,
    }

    def _raise_throttle(_item):
        raise botocore.exceptions.ClientError(
            {
                "Error": {
                    "Code": "ProvisionedThroughputExceededException",
                    "Message": "Rate exceeded",
                }
            },
            "GetItem",
        )

    # Patch the imported binding in commands_lambda's namespace.  When the real
    # code runs: classify_vehicle_data_source raises → _get_vehicle_data_source
    # catches it → returns None → gate refuses with 400.
    # When mutation (b) is applied: classify_vehicle_data_source still raises →
    # _get_vehicle_data_source catches it → returns 'vehicle-telemetry' → gate
    # allows → returns 200 → this assertion fails.
    with _patch.object(commands_lambda, "classify_vehicle_data_source", side_effect=_raise_throttle):
        resp = commands_lambda.handler(_event(_VEHICLE_ID, body), None)

    assert resp["statusCode"] == 400, (
        f"clear_dtcs must be refused with 400 when the vehicles-table read throws. "
        f"Got: {resp['statusCode']} — {resp.get('body', '')}"
    )
    resp_body = json.loads(resp["body"])
    assert "could not determine" in resp_body.get("error", "").lower(), (
        f"Error on read exception must state that the data source could not be "
        f"determined. Got: {resp_body!r}"
    )
    mock_iot.publish.assert_not_called()
