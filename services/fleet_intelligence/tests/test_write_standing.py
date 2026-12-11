"""Every FI write route requires write standing.

issues/2026-10-05-fi-pm-schedule-write-admits-read-only-roles

`POST /pm/schedules` and `POST /pm/schedules/{id}/complete` authorized with the read rule
(`authorize_fleet_scope`), which admits every cross-fleet group, so the read-only
fleet-viewer could create and complete PM schedules on any fleet. Writes now need write
standing, main_api's rule: platform-admin on any fleet, fleet-operator on a fleet it holds,
and fleet-viewer (without fleet-operator) keeps even an admin read-only. fleet-guest,
dispatcher and other groups never write, even on their own fleet.

The write routes are enumerated from ui_stack.py (every non-GET `_fi_method`), so a new
write route lands in these tests without anyone listing it.
"""
from __future__ import annotations

import json
import os
from unittest.mock import MagicMock, patch

import pytest

from services.fleet_intelligence.tests.test_authorization import _FI_ROUTES

FLEET = "flt-meridian-range-001"
WRITE_ROUTES = [
    (m, p) for m, p in _FI_ROUTES
    if m != "GET"
    # The maker routes have their own write rule (product-engineer only; group8-notes
    # G8-D3), tested in test_maker_scope.py / test_maker_routes.py, not the fleet rule.
    and "/population/" not in p
    and not (m == "POST" and p in (
        "/api/v1/fleet-intelligence/pm/schedules",
        "/api/v1/fleet-intelligence/pm/schedules/{id}/complete",
    ))
]

READ_ONLY = {
    "fleet-viewer": {"cognito:groups": "fleet-viewer"},
    "fleet-viewer with the fleet": {"cognito:groups": "fleet-viewer", "custom:fleetIds": FLEET},
    "platform-admin and fleet-viewer": {"cognito:groups": "platform-admin,fleet-viewer"},
    "fleet-guest of the fleet": {"cognito:groups": "fleet-guest", "custom:fleetIds": FLEET},
    "dispatcher of the fleet": {"cognito:groups": "dispatcher", "custom:fleetIds": FLEET},
    "product-engineer of the fleet": {"cognito:groups": "product-engineer", "custom:fleetIds": FLEET},
    "no groups, with the fleet": {"custom:fleetIds": FLEET},
}
WRITERS = {
    "platform-admin": {"cognito:groups": "platform-admin"},
    "fleet-operator of the fleet": {"cognito:groups": "fleet-operator", "custom:fleetIds": f"other,{FLEET}"},
    "operator and viewer": {"cognito:groups": "fleet-operator,fleet-viewer", "custom:fleetIds": FLEET},
    "admin, operator and viewer": {"cognito:groups": "platform-admin,fleet-operator,fleet-viewer"},
}
NOT_THIS_FLEET = {"cognito:groups": "fleet-operator", "custom:fleetIds": "some-other-fleet"}
# fleet-viewer is cross-fleet for READS, so under the read rule this caller could write
# any fleet; for writes the operator still needs the fleet itself.
VIEWER_OPERATOR_NOT_THIS_FLEET = {"cognito:groups": "fleet-operator,fleet-viewer",
                                  "custom:fleetIds": "some-other-fleet"}


def _request(method, resource, claims):
    """(event, table) for a write on FLEET; the table holds a stored plan in FLEET."""
    from services.fleet_intelligence import index  # noqa: F401
    table = MagicMock()

    _STORED_PLAN = {
        "fleetId": FLEET, "planId": "plan-wt-001",
        "taskCode": "OIL_CHANGE", "basis": "calendar", "interval": 90,
        "completions": [],
    }
    table.get_item.return_value = {"Item": {"vehicleId": "VEH-1", "scheduleId": "sched-1", "fleetId": FLEET}}
    table.put_item.return_value = {}
    table.update_item.return_value = {}
    table.query.return_value = {"Items": []}

    if resource.endswith("/complete") and "/pm/plans/" in resource:
        # POST /pm/plans/{planId}/complete: fleetId + vehicleId in body; sub required.
        body = {"fleetId": FLEET, "vehicleId": "VEH-1", "completedDate": "2026-10-05"}
        params = {"planId": "plan-wt-001"}
        table.get_item.return_value = {"Item": _STORED_PLAN}
        claims = {**claims, "sub": "usr-wt-plan-001"}
    elif resource.endswith("/complete"):
        # Legacy: POST /pm/schedules/{id}/complete (retired — should not appear in WRITE_ROUTES)
        body, params = {"vehicleId": "VEH-1", "completedDate": "2026-10-05"}, {"id": "sched-1"}
    elif "/pm/plans" in resource and method == "PUT":
        # PUT /pm/plans/{planId}: fleetId in query string, planId in path.
        body = {"intervalValue": 100}
        params = {"planId": "plan-wt-001"}
        table.get_item.return_value = {"Item": _STORED_PLAN}
    elif "/pm/plans" in resource:
        # POST or GET /pm/plans: fleetId in body; sub required for create.
        body = {"fleetId": FLEET, "taskCode": "OIL_CHANGE", "basis": "calendar",
                "intervalValue": 90, "appliesTo": {"powertrains": ["ev"]}}
        params = {}
        claims = {**claims, "sub": "usr-wt-plan-001"}
    elif resource.endswith("/cost-actions"):
        body = {
            "cost_action": "schedule_inspection",
            "vehicle_vin": "MRD0000000010",
            "month": "2026-08",
            "cause": "repeat_repair",
            "finding_id": "fnd-wt-test-001",
        }
        params = {}
        claims = {**claims, "sub": "usr-write-standing-001"}
    elif resource.endswith("/return-to-service-override"):
        # AVX spec D8 (Group 9): the override takes exactly {"reason": ...}.
        body = {"reason": "fault data regenerated; no current fault"}
        params = {"vehicleId": "VEH-099"}
        claims = {**claims, "sub": "usr-wt-ovr-001"}
    elif resource.endswith("/override-bookings"):
        # Spec D9b: the retry route takes exactly {}.
        body = {}
        params = {"vehicleId": "VEH-099"}
        claims = {**claims, "sub": "usr-wt-ovr-retry-001"}
    elif "/groundings" in resource and not resource.endswith("/return-to-service"):
        body = {
            "vin": "MRD0000000099",
            "campaignId": "MRD-2024-001",
            "findingId": "fnd-wt-gnd-001",
            "actionId": "act-wt-gnd-001",
        }
        params = {}
        claims = {**claims, "sub": "usr-wt-gnd-001"}
    elif resource.endswith("/return-to-service"):
        body = {}
        params = {"vehicleId": "VEH-099"}
        claims = {**claims, "sub": "usr-wt-rts-001"}
    elif resource.endswith("/moves") and method == "POST":
        _ACT_ID = "AVX-ACT-11111111-2222-3333-4444-aabbccddeeff"
        _VIN_A = "1HGBH41JXMN109186"  # 17-char real VINs
        _VIN_B = "2T1BURHE0JC043821"
        _VEH_A = "VEH-moves-0A1"
        _VEH_B = "VEH-moves-0B2"
        _FROM = "LOC-WS-ORIGIN"
        _DEST = "LOC-WS-DEST"
        body = {"actionId": _ACT_ID, "vehicle_vins": [_VIN_A, _VIN_B]}
        params = {}
        claims = {**claims, "sub": "usr-wt-moves-001"}
        _action_row = {
            "action_id": _ACT_ID,
            "action_kind": "move_vehicles",
            "decision": "approved",
            "finding_id": "FIND-wt-move-001",
            "parameters": {
                "fleet_id": FLEET,
                "from_location_id": _FROM,
                "to_location_id": _DEST,
                "forecast_week": "2026-W42",
                "transfer_cost_usd": 100.0,
                "predicted_on_rent_hours_gain": 24.0,
                "predicted_turnaways_avoided": 3,
                "vehicle_vins": [_VIN_A, _VIN_B],
            },
        }
        _vehicle_store = {
            _VEH_A: {"vehicleId": _VEH_A, "vin": _VIN_A, "fleetId": FLEET, "locationId": _FROM},
            _VEH_B: {"vehicleId": _VEH_B, "vin": _VIN_B, "fleetId": FLEET, "locationId": _FROM},
        }
        _move_store: dict = {}

        def _moves_get_item(*, Key=None, **kw):
            k = Key or {}
            if "action_id" in k:
                return {"Item": dict(_action_row)} if k["action_id"] == _ACT_ID else {}
            if "moveId" in k:
                row = _move_store.get(k.get("moveId", ""))
                return {"Item": dict(row)} if row else {}
            if "vehicleId" in k:
                row = _vehicle_store.get(k["vehicleId"])
                return {"Item": dict(row)} if row else {}
            if "locationId" in k:
                if k.get("locationId") == _DEST:
                    return {"Item": {"fleetId": FLEET, "locationId": _DEST, "parkingSpaces": 200}}
                return {}
            return {}

        def _moves_query(*, IndexName=None, KeyConditionExpression=None, **kw):
            if IndexName == "vin-index":
                try:
                    vin = str(KeyConditionExpression.get_expression()["values"][1])
                except Exception:
                    vin = ""
                return {"Items": [v for v in _vehicle_store.values() if v["vin"] == vin]}
            return {"Items": []}  # groundings — none open

        def _moves_scan(**kw):
            return {"Count": 0}  # destination assigned count

        def _txn(TransactItems=None, ClientRequestToken=None, **kw):
            from boto3.dynamodb.types import TypeDeserializer, TypeSerializer  # noqa: PLC0415
            _ds = TypeDeserializer()
            # What a boto3 resource client puts on the wire: it TypeSerializes every value
            # it is given, so the fake reads the wire form (AVX spec group8-notes G8-F1).
            _ts = TypeSerializer()
            _wire = []
            for item in (TransactItems or []):
                (op, spec), = item.items()
                spec = dict(spec)
                for field in ("Item", "Key", "ExpressionAttributeValues"):
                    if field in spec:
                        spec[field] = {k: _ts.serialize(v) for k, v in spec[field].items()}
                _wire.append({op: spec})
            for item in _wire:
                if "Put" in item:
                    raw = {k: _ds.deserialize(v) for k, v in item["Put"]["Item"].items()}
                    _move_store[str(raw.get("moveId", ""))] = raw
                    table.put_item(Item=raw)
                elif "Update" in item:
                    key = {k: _ds.deserialize(v) for k, v in item["Update"]["Key"].items()}
                    table.update_item(Key=key)

        table.get_item.side_effect = _moves_get_item
        table.query.side_effect = _moves_query
        table.scan.side_effect = _moves_scan
        table.meta.client.transact_write_items.side_effect = _txn
    else:
        body = {"fleetId": FLEET, "vehicleId": "VEH-1", "basis": "mileage", "intervalValue": 5000,
                "taskCode": "OIL", "lastPerformedMileage": 12000, "currentOdometer": 14500}
        params = {}

    qs = {"fleetId": FLEET} if method == "PUT" else None
    event = {"httpMethod": method, "resource": resource, "pathParameters": params,
             "queryStringParameters": qs, "body": json.dumps(body),
             "requestContext": {"authorizer": {"claims": claims}}}
    return event, table


def _call(method, resource, claims):
    from services.fleet_intelligence import index
    event, table = _request(method, resource, claims)
    if resource.endswith("/cost-actions"):
        with patch.object(index, "_table", return_value=table), \
             patch.object(index, "_resolve_vehicle_for_cost_action",
                          return_value=("VEH-010", FLEET)), \
             patch.dict(os.environ,
                        {"COST_ACTIONS_TABLE_NAME": "cms-staging-storage-cost-actions",
                         "VEHICLES_TABLE_NAME": "cms-staging-storage-vehicles",
                         "ADP_STAGE": "staging"}):
            return index.handler(event, None), table
    elif resource.endswith("/return-to-service-override"):
        import datetime as _dt  # noqa: PLC0415
        from services.fleet_intelligence import groundings as _gnd, recall_source as _rs  # noqa: PLC0415
        _fake_row = {"vehicleId": "VEH-099", "fleetId": FLEET, "vin": "MRD0000000099"}
        table.query.return_value = {
            "Items": [{"vehicleId": "VEH-099", "actionId": "act-wt-ovr-001", "openFleetId": FLEET,
                       "fleetId": FLEET, "vin": "MRD0000000099", "reason": "fault",
                       "faultCodes": ["P0A0D"], "findingId": "fnd-wt-ovr-001",
                       "approverSub": "usr-wt-approver-001"}],
        }
        _now = _dt.datetime.now(_dt.timezone.utc)
        _view = {"computed_at": (_now - _dt.timedelta(hours=1)).isoformat(),
                 "faultSourceNewest": _now.date().isoformat(), "items": [
            {"vin": "OTHER-VIN", "code": "P0AA6", "severityBand": "soon", "status": "open",
             "dataAsOf": _now.date().isoformat()}]}
        with patch.object(_gnd, "resolve_vehicle", return_value=(_fake_row, None)), \
             patch.object(_rs, "blocking_recalls", return_value=[]), \
             patch.object(index, "_load_recall_cache", return_value={}), \
             patch.object(index, "_health_views", return_value=(_view, None)), \
             patch.object(index, "_table", return_value=table), \
             patch.dict(os.environ, {
                 "VEHICLES_TABLE_NAME": "cms-staging-storage-vehicles",
                 "GROUNDINGS_TABLE_NAME": "cms-staging-storage-vehicle-groundings",
             }):
            return index.handler(event, None), table
    elif resource.endswith("/override-bookings"):
        # D9b retry route: needs a returned override row without done bookings,
        # a fresh health view with faultSourceNewest, and cancel_unused mocked.
        import datetime as _dt  # noqa: PLC0415
        from services.fleet_intelligence import groundings as _gnd, override_bookings as _ob  # noqa: PLC0415
        _fake_row = {"vehicleId": "VEH-099", "fleetId": FLEET, "vin": "MRD0000000099"}
        _now = _dt.datetime.now(_dt.timezone.utc)
        table.query.return_value = {"Items": [
            {
                "vehicleId": "VEH-099", "actionId": "act-wt-ovr-retry-001",
                "fleetId": FLEET, "vin": "MRD0000000099", "reason": "fault",
                "faultCodes": ["P0A0D"], "findingId": "fnd-wt-ovr-r-001",
                "approverSub": "usr-wt-approver-001",
                "returnedAt": "2026-11-05T10:00:00+00:00",
                "returnedBySub": "usr-wt-ovr-retry-001",
                "returnedByKind": "operator_override",
                "overrideReason": "fault data regenerated; no current fault",
            },
        ]}
        _view = {
            "computed_at": (_now - _dt.timedelta(hours=1)).isoformat(),
            "items": [{"vin": "OTHER-VIN", "code": "P0AA6", "severityBand": "soon",
                       "status": "open", "dataAsOf": _now.date().isoformat()}],
            "faultSourceNewest": _now.date().isoformat(),
        }
        with patch.object(_gnd, "resolve_vehicle", return_value=(_fake_row, None)), \
             patch.object(index, "_health_views", return_value=(_view, None)), \
             patch.object(_ob, "cancel_unused",
                          return_value={"status": "done", "cancelled": [], "kept": []}), \
             patch.object(index, "_table", return_value=table), \
             patch.dict(os.environ, {
                 "VEHICLES_TABLE_NAME": "cms-staging-storage-vehicles",
                 "GROUNDINGS_TABLE_NAME": "cms-staging-storage-vehicle-groundings",
                 "DMS_API_ENDPOINT": "https://dms.example.invalid",
             }):
            return index.handler(event, None), table
    elif "/groundings" in resource and not resource.endswith("/return-to-service"):
        from services.fleet_intelligence import groundings as _gnd  # noqa: PLC0415
        _fake_row = {"vehicleId": "VEH-099", "fleetId": FLEET, "vin": "MRD0000000099"}
        with patch.object(_gnd, "resolve_vehicle", return_value=(_fake_row, None)), \
             patch.object(index, "_table", return_value=table), \
             patch.dict(os.environ, {
                 "VEHICLES_TABLE_NAME": "cms-staging-storage-vehicles",
                 "GROUNDINGS_TABLE_NAME": "cms-staging-storage-vehicle-groundings",
             }):
            return index.handler(event, None), table
    elif resource.endswith("/return-to-service"):
        from services.fleet_intelligence import groundings as _gnd, recall_source as _rs  # noqa: PLC0415
        _fake_row = {"vehicleId": "VEH-099", "fleetId": FLEET, "vin": "MRD0000000099"}
        table.query.return_value = {
            "Items": [{"vehicleId": "VEH-099", "actionId": "act-wt-rts-001",
                       "openFleetId": FLEET}],
        }
        with patch.object(_gnd, "resolve_vehicle", return_value=(_fake_row, None)), \
             patch.object(_rs, "blocking_recalls", return_value=[]), \
             patch.object(index, "_table", return_value=table), \
             patch.dict(os.environ, {
                 "VEHICLES_TABLE_NAME": "cms-staging-storage-vehicles",
                 "GROUNDINGS_TABLE_NAME": "cms-staging-storage-vehicle-groundings",
             }):
            return index.handler(event, None), table
    elif "/pm/plans" in resource:
        # Plans routes need PM_PLANS_TABLE_NAME; complete also needs _pm_vehicle_resolver.
        _fake_vehicle = {"fleetId": FLEET, "vehicleId": "VEH-1", "vin": "MRD-wt-001"}
        with patch.object(index, "_table", return_value=table), \
             patch.object(index, "_pm_vehicle_resolver", return_value=_fake_vehicle), \
             patch.dict(os.environ, {"PM_PLANS_TABLE_NAME": "cms-staging-fi-pm-plans"}):
            return index.handler(event, None), table
    elif method == "POST" and resource.endswith("/moves"):
        with patch.object(index, "_table", return_value=table), \
             patch.dict(os.environ, {
                 "AVX_ACTIONS_TABLE_NAME": "t-avx-actions",
                 "VEHICLE_MOVES_TABLE_NAME": "t-vehicle-moves",
                 "VEHICLES_TABLE_NAME": "t-vehicles",
                 "GROUNDINGS_TABLE_NAME": "t-groundings",
                 "FLEET_LOCATIONS_TABLE_NAME": "t-fl-locations",
             }):
            return index.handler(event, None), table
    with patch.object(index, "_table", return_value=table):
        return index.handler(event, None), table


def test_the_write_routes_are_enumerated():
    assert set(WRITE_ROUTES) >= {
        ("POST", "/api/v1/fleet-intelligence/pm/plans"),
        ("PUT",  "/api/v1/fleet-intelligence/pm/plans/{planId}"),
        ("POST", "/api/v1/fleet-intelligence/pm/plans/{planId}/complete"),
        # Spec 2026-10-05-fi-recall-warranty-stage-c § G6-5:
        ("POST", "/api/v1/fleet-intelligence/groundings"),
        ("POST", "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service"),
        # AVX spec 2026-11-02-fi-ground-book-return D8 (Group 9):
        ("POST", "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service-override"),
        # Spec D9b: retry route for unused booking cancellation:
        ("POST", "/api/v1/fleet-intelligence/groundings/{vehicleId}/override-bookings"),
    }
    # Retired routes must not appear in WRITE_ROUTES (they answer 410, not the
    # write-standing rule).
    assert ("POST", "/api/v1/fleet-intelligence/pm/schedules") not in set(WRITE_ROUTES)
    assert ("POST", "/api/v1/fleet-intelligence/pm/schedules/{id}/complete") not in set(WRITE_ROUTES)


_RETIRED_ROUTES = [
    ("POST", "/api/v1/fleet-intelligence/pm/schedules"),
    ("POST", "/api/v1/fleet-intelligence/pm/schedules/{id}/complete"),
]
_ALL_CALLERS = {**READ_ONLY, **WRITERS, "not-this-fleet": NOT_THIS_FLEET}


@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize("who", sorted(_ALL_CALLERS))
@pytest.mark.parametrize("method,resource", _RETIRED_ROUTES, ids=[f"{m} {p}" for m, p in _RETIRED_ROUTES])
def test_retired_pm_write_routes_answer_410_for_every_caller(method, resource, who):
    """Retired schedule-create/complete routes answer 410 for every caller
    before any table read (G7-D6). The write-standing rule does not apply."""
    from services.fleet_intelligence import index

    claims = _ALL_CALLERS[who]
    event = {"httpMethod": method, "resource": resource, "pathParameters": {},
             "queryStringParameters": None, "body": json.dumps({}),
             "requestContext": {"authorizer": {"claims": claims}}}
    fake_table = MagicMock()
    with patch.object(index, "_table", return_value=fake_table):
        resp = index.handler(event, None)
    assert resp["statusCode"] == 410, (who, resource, resp)
    fake_table.get_item.assert_not_called()
    fake_table.scan.assert_not_called()
    fake_table.put_item.assert_not_called()
    fake_table.update_item.assert_not_called()


@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize("who", sorted(READ_ONLY))
@pytest.mark.parametrize("method,resource", WRITE_ROUTES, ids=[f"{m} {p}" for m, p in WRITE_ROUTES])
def test_read_only_callers_cannot_write(method, resource, who):
    resp, table = _call(method, resource, READ_ONLY[who])
    assert resp["statusCode"] == 403, (who, resp)
    # Refused before any table access: no write, and no lookup that would tell a
    # read-only caller which schedules exist.
    table.put_item.assert_not_called()
    table.update_item.assert_not_called()
    table.get_item.assert_not_called()
    assert FLEET not in resp["body"]


@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize("who", sorted(WRITERS))
@pytest.mark.parametrize("method,resource", WRITE_ROUTES, ids=[f"{m} {p}" for m, p in WRITE_ROUTES])
def test_writers_reach_the_handler(method, resource, who):
    resp, table = _call(method, resource, WRITERS[who])
    assert resp["statusCode"] in (200, 201), (who, resp)
    assert table.put_item.called or table.update_item.called


@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize("claims", [NOT_THIS_FLEET, VIEWER_OPERATOR_NOT_THIS_FLEET], ids=["operator", "operator+viewer"])
@pytest.mark.parametrize("method,resource", WRITE_ROUTES, ids=[f"{m} {p}" for m, p in WRITE_ROUTES])
def test_an_operator_cannot_write_another_fleet(method, resource, claims):
    resp, table = _call(method, resource, claims)
    assert resp["statusCode"] == 403
    table.put_item.assert_not_called()
    table.update_item.assert_not_called()


@pytest.mark.no_default_admin_claims
def test_reads_keep_the_read_rule():
    """A fleet-viewer still reads every fleet (the fix is for writes only)."""
    from services.fleet_intelligence import _auth
    assert _auth.authorize_fleet_scope({"cognito:groups": "fleet-viewer"}, FLEET)[0] is True
    assert _auth.authorize_fleet_write({"cognito:groups": "fleet-viewer"}, FLEET)[0] is False


def test_write_standing_matches_main_api():
    """Same rule as main_api's `is_read_only` over every combination of the groups."""
    from itertools import combinations
    from services.fleet_intelligence import _auth
    groups = ("platform-admin", "fleet-operator", "fleet-viewer", "fleet-guest", "dispatcher", "product-engineer")
    for n in range(len(groups) + 1):
        for combo in combinations(groups, n):
            g = set(combo)
            is_admin = "platform-admin" in g
            is_viewer = "fleet-viewer" in g and "fleet-operator" not in g
            is_guest = "fleet-guest" in g and not is_admin and "fleet-operator" not in g and "fleet-viewer" not in g
            read_only = is_viewer or is_guest or not (g & {"platform-admin", "fleet-operator"})
            assert _auth.has_write_standing({"cognito:groups": ",".join(combo)}) is (not read_only), combo
