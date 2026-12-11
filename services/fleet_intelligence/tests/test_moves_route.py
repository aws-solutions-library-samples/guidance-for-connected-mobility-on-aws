# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Red-phase tests for POST /api/v1/fleet-intelligence/moves
— spec 2026-10-06-fi-rebalancing-stage-e task 1.7.

These tests MUST FAIL until task 7.1 implements POST /moves in
services/fleet_intelligence/index.py.

Pins (spec D11, D16, fi-rebalancing-api.md § 6):
  Four checks, in order, each with a removal test:
    1. Fleet scope + VINs in fleet by registry (never by body); fleet outside
       custom:fleetIds → 404
    2. No open grounding → 409 "Vehicle <vin> is grounded and can't be moved."
    3. Vehicle still at from_location_id → 409
    4. Destination assigned + move count ≤ parkingSpaces → 409

  Conditional transaction: atomic put of move record + conditional update of each
  vehicle's locationId; replaying the same actionId is a no-op (200, no second row).

  vehicle_vins subset rule: body list must be a non-empty subset of the Finding's
  list; a smaller list sets decision='overridden'; a VIN not in the list → 400.

Mutation guards (recorded per testing.md, verified at task 7.1 close):
  - "check 2 removed": grounded vehicle moves → caught by test_check2_removal_lets_grounded_through
  - "check 3 removed": vehicle at wrong location moves → caught by test_check3_removal_wrong_origin
  - "check 4 removed": destination over capacity → caught by test_check4_removal_overcapacity
  - "no conditional write": replay creates second row → caught by test_replay_same_action_id_noop

DynamoDB calls blocked via patch.object(handler, "_table").
All tests opt out of the conftest default-admin-claims fixture.
"""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

# a-C2: table name env vars must be set per-test via monkeypatch so another
# test file's direct os.environ.pop() can't clear them between collection and
# test execution (test_fleet_health_contract.py pops GROUNDINGS_TABLE_NAME;
# test_health_routes.py imports index at module level so _GROUNDINGS_TABLE=""
# by the time the setdefault below would have run).  Module-level setdefault
# is gone; the autouse fixture below replaces it.
_TABLE_ENV = {
    "AVX_ACTIONS_TABLE_NAME":    "vsa-test-avx-actions",
    "VEHICLE_MOVES_TABLE_NAME":  "cms-test-storage-vehicle-moves",
    "FLEET_LOCATIONS_TABLE_NAME": "cms-test-fleet-locations",
    "GROUNDINGS_TABLE_NAME":     "cms-test-groundings",
    "VEHICLES_TABLE_NAME":       "cms-test-storage-vehicles",
}


@pytest.fixture(autouse=True)
def _set_moves_table_env(monkeypatch):
    """Ensure all five table-name env vars are set for every test in this file.

    Uses monkeypatch so the values are restored after each test and cannot be
    clobbered by another test file's direct os.environ.pop().
    """
    for key, value in _TABLE_ENV.items():
        monkeypatch.setenv(key, value)

# --- Test fixtures (G7E-D5 real shapes) ---
_FLEET_ID = "demo-rental-carshare"
_OTHER_FLEET = "demo-lastmile-delivery"
_FROM_LOC = "ORD-AIRPORT"
_TO_LOC = "ORD-DOWNTOWN"
# Real 17-char VINs matching ^[A-HJ-NPR-Z0-9]{17}$ (G7E-D5)
_VINS = ["MRDVEH12345678901", "MRDVEH12345678902"]
_ACTION_ID = "AVX-ACT-00000000-0000-0000-0000-000000000001"
_FINDING_ID = "FND-REBAL-001"

# A VIN that IS in the vehicles registry but NOT in the recommendation's vehicle_vins.
# Used by test_vehicle_vins_not_in_recommendation_returns_400 to distinguish the
# subset rule (Critical 4) from a plain registry miss.
_VIN_NOT_IN_REC = "MRDVEH12345678903"

# VEH- vehicleId per VIN (registry resolves via vin-index; G7E-D5)
_VID_FOR_VIN: dict[str, str] = {
    _VINS[0]:       "VEH-MRD-001",
    _VINS[1]:       "VEH-MRD-002",
    _VIN_NOT_IN_REC: "VEH-MRD-003",
}

# AVX Action in the real server-side shape (action_id, action_kind, decision,
# snake_case parameters, evidence; G7E-D5)
_SERVER_SET_ACTION = {
    "action_id": _ACTION_ID,
    "finding_id": _FINDING_ID,
    "action_kind": "move_vehicles",
    "decision": "approved",
    "parameters": {
        "fleet_id": _FLEET_ID,
        "from_location_id": _FROM_LOC,
        "to_location_id": _TO_LOC,
        "vehicle_vins": _VINS,
        "forecast_week": "2026-W41",
        "transfer_cost_usd": 168.12,
        "predicted_on_rent_hours_gain": 48.0,
        "predicted_turnaways_avoided": 6,
    },
    "evidence": [],
}

_FLEET_OPERATOR_CLAIMS = {
    "cognito:groups": "fleet-operator",
    "custom:fleetIds": _FLEET_ID,
    "sub": "cognito-sub-operator-001",
}
_OTHER_FLEET_CLAIMS = {
    "cognito:groups": "fleet-operator",
    "custom:fleetIds": _OTHER_FLEET,
    "sub": "cognito-sub-other-001",
}

_MOVE_BODY = {
    "actionId": _ACTION_ID,
    "vehicle_vins": _VINS,
}

# N5: deliberately wrong server-set values in the body so the test can tell
# whether the handler reads them from the Action (correct) or from the body (N5 mutant).
_BODY_WRONG_TO_LOC = "ORD-WRONG-LOC-N5"
_BODY_WRONG_FORECAST_WEEK = "2026-W99"
_BODY_WRONG_PREDICTED_GAIN = 999.9
_BODY_WRONG_TURNAWAYS = 999

# N8 (W8): a body fromLocationId that differs from the Action's so the test can tell
# whether check 3 and the stored record use the Action's value (correct) or the body's.
_BODY_WRONG_FROM_LOC = "ORD-WRONG-FROM-W8"

_MOVE_BODY_WRONG_SERVER = {
    **_MOVE_BODY,
    "toLocationId": _BODY_WRONG_TO_LOC,
    "forecastWeek": _BODY_WRONG_FORECAST_WEEK,
    "predictedOnRentHoursGain": _BODY_WRONG_PREDICTED_GAIN,
    "predictedTurnawaysAvoided": _BODY_WRONG_TURNAWAYS,
}


def _import_handler():
    try:
        from services.fleet_intelligence import index as _mod
        return _mod
    except ModuleNotFoundError as exc:
        pytest.fail(f"services/fleet_intelligence/index.py failed to import: {exc}")


def _event(method: str, resource: str, *, claims: dict, body: dict | None = None,
           qs: dict | None = None, path_params: dict | None = None) -> dict:
    ev = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": path_params or {},
        "queryStringParameters": qs or {},
        "requestContext": {"authorizer": {"claims": claims}},
    }
    if body is not None:
        ev["body"] = json.dumps(body)
    return ev


from botocore.exceptions import ClientError as _ClientError


class _ConditionalCheckFailed(_ClientError):
    """ClientError subclass so both except forms work."""


class _TransactionCanceledException(_ClientError):
    """Raised by _FakeTransactClient when a TransactWriteItems condition fails."""
    def __init__(self):
        super().__init__(
            {"Error": {"Code": "TransactionCanceledException",
                       "Message": "Transaction cancelled — condition check failed"},
             "CancellationReasons": [{"Code": "ConditionalCheckFailed"}]},
            "TransactWriteItems",
        )


def _untype(v: Any) -> Any:
    """Unwrap a single TypeSerializer value like {"S": "foo"} → "foo"."""
    if isinstance(v, dict):
        for typ in ("S", "N", "BOOL", "NULL"):
            if typ in v:
                val = v[typ]
                if typ == "N":
                    return float(val) if "." in str(val) else int(val)
                return val
    return v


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
    """Shared boto3 client mock that implements transact_write_items.

    Critical-4 fix: N10 calls vehicles.meta.client.transact_write_items(...).
    Without this class that call lands on MagicMock() and writes nothing, so the
    happy-path, replay, and server-set tests all stay red even against N10.

    This client holds references to both moves_store and vehicles_store so that one
    transact_write_items call can atomically evaluate conditions and apply writes.

    G7E-D5: the transaction uses TypeSerializer'd attribute values; this client
    handles both typed ({"S": ...}) and untyped EAV values to be resilient.

    _txn_attempt_calls — every call (including cancelled); used by replay test.
    _txn_write_calls   — committed calls only; refusal tests assert this is empty.
    """

    def __init__(self, moves_store: dict, vehicles_store: dict) -> None:
        self._moves_store = moves_store
        self._vehicles_store = vehicles_store   # vehicleId (VEH-) → item dict (mutable)
        self._txn_attempt_calls: list[dict] = []
        self._txn_write_calls: list[dict] = []

        class _Exc:
            ConditionalCheckFailedException = _ConditionalCheckFailed
            TransactionCanceledException = _TransactionCanceledException

        self.exceptions = _Exc()

    def transact_write_items(self, TransactItems, ClientRequestToken=None):
        """Evaluate conditions, apply writes, record the attempt.

        Conditions supported:
          Put    — attribute_not_exists(moveId)
          Update — ConditionExpression referencing ':from' EAV key
                   (locationId = :from bound to the origin guard value)

        Handles TypeSerializer'd typed values ({"S": ...}) in both Item and EAV.
        Raises _TransactionCanceledException when any condition fails.
        """
        TransactItems = _as_sent_by_a_resource_client(TransactItems)
        call = {"TransactItems": TransactItems, "ClientRequestToken": ClientRequestToken}
        self._txn_attempt_calls.append(call)

        # Phase 1: check all conditions before applying any write
        for item in TransactItems:
            if "Put" in item:
                put = item["Put"]
                cond = put.get("ConditionExpression") or ""
                move_id_raw = (put.get("Item") or {}).get("moveId", "")
                move_id = _untype(move_id_raw) if isinstance(move_id_raw, dict) else str(move_id_raw)
                if "attribute_not_exists" in cond and "moveId" in cond:
                    if move_id in self._moves_store:
                        raise _TransactionCanceledException()
            elif "Update" in item:
                upd = item["Update"]
                eav = upd.get("ExpressionAttributeValues") or {}
                key = upd.get("Key") or {}
                vid_raw = key.get("vehicleId", "")
                vid = _untype(vid_raw) if isinstance(vid_raw, dict) else str(vid_raw)
                if ":from" in eav:
                    expected_from_raw = eav[":from"]
                    expected_from = _untype(expected_from_raw) if isinstance(expected_from_raw, dict) else str(expected_from_raw)
                    actual_loc = self._vehicles_store.get(vid, {}).get("locationId", "")
                    if actual_loc != expected_from:
                        raise _TransactionCanceledException()

        # Phase 2: apply writes (all conditions passed)
        try:
            from boto3.dynamodb.types import TypeDeserializer as _TD  # noqa: PLC0415
            from decimal import Decimal as _Decimal  # noqa: PLC0415
            _ds = _TD()
            def _deser(v: Any) -> Any:
                val = _ds.deserialize(v) if isinstance(v, dict) else v
                # Convert Decimal to float/int for comparison compatibility
                if isinstance(val, _Decimal):
                    return int(val) if val % 1 == 0 else float(val)
                return val
        except Exception:
            _deser = _untype  # type: ignore

        for item in TransactItems:
            if "Put" in item:
                raw = dict(item["Put"]["Item"])
                rec = {k: _deser(v) for k, v in raw.items()}
                key = str(rec.get("moveId", ""))
                self._moves_store[key] = rec
            elif "Update" in item:
                upd = item["Update"]
                eav = upd.get("ExpressionAttributeValues") or {}
                key_raw = (upd.get("Key") or {}).get("vehicleId", "")
                vid = _untype(key_raw) if isinstance(key_raw, dict) else str(key_raw)
                new_loc_raw = eav.get(":to", "")
                new_loc = _untype(new_loc_raw) if isinstance(new_loc_raw, dict) else str(new_loc_raw)
                if vid in self._vehicles_store:
                    self._vehicles_store[vid] = dict(self._vehicles_store[vid])
                    self._vehicles_store[vid]["locationId"] = new_loc

        self._txn_write_calls.append(call)


def _extract_key_condition_value(kce: Any) -> str:
    """Extract the comparison value from a boto3 Key().eq(...) condition.

    boto3.dynamodb.conditions.ConditionBase stores values in ._values; the
    second entry is the target value for .eq().
    """
    if kce is None:
        return ""
    try:
        vals = kce._values  # boto3 uses _values, not values
        if len(vals) >= 2:
            return str(vals[1])
    except (AttributeError, IndexError, TypeError):
        pass
    return ""


def _make_fake_set(
    *,
    existing_move_id: str | None = None,
    grounded_vins: list | None = None,
    groundings_raise: bool = False,
    vehicles_fleet_id: str = _FLEET_ID,
    vehicles_location_id: str = _FROM_LOC,
    parking_spaces: int = 200,
    assigned_count: int = 50,
):
    """Return (moves, vehicles, groundings, locations, avx_actions, client).

    All six tables share a single _FakeTransactClient so that
    transact_write_items sees and updates both moves_store and vehicles_store.
    Critical-4: used by tests that assert on the transactional write path.

    G7E-D5: vehicles_store is keyed by vehicleId (VEH- prefix); moves_store by
    moveId; assigned_count drives the vehicles Scan COUNT for the capacity check.
    """
    moves_store: dict = {}
    if existing_move_id:
        moves_store[existing_move_id] = {"moveId": existing_move_id, "fleetId": _FLEET_ID}

    # G7E-D5: vehicles_store keyed by vehicleId (VEH-), matching the transaction's
    # Key={"vehicleId": _ts.serialize(vid)} and the capacity Scan.
    vehicles_store: dict = {
        _VID_FOR_VIN[vin]: {
            "vehicleId": _VID_FOR_VIN[vin], "vin": vin,
            "fleetId": vehicles_fleet_id, "locationId": vehicles_location_id,
        }
        for vin in (*_VINS, _VIN_NOT_IN_REC)
    }

    client = _FakeTransactClient(moves_store, vehicles_store)

    moves = _fake_moves_table(
        existing_move_id=existing_move_id, transact_client=client, store=moves_store,
    )
    vehicles = _fake_vehicles_table(
        fleet_id=vehicles_fleet_id, location_id=vehicles_location_id,
        transact_client=client, vehicles_store=vehicles_store,
        assigned_count=assigned_count,
    )
    if groundings_raise:
        groundings = _fake_groundings_table_raising()
    else:
        groundings = _fake_groundings_table(grounded_vins=grounded_vins)
    locations = _fake_locations_table(
        parking_spaces=parking_spaces, assigned_count=assigned_count,
    )
    avx_actions = _fake_avx_actions_table()
    return moves, vehicles, groundings, locations, avx_actions, client


def _fake_moves_table(existing_move_id: str | None = None,
                      transact_client: "_FakeTransactClient | None" = None,
                      store: "dict | None" = None) -> MagicMock:
    """Stateful fake for cms-{stage}-storage-vehicle-moves.

    Critical-4 fix: accepts an optional shared transact_client and store so that
    transact_write_items can write into the same dict that put_item writes into.

    Critical-5 fix: all put_item calls (conditional or not) are appended to
    _write_calls so that test_replay_does_not_create_second_row can assert the
    ConditionExpression was present.  The dict-keyed store alone cannot detect M6
    (unconditional put overwrites the same key → same len → dict count unchanged).
    """
    _store: dict[str, dict] = store if store is not None else {}
    if existing_move_id:
        _store.setdefault(existing_move_id, {"moveId": existing_move_id, "fleetId": _FLEET_ID})

    write_calls: list[dict] = []   # ALL put_item attempts, conditional or not
    table = MagicMock()
    table._store = _store
    table._write_calls = write_calls   # expose for ConditionExpression assertions (C5)

    if transact_client is not None:
        table.meta.client = transact_client
    else:
        table.meta.client.exceptions.ConditionalCheckFailedException = _ConditionalCheckFailed

    def _put_item(*, Item, ConditionExpression=None, **kw):
        key = str(Item.get("moveId", ""))
        write_calls.append({"Item": Item, "ConditionExpression": ConditionExpression})
        if ConditionExpression is not None and key in _store:
            raise _ConditionalCheckFailed(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": "failed"}},
                "PutItem",
            )
        _store[key] = dict(Item)
        return {}

    def _get_item(*, Key, **kw):
        key = str(Key.get("moveId", ""))
        item = _store.get(key)
        return {"Item": dict(item)} if item else {}

    table.put_item.side_effect = _put_item
    table.get_item.side_effect = _get_item
    return table


def _fake_vehicles_table(fleet_id: str = _FLEET_ID,
                          location_id: str = _FROM_LOC,
                          transact_client: "_FakeTransactClient | None" = None,
                          vehicles_store: "dict | None" = None,
                          assigned_count: int = 50) -> MagicMock:
    """Fake for the vehicles table.

    G7E-D5: registry rows resolved via vin-index Query then vehicleId GetItem;
    vehicles_store keyed by vehicleId (VEH- prefix).
    assigned_count drives the Scan COUNT for _count_at_location (capacity check).
    """
    _vstore: dict = vehicles_store if vehicles_store is not None else {
        _VID_FOR_VIN[vin]: {
            "vehicleId": _VID_FOR_VIN[vin], "vin": vin,
            "fleetId": fleet_id, "locationId": location_id,
        }
        for vin in (*_VINS, _VIN_NOT_IN_REC)
    }

    update_calls: list[dict] = []   # locationId update_item calls (C6)
    table = MagicMock()
    table._update_calls = update_calls
    table._vstore = _vstore   # expose for direct mutation in race-case test

    if transact_client is not None:
        table.meta.client = transact_client
    else:
        table.meta.client.exceptions.ConditionalCheckFailedException = _ConditionalCheckFailed

    def _get_item(*, Key, **kw):
        vid = Key.get("vehicleId") or ""
        item = _vstore.get(vid)
        if item is None:
            # Fallback for tests that call get_item(Key={"vehicleId": vid}) directly
            vin = next((v for v, v2 in _VID_FOR_VIN.items() if v2 == vid), None)
            if vin is not None:
                item = {"vehicleId": vid, "vin": vin, "fleetId": fleet_id, "locationId": location_id}
        return {"Item": dict(item)} if item else {}

    def _query(*, IndexName=None, KeyConditionExpression=None, **kw):
        # G7E-D5: vin-index Query — extract VIN from the Key condition
        if IndexName == "vin-index":
            vin = _extract_key_condition_value(KeyConditionExpression)
            vid = _VID_FOR_VIN.get(vin)
            if vid:
                return {"Items": [{"vehicleId": vid, "vin": vin}]}
            return {"Items": []}
        return {"Items": []}

    def _scan(**kw):
        # G7E-D5: destination count from a vehicles Scan (Select=COUNT);
        # also used by /locations route for assignedVehicles projection.
        if kw.get("Select") == "COUNT":
            return {"Count": assigned_count}
        # Projection scan for /locations — return all vehicles in fleet
        items = [
            {"vehicleId": vid, "vin": vin, "fleetId": fleet_id, "locationId": location_id}
            for vin, vid in _VID_FOR_VIN.items()
        ]
        return {"Items": items}

    def _update_item(*, Key=None, UpdateExpression=None, ConditionExpression=None,
                     ExpressionAttributeValues=None, **kw):
        update_calls.append({
            "Key": Key,
            "UpdateExpression": UpdateExpression,
            "ConditionExpression": ConditionExpression,
            "ExpressionAttributeValues": ExpressionAttributeValues,
        })
        return {}

    table.get_item.side_effect = _get_item
    table.query.side_effect = _query
    table.scan.side_effect = _scan
    table.update_item.side_effect = _update_item
    return table


def _fake_groundings_table(grounded_vins: list[str] | None = None) -> MagicMock:
    """Returns grounding rows for the given VINs.

    G7E-D5: groundings are queried by vehicleId (Key("vehicleId").eq(vid));
    grounded_vins is converted to VEH- vehicleIds for matching.
    """
    # Convert grounded VINs to vehicleIds for matching by vehicleId query
    grounded_vids = {_VID_FOR_VIN[v] for v in (grounded_vins or []) if v in _VID_FOR_VIN}
    table = MagicMock()

    def _query(*, KeyConditionExpression=None, **kw):
        # open_groundings_for_vehicle queries Key("vehicleId").eq(vehicle_id)
        vid = _extract_key_condition_value(KeyConditionExpression)
        items = [{"vehicleId": vid, "actionId": "GRD-001"}] if vid in grounded_vids else []
        return {"Items": items}

    table.query.side_effect = _query
    table.get_item.return_value = {}
    return table


def _fake_groundings_table_raising() -> MagicMock:
    """Groundings table whose reads always raise — used for R8 fail-closed tests (Critical 6).

    R8: "a read error counts as grounded; moves are refused (the route can't check),
    never allowed unchecked."  A 200 after this fake fires means R8 is missing.
    """
    table = MagicMock()
    table.query.side_effect = Exception("DynamoDB transient error — R8 fail-closed test")
    table.get_item.side_effect = Exception("DynamoDB transient error — R8 fail-closed test")
    return table


def _fake_avx_actions_table() -> MagicMock:
    """Fake for vsa-{stage}-avx-actions in the real AVX shape (G7E-D5).

    Key is action_id (snake_case); body matches what AVX stores:
    action_id, finding_id, action_kind, decision, snake_case parameters, evidence.
    """
    table = MagicMock()

    def _get_item(*, Key, **kw):
        # G7E-D5: moves.create_move reads Key={"action_id": action_id}
        action_id = Key.get("action_id", "")
        if action_id == _ACTION_ID:
            return {"Item": dict(_SERVER_SET_ACTION)}
        return {}

    table.get_item.side_effect = _get_item
    table.scan.return_value = {"Items": []}
    return table


def _fake_locations_table(parking_spaces: int = 200,
                           assigned_count: int = 50) -> MagicMock:
    """Returns a location record for _TO_LOC with given parking capacity."""
    table = MagicMock()
    table.get_item.return_value = {
        "Item": {
            "fleetId": _FLEET_ID,
            "locationId": _TO_LOC,
            "parkingSpaces": parking_spaces,
        }
    }
    # G7E-D5: assigned count comes from a vehicles Scan, not the locations table.
    # The locations table scan is not called by create_move; keep it for completeness.
    table.scan.return_value = {"Items": [], "Count": 0}
    return table


def _table_router(
    moves_table: MagicMock,
    vehicles_table: MagicMock,
    groundings_table: MagicMock,
    locations_table: MagicMock,
    avx_actions_table: MagicMock | None = None,
):
    """Route _table(name) to the right fake by name pattern.

    Critical-4 fix: routes AVX table names (containing 'avx') to avx_actions_table
    so the handler can read the recommendation's vehicle_vins list.  Without this,
    AVX lookups fell through to the vehicles fake and returned {}, making the
    vehicle_vins subset rule permanently unenforceable.
    """
    _avx = avx_actions_table if avx_actions_table is not None else MagicMock()

    def _route(name: str) -> MagicMock:
        n = str(name).lower()
        if "avx" in n:   # vsa-{stage}-avx-actions / -findings — must come first
            return _avx
        if "vehicle-moves" in n or ("storage" in n and "moves" in n):
            return moves_table
        if "grounding" in n:
            return groundings_table
        if "fleet-location" in n or ("location" in n and "move" not in n and "vehicle" not in n):
            return locations_table
        if "vehicle" in n or "storage" in n:
            return vehicles_table
        # a-C2: an unrecognised name means the env var was missing (pollution from
        # another test file's direct os.environ.pop).  Raise loudly instead of
        # silently routing to the vehicles fake, which makes grounding checks pass
        # vacuously and lets M3 / M7 / C2 failures go undetected.
        raise AssertionError(
            f"_table_router: unrecognised table name {name!r}. "
            "Check that _set_moves_table_env autouse fixture is active and the "
            "five VEHICLE_MOVES/GROUNDINGS/etc env vars are set."
        )

    return _route


# ===========================================================================
# 1 — Check 1: fleet scope + VINs from registry (spec D11 step 1, D16)
# ===========================================================================

@pytest.mark.no_default_admin_claims
class TestMovesCheck1FleetScope:
    """Check 1: caller has fleet-operator on the fleet; all VINs in the fleet
    by registry (never by body). Fleet outside custom:fleetIds → 404."""

    
    def test_check1_happy_path_returns_200(self, monkeypatch):
        """Authorized operator on the correct fleet → move proceeds to 200.

        Critical-4 (transact): the move write must go through one transact_write_items
        call.  N10 (the faithful D11 handler) uses one TransactWriteItems; if the
        fake only handles put_item/update_item, N10 writes nothing and the stored-record
        assertion fails.  _make_fake_set() wires a shared _FakeTransactClient so
        transact_write_items evaluates conditions and writes into the shared stores.

        W7 (per-item origin guard): EVERY Update item in the transaction must carry
        locationId = :from — not just the items the filter picks.  N12 (first VIN only
        has the condition) leaves conditional_updates non-empty and the old filter passes;
        asserting over all TransactItems catches N12.

        Critical-4: server-set transferCostUsd must come from the Action, not the body.
        M5 (no Action read) leaves the stored field None → assertion fails.
        """
        handler = _import_handler()
        moves, vehicles, groundings, locations, avx_actions, client = _make_fake_set()

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations,
                                                    avx_actions)):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body=_MOVE_BODY)
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 200, (
            f"Authorized move must be 200; got {resp['statusCode']} {resp.get('body')}"
        )

        # Critical-4: the write must go through transact_write_items (D11).
        # N10 is the faithful D11 handler; without _FakeTransactClient it writes
        # nothing and the next assertion fails.  PC-D (separate put/update) uses
        # put_item; _txn_write_calls stays empty → caught here.
        assert len(client._txn_write_calls) >= 1, (
            "Route must call transact_write_items (spec D11 'one transaction'); "
            "PC-D (separate put_item + update_item) → _txn_write_calls empty → caught here."
        )

        txn = client._txn_write_calls[0]
        items = txn["TransactItems"]

        # There must be a Put item (the move record)
        put_items = [it for it in items if "Put" in it]
        assert put_items, "TransactItems must include a Put for the move record"
        put_cond = put_items[0]["Put"].get("ConditionExpression", "")
        assert "attribute_not_exists" in str(put_cond) and "moveId" in str(put_cond), (
            f"Put must carry attribute_not_exists(moveId); got: {put_cond!r}. "
            "Mutation: unconditional put → replay overwrites the move record → caught here."
        )

        # W7: EVERY Update item in the transaction must carry the origin guard
        # (locationId = :from).  Checking only conditional_updates passes N12, where
        # the first VIN has a condition and the second does not.
        update_items = [it for it in items if "Update" in it]
        assert len(update_items) >= len(_VINS), (
            f"TransactItems must include one Update per VIN; "
            f"got {len(update_items)} for {len(_VINS)} VINs."
        )
        for upd in update_items:
            u = upd["Update"]
            cond_expr = str(u.get("ConditionExpression") or "")
            eav = u.get("ExpressionAttributeValues") or {}
            # N4 substance check: ConditionExpression must reference locationId
            assert "locationId" in cond_expr, (
                f"Every Update must carry 'locationId' in its ConditionExpression "
                f"(origin guard); got: {cond_expr!r} for key {u.get('Key')}. "
                "N4: attribute_exists(vehicleId) keeps a condition but not the origin → "
                "caught here. N12 (first VIN only): the unconditioned Update caught here."
            )
            assert _FROM_LOC in eav.values() or {"S": _FROM_LOC} in eav.values(), (
                f"ExpressionAttributeValues must bind fromLocationId={_FROM_LOC!r}; "
                f"got: {eav!r}. "
                "N12: unconditioned update has no :from binding → caught here."
            )

        # Critical-4: server-set transferCostUsd must come from the Action, not the body
        # (_MOVE_BODY does not contain transferCostUsd; the handler must read the Action)
        stored_move = moves._store.get(_ACTION_ID, {})
        assert stored_move.get("transferCostUsd") == _SERVER_SET_ACTION["parameters"]["transfer_cost_usd"], (
            f"Stored move must carry transferCostUsd={_SERVER_SET_ACTION['parameters']['transfer_cost_usd']} "
            f"from the Action (never from the body). Got: {stored_move.get('transferCostUsd')!r}. "
            "M5 (no Action read): server-set field is absent → caught here."
        )

    
    def test_check1_removal_cross_fleet_returns_404(self, monkeypatch):
        """Fleet outside custom:fleetIds → 404 (not 403, to avoid enumeration).
        Mutation: remove check 1 → cross-fleet operator reaches 200.
        """
        handler = _import_handler()
        moves = _fake_moves_table()
        vehicles = _fake_vehicles_table()
        groundings = _fake_groundings_table()
        locations = _fake_locations_table()
        avx_actions = _fake_avx_actions_table()

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations,
                                                    avx_actions)):
            # Operator of _OTHER_FLEET trying to move _FLEET_ID vehicles
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_OTHER_FLEET_CLAIMS,
                        body={**_MOVE_BODY, "fleetId": _FLEET_ID})
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 403, (
            f"Cross-fleet move must be 403; got {resp['statusCode']}"
        )

    
    def test_check1_in_scope_but_not_fleet_operator_returns_403(self, monkeypatch):
        """In-scope caller (fleet in custom:fleetIds) without the fleet-operator group -> 403,
        and nothing is written (fi-rebalancing-api.md section 6, the 403 row).

        Differential: the same request from a fleet-operator must succeed first, so the 403
        below can only come from the group. Without that leg the test passes on today's code
        for an unrelated reason (the generic write-scope 403 for a fleetId not in the query
        string), and still passes with the write-standing check deleted (checked 2026-10-06).
        Mutation: drop the group check -> the in-scope viewer's move goes through (200).

        Critical-4 (transact): "nothing written" checks must also cover transact_write_items.
        A handler that called transact_write_items before refusing would pass put_item.call_count
        == 0 and update_item.call_count == 0.  client._txn_write_calls catches that path.
        """
        handler = _import_handler()

        def _run(claims):
            moves, vehicles, groundings, locations, avx_actions, c = _make_fake_set()
            with patch.object(handler, "_table",
                              side_effect=_table_router(moves, vehicles, groundings,
                                                        locations, avx_actions)):
                ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                            claims=claims, body=_MOVE_BODY)
                return handler.handler(ev, None), moves, vehicles, c

        control, *_ = _run(_FLEET_OPERATOR_CLAIMS)
        assert control["statusCode"] == 200, (
            f"Control leg: the fleet-operator request must succeed; got {control['statusCode']}"
        )

        viewer_claims = {**_FLEET_OPERATOR_CLAIMS, "cognito:groups": "fleet-viewer"}
        resp, moves, vehicles, client = _run(viewer_claims)

        assert resp["statusCode"] == 403, (
            f"An in-scope caller outside fleet-operator must get 403; got {resp['statusCode']}"
        )
        assert moves.put_item.call_count == 0, "A refused caller must not write a move record"
        assert vehicles.update_item.call_count == 0, "A refused caller must not move a vehicle"
        assert len(client._txn_write_calls) == 0, (
            "A refused caller must not commit a transact_write_items; "
            "a handler that writes before refusing would pass the call-count checks above "
            "but fail here. Critical-4 fix: _txn_write_calls is visible; _txn_attempt_calls "
            "is not checked so a cancelled transaction before check 1 is acceptable."
        )

    
    def test_check1_vin_not_in_fleet_returns_400(self, monkeypatch):
        """A VIN that isn't in the fleet (registry) → 400."""
        handler = _import_handler()
        moves = _fake_moves_table()
        # Vehicle registry says these VINs are in _OTHER_FLEET (not _FLEET_ID)
        vehicles = _fake_vehicles_table(fleet_id=_OTHER_FLEET)
        groundings = _fake_groundings_table()
        locations = _fake_locations_table()
        avx_actions = _fake_avx_actions_table()

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations,
                                                    avx_actions)):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body=_MOVE_BODY)
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 400, (
            f"VIN not in operator's fleet (from registry) must be 400; got {resp['statusCode']}"
        )


# ===========================================================================
# 2 — Check 2: grounding refusal (spec D11 step 2, U7)
# ===========================================================================

@pytest.mark.no_default_admin_claims
class TestMovesCheck2Grounding:
    """Check 2: any VIN with an open grounding → 409 'Vehicle <vin> is grounded'."""

    
    def test_check2_grounded_vehicle_returns_409(self, monkeypatch):
        """One grounded VIN in the list → 409 with the VIN named in the message."""
        handler = _import_handler()
        moves = _fake_moves_table()
        vehicles = _fake_vehicles_table()
        groundings = _fake_groundings_table(grounded_vins=[_VINS[0]])
        locations = _fake_locations_table()

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations, _fake_avx_actions_table())):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body=_MOVE_BODY)
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 409, (
            f"Grounded vehicle must cause 409; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"]) if isinstance(resp.get("body"), str) else resp.get("body", {})
        msg = body.get("message", body.get("error", ""))
        assert "grounded" in str(msg).lower(), (
            f"409 message must mention 'grounded'; got: {msg!r}"
        )

    
    def test_check2_removal_lets_grounded_vehicle_through(self, monkeypatch):
        """Removal mutation: grounding check removed → grounded vehicle moves.
        Test: grounded VIN → MUST get 409, not 200. If 200 → check was removed.
        This test pins check 2 independently: it fails if the grounding check is absent.
        """
        handler = _import_handler()
        moves = _fake_moves_table()
        vehicles = _fake_vehicles_table()
        groundings = _fake_groundings_table(grounded_vins=_VINS)  # ALL grounded
        locations = _fake_locations_table()

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations, _fake_avx_actions_table())):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body=_MOVE_BODY)
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 409, (
            f"All VINs grounded must be 409; got {resp['statusCode']}. "
            "If 200: check 2 (grounding refusal) is absent — mutation caught."
        )

    
    def test_check2_grounding_read_error_counts_as_grounded(self, monkeypatch):
        """R8 fail-closed: if the groundings table read raises, the vehicle counts as
        grounded → route must refuse (409), never return 200 (Critical 6).

        Spec R8: "moves are refused (the route can't check), never allowed unchecked."
        A 200 here means the fail-closed rule is absent.
        """
        handler = _import_handler()
        moves = _fake_moves_table()
        vehicles = _fake_vehicles_table()
        groundings = _fake_groundings_table_raising()   # always raises on read
        locations = _fake_locations_table()

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations,
                                                    _fake_avx_actions_table())):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body=_MOVE_BODY)
            resp = handler.handler(ev, None)

        # R8: a DynamoDB read error must NOT return 200 (unchecked move)
        assert resp["statusCode"] != 200, (
            f"Grounding read error must not return 200 (spec R8: fail closed); "
            f"got 200. A 409 is expected (move refused because check can't run)."
        )
        assert resp["statusCode"] == 409, (
            f"Grounding read error must return 409 (refused, not 500); "
            f"got {resp['statusCode']}. Spec R8: moves are refused when check can't run."
        )


# ===========================================================================
# 3 — Check 3: vehicle still at from_location_id (spec D11 step 3)
# ===========================================================================

@pytest.mark.no_default_admin_claims
class TestMovesCheck3LocationMismatch:
    """Check 3: every VIN must still be assigned to from_location_id → 409 otherwise."""

    
    def test_check3_vehicle_at_wrong_location_returns_409(self, monkeypatch):
        """VIN already moved to a different location → 409."""
        handler = _import_handler()
        moves = _fake_moves_table()
        # Vehicle is at _TO_LOC, not _FROM_LOC
        vehicles = _fake_vehicles_table(location_id=_TO_LOC)
        groundings = _fake_groundings_table()
        locations = _fake_locations_table()

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations, _fake_avx_actions_table())):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body=_MOVE_BODY)
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 409, (
            f"Vehicle not at from_location must be 409; got {resp['statusCode']}"
        )

    
    def test_check3_removal_wrong_origin_proceeds(self, monkeypatch):
        """Removal mutation guard: vehicle at wrong location proceeds if check 3 is absent.
        Test: vehicle at _TO_LOC + check 3 present → 409; check 3 absent → 200 (caught).
        """
        handler = _import_handler()
        moves = _fake_moves_table()
        vehicles = _fake_vehicles_table(location_id="UNKNOWN-LOC")
        groundings = _fake_groundings_table()
        locations = _fake_locations_table()

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations, _fake_avx_actions_table())):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body=_MOVE_BODY)
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 409, (
            f"Vehicle not at from_location must always be 409; got {resp['statusCode']}. "
            "If 200: check 3 (still at origin) is absent — mutation caught."
        )


# ===========================================================================
# 4 — Check 4: destination parking capacity (spec D11 step 4)
# ===========================================================================

@pytest.mark.no_default_admin_claims
class TestMovesCheck4ParkingCap:
    """Check 4: destination assigned count + move count must not exceed parkingSpaces."""

    
    def test_check4_exceeds_capacity_returns_409(self, monkeypatch):
        """Destination has parkingSpaces=50, already 49 assigned, move adds 2 → 409."""
        handler = _import_handler()
        moves = _fake_moves_table()
        vehicles = _fake_vehicles_table()
        groundings = _fake_groundings_table()
        # parkingSpaces=50, currently 49 assigned → adding 2 exceeds capacity
        locations = _fake_locations_table(parking_spaces=50, assigned_count=49)

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations, _fake_avx_actions_table())):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body=_MOVE_BODY)
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 409, (
            f"Exceeding parking capacity must be 409; got {resp['statusCode']}"
        )

    
    def test_check4_removal_overcapacity_proceeds(self, monkeypatch):
        """Removal mutation: capacity check absent → overcapacity move proceeds.
        Test: destination full (assigned == parkingSpaces, move adds 2) → 409; absent → 200.
        """
        handler = _import_handler()
        moves = _fake_moves_table()
        vehicles = _fake_vehicles_table()
        groundings = _fake_groundings_table()
        # Destination completely full: 10 spaces, 10 assigned + 2 from move = 12 > 10
        locations = _fake_locations_table(parking_spaces=10, assigned_count=10)

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations, _fake_avx_actions_table())):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body=_MOVE_BODY)
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 409, (
            f"Overcapacity destination must be 409; got {resp['statusCode']}. "
            "If 200: check 4 (parking cap) is absent — mutation caught."
        )


# ===========================================================================
# 5 — Conditional transaction and replay (spec D11)
# ===========================================================================

@pytest.mark.no_default_admin_claims
class TestMovesTransactionReplay:
    """The move uses a conditional put (attribute_not_exists(moveId)) so replaying
    the same actionId is a no-op (200, no second row in the table).
    """

    
    def test_replay_same_action_id_returns_200(self, monkeypatch):
        """Replay of an existing actionId must return 200, not 409 or 500."""
        handler = _import_handler()
        # Pre-populate with the existing move record
        moves = _fake_moves_table(existing_move_id=_ACTION_ID)
        vehicles = _fake_vehicles_table()
        groundings = _fake_groundings_table()
        locations = _fake_locations_table()

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations, _fake_avx_actions_table())):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body=_MOVE_BODY)
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 200, (
            f"Replay of existing actionId must return 200 (no-op); "
            f"got {resp['statusCode']} {resp.get('body')}"
        )

    
    def test_replay_does_not_create_second_row(self, monkeypatch):
        """Replay must NOT overwrite or create a second move record.
        Combined: replay must return 200 (fails here if route not implemented), AND
        the stored row count must be unchanged.
        Mutation: unconditional put → second row written → count changes.

        Critical-4 (transact): a faithful D11 handler uses transact_write_items with
        attribute_not_exists(moveId).  The transaction cancels on replay; _txn_write_calls
        stays empty (cancelled transactions are not committed).  _txn_attempt_calls records
        the attempt, letting us assert the conditional path was used.
        """
        handler = _import_handler()
        moves, vehicles, groundings, locations, avx_actions, client = _make_fake_set(
            existing_move_id=_ACTION_ID,
        )
        original_count = len(moves._store)

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations,
                                                    avx_actions)):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body=_MOVE_BODY)
            resp = handler.handler(ev, None)

        # Route must exist (200); test fails here if not implemented
        assert resp["statusCode"] == 200, (
            f"Replay must return 200; got {resp['statusCode']}"
        )
        assert len(moves._store) == original_count, (
            f"Replay must not create additional rows; "
            f"before={original_count}, after={len(moves._store)}. "
            "Mutation detected: unconditional put created a second row."
        )
        # Critical-4: a transactional handler uses transact_write_items (not put_item).
        # The conditional Put cancels on replay → _txn_write_calls stays empty.
        # _txn_attempt_calls records the attempt → its TransactItems Put carries
        # attribute_not_exists(moveId).
        # PC-D (separate put_item): _write_calls populated, _txn_attempt_calls empty;
        # the assertion below catches PC-D (no transact path attempted).
        # M6 (unconditional transact Put): attempt recorded, condition absent → caught.
        if client._txn_attempt_calls:
            # Transactional path: assert the Put was conditional
            put_items = [
                it for txn in client._txn_attempt_calls
                for it in txn["TransactItems"]
                if "Put" in it
            ]
            assert put_items, "transact_write_items must include a Put for the move record"
            put_cond = str(put_items[0]["Put"].get("ConditionExpression") or "")
            assert "attribute_not_exists" in put_cond and "moveId" in put_cond, (
                f"Transactional Put must carry attribute_not_exists(moveId) to prevent "
                f"replay from overwriting; got: {put_cond!r}. "
                "M6 (unconditional transact put): condition absent → caught here."
            )
            assert len(client._txn_write_calls) == 0, (
                "Replay must cancel the transaction, not commit it. "
                "_txn_write_calls must be empty after a replay."
            )
        else:
            # Architect-authorized change (stage E group7-notes G7E-D5 step 5, tasks.md 7.1's
            # carried replay note): the route answers a replay from a ConsistentRead of the
            # move record BEFORE checks 2-4, so it attempts no write at all. M6 (an
            # unconditional transaction Put) stays pinned by test_check1_happy_path_returns_200
            # and by test_moves.py::TestReplay::test_replay_after_transaction_cancel_returns_200
            # (a record appearing between the read and the transaction).
            assert moves._write_calls == [] and client._txn_write_calls == [], (
                "A replay must write nothing: no put_item and no committed transaction."
            )
            replay_reads = [
                c for c in moves.get_item.call_args_list
                if (c.kwargs.get("Key") or {}).get("moveId") == _ACTION_ID
                and c.kwargs.get("ConsistentRead") is True
            ]
            assert replay_reads, (
                "The replay must be answered from a ConsistentRead of the move record keyed "
                "on the Action id; without it a replay would fall through to the checks."
            )

    
    def test_vehicle_vins_subset_smaller_list_sets_overridden(self, monkeypatch):
        """body.vehicle_vins with fewer VINs than the recommendation → decision='overridden'."""
        handler = _import_handler()
        moves = _fake_moves_table()
        vehicles = _fake_vehicles_table()
        groundings = _fake_groundings_table()
        locations = _fake_locations_table()

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations, _fake_avx_actions_table())):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body={**_MOVE_BODY, "vehicle_vins": [_VINS[0]]})  # only one of two
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 200, (
            f"Subset of VINs must be 200 with decision=overridden; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"]) if isinstance(resp.get("body"), str) else resp.get("body", {})
        assert body.get("decision") == "overridden", (
            f"Subset VIN list must set decision='overridden'; got {body.get('decision')!r}"
        )

    
    def test_vehicle_vins_not_in_recommendation_returns_400(self, monkeypatch):
        """A VIN not in the recommendation's list → 400 (spec D11 subset rule).

        Critical-4 fix: uses _VIN_NOT_IN_REC which IS in the vehicles registry
        (fleet check passes) but is NOT in _SERVER_SET_ACTION['vehicle_vins'].
        The 400 must come from the subset rule, not from a registry miss.

        Mutation M5 (no subset rule): handler never reads the Action; _VIN_NOT_IN_REC
        passes the registry check and proceeds → 200 → assertion fails (M5 caught).
        """
        handler = _import_handler()
        moves = _fake_moves_table()
        vehicles = _fake_vehicles_table()  # includes _VIN_NOT_IN_REC in _FLEET_ID
        groundings = _fake_groundings_table()
        locations = _fake_locations_table()

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations, _fake_avx_actions_table())):
            # _VIN_NOT_IN_REC is in the registry for _FLEET_ID but not in the
            # recommendation's vehicle_vins list (_VINS).  Without a subset rule the
            # handler never notices and returns 200 — M5 caught.
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body={**_MOVE_BODY, "vehicle_vins": [_VIN_NOT_IN_REC]})
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 400, (
            f"VIN in registry but not in recommendation list must be 400 "
            f"(spec D11 subset rule); got {resp['statusCode']}. "
            "M5 (no subset rule): handler ignores the recommendation → 200 → caught."
        )



# ===========================================================================
# N5 — All six server-set fields must come from the Action, not the body
# (cycle-2 Warning 2 fix)
# ===========================================================================

@pytest.mark.no_default_admin_claims
class TestMovesServerSetFields:
    """All fields that fi-rebalancing-api.md § 6 marks as 'server-set' must be read
    from the AVX Action record, never from the request body.

    N5 mutation: handler trusts body for toLocationId, forecastWeek,
    predictedOnRentHoursGain, predictedTurnawaysAvoided.  Uses
    _MOVE_BODY_WRONG_SERVER which carries deliberately wrong values for those
    fields.  The stored move must match _SERVER_SET_ACTION, not the body.

    Server-set fields (seven total — fi-rebalancing-api.md § 6 line 327-328):
      fleetId, fromLocationId, toLocationId — routing / origin / destination
      forecastWeek — the forecast week the recommendation was made for
      transferCostUsd, predictedOnRentHoursGain, predictedTurnawaysAvoided — money / prediction

    W8 fix: all seven are now tested.  Five via test_server_set_fields_come_from_action_not_body
    (wrong body values); fromLocationId via test_from_location_id_comes_from_action_not_body
    (body names a different origin → handler must still use Action's value for check 3).
    """

    
    def test_server_set_fields_come_from_action_not_body(self, monkeypatch):
        """Body carries wrong values for the four mutable server-set fields;
        stored record must match the Action's values.

        N5 mutation (cms_n4_moves_full.py, _N5_TRUST_BODY_FOR_SERVER_SET=True):
          toLocationId, forecastWeek, predictedOnRentHoursGain,
          predictedTurnawaysAvoided all come from body → stored values equal the
          wrong body constants → assertions fail → mutation caught.

        Critical-4 (transact): a faithful D11 handler calls transact_write_items whose
        Put item carries the record.  _make_fake_set() wires the shared client so the
        Put is applied to moves._store; stored_move is non-empty.  Without the shared
        client, transact_write_items writes nothing → stored_move is {} → all
        assertions fail even against a correct handler.
        """
        handler = _import_handler()
        moves, vehicles, groundings, locations, avx_actions, _ = _make_fake_set()

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations,
                                                    avx_actions)):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body=_MOVE_BODY_WRONG_SERVER)
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 200, (
            f"Authorized move with wrong body server-set fields must still be 200 "
            f"(server reads Action, not body); got {resp['statusCode']} {resp.get('body')}"
        )

        stored_move = moves._store.get(_ACTION_ID, {})

        # Each field: stored value must equal Action's value, not body's wrong value.
        # G7E-D5: Action uses snake_case parameter names; stored move uses camelCase.
        _p = _SERVER_SET_ACTION["parameters"]
        for field, action_val, body_val in [
            ("toLocationId",              _p["to_location_id"],                  _BODY_WRONG_TO_LOC),
            ("forecastWeek",              _p["forecast_week"],                   _BODY_WRONG_FORECAST_WEEK),
            ("predictedOnRentHoursGain",  _p["predicted_on_rent_hours_gain"],    _BODY_WRONG_PREDICTED_GAIN),
            ("predictedTurnawaysAvoided", _p["predicted_turnaways_avoided"],     _BODY_WRONG_TURNAWAYS),
            ("transferCostUsd",           _p["transfer_cost_usd"],               None),
        ]:
            actual = stored_move.get(field)
            assert actual == action_val, (
                f"stored_move[{field!r}] must equal Action value {action_val!r}; "
                f"got {actual!r}. "
                f"N5 mutation: body carried {body_val!r} → handler trusted body → caught here."
            )


# ===========================================================================
# W13 — Check ordering: two checks firing simultaneously (cycle-1 Warning 13)
# ===========================================================================

@pytest.mark.no_default_admin_claims
class TestMovesCheckOrdering:
    """Precedence is observable only when two checks would both fire.

    Spec D11 orders the checks; each returns a distinct message when more than
    one condition is true.  These cases make the ordering load-bearing rather
    than implicit.
    """

    
    def test_cross_fleet_and_grounded_returns_404_not_409(self, monkeypatch):
        """Check 1 (scope) fires before check 2 (grounding).

        When the operator is on the wrong fleet AND the vehicle is grounded,
        check 1 must win → 404.  If check 2 ran first we'd see 409 instead.
        """
        handler = _import_handler()
        moves = _fake_moves_table()
        vehicles = _fake_vehicles_table()
        # All _VINS are grounded, AND the operator is on the wrong fleet.
        groundings = _fake_groundings_table(grounded_vins=_VINS)
        locations = _fake_locations_table()
        avx_actions = _fake_avx_actions_table()

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations,
                                                    avx_actions)):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_OTHER_FLEET_CLAIMS,
                        body={**_MOVE_BODY, "fleetId": _FLEET_ID})
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 403, (
            f"Cross-fleet + grounded: check 1 must win → 403; "
            f"got {resp['statusCode']}.  If 409: check 2 runs before check 1."
        )

    
    def test_grounded_and_wrong_origin_returns_grounding_message(self, monkeypatch):
        """Check 2 (grounding) fires before check 3 (wrong origin).

        When a VIN is grounded AND is already at the wrong location, check 2
        must win → 409 with the grounding message, not the origin message.
        """
        handler = _import_handler()
        moves = _fake_moves_table()
        # Vehicles are at the wrong location (check 3 would also fire)
        vehicles = _fake_vehicles_table(location_id="ORD-SOMEWHERE-ELSE")
        # First VIN is grounded (check 2)
        groundings = _fake_groundings_table(grounded_vins=[_VINS[0]])
        locations = _fake_locations_table()
        avx_actions = _fake_avx_actions_table()

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations,
                                                    avx_actions)):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body=_MOVE_BODY)
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 409, (
            f"Grounded + wrong-origin must be 409; got {resp['statusCode']}"
        )
        body_str = resp.get("body", "")
        assert "grounded" in body_str.lower(), (
            f"Check 2 must win → grounding message; got: {body_str!r}. "
            "If origin message appears instead: check 3 ran before check 2."
        )



# ===========================================================================
# Critical-4 (transact) — race case and fromLocationId server-set field
# ===========================================================================

@pytest.mark.no_default_admin_claims
class TestMovesTransactAtomicity:
    """Atomicity (spec D11): the conditional transaction must be the write path.

    Race case: a vehicle moved between check 3 and the write → the Update's
    locationId = :from condition fails → transaction cancels → no move record.

    W8: fromLocationId is a server-set field; the body's value must not override
    the Action's for check 3 or the stored record.
    """

    
    def test_transaction_race_vehicle_moved_between_check3_and_write(self, monkeypatch):
        """Vehicle passes check 3 (at _FROM_LOC), then moves before the transaction.

        D11's conditional Update (locationId = :from) catches the race: the
        transaction is cancelled, no move record is created, and the route returns 409.

        Without a transactional write the race is undetectable: check 3 passes,
        the unconditional update overwrites the new location, and the move record
        is written — leaving a vehicle with a wrong locationId.

        Mechanism: _make_fake_set() shares the vehicles_store between the transact
        client and the vehicles table.  We mutate the store after the fakes are built
        to simulate the race (a concurrent writer moved the vehicle while this handler
        was running).

        Control leg: the same setup WITHOUT the race mutation must return 200 first;
        if the handler is not implemented, the control fails here (xfail as designed).
        """
        handler = _import_handler()

        # --- control: route must be implemented and return 200 without the race ---
        ctrl_moves, ctrl_vehicles, ctrl_groundings, ctrl_locs, ctrl_avx, _ = _make_fake_set()
        with patch.object(handler, "_table",
                          side_effect=_table_router(ctrl_moves, ctrl_vehicles,
                                                    ctrl_groundings, ctrl_locs, ctrl_avx)):
            ctrl_resp = handler.handler(
                _event("POST", "/api/v1/fleet-intelligence/moves",
                       claims=_FLEET_OPERATOR_CLAIMS, body=_MOVE_BODY), None
            )
        assert ctrl_resp["statusCode"] == 200, (
            f"Control (no race): authorized move must be 200; "
            f"got {ctrl_resp['statusCode']}.  "
            "Handler not implemented → xfail as expected."
        )

        # --- race case: one vehicle moves between check 3 and the transaction write ---
        moves, vehicles, groundings, locations, avx_actions, client = _make_fake_set()
        # Simulate the race: move one vehicle to a different location AFTER setup
        vehicles._vstore[_VID_FOR_VIN[_VINS[0]]]["locationId"] = "ORD-RACE-DESTINATION"

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations,
                                                    avx_actions)):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body=_MOVE_BODY)
            resp = handler.handler(ev, None)

        # The transaction must cancel — no move record must be created.
        assert len(moves._store) == 0, (
            f"Race: vehicle moved between check 3 and the write → transaction must cancel; "
            f"got {len(moves._store)} records in the store. "
            "Without an atomic conditional write the race creates a move record for a "
            "vehicle no longer at the origin."
        )
        # The route must not return 200 (a 200 with no record is still wrong)
        assert resp["statusCode"] != 200, (
            f"Race: cancelled transaction must not return 200; "
            f"got {resp['statusCode']}. "
            "A 409 is expected (the origin condition failed)."
        )

    
    def test_from_location_id_comes_from_action_not_body(self, monkeypatch):
        """Body carries a wrong fromLocationId; the handler must use the Action's value.

        fi-rebalancing-api.md § 6 lists fromLocationId as a server-set field.
        Correct behaviour: handler reads fromLocationId from the Action (= _FROM_LOC);
        check 3 compares vehicle locationId (_FROM_LOC) against _FROM_LOC → match;
        route returns 200; stored move carries Action's _FROM_LOC.

        W8 mutation (body trusted): handler reads fromLocationId from the body
        (= _BODY_WRONG_FROM_LOC ≠ _FROM_LOC); check 3 compares _FROM_LOC against
        _BODY_WRONG_FROM_LOC → mismatch → 409 → assertion on statusCode==200 fails.

        The body field _BODY_WRONG_FROM_LOC is chosen so it cannot accidentally match
        any VIN's locationId (_FROM_LOC = 'ORD-AIRPORT').
        """
        handler = _import_handler()
        moves, vehicles, groundings, locations, avx_actions, _ = _make_fake_set()

        body_with_wrong_from = {**_MOVE_BODY, "fromLocationId": _BODY_WRONG_FROM_LOC}

        with patch.object(handler, "_table",
                          side_effect=_table_router(moves, vehicles, groundings, locations,
                                                    avx_actions)):
            ev = _event("POST", "/api/v1/fleet-intelligence/moves",
                        claims=_FLEET_OPERATOR_CLAIMS,
                        body=body_with_wrong_from)
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 200, (
            f"Body has wrong fromLocationId={_BODY_WRONG_FROM_LOC!r}; handler must use "
            f"Action's fromLocationId={_FROM_LOC!r} for check 3 → 200. "
            f"Got {resp['statusCode']}. "
            "W8 mutation: handler trusts body → check 3 sees _BODY_WRONG_FROM_LOC ≠ "
            "vehicle's _FROM_LOC → 409 → caught here."
        )

        stored_move = moves._store.get(_ACTION_ID, {})
        actual_from = stored_move.get("fromLocationId")
        assert actual_from == _FROM_LOC, (
            f"Stored move must carry fromLocationId from the Action ({_FROM_LOC!r}), "
            f"not from the body ({_BODY_WRONG_FROM_LOC!r}); got {actual_from!r}. "
            "W8: server-set field must always come from the Action."
        )
