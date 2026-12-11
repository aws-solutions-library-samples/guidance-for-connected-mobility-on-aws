"""POST /moves: the transaction as DynamoDB would receive it (AVX spec group8-notes G8-F1).

``moves.create_move`` gets its client from ``table_fn(...).meta.client``, a boto3 *resource*
client, which TypeSerializes every attribute value itself. Group 7 built the items with
``TypeSerializer`` first, so the request carried ``{"moveId": {"M": {"S": {"S": ...}}}}`` and
DynamoDB would refuse the key: every operator move would have failed with a 500. The
hand-written fakes unwrapped one layer and passed.

This test sends the request through a real moto resource client, captures the request body
in botocore's ``before-call`` hook (then stops the call), and checks each value is typed
exactly once. Found while building Group 8 (2026-10-18); not deployed anywhere.
"""
from __future__ import annotations

import datetime
import json
import os
import sys
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from services.fleet_intelligence import moves as _mod  # noqa: E402

_FLEET, _FROM, _TO = "demo-rental-carshare", "ORD-AIRPORT", "ORD-DOWNTOWN"
_VIN1, _VEH1 = "1HGBH41JXMN109186", "VEH-0001"
_VIN2, _VEH2 = "2T1BURHE0JC043821", "VEH-0002"
_ACTION_ID = "AVX-ACT-11111111-2222-3333-4444-aabbccddeeff"
_NOW = datetime.datetime(2026, 10, 20, 14, 0, 0, tzinfo=datetime.timezone.utc)
_T = {
    "avx_actions": "vsa-staging-avx-actions",
    "moves": "cms-staging-storage-vehicle-moves",
    "vehicles": "cms-staging-storage-vehicles",
    "groundings": "cms-staging-storage-vehicle-groundings",
    "locations": "cms-staging-storage-fleet-locations",
}


class _Stop(Exception):
    pass


@pytest.fixture
def ddb():
    with mock_aws():
        res = boto3.resource("dynamodb", region_name="us-west-2")
        for name, keys, gsi in (
            (_T["avx_actions"], ["action_id"], None),
            (_T["moves"], ["fleetId", "moveId"], None),
            (_T["vehicles"], ["vehicleId"], "vin"),
            (_T["groundings"], ["vehicleId", "actionId"], None),
            (_T["locations"], ["fleetId", "locationId"], None),
        ):
            attrs = keys + ([gsi] if gsi else [])
            kw = {}
            if gsi:
                kw["GlobalSecondaryIndexes"] = [{
                    "IndexName": "vin-index",
                    "KeySchema": [{"AttributeName": "vin", "KeyType": "HASH"}],
                    "Projection": {"ProjectionType": "KEYS_ONLY"}}]
            res.create_table(
                TableName=name,
                KeySchema=[{"AttributeName": k, "KeyType": "HASH" if i == 0 else "RANGE"}
                           for i, k in enumerate(keys)],
                AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in attrs],
                BillingMode="PAY_PER_REQUEST", **kw)
        for vin, vid in ((_VIN1, _VEH1), (_VIN2, _VEH2)):
            res.Table(_T["vehicles"]).put_item(
                Item={"vehicleId": vid, "vin": vin, "fleetId": _FLEET, "locationId": _FROM})
        res.Table(_T["locations"]).put_item(
            Item={"fleetId": _FLEET, "locationId": _TO, "parkingSpaces": 200})
        res.Table(_T["avx_actions"]).put_item(Item={
            "action_id": _ACTION_ID, "finding_id": "FIND-1", "action_kind": "move_vehicles",
            "decision": "approved", "decided_by": {"kind": "operator", "id": "sub-op"},
            "parameters": {
                "fleet_id": _FLEET, "from_location_id": _FROM, "to_location_id": _TO,
                "forecast_week": "2026-W43", "transfer_cost_usd": Decimal("168.12"),
                "predicted_on_rent_hours_gain": Decimal("48.5"),
                "predicted_turnaways_avoided": 6, "vehicle_vins": [_VIN1, _VIN2]},
        })
        yield res


def test_the_operator_moves_transaction_types_each_value_once(ddb):
    seen = []

    def _grab(params, **_kw):
        seen.append(json.loads(params["body"]))
        raise _Stop

    ddb.meta.client.meta.events.register(
        "before-call.dynamodb.TransactWriteItems", _grab, unique_id="g8f1-grab")
    claims = {"cognito:groups": "fleet-operator", "custom:fleetIds": _FLEET, "sub": "sub-op"}
    with pytest.raises(_Stop):
        _mod.create_move({"actionId": _ACTION_ID, "vehicle_vins": [_VIN1, _VIN2]}, claims,
                         table_fn=ddb.Table, tables=dict(_T), now=_NOW)
    (body,) = seen
    (put, *updates) = [next(iter(i.values())) for i in body["TransactItems"]]
    assert put["Item"]["moveId"] == {"S": _ACTION_ID}
    assert put["Item"]["fleetId"] == {"S": _FLEET}
    assert put["Item"]["approverSub"] == {"S": "sub-op"}
    assert set(put["Item"]["transferCostUsd"]) == {"N"}
    assert put["Item"]["vins"] == {"L": [{"S": _VIN1}, {"S": _VIN2}]}
    assert [u["Key"] for u in updates] == [{"vehicleId": {"S": _VEH1}}, {"vehicleId": {"S": _VEH2}}]
    for u in updates:
        assert u["ExpressionAttributeValues"] == {
            ":to": {"S": _TO}, ":from": {"S": _FROM}, ":now": {"S": _NOW.isoformat()}}
