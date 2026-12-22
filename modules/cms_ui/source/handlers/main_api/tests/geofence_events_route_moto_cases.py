# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Geofence events route and the `@`-key episode reader, on moto (spec 2026-12-12-geofencing D4, D12, S17).

Task T2.3 (red), T3.8 (green).

NOT collected by a normal pytest run (the name doesn't match ``test_*.py``): other main_api test
files put a MagicMock in ``sys.modules['boto3']`` and moto needs the real one.
``test_geofence_events_route.py`` runs this file in a child pytest process and reports each case.
To run it alone::

    cd modules/cms_ui/source/handlers/main_api
    env -u AWS_PROFILE AWS_ACCESS_KEY_ID=testing AWS_SECRET_ACCESS_KEY=testing \\
        python -m pytest -q tests/geofence_events_route_moto_cases.py

Why moto: the critical-events table is the real schema (PK vehicleId, SK episodeKey), the
``family = geofence`` filter and the ProjectionExpression are evaluated by DynamoDB, and every Scan is
forced to 3 items a page (``before-parameter-build`` hook) so a reader that stops after one page fails.

Contract pinned for T3.8:
  - ``critical_events_routes.get_geofence_events(allowed_vehicle_ids, episodes_table, *, window,
    status, now_ms=None)``: window ``24h`` | ``7d``; status ``all`` (opened inside the window) |
    ``open`` (status OPEN at any age, as the Command Center episodes route); ValueError otherwise.
    ``allowed_vehicle_ids`` None = unscoped, a set = those cars, an empty set = empty result and no Scan.
    Items carry at least vehicleId, eventId, geofenceId, status, severity, openedAt, closedAt, newest first.
    Review cycle 1 W1: also episodeKey, fenceName, openedAtCarMs (attribute, else SK suffix), form,
    activeHours, minutes, limitKph, speedUnit, alertCode; never evidence or a coordinate.
  - ``GET /api/v1/geofence-events?window=&status=`` on index.handler: 400 on bad params; admin unscoped;
    operator scoped to the cars of their fleets; a scoped caller with no fleets gets an empty list.
  - ``get_critical_event_episodes`` (Command Center) reads `@` keys: prefers the `eventId` attribute,
    else strips ``@<geofenceId>`` from the key; old-style keys unchanged.

Mutations (T3.8, mutation-record-g3-5.md):
  - drop the family filter          -> test_function_family_filter_and_markers
  - truthiness test on the scope    -> test_function_empty_scope_reads_nothing, test_dispatch_operator_without_fleets_is_empty
  - pass None for operators         -> test_dispatch_operator_sees_own_fleet_only
  - stop following LastEvaluatedKey -> test_function_window_7d_all (3 items a page)
  - HEAD route (cycle 1, no UI fields) -> test_function_returns_the_ui_contract_fields, ..._falls_back_to_the_key
  - project + return `evidence`     -> test_function_never_returns_evidence_or_coordinates, test_dispatch_never_returns_evidence
"""
from __future__ import annotations

import json
import os
import sys
import time
from decimal import Decimal
from unittest import mock

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
HANDLER_DIR = os.path.dirname(HERE)
sys.path.insert(0, HANDLER_DIR)

REGION = "us-west-2"
STAGE = "staging"
CE = f"cms-{STAGE}-critical-events"
CER = f"cms-{STAGE}-critical-event-rules"
VEHICLES = f"cms-{STAGE}-storage-vehicles"
os.environ.update({
    "AWS_REGION": REGION,
    "AWS_DEFAULT_REGION": REGION,
    "AWS_ACCESS_KEY_ID": "testing",
    "AWS_SECRET_ACCESS_KEY": "testing",
    "DEPLOYMENT_STAGE": STAGE,
    "REDIS_ENDPOINT": "",
    "DRIVER_SELF_GUARD_ENABLED": "false",
    "USER_POOL_ID": "us-west-2_EXAMPLE",
    "CLIENT_ID": "exampleclientid",
    "CRITICAL_EVENTS_TABLE_NAME": CE,
    "CRITICAL_EVENT_RULES_TABLE_NAME": CER,
    "VEHICLES_TABLE_NAME": VEHICLES,
    "FLEETS_TABLE_NAME": f"cms-{STAGE}-storage-fleets",
    "SAFETY_EVENTS_TABLE_NAME": f"cms-{STAGE}-storage-safety-events",
    "DASHBOARD_METRICS_CACHE_TABLE": f"cms-{STAGE}-storage-dashboard-metrics-cache",
    "DRIVERS_TABLE_NAME": f"cms-{STAGE}-storage-drivers",
    "SERVICE_HISTORY_TABLE_NAME": f"cms-{STAGE}-storage-service-history",
    "FLEET_ENROLLMENT_TABLE_NAME": f"cms-{STAGE}-storage-fleet-enrollment",
})
for _k in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_ENDPOINT_URL"):
    os.environ.pop(_k, None)

import boto3  # noqa: E402  (real boto3: this file runs in its own process)
from moto import mock_aws  # noqa: E402

assert not isinstance(boto3, mock.MagicMock), "run this file in its own process"

sys.modules.setdefault("cache_client", mock.MagicMock())
sys.modules.setdefault("event_catalog_helper", mock.MagicMock())

import critical_events_routes as cer  # noqa: E402
import index  # noqa: E402

H = 3600 * 1000
D = 24 * H
GF_A = "gf-0000000000aa"
GF_B = "gf-0000000000bb"
FLEET_OF = {"VEH-A-1": "fleet-a", "VEH-A-2": "fleet-a", "VEH-A-3": "fleet-a", "VEH-B-1": "fleet-b"}


def _ep(vid, event_id, age_ms, now_ms, *, gf=None, family="geofence", severity="info", status="OPEN",
        attrs=True, closed_after_ms=None):
    opened = now_ms - age_ms
    subject = f"{event_id}@{gf}" if gf else event_id
    item = {"vehicleId": vid, "episodeKey": f"EP#{subject}#{opened - 400}", "status": status,
            "detectedAt": Decimal(opened), "notified": False}
    if family:
        item["family"] = family
        item["severity"] = severity
        item["delivery"] = "notice" if severity == "high" else "record"
        item["addressee"] = "fleet"
    if attrs:
        item["eventId"] = event_id
        if gf:
            item["geofenceId"] = gf
    if closed_after_ms is not None:
        item["closedAtMs"] = Decimal(opened + closed_after_ms)
    return item


# Engine attributes on e1 (spec D4/D8 slots), plus evidence with coordinates that must never be returned.
_E1_ENGINE = {
    "fenceName": "North depot", "openedAtCarMs": Decimal(1_799_996_399_600), "form": "geofence_exit",
    "activeHours": {"days": ["mon", "tue"], "start": "08:00", "end": "18:00"}, "minutes": Decimal(15),
    "limitKph": Decimal(50), "speedUnit": "mph", "alertCode": "EVT_GEOFENCE_EXIT",
    "evidence": [{"lat": Decimal("47.6"), "lon": Decimal("-122.3"), "speedKph": Decimal(12)}],
}


def _world(now_ms):
    """Episodes (vehicle, rule, age): ids e1..e6 are geofence family; the rest must never appear."""
    return {
        "e1": {**_ep("VEH-A-1", "critical_event.geofence_exit", 1 * H, now_ms, gf=GF_A), **_E1_ENGINE},
        "e2": _ep("VEH-A-2", "critical_event.geofence_speed", 2 * H, now_ms, gf=GF_A, severity="high",
                  status="CLOSED", attrs=False, closed_after_ms=60_000),          # `@` key, no attributes
        "e3": _ep("VEH-B-1", "critical_event.geofence_enter", 3 * H, now_ms, gf=GF_B),
        "e4": _ep("VEH-A-1", "critical_event.vehicle_moved", 30 * H, now_ms, severity="high"),  # no fence
        "e5": _ep("VEH-A-3", "critical_event.geofence_dwell", 3 * D, now_ms, gf=GF_A, status="CLOSED",
                  closed_after_ms=H),
        "e6": _ep("VEH-A-3", "critical_event.geofence_exit", 10 * D, now_ms, gf=GF_A, status="CLOSED",
                  closed_after_ms=H),
        "p0": _ep("VEH-A-1", "critical_event.tire_fast_leak", 1 * H, now_ms, family=None),
        "marker": {"vehicleId": "VEH-A-1", "episodeKey": f"OPEN#critical_event.geofence_exit@{GF_A}",
                   "family": "geofence", "severity": "info", "status": "OPEN", "detectedAt": Decimal(now_ms)},
        "cov": {"vehicleId": "VEH-A-1", "episodeKey": "COV#critical_event.geofence_exit", "family": "geofence",
                "detectedAt": Decimal(now_ms)},
    }


@pytest.fixture
def ddb():
    with mock_aws():
        c = boto3.client("dynamodb", region_name=REGION)
        c.create_table(TableName=CE, BillingMode="PAY_PER_REQUEST",
                       KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"},
                                  {"AttributeName": "episodeKey", "KeyType": "RANGE"}],
                       AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"},
                                             {"AttributeName": "episodeKey", "AttributeType": "S"}])
        for name, pk in ((VEHICLES, "vehicleId"), (CER, "event_id")):
            c.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                           KeySchema=[{"AttributeName": pk, "KeyType": "HASH"}],
                           AttributeDefinitions=[{"AttributeName": pk, "AttributeType": "S"}])
        res = boto3.resource("dynamodb", region_name=REGION)
        for vid, fid in FLEET_OF.items():
            res.Table(VEHICLES).put_item(Item={"vehicleId": vid, "fleetId": fid})
        scans = []

        def _small_pages(params, **_):
            params.setdefault("Limit", 3)
            scans.append(params.get("TableName"))

        res.meta.client.meta.events.register("before-parameter-build.dynamodb.Scan", _small_pages)
        res.scans = scans
        yield res


def _load(res, now_ms):
    t = res.Table(CE)
    world = _world(now_ms)
    for item in world.values():
        t.put_item(Item=item)
    return world


def _call(res, allowed, window, status, now_ms):
    return cer.get_geofence_events(allowed, res.Table(CE), window=window, status=status, now_ms=now_ms)


def _keys(world, out) -> list[str]:
    """World names of the returned episodes, in response order, matched on (vehicle, event, fence)."""
    index_ = {}
    for name, w in world.items():
        if not w["episodeKey"].startswith("EP#"):
            continue
        subject = w["episodeKey"][3:].rsplit("#", 1)[0]
        event_id, _, gf = subject.partition("@")
        index_[(w["vehicleId"], event_id, gf or None)] = name
    return [index_.get((e["vehicleId"], e["eventId"], e.get("geofenceId"))) for e in out["episodes"]]


NOW = 1_800_000_000_000


# ── function level ────────────────────────────────────────────────────────────

def test_function_window_24h_all(ddb):
    world = _load(ddb, NOW)
    out = _call(ddb, None, "24h", "all", NOW)
    assert _keys(world, out) == ["e1", "e2", "e3"]
    assert out["count"] == 3


def test_function_window_7d_all(ddb):
    world = _load(ddb, NOW)
    out = _call(ddb, None, "7d", "all", NOW)
    assert _keys(world, out) == ["e1", "e2", "e3", "e4", "e5"]


def test_function_status_open_any_age(ddb):
    world = _load(ddb, NOW)
    out = _call(ddb, None, "24h", "open", NOW)
    assert _keys(world, out) == ["e1", "e3", "e4"]


def test_function_family_filter_and_markers(ddb):
    _load(ddb, NOW)
    out = _call(ddb, None, "7d", "all", NOW)
    ids = [e["eventId"] for e in out["episodes"]]
    assert "critical_event.tire_fast_leak" not in ids, "stage 1/2 episodes have no family: left out"
    assert len(out["episodes"]) == 5, "OPEN# markers and COV# items never appear"


def test_function_item_fields(ddb):
    _load(ddb, NOW)
    out = _call(ddb, None, "24h", "all", NOW)
    e1, e2, e3 = out["episodes"]
    required = {"vehicleId", "eventId", "geofenceId", "status", "severity", "openedAt", "closedAt"}
    for ep in out["episodes"]:
        assert required <= set(ep), set(ep)
    assert (e1["vehicleId"], e1["eventId"], e1["geofenceId"], e1["status"], e1["severity"]) == (
        "VEH-A-1", "critical_event.geofence_exit", GF_A, "OPEN", "info")
    # e2 has no eventId/geofenceId attributes: both come from the `@` key
    assert (e2["eventId"], e2["geofenceId"], e2["severity"], e2["status"]) == (
        "critical_event.geofence_speed", GF_A, "high", "CLOSED")
    assert e2["closedAt"] is not None and e1["closedAt"] is None
    assert e1["openedAt"].endswith("Z")
    assert "lat" not in json.dumps(out) and "lng" not in json.dumps(out), "no coordinates (S18)"


def test_function_returns_the_ui_contract_fields(ddb):
    """GeofenceEventsView.test.tsx lines 15-30 (T2.5) read these names; review cycle 1 W1."""
    _load(ddb, NOW)
    out = _call(ddb, None, "24h", "all", NOW)
    e1 = out["episodes"][0]
    assert e1["episodeKey"] == f"EP#critical_event.geofence_exit@{GF_A}#1799996399600"
    assert e1["eventId"] == "critical_event.geofence_exit"
    assert e1["geofenceId"] == GF_A
    assert e1["fenceName"] == "North depot"
    assert e1["openedAtCarMs"] == 1799996399600 and isinstance(e1["openedAtCarMs"], int)
    assert e1["form"] == "geofence_exit"
    assert e1["activeHours"] == {"days": ["mon", "tue"], "start": "08:00", "end": "18:00"}
    assert e1["minutes"] == 15
    assert e1["limitKph"] == 50
    assert e1["speedUnit"] == "mph"
    assert e1["alertCode"] == "EVT_GEOFENCE_EXIT"
    assert (e1["severity"], e1["status"]) == ("info", "OPEN")
    json.dumps(out)  # every value is JSON-serialisable (no Decimal)


def test_function_open_time_falls_back_to_the_key(ddb):
    """e2 carries no openedAtCarMs attribute: the SK suffix is the car time (F12)."""
    _load(ddb, NOW)
    e2 = _call(ddb, None, "24h", "all", NOW)["episodes"][1]
    assert e2["openedAtCarMs"] == NOW - 2 * H - 400


def test_function_never_returns_evidence_or_coordinates(ddb):
    _load(ddb, NOW)
    out = _call(ddb, None, "24h", "all", NOW)
    for ep in out["episodes"]:
        assert "evidence" not in ep, ep
    text = json.dumps(out)
    for token in ('"lat"', '"lon"', '"lng"', "latitude", "longitude", "47.6", "-122.3"):
        assert token not in text, token


def test_dispatch_never_returns_evidence(ddb):
    world = _load(ddb, _now())
    assert "evidence" in world["e1"]
    status, body = _dispatch(ddb, {"cognito:groups": "platform-admin", "email": "a@example.com"})
    assert status == 200, body
    assert all("evidence" not in e for e in body["episodes"])
    assert "-122.3" not in json.dumps(body)


def test_function_fence_free_episode_has_no_geofence_id(ddb):
    _load(ddb, NOW)
    out = _call(ddb, None, "7d", "all", NOW)
    moved = [e for e in out["episodes"] if e["eventId"] == "critical_event.vehicle_moved"]
    assert len(moved) == 1 and moved[0]["geofenceId"] is None


def test_function_scoped_set(ddb):
    world = _load(ddb, NOW)
    out = _call(ddb, {"VEH-A-1", "VEH-A-3"}, "7d", "all", NOW)
    assert _keys(world, out) == ["e1", "e4", "e5"]


def test_function_empty_scope_reads_nothing(ddb):
    _load(ddb, NOW)
    ddb.scans.clear()
    out = _call(ddb, set(), "7d", "all", NOW)
    assert out["episodes"] == [] and out["count"] == 0
    assert CE not in ddb.scans, "an empty scope must not read the table (S7: identity check, not truthiness)"


@pytest.mark.parametrize("window,status", [("30d", "all"), ("24h", "closed"), (None, "all"), ("7d", None)])
def test_function_rejects_bad_params(ddb, window, status):
    with pytest.raises(ValueError):
        _call(ddb, None, window, status, NOW)


# ── Command Center reader: `@` keys ───────────────────────────────────────────

def test_command_center_reader_parses_at_keys(ddb):
    _load(ddb, NOW)
    out = cer.get_critical_event_episodes(None, ddb.Table(CE), window="24h", status="all", now_ms=NOW)
    ids = sorted((e["vehicleId"], e["eventId"]) for e in out["episodes"])
    assert ids == sorted([
        ("VEH-A-1", "critical_event.geofence_exit"),     # attribute
        ("VEH-A-2", "critical_event.geofence_speed"),    # `@` stripped from the key
        ("VEH-B-1", "critical_event.geofence_enter"),
        ("VEH-A-1", "critical_event.tire_fast_leak"),    # old-style key unchanged
    ])
    assert all("@" not in e["eventId"] for e in out["episodes"])


def test_command_center_reader_prefers_the_event_id_attribute(ddb):
    t = ddb.Table(CE)
    item = _ep("VEH-A-1", "critical_event.geofence_exit", H, NOW, gf=GF_A)
    item["eventId"] = "critical_event.geofence_enter"   # attribute disagrees with the key: attribute wins
    t.put_item(Item=item)
    out = cer.get_critical_event_episodes(None, t, window="24h", status="all", now_ms=NOW)
    assert [e["eventId"] for e in out["episodes"]] == ["critical_event.geofence_enter"]


# ── dispatch through index.handler ────────────────────────────────────────────

def _event(claims, qs):
    return {"httpMethod": "GET", "path": "/api/v1/geofence-events", "body": None,
            "requestContext": {"authorizer": {"claims": claims}}, "queryStringParameters": qs,
            "pathParameters": None, "headers": {}}


def _dispatch(ddb, claims, qs=None):
    qs = {"window": "7d", "status": "all"} if qs is None else qs
    with mock.patch.object(index, "dynamodb", ddb):
        r = index.handler(_event(claims, qs), mock.MagicMock(aws_request_id="req-1"))
    return r["statusCode"], json.loads(r["body"])


def _now() -> int:
    return int(time.time() * 1000)


def _vehicles(body) -> list[str]:
    return sorted({e["vehicleId"] for e in body["episodes"]})


def test_dispatch_admin_sees_every_car(ddb):
    _load(ddb, _now())
    status, body = _dispatch(ddb, {"cognito:groups": "platform-admin", "email": "a@example.com"})
    assert status == 200, body
    assert _vehicles(body) == ["VEH-A-1", "VEH-A-2", "VEH-A-3", "VEH-B-1"]
    assert len(body["episodes"]) == 5


def test_dispatch_operator_sees_own_fleet_only(ddb):
    _load(ddb, _now())
    status, body = _dispatch(ddb, {"cognito:groups": "fleet-operator", "custom:fleetIds": "fleet-b",
                                   "email": "o@example.com"})
    assert status == 200, body
    assert _vehicles(body) == ["VEH-B-1"]
    assert [e["eventId"] for e in body["episodes"]] == ["critical_event.geofence_enter"]


@pytest.mark.parametrize("claims", [
    {"cognito:groups": "fleet-operator", "custom:fleetIds": "", "email": "o@example.com"},
    {"cognito:groups": "fleet-operator", "email": "o@example.com"},
    {"cognito:groups": "fleet-guest", "email": "g@example.com"},
])
def test_dispatch_operator_without_fleets_is_empty(ddb, claims):
    _load(ddb, _now())
    ddb.scans.clear()
    status, body = _dispatch(ddb, claims)
    assert status in (200, 403), body
    assert body.get("episodes", []) == []
    assert CE not in ddb.scans


def test_dispatch_window_and_status_filters(ddb):
    _load(ddb, _now())
    admin = {"cognito:groups": "platform-admin", "email": "a@example.com"}
    _, day = _dispatch(ddb, admin, {"window": "24h", "status": "all"})
    _, week = _dispatch(ddb, admin, {"window": "7d", "status": "all"})
    _, open_ = _dispatch(ddb, admin, {"window": "24h", "status": "open"})
    assert len(day["episodes"]) == 3
    assert len(week["episodes"]) == 5
    assert sorted(e["eventId"] for e in open_["episodes"]) == sorted([
        "critical_event.geofence_exit", "critical_event.geofence_enter", "critical_event.vehicle_moved"])


@pytest.mark.parametrize("qs", [{"window": "30d", "status": "all"}, {"window": "24h", "status": "closed"},
                                {"status": "all"}, {"window": "7d"}])
def test_dispatch_bad_params_400_before_any_read(ddb, qs):
    ddb.scans.clear()
    status, body = _dispatch(ddb, {"cognito:groups": "platform-admin", "email": "a@example.com"}, qs)
    assert status == 400, body
    assert CE not in ddb.scans


# ── ?fleetId= (issues/2026-12-16-geofence-put-not-routed/, prompt 376) ────────

_WEEK = {"window": "7d", "status": "all"}


@pytest.mark.parametrize("groups", ["platform-admin", "fleet-viewer"])
def test_dispatch_unscoped_caller_fleet_id_narrows(ddb, groups):
    _load(ddb, _now())
    status, body = _dispatch(ddb, {"cognito:groups": groups, "email": "a@example.com"},
                             {**_WEEK, "fleetId": "fleet-b"})
    assert status == 200, body
    assert _vehicles(body) == ["VEH-B-1"]


@pytest.mark.parametrize("groups", ["platform-admin", "fleet-viewer"])
@pytest.mark.parametrize("fleet", ["all", ""])
def test_dispatch_unscoped_caller_fleet_id_all_is_every_car(ddb, groups, fleet):
    _load(ddb, _now())
    status, body = _dispatch(ddb, {"cognito:groups": groups, "email": "a@example.com"},
                             {**_WEEK, "fleetId": fleet})
    assert status == 200, body
    assert _vehicles(body) == ["VEH-A-1", "VEH-A-2", "VEH-A-3", "VEH-B-1"]


def test_dispatch_operator_fleet_id_narrows_to_that_fleet(ddb):
    _load(ddb, _now())
    claims = {"cognito:groups": "fleet-operator", "custom:fleetIds": "fleet-a,fleet-b", "email": "o@example.com"}
    status, both = _dispatch(ddb, claims, _WEEK)
    assert status == 200, both
    assert _vehicles(both) == ["VEH-A-1", "VEH-A-2", "VEH-A-3", "VEH-B-1"]
    status, body = _dispatch(ddb, claims, {**_WEEK, "fleetId": "fleet-a"})
    assert status == 200, body
    assert _vehicles(body) == ["VEH-A-1", "VEH-A-2", "VEH-A-3"]


def test_dispatch_operator_fleet_id_all_is_own_fleets(ddb):
    _load(ddb, _now())
    status, body = _dispatch(ddb, {"cognito:groups": "fleet-operator", "custom:fleetIds": "fleet-b",
                                   "email": "o@example.com"}, {**_WEEK, "fleetId": "all"})
    assert status == 200, body
    assert _vehicles(body) == ["VEH-B-1"]


def test_dispatch_operator_naming_a_foreign_fleet_is_403(ddb):
    # The scan check can't tell a late denial from an early one (the foreign fleet leaves an empty
    # scope, so nothing is read either way); the 403 is the property (review cycle 1 S1).
    _load(ddb, _now())
    ddb.scans.clear()
    status, body = _dispatch(ddb, {"cognito:groups": "fleet-operator", "custom:fleetIds": "fleet-b",
                                   "email": "o@example.com"}, {**_WEEK, "fleetId": "fleet-a"})
    assert status == 403, body
    assert "episodes" not in body
    assert CE not in ddb.scans
