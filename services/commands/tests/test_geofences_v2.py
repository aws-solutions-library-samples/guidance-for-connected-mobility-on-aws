# SPDX-License-Identifier: Apache-2.0
"""Commands API v2 fences: schema 2 create / list / update / delete, D2/D3 validation, S17 scoping.

Spec 2026-12-12-geofencing D2, D3, D11, S16, S17, S19 (fleet-route half); task T2.3 (red), T3.5 (green).

moto tables model the REAL staging schemas (checked read-only 2026-12-12; storage_stack.py):
  geofences           PK geofenceId; GSIs vehicleId-index (vehicleId) and fleetId-index (fleetId, new in D2)
  fleet-enrollment    PK `FLEET#<fleetId>`, SK `VEHICLE#<vehicleId>`; GSI vehicleId-index (vehicleId, fleetId)
  fleets              PK fleetId (fleetType `oem-owner` for owner-app fleets, F15)
  critical-event-rules PK event_id; the six geofence rows carry `family: geofence`, `fence_rule`
                      and `param_bounds` (the same shape test_seed_critical_events.py pins for the seeder)
  vehicles            PK vehicleId
`_GEOFENCE_PAGE_LIMIT = 1` forces real multi-page Scans/Queries (Group 1 convention).

Contract this file pins for T3.5 (beyond the spec text):
  - success is 200 or 201 with `geofenceId` (top level or under `geofence`); refusals write nothing.
  - validation failure 400; wrong fleet / scope 403; unknown fence 404; stale `version` on PUT 409.
  - rule bounds come from the catalog row's `param_bounds` ({param: {min, max}}), not a constant:
    test_dwell_bounds_come_from_the_catalog_row narrows the stored row and expects the API to follow.
  - every write to the geofences table goes through `GEOFENCES_TABLE` (the module's one handle).

Mutations to run in T3.5 (mutation-record-g3-5.md):
  - empty claim set treated as "all"           -> test_empty_claim_set_is_refused_everywhere fails
  - accept `kind: home` on the fleet route      -> test_kind_home_refused_on_fleet_route fails
  - drop the `version` condition on PUT          -> test_put_lost_update_race_is_409 fails
  - skip the fleet claim on create               -> test_operator_cannot_create_on_other_fleet fails
  - hardcode the dwell bounds                    -> test_dwell_bounds_come_from_the_catalog_row fails
  - drop a name rule (`<>{}` or `://`)           -> test_name_rules_refused[...] fails
"""
from __future__ import annotations

import importlib
import json
import math
import os
import re
import sys

import boto3
import pytest
from moto import mock_aws

_STAGE = "test"
_REGION = "us-west-2"
GEOFENCES = f"cms-{_STAGE}-storage-geofences"
ENROLL = f"cms-{_STAGE}-storage-fleet-enrollment"
FLEETS = f"cms-{_STAGE}-storage-fleets"
RULES = f"cms-{_STAGE}-critical-event-rules"
VEHICLES = f"cms-{_STAGE}-storage-vehicles"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")

CARS = {"fleet-a": ["VEH-A-1", "VEH-A-2", "VEH-A-3"], "fleet-b": ["VEH-B-1"], "fleet-owner": ["VEH-O-1"]}
FLEET_TYPES = {"fleet-a": "fleet", "fleet-b": "fleet", "fleet-c": "fleet", "fleet-owner": "oem-owner"}

# Catalog rows as the T3.6 seeder writes them (literals here, never read from the seeder).
CATALOG = [
    {"event_id": "critical_event.geofence_enter", "family": "geofence", "fence_rule": "enter",
     "alert_code": "EVT_GEOFENCE_ENTER", "param_bounds": {}},
    {"event_id": "critical_event.geofence_exit", "family": "geofence", "fence_rule": "exit",
     "alert_code": "EVT_GEOFENCE_EXIT", "param_bounds": {}},
    {"event_id": "critical_event.geofence_dwell", "family": "geofence", "fence_rule": "dwell",
     "alert_code": "EVT_GEOFENCE_DWELL", "param_bounds": {"minutes": {"min": 5, "max": 1440}}},
    {"event_id": "critical_event.geofence_speed", "family": "geofence", "fence_rule": "speed",
     "alert_code": "EVT_GEOFENCE_SPEEDING", "param_bounds": {"limit_kph": {"min": 5, "max": 130}}},
    {"event_id": "critical_event.geofence_missed_arrival", "family": "geofence", "fence_rule": "arrival",
     "alert_code": "EVT_GEOFENCE_MISSED_ARRIVAL", "param_bounds": {"window_minutes": {"min": 1, "max": 720}}},
    {"event_id": "critical_event.vehicle_moved", "family": "geofence",
     "alert_code": "EVT_VEHICLE_MOVED", "param_bounds": {}},
]

SUB = "3f1c2b9a-0000-4000-8000-00000000abcd"
EMAIL = "op@example.com"


def _v2(gid, scope, created, *, vehicle_id=None, fleet_id=None, active=True, version=1, name=None):
    item = {"geofenceId": gid, "schemaVersion": 2, "scope": scope, "name": name or gid, "shape": "circle",
            "centerLat": "47.6", "centerLng": "-122.3", "radiusKm": "1", "rules": [{"type": "exit"}],
            "active": active, "createdAt": created, "createdBy": "sub-seed", "updatedAt": created,
            "version": version}
    if vehicle_id is not None:
        item["vehicleId"] = vehicle_id
    if fleet_id is not None:
        item["fleetId"] = fleet_id
    return item


SEED_FENCES = [
    _v2("gf-v-a1", "vehicle", "2026-12-01", vehicle_id="VEH-A-1"),
    _v2("gf-f-a", "fleet", "2026-12-02", fleet_id="fleet-a"),
    _v2("gf-f-a-off", "fleet", "2026-12-02b", fleet_id="fleet-a", active=False),
    _v2("gf-f-b", "fleet", "2026-12-03", fleet_id="fleet-b"),
    _v2("gf-all", "all", "2026-12-04", vehicle_id="ALL"),
    _v2("gf-v-b1", "vehicle", "2026-12-05", vehicle_id="VEH-B-1"),
    _v2("gf-f-nofleet", "fleet", "2026-12-06"),  # fleet scope with no fleetId: admin-only (fail closed)
    # a schema 1 row (pre-migration) on a fleet-a car: still listed for fleet-a
    {"geofenceId": "gf-legacy-a2", "vehicleId": "VEH-A-2", "active": True, "createdAt": "2026-11-30",
     "name": "legacy", "centerLat": "1", "centerLng": "2", "radiusKm": "1", "type": "CIRCLE"},
]


def _tables():
    c = boto3.client("dynamodb", region_name=_REGION)
    c.create_table(
        TableName=GEOFENCES, BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "geofenceId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "geofenceId", "AttributeType": "S"},
                              {"AttributeName": "vehicleId", "AttributeType": "S"},
                              {"AttributeName": "fleetId", "AttributeType": "S"}],
        GlobalSecondaryIndexes=[
            {"IndexName": "vehicleId-index", "KeySchema": [{"AttributeName": "vehicleId", "KeyType": "HASH"}],
             "Projection": {"ProjectionType": "ALL"}},
            {"IndexName": "fleetId-index", "KeySchema": [{"AttributeName": "fleetId", "KeyType": "HASH"}],
             "Projection": {"ProjectionType": "ALL"}},
        ])
    c.create_table(
        TableName=ENROLL, BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                              {"AttributeName": "SK", "AttributeType": "S"},
                              {"AttributeName": "vehicleId", "AttributeType": "S"},
                              {"AttributeName": "fleetId", "AttributeType": "S"}],
        GlobalSecondaryIndexes=[{"IndexName": "vehicleId-index",
                                 "KeySchema": [{"AttributeName": "vehicleId", "KeyType": "HASH"},
                                               {"AttributeName": "fleetId", "KeyType": "RANGE"}],
                                 "Projection": {"ProjectionType": "ALL"}}])
    for name, pk in ((FLEETS, "fleetId"), (RULES, "event_id"), (VEHICLES, "vehicleId")):
        c.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                       KeySchema=[{"AttributeName": pk, "KeyType": "HASH"}],
                       AttributeDefinitions=[{"AttributeName": pk, "AttributeType": "S"}])
    r = boto3.resource("dynamodb", region_name=_REGION)
    for fid, ftype in FLEET_TYPES.items():
        r.Table(FLEETS).put_item(Item={"fleetId": fid, "fleetType": ftype})
    for fid, cars in CARS.items():
        for v in cars:
            r.Table(ENROLL).put_item(Item={"PK": f"FLEET#{fid}", "SK": f"VEHICLE#{v}", "fleetId": fid, "vehicleId": v})
            r.Table(VEHICLES).put_item(Item={"vehicleId": v, "vin": v.replace("-", "") + "0000", "fleetId": fid})
    for row in CATALOG:
        r.Table(RULES).put_item(Item={**row, "kind": "event", "rule_version": 1, "enabled": False})
    for row in SEED_FENCES:
        r.Table(GEOFENCES).put_item(Item=row)


@pytest.fixture
def cl(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_STAGE", _STAGE)
    monkeypatch.setenv("GEOFENCES_TABLE", GEOFENCES)
    monkeypatch.setenv("FLEET_ENROLLMENT_TABLE_NAME", ENROLL)
    monkeypatch.setenv("FLEETS_TABLE_NAME", FLEETS)
    monkeypatch.setenv("CRITICAL_EVENT_RULES_TABLE", RULES)
    monkeypatch.setenv("CRITICAL_EVENT_RULES_TABLE_NAME", RULES)
    monkeypatch.setenv("VEHICLES_TABLE_NAME", VEHICLES)
    with mock_aws():
        _tables()
        import _lib.fleet_membership as fm
        fm._ddb_client = None
        sys.modules.pop("commands_lambda", None)
        import commands_lambda as mod
        importlib.reload(mod)
        mod._GEOFENCE_PAGE_LIMIT = 1
        yield mod


# ── helpers ───────────────────────────────────────────────────────────────────

def _claims(groups: str, fleets: str | None = None) -> dict:
    c = {"cognito:groups": groups, "email": EMAIL, "sub": SUB}
    if fleets is not None:
        c["custom:fleetIds"] = fleets
    return c


OP_A = _claims("fleet-operator", "fleet-a")
OP_AB = _claims("fleet-operator", "fleet-a,fleet-b")
ADMIN = _claims("platform-admin")
VIEWER_A = _claims("fleet-viewer", "fleet-a")
DRIVER = {"custom:driverId": "DRV-1", "email": "d@example.com", "sub": "sub-driver"}


def _req(mod, method, path, claims, body=None, qs=None):
    ev = {"path": path, "httpMethod": method, "body": None if body is None else json.dumps(body),
          "queryStringParameters": qs, "pathParameters": None,
          "requestContext": {"authorizer": {"claims": claims}}}
    r = mod.handler(ev, None)
    return r["statusCode"], json.loads(r["body"] or "{}")


def _post(mod, claims, body):
    return _req(mod, "POST", "/api/geofences", claims, body)


def _put(mod, gid, claims, body):
    return _req(mod, "PUT", f"/api/geofences/{gid}", claims, body)


def _delete(mod, gid, claims):
    return _req(mod, "DELETE", f"/api/geofences/{gid}", claims)


def _list(mod, claims, fleet_id=None):
    return _req(mod, "GET", "/api/geofences", claims, qs=({"fleetId": fleet_id} if fleet_id else None))


def _ids(body) -> list[str]:
    return [g["geofenceId"] for g in body["geofences"]]


def _row(gid) -> dict | None:
    return boto3.resource("dynamodb", region_name=_REGION).Table(GEOFENCES).get_item(
        Key={"geofenceId": gid}).get("Item")


def _all_rows() -> dict:
    t = boto3.resource("dynamodb", region_name=_REGION).Table(GEOFENCES)
    items, kw = [], {}
    while True:
        resp = t.scan(**kw)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return {i["geofenceId"]: i for i in items}
        kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _created_id(body) -> str:
    return body.get("geofenceId") or body["geofence"]["geofenceId"]


def circle(**over) -> dict:
    body = {"scope": "fleet", "fleetId": "fleet-a", "name": "Depot North", "shape": "circle",
            "centerLat": 47.6062, "centerLng": -122.3321, "radiusKm": 0.5, "rules": [{"type": "exit"}]}
    body.update(over)
    return body


# about 1.1 km x 0.75 km at 47.6 N
SQUARE = [[47.600, -122.340], [47.600, -122.330], [47.610, -122.330], [47.610, -122.340]]


def polygon(vertices=None, **over) -> dict:
    body = {"scope": "fleet", "fleetId": "fleet-a", "name": "Yard", "shape": "polygon",
            "polygon": SQUARE if vertices is None else vertices, "rules": [{"type": "enter"}]}
    body.update(over)
    return body


def _ring(n: int, radius_deg: float = 0.01, lat: float = 47.6, lng: float = -122.3) -> list:
    return [[round(lat + radius_deg * math.sin(2 * math.pi * i / n), 6),
             round(lng + radius_deg * math.cos(2 * math.pi * i / n), 6)] for i in range(n)]


def _ok(status) -> bool:
    return status in (200, 201)


def _assert_refused(mod, claims, body, *, statuses=(400,)):
    before = _all_rows()
    status, resp = _post(mod, claims, body)
    assert status in statuses, (status, resp)
    assert _all_rows() == before, "a refused create must write nothing"
    return resp


# ── create: schema 2 row ──────────────────────────────────────────────────────

def test_create_fleet_fence_writes_schema_2_row(cl):
    status, body = _post(cl, OP_A, circle(timezone="America/Los_Angeles", kind="depot"))
    assert _ok(status), body
    gid = _created_id(body)
    assert re.fullmatch(r"gf-[0-9a-f]{12}", gid), gid
    row = _row(gid)
    assert row["schemaVersion"] == 2
    assert row["scope"] == "fleet" and row["fleetId"] == "fleet-a"
    assert "vehicleId" not in row, "a fleet fence has no vehicleId (D2)"
    assert row["shape"] == "circle" and row["kind"] == "depot"
    assert row["rules"] == [{"type": "exit"}]
    assert row["active"] is True and row["version"] == 1
    assert row["createdBy"] == SUB
    assert "ttl" not in row
    assert EMAIL not in json.dumps(row, default=str), "every write records the sub, never the email (D11)"
    assert row["createdAt"] and row["updatedAt"]


def test_create_ignores_client_supplied_server_fields(cl):
    status, body = _post(cl, OP_A, circle(geofenceId="evil#id@x", createdBy="someone-else", version=99,
                                          schemaVersion=1, ttl=1, active=False))
    assert _ok(status), body
    gid = _created_id(body)
    assert gid != "evil#id@x" and re.fullmatch(r"gf-[0-9a-f]{12}", gid)
    row = _row(gid)
    assert row["createdBy"] == SUB and row["version"] == 1 and row["schemaVersion"] == 2
    assert "ttl" not in row and row["active"] is True


def test_create_vehicle_fence_on_own_car(cl):
    status, body = _post(cl, OP_A, circle(scope="vehicle", vehicleId="VEH-A-2", fleetId=None))
    assert _ok(status), body
    row = _row(_created_id(body))
    assert row["scope"] == "vehicle" and row["vehicleId"] == "VEH-A-2"
    assert not row.get("fleetId")


def test_admin_creates_all_fence_with_vehicle_id_all(cl):
    status, body = _post(cl, ADMIN, circle(scope="all", fleetId=None))
    assert _ok(status), body
    row = _row(_created_id(body))
    assert row["scope"] == "all" and row["vehicleId"] == "ALL"


def test_polygon_fence_accepted(cl):
    status, body = _post(cl, OP_A, polygon())
    assert _ok(status), body
    row = _row(_created_id(body))
    assert row["shape"] == "polygon"
    assert [[float(a), float(b)] for a, b in row["polygon"]] == SQUARE


def test_polygon_with_100_vertices_accepted(cl):
    status, body = _post(cl, OP_A, polygon(_ring(100)))
    assert _ok(status), body


def test_name_is_trimmed_and_40_chars_allowed(cl):
    status, body = _post(cl, OP_A, circle(name="  Depot North  "))
    assert _ok(status), body
    assert _row(_created_id(body))["name"] == "Depot North"
    status, body = _post(cl, OP_A, circle(name="x" * 40))
    assert _ok(status), body
    status, body = _post(cl, OP_A, circle(name="Café Zürich"))
    assert _ok(status), body


# ── create: D2 validation ─────────────────────────────────────────────────────

@pytest.mark.parametrize("shape", [None, "square", "CIRCLE"])
def test_bad_shape_refused(cl, shape):
    body = circle()
    if shape is None:
        body.pop("shape")
    else:
        body["shape"] = shape
    _assert_refused(cl, OP_A, body)


@pytest.mark.parametrize("radius,ok", [(0.04, False), (0.05, True), (100, True), (100.1, False), (-1, False)])
def test_circle_radius_bounds(cl, radius, ok):
    if ok:
        status, body = _post(cl, OP_A, circle(radiusKm=radius))
        assert _ok(status), body
    else:
        _assert_refused(cl, OP_A, circle(radiusKm=radius))


@pytest.mark.parametrize("lat,lng", [(91, 0), (-90.5, 0), (0, 181), (0, -180.1), ("nan", 0)])
def test_circle_center_out_of_range_refused(cl, lat, lng):
    _assert_refused(cl, OP_A, circle(centerLat=lat, centerLng=lng))


@pytest.mark.parametrize("name,vertices", [
    ("two vertices", [[47.60, -122.34], [47.61, -122.33]]),
    ("fewer than 3 distinct", [[47.60, -122.34], [47.61, -122.33], [47.60, -122.34]]),
    ("101 vertices", _ring(101)),
    ("self-intersecting bowtie", [[47.60, -122.34], [47.61, -122.33], [47.60, -122.33], [47.61, -122.34]]),
    ("crosses the antimeridian", [[10.0, 179.9], [10.0, -179.9], [10.1, -179.9], [10.1, 179.9]]),
    ("box under 50 m", [[47.6, -122.3], [47.6, -122.2998], [47.6002, -122.2998], [47.6002, -122.3]]),
    ("box over 200 km", [[46.0, -124.0], [46.0, -121.0], [48.5, -121.0], [48.5, -124.0]]),
    ("vertex out of range", [[47.6, -122.3], [47.6, -122.2], [95.0, -122.2]]),
])
def test_bad_polygon_refused(cl, name, vertices):
    _assert_refused(cl, OP_A, polygon(vertices))


@pytest.mark.parametrize("name", [
    "", "   ", "x" * 41, "Depot <b>", "Depot >", "Depot {x}", "Depot }", "see http://evil.example",
    "a://b", "bell\x07", "line\nbreak", "tab\there",
    # Security review g3 engine cycle 1: Cf bidi override and zero-width space, Cs lone
    # surrogate, a non-BMP emoji, Zl, Zp and Co private use.
    "Depot\u202E", "Dep\u200Bot", "Dep\ud800ot", "Depot \U0001F69A", "Dep\u2028ot", "Dep\u2029ot",
    "Dep\ue000ot",
])
def test_name_rules_refused(cl, name):
    _assert_refused(cl, OP_A, circle(name=name))


def test_missing_name_refused(cl):
    body = circle()
    body.pop("name")
    _assert_refused(cl, OP_A, body)


@pytest.mark.parametrize("kind", ["castle", "HOME", ""])
def test_unknown_kind_refused(cl, kind):
    _assert_refused(cl, OP_A, circle(kind=kind))


@pytest.mark.parametrize("kind", ["depot", "dealer", "site", "zone"])
def test_known_kinds_accepted(cl, kind):
    status, body = _post(cl, OP_A, circle(kind=kind))
    assert _ok(status), body


def test_kind_home_refused_on_fleet_route(cl):
    """S19 / D11: `kind: home` only through the owner route, never a fleet operator or admin."""
    _assert_refused(cl, OP_A, circle(kind="home"), statuses=(400, 403))
    _assert_refused(cl, ADMIN, circle(kind="home"), statuses=(400, 403))
    owner_op = _claims("fleet-operator", "fleet-owner")
    _assert_refused(cl, owner_op, circle(fleetId="fleet-owner", kind="home"), statuses=(400, 403))
    _assert_refused(cl, owner_op, circle(scope="vehicle", vehicleId="VEH-O-1", fleetId=None, kind="home"),
                    statuses=(400, 403))


# ── create: D3 rules against the catalog row ──────────────────────────────────

@pytest.mark.parametrize("rules", [[], [{"type": "exit"}] * 7, [{"type": "teleport"}], [{}], "exit", None])
def test_bad_rule_list_refused(cl, rules):
    body = circle(rules=rules)
    if rules is None:
        body.pop("rules")
    _assert_refused(cl, OP_A, body)


def test_every_rule_type_once_accepted(cl):
    """Review g3 cycle 1 W4 made a type appear at most once, so the most a fence holds is the five
    types (this replaced test_six_rules_accepted, which repeated enter and exit)."""
    rules = [{"type": "enter"}, {"type": "exit"}, {"type": "dwell", "minutes": 30},
             {"type": "speed", "limit_kph": 40}, ARRIVAL]
    status, body = _post(cl, OP_A, circle(scope="vehicle", vehicleId="VEH-A-1", fleetId=None, rules=rules,
                                          timezone="America/Los_Angeles"))
    assert _ok(status), body
    assert [r["type"] for r in _row(_created_id(body))["rules"]] == ["enter", "exit", "dwell", "speed", "arrival"]


@pytest.mark.parametrize("minutes,ok", [(4, False), (5, True), (1440, True), (1441, False), ("30", False), (None, False)])
def test_dwell_minutes_bounds(cl, minutes, ok):
    rule = {"type": "dwell"} if minutes is None else {"type": "dwell", "minutes": minutes}
    if ok:
        status, body = _post(cl, OP_A, circle(rules=[rule]))
        assert _ok(status), body
    else:
        _assert_refused(cl, OP_A, circle(rules=[rule]))


@pytest.mark.parametrize("limit,ok", [(4, False), (5, True), (130, True), (131, False), (None, False)])
def test_speed_limit_kph_bounds(cl, limit, ok):
    rule = {"type": "speed"} if limit is None else {"type": "speed", "limit_kph": limit}
    if ok:
        status, body = _post(cl, OP_A, circle(rules=[rule]))
        assert _ok(status), body
    else:
        _assert_refused(cl, OP_A, circle(rules=[rule]))


def test_dwell_bounds_come_from_the_catalog_row(cl):
    """The bounds are read from the catalog row (D3), so narrowing the row narrows the API."""
    rules = boto3.resource("dynamodb", region_name=_REGION).Table(RULES)
    rules.update_item(Key={"event_id": "critical_event.geofence_dwell"},
                      UpdateExpression="SET param_bounds = :b",
                      ExpressionAttributeValues={":b": {"minutes": {"min": 5, "max": 60}}})
    _assert_refused(cl, OP_A, circle(rules=[{"type": "dwell", "minutes": 61}]))
    status, body = _post(cl, OP_A, circle(rules=[{"type": "dwell", "minutes": 60}]))
    assert _ok(status), body


def test_rule_with_no_catalog_row_refused(cl):
    """Fail closed: a rule type whose catalog row is missing is not written."""
    boto3.resource("dynamodb", region_name=_REGION).Table(RULES).delete_item(
        Key={"event_id": "critical_event.geofence_speed"})
    _assert_refused(cl, OP_A, circle(rules=[{"type": "speed", "limit_kph": 40}]), statuses=(400, 503))


ARRIVAL = {"type": "arrival", "days": ["MON", "TUE", "WED", "THU", "FRI"], "start": "08:00", "end": "10:00"}


@pytest.mark.parametrize("scope_body", [
    {"scope": "fleet", "fleetId": "fleet-a"},
    {"scope": "all", "fleetId": None},
])
def test_arrival_refused_off_vehicle_scope(cl, scope_body):
    claims = ADMIN if scope_body["scope"] == "all" else OP_A
    _assert_refused(cl, claims, circle(rules=[ARRIVAL], timezone="America/Los_Angeles", **scope_body))


def test_arrival_on_vehicle_scope_accepted(cl):
    status, body = _post(cl, OP_A, circle(scope="vehicle", vehicleId="VEH-A-1", fleetId=None,
                                          rules=[ARRIVAL], timezone="America/Los_Angeles"))
    assert _ok(status), body


def test_arrival_window_over_12h_refused(cl):
    rule = {**ARRIVAL, "start": "06:00", "end": "18:01"}
    _assert_refused(cl, OP_A, circle(scope="vehicle", vehicleId="VEH-A-1", fleetId=None,
                                     rules=[rule], timezone="America/Los_Angeles"))


HOURS = {"days": ["MON", "TUE"], "start": "20:00", "end": "06:00"}


def test_active_hours_needs_a_timezone(cl):
    _assert_refused(cl, OP_A, circle(rules=[{"type": "exit", "active_hours": HOURS}]))
    _assert_refused(cl, OP_A, circle(scope="vehicle", vehicleId="VEH-A-1", fleetId=None, rules=[ARRIVAL]))


def test_active_hours_crossing_midnight_accepted(cl):
    status, body = _post(cl, OP_A, circle(rules=[{"type": "exit", "active_hours": HOURS}],
                                          timezone="America/Los_Angeles"))
    assert _ok(status), body
    assert _row(_created_id(body))["timezone"] == "America/Los_Angeles"


@pytest.mark.parametrize("tz", ["Mars/Olympus", "PST8PDT-ish", "", "../etc/passwd"])
def test_bad_timezone_refused(cl, tz):
    _assert_refused(cl, OP_A, circle(rules=[{"type": "exit", "active_hours": HOURS}], timezone=tz))


@pytest.mark.parametrize("hours", [
    {"days": ["FUNDAY"], "start": "20:00", "end": "06:00"},
    {"days": [], "start": "20:00", "end": "06:00"},
    {"days": ["MON"], "start": "25:00", "end": "06:00"},
    {"days": ["MON"], "start": "20:00", "end": "6pm"},
    {"days": ["MON"], "start": "20:00"},
])
def test_bad_active_hours_refused(cl, hours):
    _assert_refused(cl, OP_A, circle(rules=[{"type": "exit", "active_hours": hours}],
                                     timezone="America/Los_Angeles"))


def test_501st_active_fence_in_a_fleet_refused(cl, monkeypatch):
    monkeypatch.setattr(cl, "_GEOFENCE_PAGE_LIMIT", 100)  # still several pages, without 500 round trips
    t = boto3.resource("dynamodb", region_name=_REGION).Table(GEOFENCES)
    with t.batch_writer() as bw:
        for i in range(499):
            bw.put_item(Item=_v2(f"gf-c{i:011x}", "fleet", f"2026-10-{i:04d}", fleet_id="fleet-c"))
        bw.put_item(Item=_v2("gf-c-inactive", "fleet", "2026-10-x", fleet_id="fleet-c", active=False))
    op_c = _claims("fleet-operator", "fleet-c")
    status, body = _post(cl, op_c, circle(fleetId="fleet-c"))  # the 500th active one
    assert _ok(status), body
    _assert_refused(cl, op_c, circle(fleetId="fleet-c"), statuses=(400, 409, 422))


# ── create: S17 scoping ───────────────────────────────────────────────────────

def test_operator_cannot_create_on_other_fleet(cl):
    _assert_refused(cl, OP_A, circle(fleetId="fleet-b"), statuses=(403,))


def test_operator_cannot_create_on_other_fleets_car(cl):
    _assert_refused(cl, OP_A, circle(scope="vehicle", vehicleId="VEH-B-1", fleetId=None), statuses=(403,))


def test_operator_cannot_create_all_fence(cl):
    _assert_refused(cl, OP_AB, circle(scope="all", fleetId=None), statuses=(403,))


def test_viewer_and_driver_cannot_create(cl):
    _assert_refused(cl, VIEWER_A, circle(), statuses=(403,))
    _assert_refused(cl, DRIVER, circle(), statuses=(403,))


def test_fleet_scope_needs_a_fleet_id(cl):
    _assert_refused(cl, ADMIN, circle(fleetId=None))
    _assert_refused(cl, ADMIN, circle(fleetId=""))


def test_admin_create_on_unknown_fleet_refused(cl):
    _assert_refused(cl, ADMIN, circle(fleetId="fleet-nope"), statuses=(400, 404))


@pytest.mark.parametrize("scope", ["global", "", None])
def test_unknown_scope_refused(cl, scope):
    body = circle(scope=scope)
    if scope is None:
        body.pop("scope")
    _assert_refused(cl, ADMIN, body, statuses=(400,))


# ── list: fleet-scoped rows (D11, S17) ────────────────────────────────────────

def test_operator_fleet_list_includes_fleet_scoped_rows(cl):
    status, body = _list(cl, OP_A, "fleet-a")
    assert status == 200, body
    # newest first; fleet-b's rows, inactive rows and the no-fleetId fleet row left out
    assert _ids(body) == ["gf-all", "gf-f-a", "gf-v-a1", "gf-legacy-a2"]


def test_operator_without_fleet_param_gets_every_claimed_fleet(cl):
    status, body = _list(cl, OP_AB)
    assert status == 200, body
    assert _ids(body) == ["gf-v-b1", "gf-all", "gf-f-b", "gf-f-a", "gf-v-a1", "gf-legacy-a2"]


def test_admin_fleet_list_includes_that_fleets_rows_only(cl):
    status, body = _list(cl, ADMIN, "fleet-b")
    assert status == 200, body
    assert _ids(body) == ["gf-v-b1", "gf-all", "gf-f-b"]


def test_admin_unfiltered_list_includes_every_active_row(cl):
    status, body = _list(cl, ADMIN)
    assert status == 200, body
    assert _ids(body) == ["gf-f-nofleet", "gf-v-b1", "gf-all", "gf-f-b", "gf-f-a", "gf-v-a1", "gf-legacy-a2"]


def test_fleet_row_without_fleet_id_is_admin_only(cl):
    _, op = _list(cl, OP_AB)
    assert "gf-f-nofleet" not in _ids(op)


def test_vehicle_route_returns_car_fleet_and_all_fences(cl):
    status, body = _req(cl, "GET", "/api/geofences/VEH-A-1", OP_A)
    assert status == 200, body
    assert sorted(_ids(body)) == ["gf-all", "gf-f-a", "gf-v-a1"]


def test_vehicle_route_for_other_fleets_car_refused(cl):
    status, body = _req(cl, "GET", "/api/geofences/VEH-B-1", OP_A)
    assert status == 403
    assert "gf-f-b" not in json.dumps(body)


# ── update (PUT) ──────────────────────────────────────────────────────────────

def _put_body(**over):
    body = circle(name="Depot North v2")
    body["version"] = 1
    body.update(over)
    return body


def test_put_updates_and_bumps_version(cl):
    before = _row("gf-f-a")
    status, body = _put(cl, "gf-f-a", OP_A, _put_body())
    assert status == 200, body
    row = _row("gf-f-a")
    assert row["name"] == "Depot North v2"
    assert row["version"] == 2
    assert row["schemaVersion"] == 2 and row["scope"] == "fleet" and row["fleetId"] == "fleet-a"
    assert row["createdBy"] == before["createdBy"] and row["createdAt"] == before["createdAt"]
    assert row["updatedAt"] != before["updatedAt"]
    assert "ttl" not in row
    assert EMAIL not in json.dumps(row, default=str)


def test_put_with_stale_version_is_409_and_writes_nothing(cl):
    before = _row("gf-f-a")
    status, body = _put(cl, "gf-f-a", OP_A, _put_body(version=7))
    assert status == 409, body
    assert _row("gf-f-a") == before


def test_put_without_version_writes_nothing(cl):
    before = _row("gf-f-a")
    body = _put_body()
    body.pop("version")
    status, resp = _put(cl, "gf-f-a", OP_A, body)
    assert status in (400, 409, 428), resp
    assert _row("gf-f-a") == before


def test_put_lost_update_race_is_409(cl):
    """Another writer bumps the version between the API's read and its write: the write must lose.

    A version compare done only in Python before an unconditional write passes the stale test above
    and fails this one; only a DynamoDB ConditionExpression on `version` catches it.
    """
    other = boto3.resource("dynamodb", region_name=_REGION).Table(GEOFENCES)
    fired = []

    def _race(params, **_):
        if params.get("TableName") == GEOFENCES and not fired:
            fired.append(True)
            other.update_item(Key={"geofenceId": "gf-f-a"},
                              UpdateExpression="SET version = :v, #n = :n",
                              ExpressionAttributeNames={"#n": "name"},
                              ExpressionAttributeValues={":v": 2, ":n": "other writer"})

    events = cl.GEOFENCES_TABLE.meta.client.meta.events
    events.register("before-parameter-build.dynamodb.UpdateItem", _race)
    events.register("before-parameter-build.dynamodb.PutItem", _race)
    try:
        status, body = _put(cl, "gf-f-a", OP_A, _put_body())
    finally:
        events.unregister("before-parameter-build.dynamodb.UpdateItem", _race)
        events.unregister("before-parameter-build.dynamodb.PutItem", _race)
    assert fired, "the PUT never wrote through GEOFENCES_TABLE"
    assert status == 409, body
    row = _row("gf-f-a")
    assert row["name"] == "other writer" and row["version"] == 2


def test_put_validates_like_create(cl):
    before = _row("gf-f-a")
    for bad in (_put_body(name="Depot <script>"), _put_body(radiusKm=500), _put_body(kind="home"),
                _put_body(rules=[{"type": "dwell", "minutes": 2}])):
        status, body = _put(cl, "gf-f-a", OP_A, bad)
        assert status in (400, 403), (bad, status, body)
    assert _row("gf-f-a") == before


def test_put_cannot_move_a_fence_to_another_fleet_or_to_all(cl):
    before = _row("gf-f-a")
    assert _put(cl, "gf-f-a", OP_A, _put_body(fleetId="fleet-b"))[0] == 403
    assert _put(cl, "gf-f-a", OP_A, _put_body(scope="all", fleetId=None))[0] == 403
    assert _row("gf-f-a") == before


def test_put_on_other_fleets_fence_refused(cl):
    before = _row("gf-f-b")
    status, _ = _put(cl, "gf-f-b", OP_A, _put_body(fleetId="fleet-a"))
    assert status == 403
    assert _row("gf-f-b") == before


def test_put_all_fence_admin_only(cl):
    before = _row("gf-all")
    body = _put_body(scope="all", fleetId=None)
    assert _put(cl, "gf-all", OP_AB, body)[0] == 403
    assert _row("gf-all") == before
    status, resp = _put(cl, "gf-all", ADMIN, body)
    assert status == 200, resp
    assert _row("gf-all")["version"] == 2


def test_operator_cannot_delete_or_rescope_an_all_row(cl):
    # S17 on the STORED row (security g5 c1 W1): a fleet operator may neither delete a platform-wide `all` fence
    # nor PUT it re-scoped to their own fleet (the target-side check alone would allow the second).
    before = _row("gf-all")
    status, body = _delete(cl, "gf-all", OP_AB)
    assert status == 403, body
    assert _row("gf-all") == before
    status, body = _put(cl, "gf-all", OP_A, _put_body(scope="fleet", fleetId="fleet-a"))
    assert status == 403, body
    assert _row("gf-all") == before


def test_put_viewer_driver_unknown(cl):
    before = _row("gf-f-a")
    assert _put(cl, "gf-f-a", VIEWER_A, _put_body())[0] == 403
    assert _put(cl, "gf-f-a", DRIVER, _put_body())[0] == 403
    assert _row("gf-f-a") == before
    assert _put(cl, "gf-nope00000000", ADMIN, _put_body())[0] == 404


def test_put_moving_a_fence_into_a_full_fleet_is_409(cl, monkeypatch):
    """The 500-fence cap applies when an edit moves a fence into another fleet (security review p376 S1)."""
    monkeypatch.setattr(cl, "_GEOFENCE_PAGE_LIMIT", 100)
    t = boto3.resource("dynamodb", region_name=_REGION).Table(GEOFENCES)
    with t.batch_writer() as bw:
        for i in range(500):
            bw.put_item(Item=_v2(f"gf-b{i:011x}", "fleet", f"2026-10-{i:04d}", fleet_id="fleet-b"))
    before = _row("gf-f-a")
    status, body = _put(cl, "gf-f-a", OP_AB, _put_body(fleetId="fleet-b"))
    assert status == 409, body
    assert _row("gf-f-a") == before


def test_put_by_an_operator_with_no_sub_on_a_schema_1_row_is_403(cl):
    """The up-front writer check in `_update_geofence` refuses a token with no `sub` before the
    schema 1 per-car path (security review p376 S2: without it the request reached the write and 500'd)."""
    claims = {k: v for k, v in OP_A.items() if k != "sub"}
    before = _row("gf-legacy-a2")
    status, body = _put(cl, "gf-legacy-a2", claims, _put_body(scope="vehicle", vehicleId="VEH-A-2", version=0))
    assert status == 403, body
    assert _row("gf-legacy-a2") == before


# ── delete ────────────────────────────────────────────────────────────────────

def test_operator_deletes_own_fleet_fence_soft_and_bumps_version(cl):
    status, body = _delete(cl, "gf-f-a", OP_A)
    assert status == 200, body
    row = _row("gf-f-a")
    assert row["active"] is False
    assert row["version"] == 2


def test_operator_cannot_delete_other_fleets_fence(cl):
    before = _row("gf-f-b")
    status, _ = _delete(cl, "gf-f-b", OP_A)
    assert status == 403
    assert _row("gf-f-b") == before


def test_fleet_row_without_fleet_id_delete_is_admin_only(cl):
    before = _row("gf-f-nofleet")
    assert _delete(cl, "gf-f-nofleet", OP_AB)[0] == 403
    assert _row("gf-f-nofleet") == before


def test_viewer_cannot_delete(cl):
    before = _row("gf-f-a")
    assert _delete(cl, "gf-f-a", VIEWER_A)[0] == 403
    assert _row("gf-f-a") == before


# ── empty claim set, every route (S17) ────────────────────────────────────────

@pytest.mark.parametrize("fleets", [None, "", " , ,"])
def test_empty_claim_set_is_refused_everywhere(cl, fleets):
    claims = _claims("fleet-operator", fleets)
    rows_before = _all_rows()
    assert _post(cl, claims, circle())[0] == 403
    assert _post(cl, claims, circle(scope="vehicle", vehicleId="VEH-A-1", fleetId=None))[0] == 403
    assert _list(cl, claims)[0] == 403
    assert _list(cl, claims, "fleet-a")[0] == 403
    assert _put(cl, "gf-f-a", claims, _put_body())[0] == 403
    assert _delete(cl, "gf-f-a", claims)[0] == 403
    assert _all_rows() == rows_before


# ── review g3 cycle 1 (W3, W4, param_bounds suggestion) ───────────────────────
# Mutations (cycle 1 fix): write the old schema 1 item in `_create_geofence` -> test_v1_post_writes_schema_2_row;
# skip validate_fence on the v1 path -> test_v1_post_is_validated_like_v2; drop the duplicate-type check ->
# test_duplicate_rule_type_refused; drop REQUIRED_PARAMS -> test_catalog_row_without_param_bounds_fails_closed.

V1_BODY = {"vehicleId": "VEH-A-1", "name": "Old depot", "centerLat": 47.6, "centerLng": -122.3, "radiusKm": 1.5}


def test_v1_post_writes_schema_2_row(cl):
    status, body = _post(cl, OP_A, dict(V1_BODY))
    assert status == 200, body
    gid = _created_id(body)
    assert re.fullmatch(r"gf-[0-9a-f]{12}", gid), gid
    row = _row(gid)
    assert row["schemaVersion"] == 2
    assert row["scope"] == "vehicle" and row["vehicleId"] == "VEH-A-1"
    assert row["shape"] == "circle"
    assert row["rules"] == [{"type": "exit"}]
    assert row["version"] == 1
    assert row["createdBy"] == SUB
    assert row["active"] is True and "ttl" not in row
    assert EMAIL not in json.dumps(row, default=str)


def test_v1_post_on_all_writes_scope_all(cl):
    status, body = _post(cl, ADMIN, {**V1_BODY, "vehicleId": "ALL"})
    assert status == 200, body
    row = _row(_created_id(body))
    assert row["schemaVersion"] == 2 and row["scope"] == "all" and row["vehicleId"] == "ALL"
    assert row["rules"] == [{"type": "exit"}] and row["createdBy"] == SUB


@pytest.mark.parametrize("over", [
    {"radiusKm": 500}, {"radiusKm": 0.01}, {"centerLat": 95}, {"name": "<b>depot</b>"},
    {"name": "see https://x.example"}, {"name": "   "},
])
def test_v1_post_is_validated_like_v2(cl, over):
    _assert_refused(cl, OP_A, {**V1_BODY, **over})


@pytest.mark.parametrize("rules", [
    [{"type": "exit"}, {"type": "exit", "active_hours": {"days": ["MON"], "start": "20:00", "end": "06:00"}}],
    [{"type": "speed", "limit_kph": 40}, {"type": "speed", "limit_kph": 60}],
    [{"type": "enter"}, {"type": "exit"}, {"type": "enter"}],
])
def test_duplicate_rule_type_refused(cl, rules):
    resp = _assert_refused(cl, OP_A, circle(rules=rules, timezone="America/Los_Angeles"))
    assert "duplicate" in resp["error"], resp


def test_duplicate_rule_type_refused_on_put(cl):
    before = _row("gf-f-a")
    status, resp = _put(cl, "gf-f-a", OP_A, circle(rules=[{"type": "exit"}, {"type": "exit"}], version=1))
    assert status == 400 and "duplicate" in resp["error"], (status, resp)
    assert _row("gf-f-a") == before


def test_validate_fence_refuses_duplicate_type_directly(cl):
    import geofence_validation as gv
    with pytest.raises(gv.FenceInvalid, match="duplicate"):
        gv.validate_fence(circle(rules=[{"type": "enter"}, {"type": "enter"}]), {"enter": {}})


@pytest.mark.parametrize("event_id,rule,vehicle_scope", [
    ("critical_event.geofence_dwell", {"type": "dwell"}, False),
    ("critical_event.geofence_dwell", {"type": "dwell", "minutes": 30}, False),
    ("critical_event.geofence_speed", {"type": "speed"}, False),
    ("critical_event.geofence_speed", {"type": "speed", "limit_kph": 40}, False),
    ("critical_event.geofence_missed_arrival",
     {"type": "arrival", "days": ["MON"], "start": "00:00", "end": "23:00"}, True),
])
def test_catalog_row_without_param_bounds_fails_closed(cl, event_id, rule, vehicle_scope):
    """A catalog row that lost `param_bounds` must not mean "no bounds" (fail closed: 503 or 400)."""
    boto3.resource("dynamodb", region_name=_REGION).Table(RULES).update_item(
        Key={"event_id": event_id}, UpdateExpression="REMOVE param_bounds")
    over = {"scope": "vehicle", "vehicleId": "VEH-A-1", "fleetId": None} if vehicle_scope else {}
    body = circle(rules=[rule], timezone="America/Los_Angeles", **over)
    _assert_refused(cl, OP_A, body, statuses=(400, 503))


@pytest.mark.parametrize("rtype,bounds", [("dwell", {}), ("speed", {}), ("arrival", {})])
def test_validate_fence_requires_each_types_parameter_bounds(cl, rtype, bounds):
    import geofence_validation as gv
    rule = {"type": rtype, "minutes": 30, "limit_kph": 40}
    if rtype == "arrival":
        rule = {"type": "arrival", "days": ["MON"], "start": "08:00", "end": "10:00"}
    else:
        rule = {"type": rtype, **({"minutes": 30} if rtype == "dwell" else {"limit_kph": 40})}
    body = circle(scope="vehicle", vehicleId="VEH-A-1", fleetId=None, rules=[rule], timezone="UTC")
    with pytest.raises(gv.FenceInvalid):
        gv.validate_fence(body, {rtype: bounds})
    with pytest.raises(gv.FenceInvalid):
        gv.parse_param_bounds(None, rtype)


# ── security review g3 cms-python cycle 1 (W1, W2, Suggestions 1 and 2) ──────
# Mutations (cycle 1 fix): drop the fleet-claim check in `_get_geofences` ->
# test_technician_vehicle_route_gets_no_fleet_fences; M4 (`if not fleet: return None` in
# `_vehicle_claim_denied`) -> test_operator_vehicle_fence_on_unenrolled_or_unknown_car_is_404;
# M2 (stored `kind: home` guard off) -> test_non_admin_cannot_put_or_delete_a_home_row;
# drop `_v1_fence_claim_denied` -> test_operator_technician_v1_and_schema1_writes_need_the_fleet_claim.

TECH = {"cognito:groups": "dms-technician", "custom:dealerIds": "dlr-1", "email": "t@example.com",
        "sub": "sub-tech"}
OP_A_TECH = {**_claims("fleet-operator,dms-technician", "fleet-a"), "custom:dealerIds": "dlr-1"}


def _ro_active(mod, monkeypatch):
    """Every VIN has an active repair order at dlr-1 (the technician-admitted precondition)."""
    monkeypatch.setattr(mod, "_check_technician_ro_access", lambda *a, **k: mod._TECH_ALLOW)


def test_technician_vehicle_route_gets_no_fleet_fences(cl, monkeypatch):
    _ro_active(cl, monkeypatch)
    status, body = _req(cl, "GET", "/api/geofences/VEH-A-1", TECH)
    assert status == 200, body  # admitted by the repair order
    assert sorted(_ids(body)) == ["gf-all", "gf-v-a1"]
    assert "gf-f-a" not in json.dumps(body)
    # the fleet's operator still sees the fleet fence on the same route
    status, body = _req(cl, "GET", "/api/geofences/VEH-A-1", OP_A)
    assert status == 200, body
    assert "gf-f-a" in _ids(body)


def test_admin_vehicle_route_keeps_fleet_fences(cl):
    status, body = _req(cl, "GET", "/api/geofences/VEH-A-1", ADMIN)
    assert status == 200, body
    assert sorted(_ids(body)) == ["gf-all", "gf-f-a", "gf-v-a1"]


@pytest.mark.parametrize("vid", ["VEH-LONE-1", "VEH-NOPE-9"])
def test_operator_vehicle_fence_on_unenrolled_or_unknown_car_is_404(cl, vid):
    # VEH-LONE-1 is a seeded vehicle row with no fleet enrollment; VEH-NOPE-9 exists nowhere.
    boto3.resource("dynamodb", region_name=_REGION).Table(VEHICLES).put_item(
        Item={"vehicleId": "VEH-LONE-1", "vin": "VEHLONE10000"})
    rows_before = _all_rows()
    status, body = _post(cl, OP_AB, circle(scope="vehicle", vehicleId=vid, fleetId=None))
    assert status == 404, body
    status, body = _put(cl, "gf-v-a1", OP_AB, _put_body(scope="vehicle", vehicleId=vid, fleetId=None))
    assert status == 404, body
    assert _all_rows() == rows_before


def test_non_admin_cannot_put_or_delete_a_home_row(cl):
    home = {**_v2("gf-home-a1", "vehicle", "2026-12-07", vehicle_id="VEH-A-1"), "kind": "home"}
    boto3.resource("dynamodb", region_name=_REGION).Table(GEOFENCES).put_item(Item=home)
    before = _row("gf-home-a1")
    status, body = _put(cl, "gf-home-a1", OP_A,
                        _put_body(scope="vehicle", vehicleId="VEH-A-1", fleetId=None))
    assert status == 403, body
    assert _row("gf-home-a1") == before
    status, body = _delete(cl, "gf-home-a1", OP_A)
    assert status == 403, body
    assert _row("gf-home-a1") == before


def test_operator_technician_v1_and_schema1_writes_need_the_fleet_claim(cl, monkeypatch):
    _ro_active(cl, monkeypatch)
    legacy = {"geofenceId": "gf-legacy-b1", "vehicleId": "VEH-B-1", "active": True, "createdAt": "2026-11-29",
              "name": "legacy b", "centerLat": "1", "centerLng": "2", "radiusKm": "1", "type": "CIRCLE"}
    boto3.resource("dynamodb", region_name=_REGION).Table(GEOFENCES).put_item(Item=legacy)
    rows_before = _all_rows()
    # VEH-B-1 is in fleet-b, outside the fleet-a claim; the repair order admits the technician half.
    status, body = _post(cl, OP_A_TECH, {**V1_BODY, "vehicleId": "VEH-B-1"})
    assert status in (403, 404), body
    status, body = _put(cl, "gf-legacy-b1", OP_A_TECH,
                        _put_body(scope="vehicle", vehicleId="VEH-A-1", fleetId=None))
    assert status in (403, 404), body
    status, body = _delete(cl, "gf-legacy-b1", OP_A_TECH)
    assert status in (403, 404), body
    assert _all_rows() == rows_before
    # inside the claim the same caller still writes
    status, body = _post(cl, OP_A_TECH, dict(V1_BODY))
    assert status == 200, body


# ── platform-admin + fleet-viewer is read-only, as in main_api (prompt 381, p376 security S3) ─────
# main_api's `is_read_only` is `is_viewer or ...`, with `is_viewer` = fleet-viewer without fleet-operator,
# so a platform-admin,fleet-viewer token may not write there. The commands Lambda let it write fences
# because `is_admin` short-circuited the role check (issues/2026-12-16-fence-write-admin-viewer/).

ADMIN_VIEWER = _claims("platform-admin,fleet-viewer")
ADMIN_VIEWER_OPERATOR = _claims("platform-admin,fleet-viewer,fleet-operator")
LEGACY_A2_PUT = dict(scope="vehicle", vehicleId="VEH-A-2", fleetId=None, version=0)  # schema 1 rows have no version


@pytest.mark.parametrize("label,call", [
    ("v2 create fleet fence", lambda m: _post(m, ADMIN_VIEWER, circle())),
    ("v2 create all fence", lambda m: _post(m, ADMIN_VIEWER, circle(scope="all", fleetId=None))),
    ("v1 create on a car", lambda m: _post(m, ADMIN_VIEWER, dict(V1_BODY))),
    ("v1 create on ALL", lambda m: _post(m, ADMIN_VIEWER, {**V1_BODY, "vehicleId": "ALL"})),
    ("put fleet fence", lambda m: _put(m, "gf-f-a", ADMIN_VIEWER, _put_body())),
    ("put all fence", lambda m: _put(m, "gf-all", ADMIN_VIEWER, _put_body(scope="all", fleetId=None))),
    ("put schema 1 row", lambda m: _put(m, "gf-legacy-a2", ADMIN_VIEWER, _put_body(**LEGACY_A2_PUT))),
    ("delete fleet fence", lambda m: _delete(m, "gf-f-a", ADMIN_VIEWER)),
    ("delete all fence", lambda m: _delete(m, "gf-all", ADMIN_VIEWER)),
    ("delete schema 1 row", lambda m: _delete(m, "gf-legacy-a2", ADMIN_VIEWER)),
    # home rows: the `kind == home` refusal exempts admins, so only the viewer check stops these (security c1 S2)
    ("put home row", lambda m: _put(m, "gf-home-av", ADMIN_VIEWER,
                                    _put_body(scope="vehicle", vehicleId="VEH-A-1", fleetId=None))),
    ("delete home row", lambda m: _delete(m, "gf-home-av", ADMIN_VIEWER)),
])
def test_admin_viewer_cannot_write_fences(cl, label, call):
    home = {**_v2("gf-home-av", "vehicle", "2026-12-08", vehicle_id="VEH-A-1"), "kind": "home"}
    boto3.resource("dynamodb", region_name=_REGION).Table(GEOFENCES).put_item(Item=home)
    before = _all_rows()
    status, body = call(cl)
    assert status == 403, (label, status, body)
    assert _all_rows() == before, f"{label}: a refused write must write nothing"


def test_admin_viewer_still_reads_fences(cl):
    status, body = _list(cl, ADMIN_VIEWER)
    assert status == 200, body
    assert "gf-f-nofleet" in _ids(body)  # unscoped admin read, unchanged
    status, body = _req(cl, "GET", "/api/geofences/ALL", ADMIN_VIEWER)
    assert status == 200, body
    status, body = _req(cl, "GET", "/api/geofences/VEH-A-1", ADMIN_VIEWER)  # per-vehicle read (review c1 S2)
    assert status == 200, body
    assert sorted(_ids(body)) == ["gf-all", "gf-f-a", "gf-v-a1"]


def test_admin_viewer_operator_still_writes_fences(cl):
    """fleet-operator lifts fleet-viewer's read-only flag in main_api (`is_viewer` needs no operator)."""
    status, body = _post(cl, ADMIN_VIEWER_OPERATOR, circle())
    assert _ok(status), body
    status, body = _put(cl, "gf-f-b", ADMIN_VIEWER_OPERATOR, _put_body(fleetId="fleet-b"))
    assert status == 200, body
    status, body = _delete(cl, "gf-all", ADMIN_VIEWER_OPERATOR)
    assert status == 200, body
    status, body = _post(cl, ADMIN_VIEWER_OPERATOR, {**V1_BODY, "vehicleId": "ALL"})
    assert status == 200, body


def test_plain_admin_still_writes_every_fence_path(cl):
    """Control for the read-only refusal: the same calls as platform-admin alone succeed."""
    assert _ok(_post(cl, ADMIN, circle())[0])
    assert _post(cl, ADMIN, {**V1_BODY, "vehicleId": "ALL"})[0] == 200
    assert _put(cl, "gf-legacy-a2", ADMIN, _put_body(**LEGACY_A2_PUT))[0] == 200
    assert _delete(cl, "gf-all", ADMIN)[0] == 200
