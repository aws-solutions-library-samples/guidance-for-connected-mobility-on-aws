# SPDX-License-Identifier: Apache-2.0
"""GET /api/geofences[?fleetId=] — the fleet map's fence list.

Spec 2026-12-12-geofencing D13 item 2 / T1.3; issues/2026-12-12-fleet-map-all-fences-read/.

moto tables model the REAL staging schemas (checked read-only 2026-12-12):
  fleet-enrollment PK=`FLEET#<fleetId>`, SK=`VEHICLE#<vehicleId>`, attributes fleetId/vehicleId;
  fleets PK=fleetId; geofences PK=geofenceId.
`_GEOFENCE_PAGE_LIMIT = 1` forces real multi-page Scans/Queries.

Mutations (mutation-record-g1.md):
  - skip the fleet-claim check (`fleet_id not in claimed`)   -> test_operator_refused_other_fleet fails
  - treat an empty claim set as "all"                         -> test_operator_with_empty_claim_is_403 fails
  - drop the vehicle filter (return every row to operators)   -> test_operator_sees_own_fleet_only fails
  - stop following LastEvaluatedKey                           -> test_reads_every_page fails
"""
from __future__ import annotations

import importlib
import json
import os
import sys

import boto3
import pytest
from moto import mock_aws

_STAGE = "test"
_REGION = "us-west-2"
GEOFENCES = f"cms-{_STAGE}-storage-geofences"
ENROLL = f"cms-{_STAGE}-storage-fleet-enrollment"
FLEETS = f"cms-{_STAGE}-storage-fleets"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")

A_CARS = ["VEH-A-1", "VEH-A-2", "VEH-A-3"]
B_CARS = ["VEH-B-1"]


def _tables():
    c = boto3.client("dynamodb", region_name=_REGION)
    c.create_table(TableName=GEOFENCES, BillingMode="PAY_PER_REQUEST",
                   KeySchema=[{"AttributeName": "geofenceId", "KeyType": "HASH"}],
                   AttributeDefinitions=[{"AttributeName": "geofenceId", "AttributeType": "S"},
                                         {"AttributeName": "vehicleId", "AttributeType": "S"}],
                   GlobalSecondaryIndexes=[{"IndexName": "vehicleId-index",
                                            "KeySchema": [{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                                            "Projection": {"ProjectionType": "ALL"}}])
    c.create_table(TableName=ENROLL, BillingMode="PAY_PER_REQUEST",
                   KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"},
                              {"AttributeName": "SK", "KeyType": "RANGE"}],
                   AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                                         {"AttributeName": "SK", "AttributeType": "S"}])
    c.create_table(TableName=FLEETS, BillingMode="PAY_PER_REQUEST",
                   KeySchema=[{"AttributeName": "fleetId", "KeyType": "HASH"}],
                   AttributeDefinitions=[{"AttributeName": "fleetId", "AttributeType": "S"}])
    r = boto3.resource("dynamodb", region_name=_REGION)
    for fid, cars in (("fleet-a", A_CARS), ("fleet-b", B_CARS)):
        r.Table(FLEETS).put_item(Item={"fleetId": fid})
        for v in cars:
            r.Table(ENROLL).put_item(Item={"PK": f"FLEET#{fid}", "SK": f"VEHICLE#{v}", "fleetId": fid, "vehicleId": v})
    r.Table(FLEETS).put_item(Item={"fleetId": "fleet-empty"})
    gf = r.Table(GEOFENCES)
    rows = [
        ("gf-a1", "VEH-A-1", True, "2026-12-01"),
        ("gf-a3", "VEH-A-3", True, "2026-12-03"),
        ("gf-a2-off", "VEH-A-2", False, "2026-12-02"),
        ("gf-b1", "VEH-B-1", True, "2026-12-04"),
        ("gf-all", "ALL", True, "2026-12-05"),
        ("gf-all-off", "ALL", False, "2026-12-06"),
        ("gf-orphan", "VEH-NOFLEET", True, "2026-12-07"),
        ("gf-blank", "", True, "2026-11-30"),
    ]
    for gid, vid, active, created in rows:
        item = {"geofenceId": gid, "vehicleId": vid, "active": active, "createdAt": created,
                "name": gid, "centerLat": "1", "centerLng": "2", "radiusKm": "1"}
        if not vid:
            del item["vehicleId"]   # a row with no vehicleId (written around the API)
        gf.put_item(Item=item)


@pytest.fixture
def cl(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_STAGE", _STAGE)
    monkeypatch.setenv("GEOFENCES_TABLE", GEOFENCES)
    monkeypatch.setenv("FLEET_ENROLLMENT_TABLE_NAME", ENROLL)
    monkeypatch.setenv("FLEETS_TABLE_NAME", FLEETS)
    with mock_aws():
        _tables()
        sys.modules.pop("commands_lambda", None)
        import commands_lambda as mod
        importlib.reload(mod)
        mod._GEOFENCE_PAGE_LIMIT = 1
        yield mod


def _claims(groups: str, fleets: str | None = None) -> dict:
    c = {"cognito:groups": groups, "email": "x@example.com", "sub": "sub-1"}
    if fleets is not None:
        c["custom:fleetIds"] = fleets
    return c


def _get(mod, claims, fleet_id=None, path="/api/geofences"):
    ev = {"path": path, "httpMethod": "GET", "body": None,
          "queryStringParameters": ({"fleetId": fleet_id} if fleet_id is not None else None),
          "requestContext": {"authorizer": {"claims": claims}}}
    r = mod.handler(ev, None)
    return r["statusCode"], json.loads(r["body"])


def _ids(body) -> list[str]:
    return [g["geofenceId"] for g in body["geofences"]]


# ── operator / viewer ─────────────────────────────────────────────────────────

def test_operator_sees_own_fleet_only(cl):
    status, body = _get(cl, _claims("fleet-operator", "fleet-a"), "fleet-a")
    assert status == 200
    # newest first; inactive rows, other fleets and a row with no vehicleId left out
    assert _ids(body) == ["gf-all", "gf-a3", "gf-a1"]
    assert body["count"] == 3


def test_operator_without_fleet_param_gets_every_claimed_fleet(cl):
    status, body = _get(cl, _claims("fleet-operator", "fleet-a,fleet-b"))
    assert status == 200
    assert _ids(body) == ["gf-all", "gf-b1", "gf-a3", "gf-a1"]


def test_viewer_reads_own_fleet(cl):
    status, body = _get(cl, _claims("fleet-viewer", "fleet-b"), "fleet-b")
    assert status == 200
    assert _ids(body) == ["gf-all", "gf-b1"]


def test_operator_refused_other_fleet(cl):
    status, body = _get(cl, _claims("fleet-operator", "fleet-a"), "fleet-b")
    assert status == 403
    assert "gf-b1" not in json.dumps(body)


def test_operator_unknown_fleet_is_403_not_404(cl):
    status, body = _get(cl, _claims("fleet-operator", "fleet-a"), "fleet-nope")
    other_status, other_body = _get(cl, _claims("fleet-operator", "fleet-a"), "fleet-b")
    assert status == other_status == 403
    # unknown and not-yours read the same apart from the echoed id, so a fleet id can't be probed
    assert body["error"].replace("fleet-nope", "X") == other_body["error"].replace("fleet-b", "X")


def test_row_without_vehicle_id_is_admin_only(cl):
    _, op = _get(cl, _claims("fleet-operator", "fleet-a,fleet-b"))
    _, admin = _get(cl, _claims("platform-admin"))
    assert "gf-blank" not in _ids(op)
    assert "gf-blank" in _ids(admin)


@pytest.mark.parametrize("fleets", [None, "", " , ,"])
def test_operator_with_empty_claim_is_403(cl, fleets):
    status, body = _get(cl, _claims("fleet-operator", fleets))
    assert status == 403
    assert body == {"error": "Caller has no fleet assignments."}


def test_driver_self_is_403(cl):
    ev_claims = {"custom:driverId": "DRV-1", "email": "d@example.com"}
    status, _ = _get(cl, ev_claims, "fleet-a")
    assert status == 403


@pytest.mark.parametrize("groups", ["", "fleet-guest", "dms-technician"])
def test_groupless_guest_and_technician_are_403(cl, groups):
    status, _ = _get(cl, _claims(groups, "fleet-a"), "fleet-a")
    assert status == 403


# ── admin ─────────────────────────────────────────────────────────────────────

def test_admin_without_fleet_gets_every_active_fence(cl):
    status, body = _get(cl, _claims("platform-admin"))
    assert status == 200
    assert _ids(body) == ["gf-orphan", "gf-all", "gf-b1", "gf-a3", "gf-a1", "gf-blank"]


def test_admin_any_fleet(cl):
    status, body = _get(cl, _claims("platform-admin"), "fleet-b")
    assert status == 200
    assert _ids(body) == ["gf-all", "gf-b1"]


def test_admin_unknown_fleet_is_404(cl):
    status, body = _get(cl, _claims("platform-admin"), "fleet-nope")
    assert status == 404
    assert body == {"error": "Unknown fleetId: fleet-nope"}


def test_admin_fleet_with_no_cars_gets_only_all_rows(cl):
    status, body = _get(cl, _claims("platform-admin"), "fleet-empty")
    assert status == 200
    assert _ids(body) == ["gf-all"]


def test_reads_every_page(cl):
    # page limit 1: 7 geofence rows and 3 enrollment rows are each read one per page
    status, body = _get(cl, _claims("fleet-operator", "fleet-a"), "fleet-a")
    assert status == 200 and "gf-a1" in _ids(body) and "gf-a3" in _ids(body)


def test_duplicate_rows_are_returned_once(cl, monkeypatch):
    real = cl._paged
    monkeypatch.setattr(cl, "_paged", lambda fn, **kw: (real(fn, **kw) * 2) if fn == cl.GEOFENCES_TABLE.scan else real(fn, **kw))
    status, body = _get(cl, _claims("fleet-operator", "fleet-b"), "fleet-b")
    assert _ids(body) == ["gf-all", "gf-b1"]


# ── the old ALL route ─────────────────────────────────────────────────────────

def test_old_all_route_for_operator_is_403_naming_fleet_route(cl):
    status, body = _get(cl, _claims("fleet-operator", "fleet-a"), path="/api/geofences/ALL")
    assert status == 403
    assert "GET /api/geofences?fleetId=" in body["error"]


def test_old_all_route_for_admin_unchanged(cl):
    status, body = _get(cl, _claims("platform-admin"), path="/api/geofences/ALL")
    assert status == 200
    assert sorted(_ids(body)) == ["gf-all", "gf-all-off"]   # old behaviour: every ALL row, no active filter


def test_old_all_route_for_driver_keeps_driver_message(cl):
    status, body = _get(cl, {"custom:driverId": "DRV-1"}, path="/api/geofences/ALL")
    assert status == 403
    assert "fleetId" not in body["error"]
