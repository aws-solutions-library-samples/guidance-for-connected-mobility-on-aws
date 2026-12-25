# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# issues/2026-12-16-commands-admin-viewer-writes/: a platform-admin,fleet-viewer token is read-only on every
# write route of the commands Lambda, the same rule as main_api's `is_read_only` and the fence writes
# (issues/2026-12-16-fence-write-admin-viewer/). Before the fix `_authorize_per_vin` returned for admins before
# its viewer check, so such a token could send vehicle commands. Reads are unchanged.

import json

import boto3
import pytest

from tests.test_sovd_authz import (  # noqa: F401  (fixture re-export)
    _COMMANDS_TABLE,
    _REGION,
    _seed_enrollment,
    _seed_vehicle,
    commands_lambda,
)

FLEET = "fleet-av"
VID = "VEH-AV-1"
VIN = "1AVTEST0000000001"
VIEWER_403 = "Read-only (fleet-viewer) tokens may not call write routes."


def _claims(groups: str, fleets: str = FLEET) -> dict:
    return {"cognito:groups": groups, "email": "av@example.com", "custom:fleetIds": fleets, "sub": "av-sub"}


ADMIN_VIEWER = _claims("platform-admin,fleet-viewer", "")
ADMIN_VIEWER_FLEET = _claims("platform-admin,fleet-viewer")
ADMIN = _claims("platform-admin", "")
ADMIN_VIEWER_OPERATOR = _claims("platform-admin,fleet-viewer,fleet-operator")

_ATTEST = {"text": "I have verified the underlying repair is complete", "user_email": "av@example.com",
           "timestamp_ms": 1735000000000}

# Every POST /api/commands/{vehicleId} body shape, one per write path behind `_authorize_per_vin(write_route=True)`.
WRITE_BODIES = {
    "actuator": {"commandName": "SetLockState", "value": 1},
    "stored_data_upload": {"commandName": "request_stored_data_upload"},
    "someip": {"commandName": "someip_set_boolean", "value": True},
    "read_dtcs": {"command_type": "read_dtcs", "components": ["ECU_ENGINE"], "include_freeze_frame": False},
    "read_identity": {"command_type": "read_identity", "components": ["ECU_ENGINE"]},
    "read_freeze_frames": {"command_type": "read_freeze_frames", "components": ["ECU_ENGINE"]},
    "read_data": {"command_type": "read_data", "components": ["ECU_ENGINE"]},
    "clear_dtcs": {"command_type": "clear_dtcs", "components": ["ECU_ENGINE"], "attestation": _ATTEST},
    "run_routine": {"command_type": "run_routine", "components": ["ECU_ENGINE"], "routine_id": "0x0203",
                    "attestation": _ATTEST},
    "state_template": {"command_type": "state_template", "operation": "fetch_snapshot",
                       "stateTemplateName": "lks-default"},
}


def _post(mod, body: dict, claims: dict, vid: str = VID) -> dict:
    return mod.handler({"path": f"/api/commands/{vid}", "httpMethod": "POST", "body": json.dumps(body),
                        "requestContext": {"authorizer": {"claims": claims}}}, None)


def _get(mod, path: str, claims: dict, params=None) -> dict:
    return mod.handler({"path": path, "httpMethod": "GET", "queryStringParameters": params,
                        "requestContext": {"authorizer": {"claims": claims}}}, None)


def _command_rows() -> int:
    return len(boto3.resource("dynamodb", region_name=_REGION).Table(_COMMANDS_TABLE).scan()["Items"])


@pytest.fixture
def seeded(commands_lambda):
    boto3.client("dynamodb", region_name=_REGION).create_table(
        TableName="cms-test-storage-geofences",
        KeySchema=[{"AttributeName": "geofenceId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"}
                              for n in ("geofenceId", "vehicleId", "fleetId")],
        GlobalSecondaryIndexes=[{"IndexName": f"{n}-index", "KeySchema": [{"AttributeName": n, "KeyType": "HASH"}],
                                 "Projection": {"ProjectionType": "ALL"}} for n in ("vehicleId", "fleetId")],
        BillingMode="PAY_PER_REQUEST",
    )
    _seed_vehicle(VID, VIN)
    _seed_enrollment(FLEET, VID)
    return commands_lambda


def _error(resp) -> str:
    try:
        return json.loads(resp["body"]).get("error", "")
    except (TypeError, ValueError, AttributeError):
        return ""


@pytest.mark.parametrize("claims", [ADMIN_VIEWER, ADMIN_VIEWER_FLEET], ids=["no-fleets", "with-fleet"])
@pytest.mark.parametrize("shape", sorted(WRITE_BODIES))
def test_admin_viewer_refused_on_every_command_write(seeded, shape, claims):
    resp = _post(seeded, WRITE_BODIES[shape], claims)
    assert resp["statusCode"] == 403, (shape, resp)
    assert _error(resp) == VIEWER_403
    assert _command_rows() == 0


@pytest.mark.parametrize("claims", [ADMIN, ADMIN_VIEWER_OPERATOR], ids=["admin", "admin-viewer-operator"])
@pytest.mark.parametrize("shape", sorted(WRITE_BODIES))
def test_admin_without_read_only_passes_the_role_gate(seeded, shape, claims):
    """Control: the gate refuses only the read-only combination. Downstream gates may still answer
    (400 on a feature flag, 404, 503), but never with the viewer refusal."""
    resp = _post(seeded, WRITE_BODIES[shape], claims)
    assert _error(resp) != VIEWER_403, (shape, resp)


def test_admin_viewer_unknown_vehicle_still_refused_before_lookup_detail(seeded):
    """The viewer refusal does not depend on fleet membership: a car in no fleet gets the same 403."""
    _seed_vehicle("VEH-AV-ORPHAN", "1AVTEST0000000002")
    resp = _post(seeded, WRITE_BODIES["actuator"], ADMIN_VIEWER, vid="VEH-AV-ORPHAN")
    assert resp["statusCode"] == 403 and _error(resp) == VIEWER_403


def test_admin_viewer_reads_unchanged(seeded):
    """Reads: history, routines, the admin-only ALL fence list and the fleet fence list stay open to admin+viewer."""
    assert _get(seeded, f"/api/commands/{VID}", ADMIN_VIEWER)["statusCode"] == 200
    routines = _get(seeded, f"/api/commands/{VID}/routines", ADMIN_VIEWER)
    assert _error(routines) != VIEWER_403 and routines["statusCode"] != 403, routines
    assert _get(seeded, "/api/geofences/ALL", ADMIN_VIEWER)["statusCode"] == 200
    assert _get(seeded, f"/api/geofences/{VID}", ADMIN_VIEWER)["statusCode"] == 200


def test_plain_viewer_unchanged(seeded):
    resp = _post(seeded, WRITE_BODIES["actuator"], _claims("fleet-viewer"))
    assert resp["statusCode"] == 403 and _error(resp) == VIEWER_403
    assert _get(seeded, f"/api/commands/{VID}", _claims("fleet-viewer"))["statusCode"] == 200


def test_authorize_admin_only_write_refuses_admin_viewer(seeded):
    """`_authorize_admin_only(write_route=True)` (fences on every car) refuses admin+viewer; the read form
    (GET /api/geofences/ALL) still admits it."""
    av = seeded._extract_caller({"requestContext": {"authorizer": {"claims": ADMIN_VIEWER}}})
    admin = seeded._extract_caller({"requestContext": {"authorizer": {"claims": ADMIN}}})
    assert seeded._authorize_admin_only(av, write_route=True)["statusCode"] == 403
    assert seeded._authorize_admin_only(av) is None
    assert seeded._authorize_admin_only(admin, write_route=True) is None
