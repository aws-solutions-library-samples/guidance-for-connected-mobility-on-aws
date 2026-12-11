"""POST /api/v1/fleet-intelligence/internal/groundings — simulated fleet operator path.

Spec: 2026-11-02-fi-ground-book-return D10 Decision 4, D10f.
Brief: records/11/briefs/cms-a-internal-groundings.md (task 11.6a).

Every refusal test asserts the specific status AND that no grounding was written.
Controls are the must-succeed cases each refusal is measured against.

Mutation guard (recorded per testing.md):
  G1 drop status check     → caught by test_status_executed_is_409
  G2 drop demo-fleet check → caught by test_fleet_not_in_demo_set_is_409
  G3 accept decided_by.kind alone → caught by test_decided_by_wrong_id_is_409
                                  and test_decided_by_extra_key_is_409
  G4 drop body-equality check → caught by test_body_wrong_vin_is_400,
                                 test_body_wrong_finding_id_is_400,
                                 test_body_fault_codes_wrong_order_is_400,
                                 test_body_wrong_fault_codes_is_400,
                                 test_body_campaign_id_wrong_form_is_400
  G5 drop VIN-fleet check  → caught by test_vin_in_another_fleet_is_409
  G6 admit auto-approver role → caught by test_auto_approver_role_is_403
  G7 groundedByKind not written → caught by test_fault_form_control (reads the stored row)
"""
from __future__ import annotations

import copy
import datetime
import json
import os
import sys

import boto3
import pytest
from moto import mock_aws

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from services.fleet_intelligence import groundings as _groundings_mod  # noqa: E402
from services.fleet_intelligence import internal_groundings as _mod  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_ACCT = "123456789012"
_SIM_OP_ROLE_NAME = "vsa-staging-avx-sim-operator-us-west-2"
_SIM_OP_ROLE_ARN = f"arn:aws:iam::{_ACCT}:role/{_SIM_OP_ROLE_NAME}"
_SIM_OP_SESSION_ARN = f"arn:aws:sts::{_ACCT}:assumed-role/{_SIM_OP_ROLE_NAME}/avx-session"

# A different role — the auto-approver (G6 mutant target)
_AUTO_APPROVER_ROLE_NAME = "vsa-staging-avx-auto-approver-us-west-2"
_AUTO_APPROVER_ROLE_ARN = f"arn:aws:iam::{_ACCT}:role/{_AUTO_APPROVER_ROLE_NAME}"
_AUTO_APPROVER_SESSION_ARN = f"arn:aws:sts::{_ACCT}:assumed-role/{_AUTO_APPROVER_ROLE_NAME}/auto-approver-session"

_FLEET = "demo-rental-carshare"
_OTHER_FLEET = "demo-lastmile-delivery"
_NON_DEMO_FLEET = "prod-meridian-range-001"

_VIN = "1HGBH41JXMN109186"
_VEH_ID = "VEH-SIM-0001"
_VIN_OTHER_FLEET = "2T1BURHE0JC043821"
_VEH_OTHER = "VEH-SIM-0002"

_ACTION_ID = "AVX-ACT-11111111-2222-3333-4444-aabbccddeeff"
_FINDING_ID = "FIND-aaaaaabb-bbbb-cccc-dddd-eeeeeeeeeeee"
_FAULT_CODES = ["P0300", "P0400"]
_CAMPAIGN_ID = "MRD-2026-002"

_NOW = datetime.datetime(2026, 11, 3, 10, 0, 0, tzinfo=datetime.timezone.utc)

T = {
    "avx_actions": "vsa-staging-avx-actions",
    "vehicles": "cms-staging-storage-vehicles",
    "groundings": "cms-staging-storage-vehicle-groundings",
}

# The canonical fault-form Action
_ACTION_FAULT = {
    "action_id": _ACTION_ID,
    "finding_id": _FINDING_ID,
    "action_kind": "ground_vehicle",
    "fleet_id": _FLEET,
    "status": "pending_execution",
    "decision": "approved",
    "decided_by": {"kind": "simulated_fleet_operator", "id": "simulated-fleet-operator"},
    "parameters": {
        "vehicle_vin": _VIN,
        "fault_codes": list(_FAULT_CODES),
    },
}

# The canonical recall-form Action
_ACTION_RECALL = {
    "action_id": _ACTION_ID,
    "finding_id": _FINDING_ID,
    "action_kind": "ground_vehicle",
    "fleet_id": _FLEET,
    "status": "pending_execution",
    "decision": "approved",
    "decided_by": {"kind": "simulated_fleet_operator", "id": "simulated-fleet-operator"},
    "parameters": {
        "vehicle_vin": _VIN,
        "recall_id": _CAMPAIGN_ID,
    },
}


# ---------------------------------------------------------------------------
# moto table setup
# ---------------------------------------------------------------------------

def _create_tables(ddb) -> None:
    def table(name, keys, gsis=None):
        attrs = {k for k, _ in keys}
        kw: dict = {}
        if gsis:
            kw["GlobalSecondaryIndexes"] = []
            for gname, gkeys, proj in gsis:
                attrs |= {k for k, _ in gkeys}
                kw["GlobalSecondaryIndexes"].append({
                    "IndexName": gname,
                    "KeySchema": [{"AttributeName": k, "KeyType": t} for k, t in gkeys],
                    "Projection": {"ProjectionType": proj},
                })
        ddb.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": k, "KeyType": t} for k, t in keys],
            AttributeDefinitions=[
                {"AttributeName": a, "AttributeType": "S"} for a in sorted(attrs)
            ],
            BillingMode="PAY_PER_REQUEST",
            **kw,
        )

    table(T["avx_actions"], [("action_id", "HASH")])
    table(
        T["vehicles"],
        [("vehicleId", "HASH")],
        gsis=[("vin-index", [("vin", "HASH")], "KEYS_ONLY")],
    )
    table(T["groundings"], [("vehicleId", "HASH"), ("actionId", "RANGE")])


def _iam_event(user_arn: str = _SIM_OP_SESSION_ARN, claims: "dict | None" = None) -> dict:
    ctx: dict = {"identity": {"userArn": user_arn, "accountId": _ACCT}}
    if claims is not None:
        ctx["authorizer"] = {"claims": claims}
    return {
        "httpMethod": "POST",
        "resource": _mod.INTERNAL_GROUNDINGS_RESOURCE,
        "requestContext": ctx,
    }


# ---------------------------------------------------------------------------
# World fixture
# ---------------------------------------------------------------------------

class World:
    """moto tables seeded with a valid fault-form Action and vehicle."""

    def __init__(self, ddb) -> None:
        self.ddb = ddb
        self.raise_on: set[str] = set()

    def table_fn(self, name: str):
        if name in self.raise_on:
            raise RuntimeError(f"injected read failure on {name}")
        return self.ddb.Table(name)

    def put(self, key: str, item: dict) -> None:
        self.ddb.Table(T[key]).put_item(Item=item)

    def action(self, template: dict = _ACTION_FAULT, **changes) -> dict:
        item = copy.deepcopy(template)
        params = changes.pop("parameters", None)
        if params is not None:
            item["parameters"] = {**item.get("parameters", {}), **params}
        item.update(changes)
        self.put("avx_actions", item)
        return item

    def call_fault(
        self,
        body: "dict | None" = None,
        event: "dict | None" = None,
        role_arn: str = _SIM_OP_ROLE_ARN,
    ) -> dict:
        if body is None:
            body = {
                "vin": _VIN,
                "findingId": _FINDING_ID,
                "actionId": _ACTION_ID,
                "faultCodes": list(_FAULT_CODES),
            }
        return self._call(body, event, role_arn)

    def call_recall(
        self,
        body: "dict | None" = None,
        event: "dict | None" = None,
        role_arn: str = _SIM_OP_ROLE_ARN,
    ) -> dict:
        if body is None:
            body = {
                "vin": _VIN,
                "findingId": _FINDING_ID,
                "actionId": _ACTION_ID,
                "campaignId": _CAMPAIGN_ID,
            }
        return self._call(body, event, role_arn)

    def _call(self, body: dict, event: "dict | None", role_arn: str) -> dict:
        resp = _mod.create_internal_grounding(
            event if event is not None else _iam_event(),
            body,
            table_fn=self.table_fn,
            tables=dict(T),
            role_arn=role_arn,
            now=_NOW,
        )
        resp["json"] = json.loads(resp["body"])
        return resp

    def groundings_count(self) -> int:
        return len(self.ddb.Table(T["groundings"]).scan(ConsistentRead=True)["Items"])

    def assert_nothing_written(self) -> None:
        assert self.groundings_count() == 0, "Expected no grounding to be written"


@pytest.fixture
def world_fault():
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-west-2")
        _create_tables(ddb)
        w = World(ddb)
        w.action()
        w.put("vehicles", {"vehicleId": _VEH_ID, "vin": _VIN, "fleetId": _FLEET})
        w.put("vehicles", {"vehicleId": _VEH_OTHER, "vin": _VIN_OTHER_FLEET, "fleetId": _OTHER_FLEET})
        yield w


@pytest.fixture
def world_recall():
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-west-2")
        _create_tables(ddb)
        w = World(ddb)
        w.action(template=_ACTION_RECALL)
        w.put("vehicles", {"vehicleId": _VEH_ID, "vin": _VIN, "fleetId": _FLEET})
        yield w


# ---------------------------------------------------------------------------
# Controls
# ---------------------------------------------------------------------------

class TestFaultFormControl:
    def test_fault_form_creates_grounding_with_expected_fields(self, world_fault):
        resp = world_fault.call_fault()
        assert resp["statusCode"] == 201, resp["json"]
        # Read back the stored row directly from the table (not just the response body)
        stored = world_fault.ddb.Table(T["groundings"]).get_item(
            Key={"vehicleId": _VEH_ID, "actionId": _ACTION_ID}, ConsistentRead=True
        ).get("Item")
        assert stored is not None
        assert stored["approverSub"] == "simulated-fleet-operator"
        assert stored.get("groundedByKind") == "simulated_fleet_operator"   # G7 mutant target
        assert stored["reason"] == "fault"
        assert stored["faultCodes"] == sorted(_FAULT_CODES)
        assert stored["fleetId"] == _FLEET


class TestRecallFormControl:
    def test_recall_form_creates_grounding_with_expected_fields(self, world_recall):
        resp = world_recall.call_recall()
        assert resp["statusCode"] == 201, resp["json"]
        stored = world_recall.ddb.Table(T["groundings"]).get_item(
            Key={"vehicleId": _VEH_ID, "actionId": _ACTION_ID}, ConsistentRead=True
        ).get("Item")
        assert stored is not None
        assert stored["approverSub"] == "simulated-fleet-operator"
        assert stored.get("groundedByKind") == "simulated_fleet_operator"
        assert stored["campaignId"] == _CAMPAIGN_ID
        assert stored["fleetId"] == _FLEET


# ---------------------------------------------------------------------------
# Caller identity refusals (all → 403, nothing written)
# ---------------------------------------------------------------------------

class TestCallerRefusals:
    def test_cognito_claims_present_is_403(self, world_fault):
        resp = world_fault.call_fault(event=_iam_event(claims={"sub": "u-123"}))
        assert resp["statusCode"] == 403
        world_fault.assert_nothing_written()

    def test_auto_approver_role_is_403(self, world_fault):
        """G6 mutant: admitting the auto-approver role would let this pass."""
        resp = world_fault.call_fault(event=_iam_event(user_arn=_AUTO_APPROVER_SESSION_ARN))
        assert resp["statusCode"] == 403
        world_fault.assert_nothing_written()

    def test_another_role_is_403(self, world_fault):
        other = f"arn:aws:sts::{_ACCT}:assumed-role/some-other-role/session"
        resp = world_fault.call_fault(event=_iam_event(user_arn=other))
        assert resp["statusCode"] == 403
        world_fault.assert_nothing_written()

    def test_session_containing_slash_is_403(self, world_fault):
        slashed = f"arn:aws:sts::{_ACCT}:assumed-role/{_SIM_OP_ROLE_NAME}/a/b"
        resp = world_fault.call_fault(event=_iam_event(user_arn=slashed))
        assert resp["statusCode"] == 403
        world_fault.assert_nothing_written()

    def test_unset_role_env_is_403(self, world_fault):
        resp = world_fault.call_fault(role_arn="")
        assert resp["statusCode"] == 403
        world_fault.assert_nothing_written()


# ---------------------------------------------------------------------------
# Action lookup refusals
# ---------------------------------------------------------------------------

class TestActionLookupRefusals:
    def test_action_missing_is_404(self, world_fault):
        # Delete the action row so the lookup finds nothing
        world_fault.ddb.Table(T["avx_actions"]).delete_item(Key={"action_id": _ACTION_ID})
        resp = world_fault.call_fault()
        assert resp["statusCode"] == 404
        world_fault.assert_nothing_written()

    def test_action_read_raises_is_503(self, world_fault):
        world_fault.raise_on.add(T["avx_actions"])
        resp = world_fault.call_fault()
        assert resp["statusCode"] == 503
        world_fault.assert_nothing_written()


# ---------------------------------------------------------------------------
# Action content refusals
# ---------------------------------------------------------------------------

class TestActionContentRefusals:
    def test_action_kind_move_vehicles_is_400(self, world_fault):
        world_fault.action(action_kind="move_vehicles")
        resp = world_fault.call_fault()
        assert resp["statusCode"] == 400
        world_fault.assert_nothing_written()

    def test_status_executed_is_409(self, world_fault):
        """G1 mutant: dropping the status check would let this pass."""
        world_fault.action(status="executed")
        resp = world_fault.call_fault()
        assert resp["statusCode"] == 409
        world_fault.assert_nothing_written()

    def test_decided_by_kind_rule_is_409(self, world_fault):
        world_fault.action(decided_by={"kind": "rule", "id": "simulated-fleet-operator"})
        resp = world_fault.call_fault()
        assert resp["statusCode"] == 409
        world_fault.assert_nothing_written()

    def test_decided_by_kind_operator_is_409(self, world_fault):
        world_fault.action(decided_by={"kind": "operator", "id": "simulated-fleet-operator"})
        resp = world_fault.call_fault()
        assert resp["statusCode"] == 409
        world_fault.assert_nothing_written()

    def test_decided_by_extra_key_is_409(self, world_fault):
        """G3 mutant: accepting kind alone (ignoring extra keys) would let this pass."""
        world_fault.action(decided_by={
            "kind": "simulated_fleet_operator",
            "id": "simulated-fleet-operator",
            "extra": "value",
        })
        resp = world_fault.call_fault()
        assert resp["statusCode"] == 409
        world_fault.assert_nothing_written()

    def test_decided_by_wrong_id_is_409(self, world_fault):
        """G3 mutant: accepting kind alone (ignoring id) would let this pass."""
        world_fault.action(decided_by={
            "kind": "simulated_fleet_operator",
            "id": "wrong-id",
        })
        resp = world_fault.call_fault()
        assert resp["statusCode"] == 409
        world_fault.assert_nothing_written()

    def test_fleet_not_in_demo_set_is_409(self, world_fault):
        """G2 mutant: dropping the demo-fleet check would let this pass.

        The vehicle is also seeded in the non-demo fleet so the VIN-fleet
        check (G5) passes — only the demo-fleet check is the discriminator.
        """
        # Override action to non-demo fleet; move vehicle to that same fleet
        world_fault.action(fleet_id=_NON_DEMO_FLEET, parameters={"vehicle_vin": _VIN})
        world_fault.ddb.Table(T["vehicles"]).put_item(
            Item={"vehicleId": _VEH_ID, "vin": _VIN, "fleetId": _NON_DEMO_FLEET}
        )
        resp = world_fault.call_fault()
        assert resp["statusCode"] == 409
        world_fault.assert_nothing_written()


# ---------------------------------------------------------------------------
# Body equality refusals (G4 mutant target)
# ---------------------------------------------------------------------------

class TestBodyEqualityRefusals:
    def test_body_wrong_vin_is_400(self, world_fault):
        body = {
            "vin": "ZZZZZZZZZZZZZZZZ1",
            "findingId": _FINDING_ID,
            "actionId": _ACTION_ID,
            "faultCodes": list(_FAULT_CODES),
        }
        resp = world_fault.call_fault(body=body)
        assert resp["statusCode"] == 400
        world_fault.assert_nothing_written()

    def test_body_wrong_finding_id_is_400(self, world_fault):
        body = {
            "vin": _VIN,
            "findingId": "WRONG-FINDING",
            "actionId": _ACTION_ID,
            "faultCodes": list(_FAULT_CODES),
        }
        resp = world_fault.call_fault(body=body)
        assert resp["statusCode"] == 400
        world_fault.assert_nothing_written()

    def test_body_fault_codes_wrong_order_is_400(self, world_fault):
        """The body must carry codes in the same order as the Action's fault_codes list."""
        reversed_codes = list(reversed(_FAULT_CODES))
        body = {
            "vin": _VIN,
            "findingId": _FINDING_ID,
            "actionId": _ACTION_ID,
            "faultCodes": reversed_codes,
        }
        resp = world_fault.call_fault(body=body)
        assert resp["statusCode"] == 400
        world_fault.assert_nothing_written()

    def test_body_wrong_fault_codes_is_400(self, world_fault):
        body = {
            "vin": _VIN,
            "findingId": _FINDING_ID,
            "actionId": _ACTION_ID,
            "faultCodes": ["P9999"],
        }
        resp = world_fault.call_fault(body=body)
        assert resp["statusCode"] == 400
        world_fault.assert_nothing_written()

    def test_body_campaign_id_wrong_form_is_400(self, world_fault):
        """Fault-form Action: sending campaignId instead of faultCodes → body mismatch."""
        body = {
            "vin": _VIN,
            "findingId": _FINDING_ID,
            "actionId": _ACTION_ID,
            "campaignId": _CAMPAIGN_ID,
        }
        resp = world_fault.call_fault(body=body)
        assert resp["statusCode"] == 400
        world_fault.assert_nothing_written()


# ---------------------------------------------------------------------------
# VIN-fleet check refusal (G5 mutant target)
# ---------------------------------------------------------------------------

class TestVinFleetRefusal:
    def test_vin_in_another_fleet_is_409(self, world_fault):
        """G5 mutant: dropping the VIN-fleet check would let this pass."""
        # Move the vehicle to a different fleet so fleetId doesn't match the Action's fleet
        world_fault.ddb.Table(T["vehicles"]).put_item(
            Item={"vehicleId": _VEH_ID, "vin": _VIN, "fleetId": _OTHER_FLEET}
        )
        resp = world_fault.call_fault()
        assert resp["statusCode"] == 409
        world_fault.assert_nothing_written()


# ---------------------------------------------------------------------------
# Replay (idempotency)
# ---------------------------------------------------------------------------

class TestReplay:
    def test_replay_returns_200_with_nothing_new_written(self, world_fault):
        first = world_fault.call_fault()
        assert first["statusCode"] == 201
        before_count = world_fault.groundings_count()

        second = world_fault.call_fault()
        assert second["statusCode"] == 200
        assert world_fault.groundings_count() == before_count


# ---------------------------------------------------------------------------
# History projection: grounded_by_kind
# ---------------------------------------------------------------------------

class TestHistoryGroundedByKind:
    def test_history_entry_carries_grounded_by_kind_for_simulated_row(self):
        """A grounding row with groundedByKind set surfaces it in the history entry."""
        with mock_aws():
            ddb = boto3.resource("dynamodb", region_name="us-west-2")
            ddb.create_table(
                TableName="gt",
                KeySchema=[
                    {"AttributeName": "vehicleId", "KeyType": "HASH"},
                    {"AttributeName": "actionId", "KeyType": "RANGE"},
                ],
                AttributeDefinitions=[
                    {"AttributeName": "vehicleId", "AttributeType": "S"},
                    {"AttributeName": "actionId", "AttributeType": "S"},
                ],
                BillingMode="PAY_PER_REQUEST",
            )
            # Simulated-operator row: groundedByKind set
            ddb.Table("gt").put_item(Item={
                "vehicleId": "V1",
                "actionId": "A1",
                "fleetId": _FLEET,
                "vin": _VIN,
                "reason": "fault",
                "faultCodes": ["P0300"],
                "approverSub": "simulated-fleet-operator",
                "groundedByKind": "simulated_fleet_operator",
                "groundedAt": "2026-11-03T10:00:00Z",
                "returnedAt": "2026-11-03T11:00:00Z",
                "returnedByKind": "operator_override",
                "returnedBySub": "op-sub",
            })
            # Operator row: no groundedByKind
            ddb.Table("gt").put_item(Item={
                "vehicleId": "V1",
                "actionId": "A2",
                "fleetId": _FLEET,
                "vin": _VIN,
                "reason": "fault",
                "faultCodes": ["P0400"],
                "approverSub": "op-sub",
                "groundedAt": "2026-11-02T10:00:00Z",
                "returnedAt": "2026-11-02T11:00:00Z",
                "returnedByKind": "operator_override",
                "returnedBySub": "op-sub",
            })

            table_fn = ddb.Table
            entries = _groundings_mod.returned_groundings_for_vehicle(
                table_fn, "gt", "V1"
            )

            assert len(entries) == 2
            # Newest return first
            sim_entry = next(e for e in entries if e["action_id"] == "A1")
            op_entry = next(e for e in entries if e["action_id"] == "A2")
            assert sim_entry["grounded_by_kind"] == "simulated_fleet_operator"
            assert op_entry["grounded_by_kind"] is None


class TestActionValueShapes:
    """Architect additions (prompt 305): the Action's VIN and campaign id are format-checked
    like the operator route's, so a malformed value refuses (409) instead of reaching a key."""

    def test_action_vin_malformed_is_409(self, world_fault):
        world_fault.action(parameters={"vehicle_vin": "MRDN000000000001O"})
        body = {"vin": "MRDN000000000001O", "findingId": _FINDING_ID, "actionId": _ACTION_ID,
                "faultCodes": list(_FAULT_CODES)}
        resp = world_fault.call_fault(body=body)
        assert resp["statusCode"] == 409
        assert world_fault.ddb.Table(T["groundings"]).scan()["Items"] == []

    def test_action_recall_id_malformed_is_409(self, world_recall):
        world_recall.action(template=_ACTION_RECALL, parameters={"recall_id": "NOT-A-CAMPAIGN"})
        body = {"vin": _VIN, "findingId": _FINDING_ID, "actionId": _ACTION_ID, "campaignId": "NOT-A-CAMPAIGN"}
        resp = world_recall.call_recall(body=body)
        assert resp["statusCode"] == 409
        assert world_recall.ddb.Table(T["groundings"]).scan()["Items"] == []


# ---------------------------------------------------------------------------
# W1 — handler-level dispatch with both AVX env vars set
# ---------------------------------------------------------------------------

@pytest.mark.no_default_admin_claims
class TestHandlerDispatch:
    """index.handler dispatch with AVX_AUTO_APPROVER_ROLE_ARN and AVX_SIM_OPERATOR_ROLE_ARN both set.

    Mutation 1 guard: if the groundings dispatch reads AVX_AUTO_APPROVER_ROLE_ARN instead of
    AVX_SIM_OPERATOR_ROLE_ARN:
    - sim-op session is refused by groundings → test_sim_op_session_groundings_201 fails
    - auto-approver session is admitted by groundings → test_auto_approver_session_groundings_403 fails
    """

    _GROUNDINGS_ENV = {
        "AVX_ACTIONS_TABLE_NAME": T["avx_actions"],
        "VEHICLES_TABLE_NAME": T["vehicles"],
        "GROUNDINGS_TABLE_NAME": T["groundings"],
        "AVX_AUTO_APPROVER_ROLE_ARN": _AUTO_APPROVER_ROLE_ARN,
        "AVX_SIM_OPERATOR_ROLE_ARN": _SIM_OP_ROLE_ARN,
    }

    @pytest.fixture
    def hw(self, world_fault, monkeypatch):
        """Groundings world with both ARN env vars set; moves.create_internal_move stubbed."""
        from services.fleet_intelligence import index, moves as _moves_mod

        for k, v in self._GROUNDINGS_ENV.items():
            monkeypatch.setenv(k, v)
        monkeypatch.setattr(index, "_table", world_fault.table_fn)

        # Stub the moves route (dispatch test only; moves logic in test_internal_moves.py).
        # The stub still enforces the IAM identity check so sim-op → moves → 403.
        def _ok_move(event, body, *, role_arn="", **kw):
            from services.fleet_intelligence.moves import is_internal_caller as _chk
            if not _chk(event, role_arn):
                return {"statusCode": 403, "headers": {},
                        "body": json.dumps({"error": "Not authorized for the requested fleet scope"})}
            return {"statusCode": 200, "headers": {},
                    "body": json.dumps({"moveId": "stub", "decision": "auto_approved"})}

        monkeypatch.setattr(_moves_mod, "create_internal_move", _ok_move)
        return world_fault

    def _groundings_event(self, session_arn=_SIM_OP_SESSION_ARN):
        e = _iam_event(user_arn=session_arn)
        e["body"] = json.dumps({
            "vin": _VIN,
            "findingId": _FINDING_ID,
            "actionId": _ACTION_ID,
            "faultCodes": list(_FAULT_CODES),
        })
        return e

    def _moves_event(self, session_arn=_AUTO_APPROVER_SESSION_ARN):
        from services.fleet_intelligence import moves as _moves_mod
        return {
            "httpMethod": "POST",
            "resource": _moves_mod.INTERNAL_MOVES_RESOURCE,
            "requestContext": {"identity": {"userArn": session_arn, "accountId": _ACCT}},
            "body": json.dumps({"actionId": _ACTION_ID}),
        }

    def test_sim_op_session_groundings_201(self, hw):
        """Mutation 1 catch: groundings dispatch must read AVX_SIM_OPERATOR_ROLE_ARN.
        With the mutant (reads auto-approver ARN), sim-op is refused → 403."""
        from services.fleet_intelligence import index
        resp = index.handler(self._groundings_event())
        assert resp["statusCode"] == 201, json.loads(resp["body"])

    def test_auto_approver_session_groundings_403(self, hw):
        """Mutation 1 catch: auto-approver must be refused by groundings.
        With the mutant (reads auto-approver ARN), auto-approver is admitted → 201."""
        from services.fleet_intelligence import index
        resp = index.handler(self._groundings_event(session_arn=_AUTO_APPROVER_SESSION_ARN))
        assert resp["statusCode"] == 403
        hw.assert_nothing_written()

    def test_sim_op_env_unset_groundings_403(self, hw, monkeypatch):
        """AVX_SIM_OPERATOR_ROLE_ARN unset → every caller refused → 403. Nothing written."""
        from services.fleet_intelligence import index
        monkeypatch.delenv("AVX_SIM_OPERATOR_ROLE_ARN")
        resp = index.handler(self._groundings_event())
        assert resp["statusCode"] == 403
        hw.assert_nothing_written()

    def test_sim_op_session_moves_403(self, hw):
        """Sim-op session → moves route → 403 (moves admits only auto-approver)."""
        from services.fleet_intelligence import index
        resp = index.handler(self._moves_event(session_arn=_SIM_OP_SESSION_ARN))
        assert resp["statusCode"] == 403
        hw.assert_nothing_written()

    def test_auto_approver_session_moves_200(self, hw):
        """Auto-approver session → moves route → 200 (dispatch test only)."""
        from services.fleet_intelligence import index
        resp = index.handler(self._moves_event())
        assert resp["statusCode"] == 200, json.loads(resp["body"])


# ---------------------------------------------------------------------------
# W3 — DEMO_FLEET_IDS pin
# ---------------------------------------------------------------------------

_EXPECTED_DEMO_FLEET_IDS = frozenset({
    "demo-lastmile-delivery",
    "demo-field-service",
    "demo-city-public",
    "demo-rental-carshare",
})


class TestDemoFleetIdSet:
    """internal_groundings.DEMO_FLEET_IDS is a hardcoded allowlist (spec Decision 4).
    An unguarded widening (Mutation 5) must fail an assertion.
    """

    def test_demo_fleet_ids_exact(self):
        """Mutation 5 catch: adding a fifth ID must fail this assertion."""
        assert _mod.DEMO_FLEET_IDS == _EXPECTED_DEMO_FLEET_IDS, (
            f"DEMO_FLEET_IDS must be exactly {sorted(_EXPECTED_DEMO_FLEET_IDS)!r}; "
            f"got {sorted(_mod.DEMO_FLEET_IDS)!r}. "
            "This allowlist is a security boundary: every change must be intentional."
        )

    def test_demo_fleet_ids_match_avx_simulated_operator(self):
        """Cross-repo pin: AVX's agents/executors/simulated_operator.py must carry the same IDs.

        Skip-tolerant per the AVX_REPO pattern in test_fi_action_queue_storage_pin.py.
        AVX_REPO env var or ~/guidance-for-connected-vehicle-experience-on-aws default.
        """
        import importlib.util
        from pathlib import Path

        def _avx_root():
            for candidate in (
                os.environ.get("AVX_REPO"),
                str(Path.home() / "guidance-for-connected-vehicle-experience-on-aws"),
            ):
                if candidate and (Path(candidate) / "infrastructure/lib/vsa-tier2-stack.ts").is_file():
                    return Path(candidate)
            return None

        avx = _avx_root()
        if avx is None:
            pytest.skip("AVX repo not available (set AVX_REPO)")

        sim_op_path = avx / "agents" / "executors" / "simulated_operator.py"
        if not sim_op_path.is_file():
            pytest.skip(f"AVX simulated_operator.py not found at {sim_op_path}")

        spec = importlib.util.spec_from_file_location("avx_simulated_operator", sim_op_path)
        avx_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(avx_mod)

        avx_ids = getattr(avx_mod, "DEMO_FLEET_IDS", None)
        if avx_ids is None:
            pytest.skip("AVX simulated_operator.py has no DEMO_FLEET_IDS")

        assert frozenset(avx_ids) == _mod.DEMO_FLEET_IDS, (
            f"CMS internal_groundings.DEMO_FLEET_IDS {sorted(_mod.DEMO_FLEET_IDS)!r} "
            f"must match AVX's DEMO_FLEET_IDS {sorted(avx_ids)!r}"
        )


# ---------------------------------------------------------------------------
# _CAMPAIGN_ID_RE copy pin
# ---------------------------------------------------------------------------

def test_campaign_id_re_pattern_matches_groundings():
    """sim_operator._CAMPAIGN_ID_RE is a copy of groundings._CAMPAIGN_ID_RE.
    A divergence would let one module accept IDs the other rejects.
    """
    from services.fleet_intelligence import sim_operator as _sim_mod
    assert _sim_mod._CAMPAIGN_ID_RE.pattern == _groundings_mod._CAMPAIGN_ID_RE.pattern, (
        f"sim_operator._CAMPAIGN_ID_RE.pattern {_sim_mod._CAMPAIGN_ID_RE.pattern!r} "
        f"must equal groundings._CAMPAIGN_ID_RE.pattern {_groundings_mod._CAMPAIGN_ID_RE.pattern!r}"
    )
