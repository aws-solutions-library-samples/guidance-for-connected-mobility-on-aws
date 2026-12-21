"""Unit tests for services/fleet_intelligence/moves.py.

Spec: 2026-10-06-fi-rebalancing-stage-e, G7E-D5 (create_move) and D6 (list_moves).

Real shapes throughout:
  - AVX-ACT-<uuid> action ids
  - 17-char VINs  (A-HJ-NPR-Z0-9)
  - VEH- vehicle ids discovered via vin-index query
  - TypeSerializer-encoded transaction items

Mutation guards verified at task 7.1 close (each caught on its own assertion):
  M-c1  check 1 removed → cross-fleet caller reaches 200
  M-c2  check 2 removed → grounded vehicle reaches 200
  M-c3  check 3 removed → wrong-origin vehicle reaches 200
  M-c4  check 4 removed → overcapacity destination reaches 200
  M-org  origin condition removed from Update → race returns 200 + move record created
  M-rpl  replay moved after check 3 → grounded vehicle isn't replayed, reaches 409
  M-flt  body fleetId trusted → wrong-fleet body breaks fleet check
"""
from __future__ import annotations

import datetime
import json
import os
import sys

import pytest
from botocore.exceptions import ClientError

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from services.fleet_intelligence import moves as _mod
from services.fleet_intelligence import lifecycle_cache

# ---------------------------------------------------------------------------
# Test fixtures — real shapes
# ---------------------------------------------------------------------------
_FLEET_A = "demo-rental-carshare"
_FLEET_B = "demo-lastmile-delivery"
_FROM_LOC = "ORD-AIRPORT"
_TO_LOC = "ORD-DOWNTOWN"

# Real 17-char VINs (A-HJ-NPR-Z0-9 alphabet, no I/O/Q)
_VIN1 = "1HGBH41JXMN109186"
_VIN2 = "2T1BURHE0JC043821"
_VIN3 = "3FADP4BJ5EM159234"   # in registry, NOT in recommendation list (subset rule test)
_VINS = [_VIN1, _VIN2]

_VEH1 = "VEH-0001"
_VEH2 = "VEH-0002"
_VEH3 = "VEH-0003"

_ACTION_ID = "AVX-ACT-11111111-2222-3333-4444-aabbccddeeff"
_FINDING_ID = "FIND-aaaaaabb-bbbb-cccc-dddd-eeeeeeeeeeee"

_NOW = datetime.datetime(2026, 10, 20, 14, 0, 0, tzinfo=datetime.timezone.utc)
_EFFECTIVE_DATE = "2026-10-21"   # next UTC day

# The AVX Action as stored in DDB (snake_case, real schema)
_AVX_ACTION = {
    "action_id": _ACTION_ID,
    "finding_id": _FINDING_ID,
    "action_kind": "move_vehicles",
    "decision": "approved",
    "status": "pending_execution",
    "target_system": "cms",
    "parameters": {
        "fleet_id": _FLEET_A,
        "from_location_id": _FROM_LOC,
        "to_location_id": _TO_LOC,
        "forecast_week": "2026-W43",
        "transfer_cost_usd": 168.12,
        "predicted_on_rent_hours_gain": 48.0,
        "predicted_turnaways_avoided": 6,
        "vehicle_vins": _VINS,
    },
    "evidence": [
        {"kind": "rebalance.vehicle", "vin": _VIN1, "source": "adp",
         "source_ref": "x", "value": {}, "computed_at": "2026-10-20T06:00:00Z",
         "provenance": "live"},
        {"kind": "rebalance.vehicle", "vin": _VIN2, "source": "adp",
         "source_ref": "x", "value": {}, "computed_at": "2026-10-20T06:00:00Z",
         "provenance": "live"},
    ],
    "audit_trail": [],
}

_OPERATOR_A = {
    "cognito:groups": "fleet-operator",
    "custom:fleetIds": _FLEET_A,
    "sub": "sub-operator-a",
}
_OPERATOR_B = {
    "cognito:groups": "fleet-operator",
    "custom:fleetIds": _FLEET_B,
    "sub": "sub-operator-b",
}
_ADMIN = {
    "cognito:groups": "platform-admin",
    "sub": "sub-admin",
}
_VIEWER = {
    "cognito:groups": "fleet-viewer",
    "custom:fleetIds": _FLEET_A,
    "sub": "sub-viewer",
}

_BODY = {
    "actionId": _ACTION_ID,
    "vehicle_vins": _VINS,
}


# ---------------------------------------------------------------------------
# Fake DynamoDB client that handles TypeSerializer-encoded values
# ---------------------------------------------------------------------------
def _as_sent_by_a_resource_client(transact_items):
    """The TransactItems a boto3 DynamoDB *resource* client puts on the wire.

    ``moves.py`` calls ``table_fn(...).meta.client.transact_write_items``; that client
    TypeSerializes every attribute value it is given (``boto3.dynamodb.transform``), so a
    value that is already typed is serialized again into a map. Running the fake on the
    wire form lets it fail the way DynamoDB does (AVX spec group8-notes, G8-F1).
    """
    from boto3.dynamodb.types import TypeSerializer

    ts = TypeSerializer()
    out = []
    for item in transact_items:
        (op, spec), = item.items()
        spec = dict(spec)
        for field in ("Item", "Key", "ExpressionAttributeValues"):
            if field in spec:
                spec[field] = {k: ts.serialize(v) for k, v in spec[field].items()}
        out.append({op: spec})
    return out


class _FakeTransactClient:
    """Evaluates typed conditions and applies writes in two phases.

    race_mutations: {vehicleId: new_locationId} applied INSIDE transact_write_items
      BEFORE condition checks, simulating a concurrent writer that moved a vehicle
      after check 3 but before the transaction committed (C4 race case).
    put_ccf_inject: {moveId: record} added to moves_store INSIDE transact_write_items
      BEFORE the Put condition check, simulating a concurrent commit of the same
      move record between the step-5 replay read and the transaction (C4 Put-CCF case).
    """

    def __init__(self, moves_store: dict, vehicles_store: dict,
                 race_mutations: "dict | None" = None,
                 put_ccf_inject: "dict | None" = None) -> None:
        self._moves = moves_store        # moveId str → plain item dict
        self._vehicles = vehicles_store  # vehicleId str → plain item dict
        self.attempts: list[dict] = []
        self.commits: list[dict] = []
        self._race_mutations = race_mutations or {}
        self._put_ccf_inject = put_ccf_inject or {}

    @staticmethod
    def _ds(typed: dict) -> object:
        from boto3.dynamodb.types import TypeDeserializer
        return TypeDeserializer().deserialize(typed)

    @staticmethod
    def _ds_map(typed_item: dict) -> dict:
        from boto3.dynamodb.types import TypeDeserializer
        ds = TypeDeserializer()
        return {k: ds.deserialize(v) for k, v in typed_item.items()}

    class exceptions:  # noqa: N801
        class ConditionalCheckFailedException(Exception):
            pass

    def transact_write_items(self, TransactItems, ClientRequestToken=None):
        TransactItems = _as_sent_by_a_resource_client(TransactItems)
        call = {"TransactItems": TransactItems, "ClientRequestToken": ClientRequestToken}
        self.attempts.append(call)

        # --- C4 race injection: simulate a concurrent write that moved a vehicle
        # after check 3 passed but before this transaction commits ---
        for vid, new_loc in self._race_mutations.items():
            if vid in self._vehicles:
                self._vehicles[vid]["locationId"] = new_loc

        # --- C4 Put-CCF injection: simulate a concurrent commit of the move record
        # between the step-5 replay read and this transaction ---
        for mid, record in self._put_ccf_inject.items():
            self._moves[mid] = dict(record)

        # Phase 1: evaluate all conditions
        reasons: list[dict] = []
        for item in TransactItems:
            if "Put" in item:
                put = item["Put"]
                raw = self._ds_map(put.get("Item") or {})
                cond = put.get("ConditionExpression", "")
                move_id = str(raw.get("moveId", ""))
                if "attribute_not_exists" in cond and move_id in self._moves:
                    reasons.append({"Code": "ConditionalCheckFailed"})
                else:
                    reasons.append({"Code": "None"})
            elif "Update" in item:
                upd = item["Update"]
                key = self._ds_map(upd.get("Key") or {})
                vid = str(key.get("vehicleId", ""))
                eav_raw = upd.get("ExpressionAttributeValues") or {}
                eav = {k: self._ds(v) for k, v in eav_raw.items()}
                cond = upd.get("ConditionExpression", "")
                if ":from" in eav and "locationId" in cond:
                    actual = self._vehicles.get(vid, {}).get("locationId", "")
                    if actual != eav[":from"]:
                        reasons.append({"Code": "ConditionalCheckFailed"})
                    else:
                        reasons.append({"Code": "None"})
                else:
                    reasons.append({"Code": "None"})
            else:
                reasons.append({"Code": "None"})

        if any(r["Code"] == "ConditionalCheckFailed" for r in reasons):
            resp = {
                "Error": {"Code": "TransactionCanceledException",
                           "Message": "Transaction cancelled"},
                "CancellationReasons": reasons,
            }
            raise ClientError(resp, "TransactWriteItems")

        # Phase 2: apply writes
        for item in TransactItems:
            if "Put" in item:
                raw = self._ds_map(item["Put"].get("Item") or {})
                mid = str(raw.get("moveId", ""))
                self._moves[mid] = raw
            elif "Update" in item:
                key = self._ds_map(item["Update"].get("Key") or {})
                vid = str(key.get("vehicleId", ""))
                eav_raw = item["Update"].get("ExpressionAttributeValues") or {}
                eav = {k: self._ds(v) for k, v in eav_raw.items()}
                if vid in self._vehicles:
                    if ":to" in eav:
                        self._vehicles[vid]["locationId"] = eav[":to"]

        self.commits.append(call)


# ---------------------------------------------------------------------------
# Fake table factories
# ---------------------------------------------------------------------------

def _make_vehicles_store(
    fleet_id: str = _FLEET_A,
    location_id: str = _FROM_LOC,
) -> dict:
    """Shared vehicles dict: VEH-id → item."""
    return {
        _VEH1: {"vehicleId": _VEH1, "vin": _VIN1, "fleetId": fleet_id, "locationId": location_id},
        _VEH2: {"vehicleId": _VEH2, "vin": _VIN2, "fleetId": fleet_id, "locationId": location_id},
        _VEH3: {"vehicleId": _VEH3, "vin": _VIN3, "fleetId": fleet_id, "locationId": location_id},
    }


def _fake_vehicles(vehicles_store: dict, client: _FakeTransactClient) -> object:
    from unittest.mock import MagicMock
    from boto3.dynamodb.conditions import Key

    t = MagicMock()
    t.meta.client = client

    def _get(*, Key=None, **kw):
        vid = (Key or {}).get("vehicleId", "")
        row = vehicles_store.get(vid)
        return {"Item": dict(row)} if row else {}

    def _query(*, IndexName=None, KeyConditionExpression=None,
               ExpressionAttributeValues=None, ExclusiveStartKey=None, **kw):
        # vin-index lookup: Key("vin").eq(vin) → values[1]
        vin = _get_cond_value(KeyConditionExpression) if KeyConditionExpression is not None else ""
        hits = [v for v in vehicles_store.values() if v.get("vin") == vin]
        return {"Items": hits}

    def _scan(*, FilterExpression=None, Select=None, ExclusiveStartKey=None, **kw):
        # For location count
        count = sum(
            1 for v in vehicles_store.values()
            if _filter_matches(FilterExpression, v)
        )
        return {"Count": count, "Items": []}

    t.get_item.side_effect = _get
    t.query.side_effect = _query
    t.scan.side_effect = _scan
    return t


def _get_cond_value(cond_expr) -> str:
    """Extract the scalar value from a boto3 Key/Attr .eq() condition (values[1])."""
    try:
        return str(cond_expr.get_expression()["values"][1])
    except Exception:
        return ""


def _filter_matches(expr, row: dict) -> bool:
    """Minimal FilterExpression evaluator for fleet+locationId AND conditions."""
    if expr is None:
        return True
    try:
        top = expr.get_expression()
        if top["operator"] == "AND":
            sub1, sub2 = top["values"]
            e1, e2 = sub1.get_expression(), sub2.get_expression()
            k1 = e1["values"][0].name  # Attr.name
            v1 = str(e1["values"][1])
            k2 = e2["values"][0].name
            v2 = str(e2["values"][1])
            return row.get(k1) == v1 and row.get(k2) == v2
        return True
    except Exception:
        return True


def _fake_avx_actions(action: dict | None = _AVX_ACTION) -> object:
    from unittest.mock import MagicMock

    t = MagicMock()

    def _get(*, Key=None, **kw):
        aid = (Key or {}).get("action_id", "")
        if action and aid == action.get("action_id"):
            return {"Item": dict(action)}
        return {}

    t.get_item.side_effect = _get
    return t


def _fake_groundings(grounded_vids: set | None = None, raise_on: set | None = None) -> object:
    from unittest.mock import MagicMock

    t = MagicMock()
    _grounded = grounded_vids or set()
    _raise = raise_on or set()

    def _query(*, KeyConditionExpression=None, ExpressionAttributeValues=None,
               ExclusiveStartKey=None, **kw):
        # Key("vehicleId").eq(vid) → values[1]
        vid = _get_cond_value(KeyConditionExpression) if KeyConditionExpression is not None else ""
        if vid in _raise:
            raise Exception("DynamoDB transient error")
        rows = [{"vehicleId": vid, "actionId": "GRD-001"}] if vid in _grounded else []
        return {"Items": rows}

    t.query.side_effect = _query
    return t


def _fake_locations(parking: int = 200, assigned_at_dest: int = 50) -> object:
    from unittest.mock import MagicMock

    t = MagicMock()

    def _get(*, Key=None, **kw):
        lid = (Key or {}).get("locationId", "")
        if lid == _TO_LOC:
            return {"Item": {"fleetId": _FLEET_A, "locationId": _TO_LOC,
                             "parkingSpaces": parking}}
        return {}

    t.get_item.side_effect = _get
    return t


def _fake_moves(client: _FakeTransactClient, store: dict) -> object:
    """Moves table fake sharing ``store`` with the transact client.

    Uses the same dict for get_item reads and transact writes, so the step-5
    replay check and the step-9 post-CCF re-read both see what the client wrote.
    """
    from unittest.mock import MagicMock

    t = MagicMock()
    t._store = store
    t.meta.client = client

    def _get(*, Key=None, **kw):
        move_id = (Key or {}).get("moveId", "")
        row = store.get(move_id)
        return {"Item": dict(row)} if row else {}

    t.get_item.side_effect = _get
    return t


# ---------------------------------------------------------------------------
# Full fixture set builder
# ---------------------------------------------------------------------------

def _make_set(
    *,
    fleet_id: str = _FLEET_A,
    location_id: str = _FROM_LOC,
    parking: int = 200,
    existing_move: dict | None = None,
    grounded_vids: "set | None" = None,
    raise_groundings: "set | None" = None,
    action: dict | None = _AVX_ACTION,
    race_mutations: "dict | None" = None,
    put_ccf_inject: "dict | None" = None,
):
    """Returns (tables_dict, table_fn, client) sharing the vehicles_store."""
    moves_store: dict = {}
    if existing_move is not None:
        moves_store[existing_move.get("moveId", "")] = dict(existing_move)
    veh_store = _make_vehicles_store(fleet_id=fleet_id, location_id=location_id)
    client = _FakeTransactClient(moves_store, veh_store,
                                  race_mutations=race_mutations,
                                  put_ccf_inject=put_ccf_inject)

    m_table = _fake_moves(client=client, store=moves_store)
    v_table = _fake_vehicles(veh_store, client)
    g_table = _fake_groundings(grounded_vids=grounded_vids, raise_on=raise_groundings)
    l_table = _fake_locations(parking=parking)
    a_table = _fake_avx_actions(action)

    TABLES = {
        "avx_actions": "vsa-staging-avx-actions",
        "moves": "cms-staging-vehicle-moves",
        "vehicles": "cms-staging-storage-vehicles",
        "groundings": "cms-staging-storage-groundings",
        "locations": "cms-staging-fleet-locations",
    }

    _map = {
        TABLES["avx_actions"]: a_table,
        TABLES["moves"]: m_table,
        TABLES["vehicles"]: v_table,
        TABLES["groundings"]: g_table,
        TABLES["locations"]: l_table,
    }

    def table_fn(name):
        return _map.get(name, m_table)

    return TABLES, table_fn, client, moves_store, veh_store


# ===========================================================================
# create_move — happy path
# ===========================================================================

class TestCreateMoveHappyPath:
    def test_returns_200_with_move_fields(self):
        tables, tfn, client, moves_store, _ = _make_set()
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 200
        body = json.loads(resp["body"])
        assert body["moveId"] == _ACTION_ID
        assert body["effectiveDate"] == _EFFECTIVE_DATE
        assert body["vehiclesApproved"] == 2
        assert body["decision"] == "approved"

    def test_transaction_commits_one_put_and_two_updates(self):
        tables, tfn, client, _, _ = _make_set()
        _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert len(client.commits) == 1
        items = client.commits[0]["TransactItems"]
        puts = [i for i in items if "Put" in i]
        upds = [i for i in items if "Update" in i]
        assert len(puts) == 1
        assert len(upds) == 2   # one per VIN

    def test_put_has_attribute_not_exists_condition(self):
        tables, tfn, client, _, _ = _make_set()
        _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        items = client.commits[0]["TransactItems"]
        put = next(i["Put"] for i in items if "Put" in i)
        cond = put.get("ConditionExpression", "")
        assert "attribute_not_exists" in cond
        assert "moveId" in cond
        # s2-W5: the exact condition, so a weakened form (an OR, an extra clause) fails.
        assert cond == "attribute_not_exists(moveId)", cond

    def test_update_carries_origin_condition(self):
        tables, tfn, client, _, _ = _make_set()
        _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        items = client.commits[0]["TransactItems"]
        for upd_item in (i for i in items if "Update" in i):
            u = upd_item["Update"]
            cond = u.get("ConditionExpression", "")
            eav_raw = u.get("ExpressionAttributeValues") or {}
            from boto3.dynamodb.types import TypeDeserializer
            ds = TypeDeserializer()
            eav = {k: ds.deserialize(v) for k, v in eav_raw.items()}
            assert "locationId" in cond, "origin guard missing from Update ConditionExpression"
            assert eav.get(":from") == _FROM_LOC, "origin :from must be from Action, not body"

    def test_update_condition_names_exactly_location_id(self):
        """G7E-D12: Update condition must be 'locationId = :from' ONLY.

        IAM dynamodb:Attributes counts condition attributes too — adding
        fleetId to the condition would need fleetId in the allowed attribute set,
        letting the FI role SET fleetId on any vehicle (which breaks fleet scoping).

        This test asserts:
        1. The ConditionExpression references 'locationId' (origin guard present).
        2. The ConditionExpression does NOT reference 'fleetId' (D12).
        3. ':fleet' is NOT in ExpressionAttributeValues (no fleetId binding).
        """
        tables, tfn, client, _, _ = _make_set()
        _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        items = client.commits[0]["TransactItems"]
        for upd_item in (i for i in items if "Update" in i):
            u = upd_item["Update"]
            cond = str(u.get("ConditionExpression") or "")
            eav = u.get("ExpressionAttributeValues") or {}
            assert "locationId" in cond, (
                f"Update condition must contain 'locationId = :from'; got {cond!r}"
            )
            assert "fleetId" not in cond, (
                f"D12: Update condition must NOT contain 'fleetId'; got {cond!r}. "
                "fleetId in the condition needs the attribute in the IAM allowed set, "
                "which would let the FI role SET fleetId — breaking fleet scoping."
            )
            assert ":fleet" not in eav, (
                f"D12: ':fleet' must not be in ExpressionAttributeValues; got {list(eav.keys())}. "
                "Binding :fleet means the condition references fleetId."
            )

    def test_server_set_fields_stored_from_action_not_body(self):
        """M-flt / N5: server-set fields must come from the Action."""
        wrong_body = {**_BODY, "toLocationId": "WRONG-LOC", "forecastWeek": "2026-W99",
                      "fleetId": _FLEET_B}  # wrong body values
        tables, tfn, client, moves_store, _ = _make_set()
        resp = _mod.create_move(wrong_body, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        # Must succeed (server reads Action, ignores body's wrong fields)
        assert resp["statusCode"] == 200, f"must be 200 with wrong body fields; got {resp['statusCode']} {resp.get('body')}"
        stored = moves_store.get(_ACTION_ID, {})
        # fromLocationId, toLocationId come from Action
        assert stored.get("fromLocationId") == _FROM_LOC
        assert stored.get("toLocationId") == _TO_LOC
        assert stored.get("forecastWeek") == "2026-W43"
        assert float(stored.get("transferCostUsd", 0)) == 168.12
        assert stored.get("fleetId") == _FLEET_A

    def test_client_request_token_is_uuid_part(self):
        tables, tfn, client, _, _ = _make_set()
        _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        token = client.commits[0]["ClientRequestToken"]
        assert token == "11111111-2222-3333-4444-aabbccddeeff"
        assert len(token) <= 36


# ===========================================================================
# Check 1 — fleet scope + VINs subset + registry (M-c1)
# ===========================================================================

class TestCheck1:
    def _run(self, body, claims, **kw):
        tables, tfn, client, moves_store, _ = _make_set(**kw)
        resp = _mod.create_move(body, claims, table_fn=tfn, tables=tables, now=_NOW)
        return resp, client, moves_store

    def test_cross_fleet_is_403(self):
        resp, client, ms = self._run(_BODY, _OPERATOR_B)
        assert resp["statusCode"] == 403
        assert len(client.commits) == 0, "check 1 refuse must not commit (M-c1)"

    def test_reader_only_is_403(self):
        resp, client, ms = self._run(_BODY, _VIEWER)
        assert resp["statusCode"] == 403
        assert len(client.commits) == 0

    def test_vin_not_in_recommendation_is_400(self):
        body = {**_BODY, "vehicle_vins": [_VIN1, _VIN3]}  # _VIN3 not in rec list
        resp, client, ms = self._run(body, _OPERATOR_A)
        assert resp["statusCode"] == 400
        assert len(client.commits) == 0

    def test_vin_in_different_fleet_is_400(self):
        # Vehicles registry says _FLEET_B owns them
        tables, tfn, client, ms, _ = _make_set(fleet_id=_FLEET_B)
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] in (400, 403)
        assert len(client.commits) == 0

    def test_vin_not_in_registry_returns_400(self):
        """W5: a VIN that isn't in the registry at all must return 400
        'Vehicle <vin> is not in this fleet.', NOT the generic 403 from
        groundings.resolve_vehicle's error response.

        AVX's executor treats 403 as a terminal client error (not a refusal),
        so a deregistered vehicle would be reported as an executor error.
        """
        # Make an empty vehicles table so resolve_vehicle finds nothing for the VINs
        from unittest.mock import MagicMock
        moves_store: dict = {}
        veh_store: dict = {}  # empty — no vehicles registered
        empty_client = _FakeTransactClient(moves_store, veh_store)

        # vin-index returns no rows → resolve_vehicle returns (None, 403 err)
        empty_veh = MagicMock()
        empty_veh.meta.client = empty_client
        empty_veh.query.return_value = {"Items": []}
        empty_veh.get_item.return_value = {}
        empty_veh.scan.return_value = {"Count": 0, "Items": []}

        TABLES = {
            "avx_actions": "vsa-staging-avx-actions",
            "moves": "cms-staging-vehicle-moves",
            "vehicles": "cms-staging-storage-vehicles",
            "groundings": "cms-staging-storage-groundings",
            "locations": "cms-staging-fleet-locations",
        }
        _map = {
            TABLES["avx_actions"]: _fake_avx_actions(),
            TABLES["moves"]: _fake_moves(empty_client, moves_store),
            TABLES["vehicles"]: empty_veh,
            TABLES["groundings"]: _fake_groundings(),
            TABLES["locations"]: _fake_locations(),
        }
        resp = _mod.create_move(
            _BODY, _OPERATOR_A,
            table_fn=lambda n: _map.get(n, empty_veh),
            tables=TABLES,
            now=_NOW,
        )
        assert resp["statusCode"] == 400, (
            f"W5: VIN not in registry must be 400 'Vehicle ... is not in this fleet.'; "
            f"got {resp['statusCode']} {resp.get('body')}. "
            "Current code returns the resolve_vehicle error (403)."
        )
        body_text = resp.get("body", "")
        assert "not in this fleet" in body_text, (
            f"W5: error message must say 'not in this fleet'; got {body_text!r}"
        )

    def test_admin_cross_fleet_is_allowed(self):
        """M-c1 control: platform-admin may move any fleet."""
        resp, client, _ = self._run(_BODY, _ADMIN)
        assert resp["statusCode"] == 200
        assert len(client.commits) == 1

    def test_body_fleet_id_not_trusted(self):
        """M-flt: even if body.fleetId = _FLEET_B, handler must use Action's fleet_id."""
        body = {**_BODY, "fleetId": _FLEET_B}
        resp, client, ms = self._run(body, _OPERATOR_A)
        # Action.fleet_id = _FLEET_A; _OPERATOR_A has _FLEET_A → should succeed
        assert resp["statusCode"] == 200, (
            f"Must use Action fleet, not body; got {resp['statusCode']} — M-flt caught"
        )


# ===========================================================================
# Check 2 — groundings (M-c2)
# ===========================================================================

class TestCheck2:
    def test_grounded_vehicle_is_409(self):
        tables, tfn, client, ms, _ = _make_set(grounded_vids={_VEH1})
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 409
        assert "grounded" in resp["body"].lower()
        assert len(client.commits) == 0, "grounded refuse must not commit (M-c2)"

    def test_grounding_read_error_is_409(self):
        tables, tfn, client, ms, _ = _make_set(raise_groundings={_VEH1})
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 409, "grounding read error must be 409 (fail-closed)"
        assert len(client.commits) == 0

    def test_no_groundings_proceeds(self):
        """M-c2 control: ungrounded vehicles reach 200."""
        tables, tfn, client, ms, _ = _make_set(grounded_vids=set())
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 200, f"ungrounded must be 200; got {resp.get('body')}"


# ===========================================================================
# Check 3 — still at origin (M-c3)
# ===========================================================================

class TestCheck3:
    def test_vehicle_at_wrong_location_is_409(self):
        tables, tfn, client, ms, _ = _make_set(location_id=_TO_LOC)
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 409
        assert len(client.commits) == 0, "wrong-origin refuse must not commit (M-c3)"

    def test_vehicle_at_correct_location_proceeds(self):
        """M-c3 control."""
        tables, tfn, client, ms, _ = _make_set(location_id=_FROM_LOC)
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 200

    def test_check3_fires_before_transaction(self):
        """M-c3: check 3 must fire before the transaction (no txn attempt on wrong origin).
        M-c3 removed → transaction runs with a wrong-origin Update, CCF → attempts > 0 → caught.
        """
        tables, tfn, client, ms, _ = _make_set(location_id=_TO_LOC)
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 409
        assert len(client.attempts) == 0, (
            "check 3 must refuse before the transaction; "
            "M-c3 removed: transaction attempted → client.attempts non-empty → caught here"
        )


# ===========================================================================
# Check 4 — destination capacity (M-c4)
# ===========================================================================

class TestCheck4:
    def test_overcapacity_is_409(self):
        # parkingSpaces=2, 2 already assigned, move adds 2 → 409
        tables, tfn, client, ms, _ = _make_set(parking=2)
        # Seed 2 vehicles at destination in the vehicles_store
        # (the fake scan counts all vehicles matching fleet+location)
        # We rely on the scan mock returning assigned_at_dest via the store count
        # For this test: use a real vehicles_store with 2 at _TO_LOC
        from unittest.mock import MagicMock
        moves_store: dict = {}
        veh_store = {
            "X1": {"vehicleId": "X1", "vin": "X1X1X1X1X1X1X1X1X",
                   "fleetId": _FLEET_A, "locationId": _TO_LOC},
            "X2": {"vehicleId": "X2", "vin": "X2X2X2X2X2X2X2X2X",
                   "fleetId": _FLEET_A, "locationId": _TO_LOC},
            _VEH1: {"vehicleId": _VEH1, "vin": _VIN1,
                    "fleetId": _FLEET_A, "locationId": _FROM_LOC},
            _VEH2: {"vehicleId": _VEH2, "vin": _VIN2,
                    "fleetId": _FLEET_A, "locationId": _FROM_LOC},
            _VEH3: {"vehicleId": _VEH3, "vin": _VIN3,
                    "fleetId": _FLEET_A, "locationId": _FROM_LOC},
        }
        c = _FakeTransactClient(moves_store, veh_store)
        v_table = _fake_vehicles(veh_store, c)
        g_table = _fake_groundings()
        l_table = _fake_locations(parking=2)
        a_table = _fake_avx_actions()
        m_table = _fake_moves(client=c, store=moves_store)

        TABLES = {
            "avx_actions": "vsa-staging-avx-actions",
            "moves": "cms-staging-vehicle-moves",
            "vehicles": "cms-staging-storage-vehicles",
            "groundings": "cms-staging-storage-groundings",
            "locations": "cms-staging-fleet-locations",
        }
        _map = {
            TABLES["avx_actions"]: a_table,
            TABLES["moves"]: m_table,
            TABLES["vehicles"]: v_table,
            TABLES["groundings"]: g_table,
            TABLES["locations"]: l_table,
        }

        resp = _mod.create_move(
            _BODY, _OPERATOR_A,
            table_fn=lambda n: _map[n],
            tables=TABLES,
            now=_NOW,
        )
        assert resp["statusCode"] == 409, f"overcapacity must be 409; got {resp.get('body')}"
        assert len(c.commits) == 0, "capacity refuse must not commit (M-c4)"

    def test_room_at_destination_proceeds(self):
        tables, tfn, client, ms, _ = _make_set(parking=200)
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 200


# ===========================================================================
# Replay — must fire BEFORE checks 2-4 (M-rpl)
# ===========================================================================

class TestReplay:
    _existing_move = {
        "moveId": _ACTION_ID,
        "fleetId": _FLEET_A,
        "fromLocationId": _FROM_LOC,
        "toLocationId": _TO_LOC,
        "vehiclesApproved": 2,
        "effectiveDate": _EFFECTIVE_DATE,
        "decision": "approved",
    }

    def test_replay_returns_200_with_replayed_true(self):
        tables, tfn, client, ms, _ = _make_set(existing_move=self._existing_move)
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 200
        body = json.loads(resp["body"])
        assert body.get("replayed") is True

    def test_replay_does_not_commit_transaction(self):
        """Replay must short-circuit: no transaction attempt."""
        tables, tfn, client, ms, _ = _make_set(existing_move=self._existing_move)
        _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        # A replay should not commit a new write
        assert len(client.commits) == 0, "replay must not commit a transaction"

    def test_replay_fires_before_grounding_check(self):
        """M-rpl: replay is BEFORE check 2. Grounded + replay → 200 (replayed).
        If replay is moved after check 2, grounding fires first → 409.
        """
        tables, tfn, client, ms, _ = _make_set(
            existing_move=self._existing_move,
            grounded_vids={_VEH1},   # would fail check 2
        )
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 200, (
            "replay must return 200 even when vehicle is grounded — "
            "replay fires BEFORE check 2; M-rpl caught if 409 here"
        )
        body = json.loads(resp["body"])
        assert body.get("replayed") is True

    def test_replay_after_transaction_cancel_returns_200(self):
        """Pre-populated move record → step 5 detects replay → 200 with replayed=True.
        Also covers the step-9 CCF path: when ms is the shared store, the transact
        client sees the record and cancels the Put, then the post-CCF re-read finds it.
        """
        tables, tfn, client, ms, _ = _make_set()
        # Populate the shared store (client._moves == ms == table's get_item store)
        ms[_ACTION_ID] = dict(self._existing_move)
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 200, f"replay must be 200; got {resp.get('body')}"
        body = json.loads(resp["body"])
        assert body.get("replayed") is True


# ===========================================================================
# Race — vehicle moved INSIDE the transaction (between check 3 and the write)
# ===========================================================================

class TestRace:
    def test_race_returns_409_and_no_move_record(self):
        """M-org (origin condition): vehicle passes check 3 (at _FROM_LOC),
        then moves to a new location INSIDE transact_write_items (simulating a
        concurrent writer). The Update condition `locationId = :from` fails →
        TransactionCanceledException → 409; no move record created.

        The race mutation is injected inside _FakeTransactClient.transact_write_items
        BEFORE condition checks, so check 3 sees _FROM_LOC and passes, but the
        transaction sees the race destination and cancels.

        Without the `locationId = :from` condition (M-org), the transaction would
        succeed despite the race → 200 + record created → caught here.
        """
        tables, tfn, client, ms, veh_store = _make_set(
            race_mutations={_VEH1: "ORD-RACE-DESTINATION"},
        )

        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)

        assert resp["statusCode"] == 409, (
            f"Race: transaction cancel must give 409; got {resp['statusCode']} {resp.get('body')}. "
            "M-org (no origin condition): transaction succeeds despite race → 200 → caught here."
        )
        body = json.loads(resp["body"])
        assert "moved" in body.get("error", "").lower(), (
            f"Race 409 message must mention vehicle moved; got {body.get('error')!r}"
        )
        assert len(ms) == 0, (
            f"Race: no move record must be created; got {len(ms)} records. "
            "M-org: conditional transaction skipped → record written → caught here."
        )
        # Vehicle must NOT have been moved (transaction cancelled)
        assert veh_store[_VEH1]["locationId"] == "ORD-RACE-DESTINATION", (
            "The vehicle should still be at the race destination (not moved back by the route)"
        )

    def test_put_ccf_replays_concurrent_commit_as_200(self):
        """M2 (Put-CCF branch): a move record appears INSIDE the transaction
        (concurrent commit of the same actionId between step-5 replay read and
        the transaction). The Put condition `attribute_not_exists(moveId)` fails →
        TransactionCanceledException → route re-reads the record → 200 replayed=True.

        Without the Put-CCF re-read (M2, Put-CCF branch disabled), the Put cancellation
        returns 503 instead of 200 replayed → caught here.
        """
        _existing_record = {
            "moveId": _ACTION_ID,
            "fleetId": _FLEET_A,
            "fromLocationId": _FROM_LOC,
            "toLocationId": _TO_LOC,
            "vehiclesApproved": 2,
            "effectiveDate": _EFFECTIVE_DATE,
            "decision": "approved",
        }
        tables, tfn, client, ms, _ = _make_set(
            # Record not present at step-5 replay read, but injected inside the transaction
            put_ccf_inject={_ACTION_ID: _existing_record},
        )

        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)

        assert resp["statusCode"] == 200, (
            f"Put-CCF: concurrent commit → re-read → 200 replayed; got {resp['statusCode']} {resp.get('body')}. "
            "M2 (Put-CCF branch disabled): 503 instead of 200 → caught here."
        )
        body = json.loads(resp["body"])
        assert body.get("replayed") is True, (
            f"Put-CCF re-read must set replayed=True; got {body.get('replayed')!r}"
        )


# ===========================================================================
# Replay response shape (security cycle 1 s2-W1)
# ===========================================================================

class TestReplayResponseShape:
    """A replay answers with the first commit's response fields plus replayed=True,
    never the stored record: that carries the approving operator's Cognito sub, the
    VINs, the Finding id and the cost figures (security cycle 1 s2-W1)."""

    _stored = {
        "moveId": _ACTION_ID,
        "fleetId": _FLEET_A,
        "fromLocationId": _FROM_LOC,
        "toLocationId": _TO_LOC,
        "vins": ["1HGCM82633A004352", "2HGCM82633A004353"],
        "vehiclesRecommended": 3,
        "vehiclesApproved": 2,
        "effectiveDate": _EFFECTIVE_DATE,
        "forecastWeek": "2026-W42",
        "transferCostUsd": 180.0,
        "predictedOnRentHoursGain": 12.5,
        "predictedTurnawaysAvoided": 2,
        "actionId": _ACTION_ID,
        "findingId": "AVX-FIND-REPLAY-SHAPE",
        "decidedByKind": "operator",
        "approverSub": "operator-sub-from-the-original-approval",
        "createdAt": "2026-10-14T06:00:00+00:00",
        "decision": "overridden",
    }
    _expected = {
        "moveId": _ACTION_ID,
        "effectiveDate": _EFFECTIVE_DATE,
        "vehiclesRecommended": 3,
        "vehiclesApproved": 2,
        "decision": "overridden",
        "replayed": True,
    }

    def test_first_commit_returns_only_the_response_fields(self):
        """The first commit's 200 is the same five fields (security cycle 2 S1, c2-m1)."""
        tables, tfn, client, ms, _ = _make_set()
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 200, resp.get("body")
        body = json.loads(resp["body"])
        assert set(body) == {"moveId", "effectiveDate", "vehiclesRecommended",
                             "vehiclesApproved", "decision"}, sorted(body)
        assert body["moveId"] == _ACTION_ID
        assert body["vehiclesApproved"] == 2
        assert body["decision"] == "approved"

    def test_pre_check_replay_returns_only_the_response_fields(self):
        tables, tfn, client, ms, _ = _make_set(existing_move=dict(self._stored))
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 200, resp.get("body")
        body = json.loads(resp["body"])
        assert body == self._expected, (
            f"replay body must be exactly the response fields + replayed; extra keys "
            f"{sorted(set(body) - set(self._expected))}"
        )

    def test_put_ccf_replay_returns_only_the_response_fields(self):
        tables, tfn, client, ms, _ = _make_set(put_ccf_inject={_ACTION_ID: dict(self._stored)})
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 200, resp.get("body")
        body = json.loads(resp["body"])
        assert body == self._expected, (
            f"Put-CCF replay body must be exactly the response fields + replayed; extra keys "
            f"{sorted(set(body) - set(self._expected))}"
        )


# ===========================================================================
# Decision overridden on subset
# ===========================================================================

class TestDecisionOverridden:
    def test_subset_sets_decision_overridden(self):
        tables, tfn, client, ms, _ = _make_set()
        body = {**_BODY, "vehicle_vins": [_VIN1]}  # only one of two
        resp = _mod.create_move(body, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 200
        body_out = json.loads(resp["body"])
        assert body_out["decision"] == "overridden"
        stored = ms.get(_ACTION_ID, {})
        assert stored.get("vehiclesApproved") == 1

    def test_full_list_sets_decision_approved(self):
        tables, tfn, client, ms, _ = _make_set()
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 200
        body_out = json.loads(resp["body"])
        assert body_out["decision"] == "approved"

    def test_scaling_applied_to_predictions(self):
        """Subset of 1 of 2 VINs → scale 0.5 → predictedOnRentHoursGain = 24.0."""
        tables, tfn, client, ms, _ = _make_set()
        body = {**_BODY, "vehicle_vins": [_VIN1]}
        _mod.create_move(body, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        stored = ms.get(_ACTION_ID, {})
        assert float(stored.get("predictedOnRentHoursGain", 0)) == 24.0
        assert int(stored.get("predictedTurnawaysAvoided", 0)) == 3   # floor(6 * 0.5)


# ===========================================================================
# list_moves
# ===========================================================================

class TestListMoves:
    def _moves_table(self, rows: list[dict]) -> object:
        from unittest.mock import MagicMock
        from boto3.dynamodb.conditions import Key

        t = MagicMock()

        def _query(*, KeyConditionExpression=None, ExclusiveStartKey=None, **kw):
            return {"Items": rows}

        t.query.side_effect = _query
        return t

    def _tfn(self, t):
        return lambda name: t

    def test_returns_rows(self):
        row = {"fleetId": _FLEET_A, "moveId": _ACTION_ID, "createdAt": "2026-10-20T14:00:00Z",
               "decidedByKind": "operator", "effectiveDate": _EFFECTIVE_DATE}
        t = self._moves_table([row])
        resp = _mod.list_moves(_FLEET_A, {}, table_fn=self._tfn(t),
                               moves_table="moves", outcomes_loader=lambda: [])
        assert resp["statusCode"] == 200
        body = json.loads(resp["body"])
        assert len(body["rows"]) == 1

    def test_seed_records_excluded(self):
        seed_row = {"fleetId": _FLEET_A, "moveId": "SEED-001",
                    "decidedByKind": "seed", "createdAt": "2026-10-20T12:00:00Z"}
        real_row = {"fleetId": _FLEET_A, "moveId": _ACTION_ID,
                    "decidedByKind": "operator", "createdAt": "2026-10-20T14:00:00Z",
                    "effectiveDate": _EFFECTIVE_DATE}
        t = self._moves_table([seed_row, real_row])
        resp = _mod.list_moves(_FLEET_A, {}, table_fn=self._tfn(t),
                               moves_table="moves", outcomes_loader=lambda: [])
        body = json.loads(resp["body"])
        assert all(r.get("decidedByKind") != "seed" for r in body["rows"])
        assert len(body["rows"]) == 1

    def test_outcome_joined_when_present(self):
        row = {"fleetId": _FLEET_A, "moveId": _ACTION_ID,
               "decidedByKind": "operator", "createdAt": "2026-10-20T14:00:00Z",
               "effectiveDate": _EFFECTIVE_DATE}
        outcome = {"moveId": _ACTION_ID, "ratioHours": 1.2, "method": "ml",
                   "actualOnRentHoursGain": 50.0}
        t = self._moves_table([row])
        resp = _mod.list_moves(_FLEET_A, {}, table_fn=self._tfn(t),
                               moves_table="moves",
                               outcomes_loader=lambda: [outcome])
        body = json.loads(resp["body"])
        r = body["rows"][0]
        assert r.get("outcome") is not None
        assert r["outcome"].get("ratioHours") == 1.2
        assert "outcomesUnavailable" not in r

    def test_outcome_null_with_review_date_when_missing(self):
        row = {"fleetId": _FLEET_A, "moveId": _ACTION_ID,
               "decidedByKind": "operator", "createdAt": "2026-10-20T14:00:00Z",
               "effectiveDate": "2026-10-21"}
        t = self._moves_table([row])
        resp = _mod.list_moves(_FLEET_A, {}, table_fn=self._tfn(t),
                               moves_table="moves", outcomes_loader=lambda: [])
        body = json.loads(resp["body"])
        r = body["rows"][0]
        assert r.get("outcome") is None
        assert r.get("reviewAvailableOn") == "2026-10-28"  # effectiveDate + 7

    def test_outcomes_unavailable_sets_flag(self):
        row = {"fleetId": _FLEET_A, "moveId": _ACTION_ID,
               "decidedByKind": "operator", "createdAt": "2026-10-20T14:00:00Z"}

        def _raise():
            raise lifecycle_cache.ViewUnavailable("no manifest", None)

        t = self._moves_table([row])
        resp = _mod.list_moves(_FLEET_A, {}, table_fn=self._tfn(t),
                               moves_table="moves", outcomes_loader=_raise)
        body = json.loads(resp["body"])
        assert body.get("outcomesUnavailable") is True
        assert body["rows"][0].get("outcome") is None
        # Must not have reviewAvailableOn when outcomesUnavailable
        assert "reviewAvailableOn" not in body["rows"][0]

    def test_list_moves_has_cors_headers(self):
        """W6: list_moves responses must include CORS headers (Access-Control-Allow-Origin).
        Without CORS headers the browser blocks cross-origin GET /moves requests.
        """
        row = {"fleetId": _FLEET_A, "moveId": _ACTION_ID, "decidedByKind": "operator",
               "createdAt": "2026-10-20T14:00:00Z"}
        t = self._moves_table([row])
        resp = _mod.list_moves(_FLEET_A, {}, table_fn=self._tfn(t),
                               moves_table="moves", outcomes_loader=lambda: [])
        assert "headers" in resp, (
            "W6: list_moves response must include headers with CORS; got no 'headers' key. "
            "Browser blocks cross-origin GET /moves without Access-Control-Allow-Origin."
        )
        headers = resp["headers"]
        assert "Access-Control-Allow-Origin" in headers, (
            f"W6: headers must contain Access-Control-Allow-Origin; got {headers}"
        )

    def test_create_move_200_has_cors_headers(self):
        """W6: create_move 200 response must include CORS headers."""
        tables, tfn, client, _, _ = _make_set()
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 200
        assert "headers" in resp, "W6: create_move 200 must include CORS headers"
        assert "Access-Control-Allow-Origin" in resp["headers"]

    def test_create_move_error_has_cors_headers(self):
        """W6: create_move error responses (400/403/409) must also include CORS headers."""
        tables, tfn, _, _, _ = _make_set()
        resp = _mod.create_move({}, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 400
        assert "headers" in resp, "W6: create_move error must include CORS headers"
        assert "Access-Control-Allow-Origin" in resp["headers"]


class TestCountAtLocation:
    """_count_at_location must page through ALL Scan pages to get the correct total."""

    # Shared helpers so the W4 list_moves tests that were co-located here still work
    def _moves_table(self, rows: list) -> object:
        from unittest.mock import MagicMock

        t = MagicMock()

        def _query(*, KeyConditionExpression=None, ExclusiveStartKey=None, **kw):
            return {"Items": rows}

        t.query.side_effect = _query
        return t

    def _tfn(self, t: object):
        return lambda name: t

    def test_two_page_scan_returns_full_count(self):
        """W7: _count_at_location must read ALL pages of the Scan, not just the first.

        If M7 is applied (stops after page 1), total = 3 instead of 5.
        The destination capacity check would then undercount assigned vehicles
        and allow over-capacity moves.
        """
        from unittest.mock import MagicMock
        from boto3.dynamodb.conditions import Attr

        t = MagicMock()
        # Two pages: first page returns Count=3 with a LastEvaluatedKey,
        # second page returns Count=2 with no key (exhausted).
        last_key = {"vehicleId": {"S": "VEH-last"}}
        t.scan.side_effect = [
            {"Count": 3, "LastEvaluatedKey": last_key},
            {"Count": 2},
        ]

        total = _mod._count_at_location(lambda _: t, "vehicles-table", _FLEET_A, _FROM_LOC)

        assert total == 5, (
            f"_count_at_location must read both Scan pages; got {total}. "
            "M7 (stops after page 1): returns 3 → over-capacity move allowed → caught here."
        )
        assert t.scan.call_count == 2, (
            f"Scan must be called twice (once per page); got {t.scan.call_count}."
        )

    def test_scan_resume_key_passed_to_second_page(self):
        """W4: ExclusiveStartKey from page 1 must be forwarded to the page-2 Scan call.

        The fake serves pages keyed on ExclusiveStartKey and raises after 50 calls.
        Mutant a-W7-scan-restart never sets kw["ExclusiveStartKey"], so the loop
        re-requests page 1 on every iteration; after 50 calls the fake raises and
        pytest.fail reports the loop instead of hanging.
        """
        from unittest.mock import MagicMock

        last_key = {"vehicleId": {"S": "VEH-cursor"}}
        call_count: list = []

        def _scan(**kw):
            call_count.append(1)
            if len(call_count) > 50:
                raise RuntimeError(
                    f"Scan called {len(call_count)} times — ExclusiveStartKey not "
                    "forwarded between pages (a-W7-scan-restart mutant)."
                )
            if kw.get("ExclusiveStartKey") is None:
                return {"Count": 3, "LastEvaluatedKey": last_key}
            if kw.get("ExclusiveStartKey") == last_key:
                return {"Count": 2}
            raise RuntimeError(
                f"Unexpected ExclusiveStartKey: {kw.get('ExclusiveStartKey')!r}"
            )

        t = MagicMock()
        t.scan.side_effect = _scan

        try:
            total = _mod._count_at_location(lambda _: t, "vehicles-table", _FLEET_A, _FROM_LOC)
        except RuntimeError as exc:
            pytest.fail(
                f"_count_at_location looped without forwarding ExclusiveStartKey: {exc}"
            )

        assert total == 5, (
            f"_count_at_location must sum both pages (3+2=5); got {total}. "
            "a-W7-scan-restart mutant never forwards the resume key."
        )
        assert t.scan.call_count == 2, (
            f"Scan must be called exactly twice; got {t.scan.call_count}."
        )

    def test_vin_filter_applied(self):
        row1 = {"fleetId": _FLEET_A, "moveId": "M1", "decidedByKind": "operator",
                "createdAt": "2026-10-20T14:00:00Z", "vins": [_VIN1]}
        row2 = {"fleetId": _FLEET_A, "moveId": "M2", "decidedByKind": "operator",
                "createdAt": "2026-10-20T13:00:00Z", "vins": [_VIN2]}
        t = self._moves_table([row1, row2])
        resp = _mod.list_moves(_FLEET_A, {"vin": _VIN1}, table_fn=self._tfn(t),
                               moves_table="moves", outcomes_loader=lambda: [])
        body = json.loads(resp["body"])
        assert len(body["rows"]) == 1
        assert _VIN1 in body["rows"][0]["vins"]

    def test_sorted_newest_first(self):
        rows = [
            {"fleetId": _FLEET_A, "moveId": "M1", "decidedByKind": "operator",
             "createdAt": "2026-10-19T10:00:00Z"},
            {"fleetId": _FLEET_A, "moveId": "M2", "decidedByKind": "operator",
             "createdAt": "2026-10-20T14:00:00Z"},
        ]
        t = self._moves_table(rows)
        resp = _mod.list_moves(_FLEET_A, {}, table_fn=self._tfn(t),
                               moves_table="moves", outcomes_loader=lambda: [])
        body = json.loads(resp["body"])
        assert body["rows"][0]["moveId"] == "M2"  # newer first
        assert body["rows"][1]["moveId"] == "M1"

    def test_location_id_filter_applied(self):
        """locationId param filters rows by fromLocationId or toLocationId.
        D6: 'moves from or to one location'.
        M8 (truncation removed) must not hide this; all rows are fetched then filtered.
        """
        row_ord = {"fleetId": _FLEET_A, "moveId": "M1", "decidedByKind": "operator",
                   "createdAt": "2026-10-20T14:00:00Z",
                   "fromLocationId": "ORD-AIRPORT", "toLocationId": "ORD-DOWNTOWN"}
        row_lax = {"fleetId": _FLEET_A, "moveId": "M2", "decidedByKind": "operator",
                   "createdAt": "2026-10-20T13:00:00Z",
                   "fromLocationId": "LAX-AIRPORT", "toLocationId": "LAX-DOWNTOWN"}
        t = self._moves_table([row_ord, row_lax])
        resp = _mod.list_moves(_FLEET_A, {"locationId": "ORD-AIRPORT"},
                               table_fn=self._tfn(t),
                               moves_table="moves", outcomes_loader=lambda: [])
        body = json.loads(resp["body"])
        assert len(body["rows"]) == 1
        assert body["rows"][0]["moveId"] == "M1"

    def test_bad_limit_zero_returns_400(self):
        """limit=0 is invalid; the contract says 400 on a bad limit."""
        t = self._moves_table([])
        resp = _mod.list_moves(_FLEET_A, {"limit": "0"},
                               table_fn=self._tfn(t),
                               moves_table="moves", outcomes_loader=lambda: [])
        assert resp["statusCode"] == 400, (
            f"limit=0 must be 400; got {resp['statusCode']}"
        )

    def test_bad_limit_negative_returns_400(self):
        t = self._moves_table([])
        resp = _mod.list_moves(_FLEET_A, {"limit": "-5"},
                               table_fn=self._tfn(t),
                               moves_table="moves", outcomes_loader=lambda: [])
        assert resp["statusCode"] == 400

    def test_bad_next_token_returns_400(self):
        """An invalid nextToken (not a valid base64-encoded offset) → 400."""
        t = self._moves_table([])
        resp = _mod.list_moves(_FLEET_A, {"nextToken": "not-valid-base64!!!"},
                               table_fn=self._tfn(t),
                               moves_table="moves", outcomes_loader=lambda: [])
        assert resp["statusCode"] == 400, (
            f"Invalid nextToken must be 400; got {resp['statusCode']}"
        )

    def test_pagination_offset_serves_all_rows(self):
        """All rows must be reachable via offset-based nextToken pagination.

        With 5 operator rows and limit=2, following all nextTokens must yield
        all 5 rows with no duplicates and no gaps.  The DDB-key-based approach
        (current code) drops rows [limit:fetched] each page → rows are skipped.
        M8 (truncation removed): returns all 5 rows on the first call → len(page1) > 2.
        """
        import base64, json as _json
        all_rows = [
            {"fleetId": _FLEET_A, "moveId": f"M{i}", "decidedByKind": "operator",
             "createdAt": f"2026-10-20T{20-i:02d}:00:00Z"}
            for i in range(5)
        ]
        t = self._moves_table(all_rows)

        collected: list[str] = []
        token = None
        for _ in range(10):
            qs = {"limit": "2"}
            if token:
                qs["nextToken"] = token
            resp = _mod.list_moves(_FLEET_A, qs, table_fn=self._tfn(t),
                                   moves_table="moves", outcomes_loader=lambda: [])
            body = _json.loads(resp["body"])
            page = body["rows"]
            assert len(page) <= 2, f"Page must not exceed limit=2; got {len(page)}"
            for r in page:
                collected.append(r["moveId"])
            token = body.get("nextToken")
            if not token:
                break

        assert len(collected) == 5, (
            f"All 5 rows must be reachable via nextToken pagination; got {collected}. "
            "DDB-key nextToken drops rows [limit:fetched] each page → skips rows → caught here."
        )
        # No duplicates
        assert len(set(collected)) == 5, f"Rows must not repeat; got {collected}"

    # ------------------------------------------------------------------
    # W2: three-page fake pins the full-partition read and toLocationId
    # ------------------------------------------------------------------

    def _moves_table_paged(self, page1_rows, page2_rows, page3_rows):
        """Three-page query fake; pages keyed on ExclusiveStartKey.

        Page 1 is returned when ExclusiveStartKey is absent.
        Page 2 when ExclusiveStartKey == _KEY1.
        Page 3 when ExclusiveStartKey == _KEY2 (no LastEvaluatedKey returned).
        """
        from unittest.mock import MagicMock

        t = MagicMock()
        _KEY1 = {"fleetId": "demo-rental-carshare", "moveId": "cursor-page1"}
        _KEY2 = {"fleetId": "demo-rental-carshare", "moveId": "cursor-page2"}

        def _query(*, KeyConditionExpression=None, ExclusiveStartKey=None, **kw):
            if ExclusiveStartKey is None:
                return {"Items": page1_rows, "LastEvaluatedKey": _KEY1}
            if ExclusiveStartKey == _KEY1:
                return {"Items": page2_rows, "LastEvaluatedKey": _KEY2}
            return {"Items": page3_rows}

        t.query.side_effect = _query
        return t

    def test_three_page_read_newest_first(self):
        """list_moves must read all DDB pages (pins a-W4-onepage mutant).

        The newest move is placed on page 3 (last page). If only one page is
        read the newest row is absent and the first row in the response is NOT M3.
        """
        p1 = [{"fleetId": _FLEET_A, "moveId": "M1", "decidedByKind": "operator",
               "createdAt": "2026-10-19T08:00:00Z"}]
        p2 = [{"fleetId": _FLEET_A, "moveId": "M2", "decidedByKind": "operator",
               "createdAt": "2026-10-19T09:00:00Z"}]
        p3 = [{"fleetId": _FLEET_A, "moveId": "M3", "decidedByKind": "operator",
               "createdAt": "2026-10-20T14:00:00Z"}]   # newest, on last page
        t = self._moves_table_paged(p1, p2, p3)
        resp = _mod.list_moves(_FLEET_A, {}, table_fn=self._tfn(t),
                               moves_table="moves", outcomes_loader=lambda: [])
        assert resp["statusCode"] == 200
        body = json.loads(resp["body"])
        assert len(body["rows"]) == 3, (
            f"all three DDB pages must be read; got {len(body['rows'])} rows. "
            "a-W4-onepage mutant (range(1)) reads only page 1 → M2 and M3 missing."
        )
        assert body["rows"][0]["moveId"] == "M3", (
            f"newest move (M3, on page 3) must sort first; got {body['rows'][0]['moveId']}. "
            "a-W4-onepage mutant misses page 3 → M3 absent → wrong first row."
        )

    def test_location_id_filter_to_only(self):
        """locationId must match moves where toLocationId == locationId (pins a-W4-loc-to mutant).

        row_to has toLocationId matching the filter; row_neither has neither field matching.
        If the filter only checks fromLocationId (a-W4-loc-to mutant), row_to is dropped.
        """
        row_to = {"fleetId": _FLEET_A, "moveId": "M1", "decidedByKind": "operator",
                  "createdAt": "2026-10-20T14:00:00Z",
                  "fromLocationId": "SFO-NORTH", "toLocationId": "ORD-AIRPORT"}
        row_neither = {"fleetId": _FLEET_A, "moveId": "M2", "decidedByKind": "operator",
                       "createdAt": "2026-10-20T13:00:00Z",
                       "fromLocationId": "LAX-SOUTH", "toLocationId": "LAX-NORTH"}
        t = self._moves_table([row_to, row_neither])
        resp = _mod.list_moves(_FLEET_A, {"locationId": "ORD-AIRPORT"},
                               table_fn=self._tfn(t),
                               moves_table="moves", outcomes_loader=lambda: [])
        assert resp["statusCode"] == 200
        body = json.loads(resp["body"])
        assert len(body["rows"]) == 1, (
            f"only M1 matches toLocationId=ORD-AIRPORT; got {len(body['rows'])} rows. "
            "a-W4-loc-to mutant (drops toLocationId branch) returns 0 rows."
        )
        assert body["rows"][0]["moveId"] == "M1", (
            "M1 must appear: it matches on toLocationId only. "
            "a-W4-loc-to mutant drops it."
        )


# ===========================================================================
# IdempotentParameterMismatchException → 409 (Decision 1b)
# ===========================================================================

class TestIdempotentParamMismatch:
    """Decision 1b: IdempotentParameterMismatchException from transact_write_items
    → 409 with a fixed message, not 500.  No stack trace or token in body."""

    def _raise_mismatch(self, *args, **kw):
        raise ClientError(
            {
                "Error": {
                    "Code": "IdempotentParameterMismatchException",
                    "Message": "Request made with the same client token but different parameters.",
                }
            },
            "TransactWriteItems",
        )

    def test_idempotent_mismatch_returns_409(self):
        tables, tfn, client, ms, _ = _make_set()
        client.transact_write_items = self._raise_mismatch
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 409, (
            f"IdempotentParameterMismatchException must map to 409; "
            f"got {resp['statusCode']}: {resp.get('body')}"
        )

    def test_idempotent_mismatch_body_has_no_token_or_traceback(self):
        tables, tfn, client, ms, _ = _make_set()
        client.transact_write_items = self._raise_mismatch
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        raw = resp.get("body", "")
        token = _ACTION_ID[len("AVX-ACT-"):]  # uuid part used as ClientRequestToken
        assert token not in raw, f"ClientRequestToken must not appear in 409 body: {raw}"
        assert "traceback" not in raw.lower(), f"No traceback in 409 body: {raw}"
        # W1: 409 message is a fixed string (not str(exc) which leaks boto internals)
        _MSG_409 = "Move idempotency conflict: same token, different parameters."
        assert json.loads(raw).get("error") == _MSG_409, (
            f"409 body must carry the fixed message {_MSG_409!r}; got {raw}"
        )

    def test_other_client_error_still_raises(self):
        """Non-TCE, non-IdempotentMismatch ClientErrors still propagate unchanged."""
        import pytest as _pytest

        tables, tfn, client, ms, _ = _make_set()

        def _raise_throttle(*args, **kw):
            raise ClientError(
                {"Error": {"Code": "ProvisionedThroughputExceededException",
                           "Message": "throttled"}},
                "TransactWriteItems",
            )

        client.transact_write_items = _raise_throttle
        with _pytest.raises(ClientError):
            _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)


# ===========================================================================
# Post-write fleet guard (Decision 1c)
# ===========================================================================

class TestPostWriteFleetGuard:
    """Decision 1c: after the committed transaction re-read each moved vehicle.

    If fleetId differs, log one error (move id + vehicle id, no other fields) and
    emit one EMF record with MoveFleetMismatch = <count>.  A read error is counted
    the same way (never raised).  The 200 body is unchanged in all three cases.
    """

    def _make_set_with_guard_returns(self, *, wrong_fleet_vids=None, raise_vids=None):
        """Wraps _make_set so that the vehicles table returns unexpected data for
        post-commit guard reads (second get_item per vehicleId).

        resolve_vehicle calls get_item once per VIN (count → 1).
        The guard calls get_item once per VIN (count → 2, is_guard=True).
        """
        wrong = frozenset(wrong_fleet_vids or [])
        raises = frozenset(raise_vids or [])

        tables, tfn, client, ms, veh_store = _make_set()
        v_table = tfn(tables["vehicles"])
        orig_get = v_table.get_item.side_effect
        get_counts: dict = {}

        def _patched_get(*, Key=None, **kw):
            vid = (Key or {}).get("vehicleId", "")
            get_counts[vid] = get_counts.get(vid, 0) + 1
            is_guard = get_counts[vid] >= 2
            if is_guard:
                if vid in raises:
                    raise Exception(f"simulated guard read error for {vid}")
                if vid in wrong:
                    return {
                        "Item": {
                            "vehicleId": vid, "vin": "UNKNOWN",
                            "fleetId": "WRONG_FLEET_POST_COMMIT",
                            "locationId": "somewhere",
                        }
                    }
            return orig_get(Key=Key, **kw)

        v_table.get_item.side_effect = _patched_get
        return tables, tfn, client, ms, veh_store

    def _emf_from_stdout(self, out: str) -> list:
        records = []
        for line in out.strip().splitlines():
            if not line.strip():
                continue
            try:
                r = json.loads(line)
                if isinstance(r, dict) and "_aws" in r:
                    records.append(r)
            except Exception:
                pass
        return records

    def test_matching_fleet_200_no_metric(self, capsys):
        """Matching fleetId after commit: 200 unchanged (exact _move_response fields), no EMF."""
        tables, tfn, client, ms, _ = _make_set()
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        out = capsys.readouterr().out
        assert resp["statusCode"] == 200
        # C2/W1: body equals exactly the _move_response fields AND values — not the stored record
        body = json.loads(resp["body"])
        _expected_body = {
            "moveId": _ACTION_ID,
            "effectiveDate": _EFFECTIVE_DATE,
            "vehiclesRecommended": 2,  # 2 rebalance.vehicle evidence entries in _AVX_ACTION
            "vehiclesApproved": 2,
            "decision": "approved",
        }
        assert body == _expected_body, (
            f"guard match must return exactly _move_response fields and values; "
            f"got {body}"
        )
        assert "MoveFleetMismatch" not in out

    def test_mismatch_logs_error_and_emits_metric(self, capsys, caplog):
        """fleetId mismatch on guard read: 200 body unchanged, error logged, EMF = 1."""
        import logging as _logging

        tables, tfn, client, ms, _ = self._make_set_with_guard_returns(
            wrong_fleet_vids={_VEH1},  # one of the two VINs gets wrong fleetId
        )
        with caplog.at_level(_logging.ERROR, logger="services.fleet_intelligence.moves"):
            resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)

        assert resp["statusCode"] == 200, f"guard must NOT change 200; got {resp}"
        # C2/W1: body equals exactly the _move_response fields AND values (not the stored record)
        body = json.loads(resp["body"])
        _expected_body = {
            "moveId": _ACTION_ID,
            "effectiveDate": _EFFECTIVE_DATE,
            "vehiclesRecommended": 2,  # 2 rebalance.vehicle evidence entries in _AVX_ACTION
            "vehiclesApproved": 2,
            "decision": "approved",
        }
        assert body == _expected_body, (
            f"mismatch guard must return exactly _move_response fields and values; "
            f"got {body}"
        )

        # EMF: exactly one record
        out = capsys.readouterr().out
        emf = self._emf_from_stdout(out)
        assert len(emf) == 1, f"expected 1 EMF record; got {len(emf)}: {out!r}"
        assert emf[0].get("MoveFleetMismatch") == 1, emf[0]
        ns = emf[0].get("_aws", {}).get("CloudWatchMetrics", [{}])[0].get("Namespace", "")
        assert ns == "CMS/FleetIntelligence", f"wrong namespace: {ns}"

        # W1: exactly one ERROR record per affected vehicle; message is the fixed form only
        errors = [r for r in caplog.records if r.levelno >= _logging.ERROR]
        assert len(errors) == 1, (
            f"exactly one ERROR per mismatch vehicle (one wrong vid); "
            f"got {[r.getMessage() for r in errors]}"
        )
        _expected_msg = f"MoveFleetMismatch move={_ACTION_ID} vehicle={_VEH1}"
        assert errors[0].getMessage() == _expected_msg, (
            f"error log must be exactly {_expected_msg!r}; got {errors[0].getMessage()!r}"
        )

    def test_read_error_counted_not_raised(self, capsys, caplog):
        """Guard read error: 200 unchanged (exact _move_response fields), error counted in EMF."""
        import logging as _logging

        tables, tfn, client, ms, _ = self._make_set_with_guard_returns(
            raise_vids={_VEH1}
        )
        with caplog.at_level(_logging.ERROR, logger="services.fleet_intelligence.moves"):
            resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)

        assert resp["statusCode"] == 200, (
            f"guard read error must NOT be raised; got {resp}"
        )
        # C2/W1: body equals exactly the _move_response fields AND values (not the stored record)
        body = json.loads(resp["body"])
        _expected_body = {
            "moveId": _ACTION_ID,
            "effectiveDate": _EFFECTIVE_DATE,
            "vehiclesRecommended": 2,  # 2 rebalance.vehicle evidence entries in _AVX_ACTION
            "vehiclesApproved": 2,
            "decision": "approved",
        }
        assert body == _expected_body, (
            f"read-error guard must return exactly _move_response fields and values; "
            f"got {body}"
        )
        out = capsys.readouterr().out
        emf = self._emf_from_stdout(out)
        assert len(emf) == 1, f"expected 1 EMF record for counted error; got {len(emf)}"
        assert emf[0].get("MoveFleetMismatch") == 1, emf[0]
        errors = [r for r in caplog.records if r.levelno >= _logging.ERROR]
        # W2: exactly one ERROR per read-error vehicle; message is the fixed form only (no exception text)
        assert len(errors) == 1, (
            f"exactly one ERROR per read-error vehicle (one raise vid); "
            f"got {[r.getMessage() for r in errors]}"
        )
        _expected_msg = f"MoveFleetMismatch move={_ACTION_ID} vehicle={_VEH1}"
        assert errors[0].getMessage() == _expected_msg, (
            f"read-error log must be exactly {_expected_msg!r}; got {errors[0].getMessage()!r}"
        )
        # Review c3 W: no traceback attached either (exc_info=True or _LOG.exception would put
        # boto's exception text, which carries table ARNs, into the formatted line).
        assert errors[0].exc_info is None, (
            "read-error log must not attach the exception (exc_info / _LOG.exception)"
        )
        assert "simulated guard read error" not in caplog.text, (
            "the exception text must not reach the formatted log output"
        )

    def test_two_mismatches_count_two_and_log_each(self, capsys, caplog):
        """Review c3 S2: the metric is the total count, and each affected vehicle gets
        its own fixed-form error line."""
        import logging as _logging

        tables, tfn, client, ms, _ = self._make_set_with_guard_returns(
            wrong_fleet_vids={_VEH1, _VEH2}
        )
        with caplog.at_level(_logging.ERROR, logger="services.fleet_intelligence.moves"):
            resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)

        assert resp["statusCode"] == 200, resp
        emf = self._emf_from_stdout(capsys.readouterr().out)
        assert len(emf) == 1, f"expected one EMF record for the move; got {len(emf)}"
        assert emf[0].get("MoveFleetMismatch") == 2, emf[0]
        messages = sorted(r.getMessage() for r in caplog.records if r.levelno >= _logging.ERROR)
        assert messages == sorted(
            f"MoveFleetMismatch move={_ACTION_ID} vehicle={v}" for v in (_VEH1, _VEH2)
        ), messages

    def test_guard_uses_consistent_read(self):
        """Guard's vehicle re-read must use ConsistentRead=True (S.S1 suggestion pinned).

        Without ConsistentRead a fleet reassignment that committed just before the
        transaction could be missed, defeating the guard's purpose (S.S1).
        """
        tables, tfn, client, ms, _ = _make_set()
        v_table = tfn(tables["vehicles"])
        orig_get = v_table.get_item.side_effect
        get_counts: dict = {}
        guard_kws: list = []

        def _tracking_get(*, Key=None, **kw):
            vid = (Key or {}).get("vehicleId", "")
            get_counts[vid] = get_counts.get(vid, 0) + 1
            if get_counts[vid] >= 2:      # second call per vehicle = post-commit guard
                guard_kws.append(dict(kw))
            return orig_get(Key=Key, **kw)

        v_table.get_item.side_effect = _tracking_get
        resp = _mod.create_move(_BODY, _OPERATOR_A, table_fn=tfn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 200
        assert guard_kws, "guard must call get_item for each moved vehicle"
        for kw in guard_kws:
            assert kw.get("ConsistentRead") is True, (
                f"guard read must pass ConsistentRead=True; got kwargs {kw!r}"
            )
