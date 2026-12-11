"""POST /api/v1/fleet-intelligence/internal/moves — the rule path (stage E task 8.1, U6).

AVX spec `2026-10-06-fi-rebalancing-stage-e`, `group8-notes.md` G8-D3 (the caller), G8-D4
(the re-checks, in order) and G8-D5 (the bounds). Runs on moto, so conditional writes, the
transaction and the KEYS_ONLY ``vin-index`` behave as DynamoDB does; shapes follow the AVX
auto-approver's Action (``lambdas/avx-auto-approver/handler.py``) and the AVX rules table
(pk ``fleet_id``, sk ``rule_id``).

Every refusal test asserts the specific message AND that nothing was written: no move
record, every vehicle still at its origin. The happy path is the must-succeed control the
refusals are measured against (each refusal changes exactly one input from it).
"""
from __future__ import annotations

import copy
import datetime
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

_ACCT = "123456789012"
_ROLE_NAME = "vsa-staging-avx-auto-approver-us-west-2"
_ROLE_ARN = f"arn:aws:iam::{_ACCT}:role/{_ROLE_NAME}"
_SESSION_ARN = f"arn:aws:sts::{_ACCT}:assumed-role/{_ROLE_NAME}/{_ROLE_NAME}"
# Sim-operator role (spec 2026-11-02-fi-ground-book-return D10f). Its session must be
# refused by the moves route, which admits only the auto-approver.
_SIM_OP_ROLE_NAME = "vsa-staging-avx-sim-operator-us-west-2"
_SIM_OP_SESSION_ARN = f"arn:aws:sts::{_ACCT}:assumed-role/{_SIM_OP_ROLE_NAME}/{_SIM_OP_ROLE_NAME}"
# Another account, built from two literals so no 12-digit run sits in the source.
_OTHER_ACCT = "000000" + "000002"

_FLEET = "demo-rental-carshare"
_OTHER_FLEET = "demo-lastmile-delivery"
_FROM = "ORD-AIRPORT"
_TO = "ORD-DOWNTOWN"
_RULE_ID = "small-moves"

# 17-char VINs, A-HJ-NPR-Z0-9. vehicleIds differ from VINs (101 managed vehicles do).
_VIN1, _VEH1 = "1HGBH41JXMN109186", "VEH-0001"
_VIN2, _VEH2 = "2T1BURHE0JC043821", "VEH-0002"
_VIN3, _VEH3 = "3FADP4BJ5EM159234", "VEH-0003"   # in the other fleet
_VIN4, _VEH4 = "5YJSA1E2XJF223311", "VEH-0004"   # same fleet, same origin, not in the move

_ACTION_ID = "AVX-ACT-11111111-2222-3333-4444-aabbccddeeff"
_FINDING_ID = "FIND-aaaaaabb-bbbb-cccc-dddd-eeeeeeeeeeee"
_NOW = datetime.datetime(2026, 10, 20, 14, 0, 0, tzinfo=datetime.timezone.utc)

T = {
    "avx_actions": "vsa-staging-avx-actions",
    "approval_rules": "vsa-staging-avx-approval-rules",
    "moves": "cms-staging-storage-vehicle-moves",
    "vehicles": "cms-staging-storage-vehicles",
    "groundings": "cms-staging-storage-vehicle-groundings",
    "locations": "cms-staging-storage-fleet-locations",
}

_BOUNDS = {"max_limit_usd": 500.0, "max_vehicles_per_auto_move": 5}

# The decision Action as the AVX auto-approver writes it (handler._process_record).
_ACTION = {
    "action_id": _ACTION_ID,
    "finding_id": _FINDING_ID,
    "action_kind": "move_vehicles",
    "target_system": "cms",
    "status": "pending_execution",
    "decision": "auto_approved",
    "decided_by": {"kind": "rule", "id": f"{_FLEET}/{_RULE_ID}"},
    "created_by": f"rule-{_FLEET}/{_RULE_ID}",
    "fleet_id": _FLEET,
    "parameters": {
        "fleet_id": _FLEET,
        "from_location_id": _FROM,
        "to_location_id": _TO,
        "forecast_week": "2026-W43",
        "transfer_cost_usd": Decimal("168.12"),
        "predicted_on_rent_hours_gain": Decimal("48.5"),
        "predicted_turnaways_avoided": 6,
        "vehicle_vins": [_VIN1, _VIN2],
    },
    "evidence": [
        {"kind": "rebalance.vehicle", "vin": _VIN1},
        {"kind": "rebalance.vehicle", "vin": _VIN2},
    ],
    "audit_trail": [],
    "created_at": "2026-10-20T06:00:05Z",
    "updated_at": "2026-10-20T06:00:05Z",
}

_RULE = {
    "fleet_id": _FLEET,
    "rule_id": _RULE_ID,
    "action_kind": "move_vehicles",
    "enabled": True,
    "limit": Decimal("200"),
    "created_by": "sub-operator-a",
    "updated_at": "2026-10-19T10:00:00Z",
}


def _iam_event(user_arn: "str | None" = _SESSION_ARN, claims: "dict | None" = None) -> dict:
    ctx: dict = {"identity": {"userArn": user_arn, "accountId": _ACCT}}
    if claims is not None:
        ctx["authorizer"] = {"claims": claims}
    return {"httpMethod": "POST", "resource": _mod.INTERNAL_MOVES_RESOURCE, "requestContext": ctx}


def _create_tables(ddb) -> None:
    def table(name, keys, gsis=None):
        attrs = {k for k, _ in keys}
        kw = {}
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
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in sorted(attrs)],
            BillingMode="PAY_PER_REQUEST",
            **kw,
        )

    table(T["avx_actions"], [("action_id", "HASH")])
    table(T["approval_rules"], [("fleet_id", "HASH"), ("rule_id", "RANGE")])
    table(T["moves"], [("fleetId", "HASH"), ("moveId", "RANGE")])
    table(T["vehicles"], [("vehicleId", "HASH")], gsis=[("vin-index", [("vin", "HASH")], "KEYS_ONLY")])
    table(T["groundings"], [("vehicleId", "HASH"), ("actionId", "RANGE")])
    table(T["locations"], [("fleetId", "HASH"), ("locationId", "RANGE")])


class _Transactions:
    """``transact_write_items`` for moto 5.0.10, which rejects every transactional Update.

    moto's own ``update_item`` takes the move's expression (``SET locationId = :to,
    locationAssignedAt = :now``) but its ``transact_write_items`` answers "The SET section can
    only be used once" for the same Update (checked 2026-10-18, group8-notes). So this checks
    the two condition shapes the move writes, exactly, against moto's stored items with
    consistent reads, cancels the whole transaction if any fails (DynamoDB's
    CancellationReasons order), and otherwise applies each item through moto's own
    ``put_item`` / ``update_item`` with the same conditions. Any other condition is an error.

    ``client`` is the moto resource's ``meta.client``, the same kind of client ``moves.py``
    gets from ``table_fn``: it serializes the values it is given, so a typed value from
    ``moves.py`` would reach moto as a map and fail here as it would in DynamoDB (G8-F1).
    """

    def __init__(self, client) -> None:
        self._c = client
        self.calls: list[dict] = []
        self.before = None  # a concurrent writer, run inside the call before any check

    def transact_write_items(self, TransactItems, ClientRequestToken=None):
        from botocore.exceptions import ClientError

        self.calls.append({"TransactItems": TransactItems, "ClientRequestToken": ClientRequestToken})
        if self.before is not None:
            self.before()
        reasons = []
        for item in TransactItems:
            (op, spec), = item.items()
            if op == "Put":
                assert spec["ConditionExpression"] == "attribute_not_exists(moveId)", spec
                key = {k: spec["Item"][k] for k in ("fleetId", "moveId")}
                found = self._c.get_item(TableName=spec["TableName"], Key=key, ConsistentRead=True)
                reasons.append({"Code": "ConditionalCheckFailed" if "Item" in found else "None"})
            elif op == "Update":
                assert spec["ConditionExpression"] == "locationId = :from", spec
                found = self._c.get_item(TableName=spec["TableName"], Key=spec["Key"],
                                         ConsistentRead=True).get("Item") or {}
                actual = found.get("locationId")
                want = spec["ExpressionAttributeValues"][":from"]
                reasons.append({"Code": "None" if actual == want else "ConditionalCheckFailed"})
            else:
                raise AssertionError(f"unexpected transaction item {op}")
        if any(r["Code"] == "ConditionalCheckFailed" for r in reasons):
            raise ClientError({"Error": {"Code": "TransactionCanceledException",
                                         "Message": "Transaction cancelled"},
                               "CancellationReasons": reasons}, "TransactWriteItems")
        for item in TransactItems:
            (op, spec), = item.items()
            if op == "Put":
                self._c.put_item(**spec)
            else:
                self._c.update_item(**spec)


class _Table:
    """A moto Table whose ``meta.client`` is :class:`_Transactions`; records ``get_item`` calls.

    moto reads are always strongly consistent, so the only way to pin ``ConsistentRead`` is to
    record the kwargs the code passes.
    """

    def __init__(self, table, txn, get_items: list) -> None:
        self._table = table
        self.meta = type("Meta", (), {"client": txn})()
        self._get_items = get_items

    def get_item(self, **kwargs):
        self._get_items.append((self._table.name, kwargs))
        return self._table.get_item(**kwargs)

    def __getattr__(self, name):
        return getattr(self._table, name)


class World:
    """moto tables seeded with one rule-approved two-vehicle move that should execute."""

    def __init__(self, ddb) -> None:
        self.ddb = ddb
        self.txn = _Transactions(ddb.meta.client)
        self.bounds = dict(_BOUNDS)
        self.reads: list[str] = []
        self.get_items: list[tuple] = []
        self.raise_on: set[str] = set()

    def table_fn(self, name):
        self.reads.append(name)
        if name in self.raise_on:
            raise RuntimeError(f"injected read failure on {name}")
        return _Table(self.ddb.Table(name), self.txn, self.get_items)

    def put(self, key: str, item: dict) -> None:
        self.ddb.Table(T[key]).put_item(Item=item)

    def action(self, **changes) -> dict:
        item = copy.deepcopy(_ACTION)
        params = changes.pop("parameters", None)
        if params:
            item["parameters"].update(params)
        item.update(changes)
        self.put("avx_actions", item)
        return item

    def rule(self, **changes) -> dict:
        item = dict(_RULE)
        item.update(changes)
        self.put("approval_rules", item)
        return item

    def bounds_loader(self) -> dict:
        if self.bounds is None:
            raise _mod.BoundsUnavailable("injected")
        return dict(self.bounds)

    def call(self, body: "dict | None" = None, event: "dict | None" = None,
             role_arn: str = _ROLE_ARN) -> dict:
        import json
        resp = _mod.create_internal_move(
            event if event is not None else _iam_event(),
            body if body is not None else {"actionId": _ACTION_ID},
            table_fn=self.table_fn,
            tables=dict(T),
            bounds_loader=self.bounds_loader,
            role_arn=role_arn,
            now=_NOW,
        )
        resp["json"] = json.loads(resp["body"])
        return resp

    # --- what the store holds afterwards ---------------------------------
    def moves(self) -> list:
        return self.ddb.Table(T["moves"]).scan(ConsistentRead=True)["Items"]

    def location_of(self, vehicle_id: str) -> str:
        return self.ddb.Table(T["vehicles"]).get_item(
            Key={"vehicleId": vehicle_id}, ConsistentRead=True)["Item"]["locationId"]

    def assert_nothing_written(self) -> None:
        assert self.moves() == []
        assert self.location_of(_VEH1) == _FROM
        assert self.location_of(_VEH2) == _FROM


@pytest.fixture
def world():
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-west-2")
        _create_tables(ddb)
        w = World(ddb)
        for vin, vid, fleet in ((_VIN1, _VEH1, _FLEET), (_VIN2, _VEH2, _FLEET),
                                (_VIN3, _VEH3, _OTHER_FLEET), (_VIN4, _VEH4, _FLEET)):
            w.put("vehicles", {"vehicleId": vid, "vin": vin, "fleetId": fleet, "locationId": _FROM})
        w.put("locations", {"fleetId": _FLEET, "locationId": _TO, "parkingSpaces": 200})
        w.action()
        w.rule()
        yield w


def _assert_refused(w: World, resp: dict, status: int, needle: str) -> None:
    assert resp["statusCode"] == status, resp["json"]
    assert needle in resp["json"]["error"], resp["json"]
    w.assert_nothing_written()


# ===========================================================================
# The control: a rule-approved move within its rule executes and records the rule
# ===========================================================================

class TestRuleApprovedMoveExecutes:
    def test_moves_both_vehicles_and_records_the_rule(self, world):
        resp = world.call()
        assert resp["statusCode"] == 200, resp["json"]
        assert resp["json"] == {
            "moveId": _ACTION_ID, "effectiveDate": "2026-10-21",
            "vehiclesRecommended": 2, "vehiclesApproved": 2, "decision": "auto_approved",
        }
        assert world.location_of(_VEH1) == _TO
        assert world.location_of(_VEH2) == _TO
        assert world.location_of(_VEH4) == _FROM
        (record,) = world.moves() if len(world.moves()) == 1 else pytest.fail(world.moves())
        assert record["decidedByKind"] == "rule"
        assert record["ruleId"] == _RULE_ID
        assert record["decision"] == "auto_approved"
        assert "approverSub" not in record
        assert record["vins"] == [_VIN1, _VIN2]
        assert record["fromLocationId"] == _FROM and record["toLocationId"] == _TO
        assert record["transferCostUsd"] == Decimal("168.12")
        assert record["findingId"] == _FINDING_ID

    def test_a_replay_answers_the_original_move_and_writes_nothing_more(self, world):
        first = world.call()
        assert first["statusCode"] == 200
        second = world.call()
        assert second["statusCode"] == 200
        assert second["json"]["replayed"] is True
        assert second["json"]["moveId"] == _ACTION_ID
        assert len(world.moves()) == 1

    @pytest.mark.parametrize("change", ["rule_disabled", "rule_deleted", "limit_lowered",
                                        "bounds_unreadable", "bounds_lowered"])
    def test_a_retry_after_the_rule_or_bounds_change_answers_the_committed_move(self, world, change):
        """A lost response is retried by AVX; the move already happened, so CMS says so
        rather than 409, which AVX would record as an unknown outcome."""
        assert world.call()["statusCode"] == 200
        if change == "rule_disabled":
            world.rule(enabled=False)
        elif change == "rule_deleted":
            world.ddb.Table(T["approval_rules"]).delete_item(Key={"fleet_id": _FLEET, "rule_id": _RULE_ID})
        elif change == "limit_lowered":
            world.rule(limit=Decimal("1"))
        elif change == "bounds_unreadable":
            world.bounds = None
        else:
            world.bounds = {"max_limit_usd": 1.0, "max_vehicles_per_auto_move": 1}
        again = world.call()
        assert again["statusCode"] == 200, again["json"]
        assert again["json"]["replayed"] is True
        assert again["json"]["decision"] == "auto_approved"
        assert len(world.moves()) == 1

    def test_no_replay_before_the_action_is_rechecked(self, world):
        """The early replay sits after re-checks 1-4: a stored move doesn't let an operator-
        approved Action through the rule path."""
        assert world.call()["statusCode"] == 200
        world.action(decision="approved", decided_by={"kind": "operator", "id": "sub-op"})
        resp = world.call()
        assert resp["statusCode"] == 409, resp["json"]
        assert "wasn't approved by a rule" in resp["json"]["error"]
        assert "replayed" not in resp["json"]
        assert len(world.moves()) == 1

    def test_cost_exactly_at_the_limit_executes(self, world):
        world.rule(limit=Decimal("168.12"))
        assert world.call()["statusCode"] == 200

    def test_vehicle_count_exactly_at_the_bound_executes(self, world):
        world.bounds["max_vehicles_per_auto_move"] = 2
        assert world.call()["statusCode"] == 200

    def test_a_body_naming_the_same_vins_executes(self, world):
        resp = world.call(body={"actionId": _ACTION_ID, "vehicle_vins": [_VIN1, _VIN2]})
        assert resp["statusCode"] == 200

    def test_a_returned_grounding_does_not_block(self, world):
        world.put("groundings", {"vehicleId": _VEH1, "actionId": "AVX-ACT-old",
                                 "returnedAt": "2026-10-01T00:00:00Z"})
        assert world.call()["statusCode"] == 200


# ===========================================================================
# G8-D3: only the AVX auto-approver role's IAM session reaches the route
# ===========================================================================

class TestConsistentReads:
    def test_the_action_and_the_rule_are_read_strongly_consistent(self, world):
        """G8-D4: a rule disabled, or its limit lowered, a moment before the call must be seen.
        An eventually consistent read could still return the old item and let the move commit."""
        resp = world.call()
        assert resp["statusCode"] == 200, resp["json"]
        by_table = {}
        for table, kwargs in world.get_items:
            by_table.setdefault(table, []).append(kwargs)
        for key in ("avx_actions", "approval_rules"):
            calls = by_table.get(T[key])
            assert calls, f"{key} was never read with get_item"
            assert all(c.get("ConsistentRead") is True for c in calls), (key, calls)


class TestCaller:
    @pytest.mark.parametrize("user_arn", [
        None,
        "",
        f"arn:aws:sts::{_ACCT}:assumed-role/vsa-staging-tier2-health-agent/x",
        f"arn:aws:sts::{_ACCT}:assumed-role/{_ROLE_NAME}-evil/{_ROLE_NAME}",
        f"arn:aws:sts::{_OTHER_ACCT}:assumed-role/{_ROLE_NAME}/{_ROLE_NAME}",
        f"arn:aws:sts::{_ACCT}:assumed-role/{_ROLE_NAME}/",
        f"arn:aws:sts::{_ACCT}:assumed-role/{_ROLE_NAME}/a/b",  # no session name has a '/'
        f"arn:aws:iam::{_ACCT}:user/an-operator",
        _ROLE_ARN,
    ])
    def test_any_other_caller_is_403_before_any_read(self, world, user_arn):
        resp = world.call(event=_iam_event(user_arn=user_arn))
        assert resp["statusCode"] == 403
        assert world.reads == []
        world.assert_nothing_written()

    def test_cognito_claims_are_refused_even_with_the_right_session(self, world):
        claims = {"cognito:groups": "platform-admin", "sub": "sub-admin"}
        resp = world.call(event=_iam_event(claims=claims))
        assert resp["statusCode"] == 403
        assert world.reads == []
        world.assert_nothing_written()

    @pytest.mark.parametrize("role_arn", ["", None, "not-an-arn",
                                          f"arn:aws:iam::{_ACCT}:role/"])
    def test_an_unset_or_malformed_role_arn_admits_nobody(self, world, role_arn):
        resp = world.call(role_arn=role_arn)
        assert resp["statusCode"] == 403
        assert world.reads == []
        world.assert_nothing_written()

    def test_an_unconfigured_table_is_503_before_any_read(self, world):
        tables = dict(T, approval_rules="")
        resp = _mod.create_internal_move(
            _iam_event(), {"actionId": _ACTION_ID}, table_fn=world.table_fn, tables=tables,
            bounds_loader=world.bounds_loader, role_arn=_ROLE_ARN, now=_NOW)
        assert resp["statusCode"] == 503
        assert world.reads == []
        world.assert_nothing_written()


# ===========================================================================
# G8-D4 re-checks 1-6: CMS doesn't take AVX's say-so
# ===========================================================================

class TestActionReChecks:
    def test_a_missing_action_is_404(self, world):
        world.ddb.Table(T["avx_actions"]).delete_item(Key={"action_id": _ACTION_ID})
        _assert_refused(world, world.call(), 404, "Action not found")

    def test_another_kind_is_400(self, world):
        world.action(action_kind="ground_vehicle")
        _assert_refused(world, world.call(), 400, "not a move_vehicles action")

    @pytest.mark.parametrize("decision", ["approved", "overridden", "declined", None])
    def test_an_operator_or_missing_decision_is_409(self, world, decision):
        world.action(decision=decision)
        _assert_refused(world, world.call(), 409, "wasn't approved by a rule")

    @pytest.mark.parametrize("decided_by", [
        {"kind": "operator", "id": f"{_FLEET}/{_RULE_ID}"},
        {"kind": "user", "id": f"{_FLEET}/{_RULE_ID}"},
        None,
        "rule",
    ])
    def test_a_non_rule_decider_is_409(self, world, decided_by):
        world.action(decided_by=decided_by)
        _assert_refused(world, world.call(), 409, "wasn't approved by a rule")

    def test_the_decisions_fleet_must_be_the_moves_fleet(self, world):
        world.action(fleet_id=_OTHER_FLEET)
        _assert_refused(world, world.call(), 409, "doesn't match the move's fleet")

    def test_a_missing_storage_fleet_is_409(self, world):
        item = copy.deepcopy(_ACTION)
        del item["fleet_id"]
        world.put("avx_actions", item)
        _assert_refused(world, world.call(), 409, "doesn't match the move's fleet")

    @pytest.mark.parametrize("did", [
        f"{_OTHER_FLEET}/{_RULE_ID}",       # another fleet's rule, which exists and is enabled
        f"{_FLEET}-x/{_RULE_ID}",
        f"{_FLEET}/",
        f"{_FLEET}/a/b",
        _RULE_ID,
        None,
    ])
    def test_decided_by_id_must_name_a_rule_of_the_moves_fleet(self, world, did):
        world.rule(fleet_id=_OTHER_FLEET)
        world.action(decided_by={"kind": "rule", "id": did})
        _assert_refused(world, world.call(), 409, "isn't in the move's fleet")


class TestRuleReChecks:
    def test_a_deleted_rule_is_409(self, world):
        world.ddb.Table(T["approval_rules"]).delete_item(
            Key={"fleet_id": _FLEET, "rule_id": _RULE_ID})
        _assert_refused(world, world.call(), 409, "missing or disabled")

    @pytest.mark.parametrize("enabled", [False, "true", 1, None])
    def test_a_rule_that_isnt_exactly_enabled_is_409(self, world, enabled):
        world.rule(enabled=enabled)
        _assert_refused(world, world.call(), 409, "missing or disabled")

    def test_a_rule_for_another_kind_is_409(self, world):
        world.rule(action_kind="acknowledge_only")
        _assert_refused(world, world.call(), 409, "missing or disabled")

    def test_a_limit_under_the_cost_is_409(self, world):
        world.rule(limit=Decimal("168.11"))
        _assert_refused(world, world.call(), 409, "over the rule's limit")

    @pytest.mark.parametrize("limit", [None, True, "500", Decimal("-1")])
    def test_a_missing_or_malformed_limit_is_409(self, world, limit):
        world.rule(limit=limit)
        _assert_refused(world, world.call(), 409, "over the rule's limit")

    def test_a_limit_exactly_at_the_configured_bound_executes(self, world):
        world.rule(limit=Decimal("500"))
        resp = world.call()
        assert resp["statusCode"] == 200, resp["json"]

    def test_a_limit_above_the_configured_bound_is_409_even_when_it_covers_the_cost(self, world):
        world.rule(limit=Decimal("600"))
        _assert_refused(world, world.call(), 409, "over the rule's limit")

    def test_a_bound_lowered_under_the_rules_limit_is_409(self, world):
        world.bounds["max_limit_usd"] = 150.0
        _assert_refused(world, world.call(), 409, "over the rule's limit")

    def test_more_vehicles_than_the_bound_is_409(self, world):
        world.bounds["max_vehicles_per_auto_move"] = 1
        _assert_refused(world, world.call(), 409, "more vehicles than a rule may approve")

    def test_unreadable_bounds_refuse_the_move(self, world):
        world.bounds = None
        _assert_refused(world, world.call(), 409, "bounds couldn't be read")

    @pytest.mark.parametrize("params", [
        {"vehicle_vins": []},
        {"vehicle_vins": [_VIN1, _VIN1]},
        {"vehicle_vins": [_VIN1, "not-a-vin"]},
        {"transfer_cost_usd": None},
        {"from_location_id": ""},
        {"to_location_id": ""},
        {"fleet_id": None},
        {"forecast_week": None},
        {"predicted_on_rent_hours_gain": None},
        {"predicted_turnaways_avoided": None},
    ])
    def test_an_incomplete_action_is_409(self, world, params):
        world.action(parameters=params)
        _assert_refused(world, world.call(), 409, "incomplete")

    def test_a_negative_cost_is_409(self, world):
        world.action(parameters={"transfer_cost_usd": Decimal("-5")})
        _assert_refused(world, world.call(), 409, "over the rule's limit")

    @pytest.mark.parametrize("body_vins", [[_VIN1], [_VIN2, _VIN1], [_VIN1, _VIN2, _VIN4]])
    def test_a_body_vin_list_other_than_the_actions_is_400(self, world, body_vins):
        resp = world.call(body={"actionId": _ACTION_ID, "vehicle_vins": body_vins})
        _assert_refused(world, resp, 400, "must equal the auto-approved move's list")

    def test_a_bad_action_id_is_400_before_any_read(self, world):
        resp = world.call(body={"actionId": "AVX-ACT-nope"})
        assert resp["statusCode"] == 400
        assert world.reads == []


# ===========================================================================
# G8-D4 re-check 7 and the operator path's checks 2-4, on the rule path
# ===========================================================================

class TestRegistryAndMoveChecks:
    def test_a_vin_in_another_fleet_is_400(self, world):
        world.action(parameters={"vehicle_vins": [_VIN1, _VIN3]})
        resp = world.call()
        assert resp["statusCode"] == 400
        assert f"Vehicle {_VIN3} is not in this fleet" in resp["json"]["error"]
        assert world.moves() == []
        assert world.location_of(_VEH3) == _FROM

    def test_a_vin_not_in_the_registry_is_400(self, world):
        world.action(parameters={"vehicle_vins": [_VIN1, "JH4KA8260MC000000"]})
        _assert_refused(world, world.call(), 400, "is not in this fleet")

    def test_a_grounded_vehicle_is_never_moved_by_a_rule(self, world):
        world.put("groundings", {"vehicleId": _VEH2, "actionId": "AVX-ACT-ground"})
        _assert_refused(world, world.call(), 409, f"Vehicle {_VIN2} is grounded and can't be moved")

    def test_an_unreadable_groundings_table_refuses_the_move(self, world):
        world.raise_on.add(T["groundings"])
        _assert_refused(world, world.call(), 409, "Groundings couldn't be read")

    def test_a_vehicle_no_longer_at_the_origin_is_409(self, world):
        world.put("vehicles", {"vehicleId": _VEH2, "vin": _VIN2, "fleetId": _FLEET,
                               "locationId": "ORD-HUB-1"})
        resp = world.call()
        assert resp["statusCode"] == 409
        assert f"Vehicle {_VIN2} is no longer at {_FROM}" in resp["json"]["error"]
        assert world.moves() == []
        assert world.location_of(_VEH1) == _FROM

    def test_a_vehicle_moved_during_the_transaction_cancels_all_of_it(self, world):
        def _concurrent_move():
            world.ddb.Table(T["vehicles"]).update_item(
                Key={"vehicleId": _VEH2}, UpdateExpression="SET locationId = :x",
                ExpressionAttributeValues={":x": "ORD-HUB-2"})
        world.txn.before = _concurrent_move
        resp = world.call()
        assert resp["statusCode"] == 409
        assert "nothing was changed" in resp["json"]["error"]
        assert world.moves() == []
        assert world.location_of(_VEH1) == _FROM

    def test_the_transaction_is_one_call_keyed_on_the_action(self, world):
        assert world.call()["statusCode"] == 200
        (call,) = world.txn.calls
        assert call["ClientRequestToken"] == _ACTION_ID[len("AVX-ACT-"):]
        ops = [next(iter(i)) for i in call["TransactItems"]]
        assert ops == ["Put", "Update", "Update"]

    def test_a_full_destination_is_409(self, world):
        world.put("locations", {"fleetId": _FLEET, "locationId": _TO, "parkingSpaces": 1})
        _assert_refused(world, world.call(), 409, "has room for 1 more vehicles")


class TestPathsDoNotCross:
    def test_the_operator_route_refuses_a_rule_approved_action(self, world):
        claims = {"cognito:groups": "fleet-operator", "custom:fleetIds": _FLEET, "sub": "sub-op"}
        tables = {k: v for k, v in T.items() if k != "approval_rules"}
        resp = _mod.create_move(
            {"actionId": _ACTION_ID, "vehicle_vins": [_VIN1, _VIN2]}, claims,
            table_fn=world.table_fn, tables=tables, now=_NOW)
        assert resp["statusCode"] == 409
        world.assert_nothing_written()

    def test_the_internal_route_refuses_an_operator_approved_action(self, world):
        world.action(decision="approved", decided_by={"kind": "operator", "id": "sub-op"})
        _assert_refused(world, world.call(), 409, "wasn't approved by a rule")


# ===========================================================================
# G8-D5: the bounds parameter
# ===========================================================================

class TestBounds:
    def test_the_config_files_shape_parses(self):
        assert _mod.parse_auto_approval_bounds(
            '{"max_limit_usd": 500, "max_vehicles_per_auto_move": 5}'
        ) == {"max_limit_usd": 500.0, "max_vehicles_per_auto_move": 5}

    @pytest.mark.parametrize("raw", [
        "not json",
        "[]",
        {"max_limit_usd": 500},
        {"max_limit_usd": 500, "max_vehicles_per_auto_move": 5, "extra": 1},
        {"max_limit_usd": True, "max_vehicles_per_auto_move": 5},
        {"max_limit_usd": 0, "max_vehicles_per_auto_move": 5},
        {"max_limit_usd": 100001, "max_vehicles_per_auto_move": 5},
        {"max_limit_usd": float("nan"), "max_vehicles_per_auto_move": 5},
        {"max_limit_usd": 500, "max_vehicles_per_auto_move": 5.0},
        {"max_limit_usd": 500, "max_vehicles_per_auto_move": True},
        {"max_limit_usd": 500, "max_vehicles_per_auto_move": 0},
        {"max_limit_usd": 500, "max_vehicles_per_auto_move": 51},
        '{"max_limit_usd": 1' + "0" * 400 + ', "max_vehicles_per_auto_move": 5}',
    ])
    def test_malformed_bounds_are_refused(self, raw):
        with pytest.raises(Exception) as ei:
            _mod.parse_auto_approval_bounds(raw)
        assert type(ei.value) is _mod.BoundsUnavailable

    def test_a_read_failure_is_bounds_unavailable(self):
        class _Ssm:
            def get_parameter(self, Name):
                raise RuntimeError("AccessDenied")
        with pytest.raises(Exception) as ei:
            _mod.load_auto_approval_bounds(_Ssm(), "/vsa/staging/avx/fi-rebalancing/auto-approval-bounds")
        assert type(ei.value) is _mod.BoundsUnavailable

    @pytest.mark.parametrize("name", ["", None, "vsa/staging/x"])
    def test_an_unset_parameter_name_is_bounds_unavailable(self, name):
        """Refused before any read: the stub would answer with valid bounds."""
        seen = []

        class _Ssm:
            def get_parameter(self, Name):
                seen.append(Name)
                return {"Parameter": {"Value": '{"max_limit_usd": 500, "max_vehicles_per_auto_move": 5}'}}
        with pytest.raises(Exception) as ei:
            _mod.load_auto_approval_bounds(_Ssm(), name)
        assert type(ei.value) is _mod.BoundsUnavailable
        assert seen == []

    def test_the_parameter_is_read_by_the_name_given(self):
        seen = []

        class _Ssm:
            def get_parameter(self, Name):
                seen.append(Name)
                return {"Parameter": {"Value": '{"max_limit_usd": 300, "max_vehicles_per_auto_move": 3}'}}
        got = _mod.load_auto_approval_bounds(_Ssm(), "/vsa/staging/avx/fi-rebalancing/auto-approval-bounds")
        assert got == {"max_limit_usd": 300.0, "max_vehicles_per_auto_move": 3}
        assert seen == ["/vsa/staging/avx/fi-rebalancing/auto-approval-bounds"]


# ===========================================================================
# G8-F1: what the move transaction sends through a real boto3 resource client
# ===========================================================================

class _Stop(Exception):
    """Raised from botocore's before-call hook once the request body is captured."""


def _capture_transaction(world: World) -> list:
    """Run the request through the real moto resource client and keep its wire body."""
    import json as _json

    seen: list = []

    def _grab(params, **_kw):
        seen.append(_json.loads(params["body"]))
        raise _Stop

    world.ddb.meta.client.meta.events.register(
        "before-call.dynamodb.TransactWriteItems", _grab, unique_id="g8-wire-grab")
    return seen


class TestWireShape:
    """The rule path's transaction, as DynamoDB would receive it (not as a fake reads it).

    The operator path's twin is ``test_moves_wire_shape.py`` (G8-F1).
    """

    @staticmethod
    def _assert_typed_once(body: dict, action_id: str) -> None:
        (put, *updates) = [next(iter(i.values())) for i in body["TransactItems"]]
        assert put["Item"]["moveId"] == {"S": action_id}
        assert put["Item"]["fleetId"] == {"S": _FLEET}
        assert set(put["Item"]["transferCostUsd"]) == {"N"}
        assert put["ConditionExpression"] == "attribute_not_exists(moveId)"
        assert [u["Key"] for u in updates] == [{"vehicleId": {"S": _VEH1}},
                                              {"vehicleId": {"S": _VEH2}}]
        for u in updates:
            assert u["ExpressionAttributeValues"][":from"] == {"S": _FROM}
            assert u["ExpressionAttributeValues"][":to"] == {"S": _TO}
        assert body["ClientRequestToken"] == action_id[len("AVX-ACT-"):]

    def test_the_rule_paths_transaction_is_typed_once(self, world):
        seen = _capture_transaction(world)
        with pytest.raises(_Stop):
            _mod.create_internal_move(
                _iam_event(), {"actionId": _ACTION_ID}, table_fn=world.ddb.Table,
                tables=dict(T), bounds_loader=world.bounds_loader, role_arn=_ROLE_ARN, now=_NOW)
        (body,) = seen
        self._assert_typed_once(body, _ACTION_ID)
        assert body["TransactItems"][0]["Put"]["Item"]["decidedByKind"] == {"S": "rule"}
        assert body["TransactItems"][0]["Put"]["Item"]["ruleId"] == {"S": _RULE_ID}
        assert "approverSub" not in body["TransactItems"][0]["Put"]["Item"]


# ===========================================================================
# index.handler: the internal route is dispatched before the Cognito fleet gate
# ===========================================================================

@pytest.mark.no_default_admin_claims
class TestHandlerDispatch:
    @pytest.fixture
    def handler_world(self, world, monkeypatch):
        import json as _json
        from services.fleet_intelligence import index

        env = {
            "AVX_ACTIONS_TABLE_NAME": T["avx_actions"],
            "AVX_APPROVAL_RULES_TABLE_NAME": T["approval_rules"],
            "VEHICLE_MOVES_TABLE_NAME": T["moves"],
            "VEHICLES_TABLE_NAME": T["vehicles"],
            "GROUNDINGS_TABLE_NAME": T["groundings"],
            "FLEET_LOCATIONS_TABLE_NAME": T["locations"],
            "AVX_AUTO_APPROVER_ROLE_ARN": _ROLE_ARN,
        }
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        monkeypatch.setattr(index, "_table", world.table_fn)
        monkeypatch.setattr(index, "_auto_approval_bounds", world.bounds_loader)
        monkeypatch.setattr(index, "_utcnow", lambda: _NOW)

        def invoke(event):
            event = dict(event, body=_json.dumps({"actionId": _ACTION_ID}))
            resp = index.handler(event)
            resp["json"] = _json.loads(resp["body"])
            return resp
        return world, invoke

    def test_a_signed_call_from_the_auto_approver_executes(self, handler_world):
        world, invoke = handler_world
        resp = invoke(_iam_event())
        assert resp["statusCode"] == 200, resp["json"]
        assert resp["json"]["decision"] == "auto_approved"
        assert world.location_of(_VEH1) == _TO

    def test_a_cognito_operator_of_the_fleet_is_refused_before_any_read(self, handler_world):
        world, invoke = handler_world
        claims = {"cognito:groups": "fleet-operator", "custom:fleetIds": _FLEET, "sub": "sub-op"}
        event = {"httpMethod": "POST", "resource": _mod.INTERNAL_MOVES_RESOURCE,
                 "requestContext": {"authorizer": {"claims": claims}}}
        resp = invoke(event)
        assert resp["statusCode"] == 403
        assert world.reads == []
        world.assert_nothing_written()

    def test_an_unset_role_arn_refuses_every_caller(self, handler_world, monkeypatch):
        world, invoke = handler_world
        monkeypatch.delenv("AVX_AUTO_APPROVER_ROLE_ARN")
        resp = invoke(_iam_event())
        assert resp["statusCode"] == 403
        world.assert_nothing_written()

    def test_an_unset_rules_table_is_503_before_any_read(self, handler_world, monkeypatch):
        """index passes the env's table name with no default (G8-D4): unset, nothing is read."""
        world, invoke = handler_world
        monkeypatch.delenv("AVX_APPROVAL_RULES_TABLE_NAME")
        resp = invoke(_iam_event())
        assert resp["statusCode"] == 503
        assert world.reads == []
        world.assert_nothing_written()

    def test_the_bounds_come_from_the_parameter_the_env_names(self, monkeypatch):
        from services.fleet_intelligence import index

        seen = []

        class _Ssm:
            def get_parameter(self, Name):
                seen.append(Name)
                return {"Parameter": {"Value": '{"max_limit_usd": 500, "max_vehicles_per_auto_move": 5}'}}

        monkeypatch.setenv("AVX_AUTO_APPROVAL_BOUNDS_PARAM",
                           "/vsa/staging/avx/fi-rebalancing/auto-approval-bounds")
        monkeypatch.setattr("boto3.client", lambda service, **kw: _Ssm() if service == "ssm" else None)
        assert index._auto_approval_bounds() == {"max_limit_usd": 500.0,
                                                 "max_vehicles_per_auto_move": 5}
        assert seen == ["/vsa/staging/avx/fi-rebalancing/auto-approval-bounds"]

    def test_no_ssm_client_is_bounds_unavailable(self, monkeypatch):
        from services.fleet_intelligence import index

        def _boom(service, **kw):
            raise RuntimeError("no region")
        monkeypatch.setenv("AVX_AUTO_APPROVAL_BOUNDS_PARAM",
                           "/vsa/staging/avx/fi-rebalancing/auto-approval-bounds")
        monkeypatch.setattr("boto3.client", _boom)
        with pytest.raises(Exception) as ei:
            index._auto_approval_bounds()
        assert type(ei.value) is _mod.BoundsUnavailable

    def test_an_unset_bounds_parameter_refuses_the_move(self, monkeypatch):
        from services.fleet_intelligence import index

        monkeypatch.delenv("AVX_AUTO_APPROVAL_BOUNDS_PARAM", raising=False)
        monkeypatch.setattr("boto3.client", lambda service, **kw: object())
        with pytest.raises(Exception) as ei:
            index._auto_approval_bounds()
        assert type(ei.value) is _mod.BoundsUnavailable


# ===========================================================================
# Sim-operator is NOT admitted by the moves route (spec D10f)
# ===========================================================================

def test_sim_operator_session_is_refused_by_the_moves_route(world):
    """The moves route admits only the AVX auto-approver, not the sim-operator.

    Must-succeed control: the auto-approver session executes the move.
    Mutation guard (P5): if the caller passes the sim-operator ARN to is_internal_caller,
    a sim-operator event becomes 200 instead of 403 and this test fails.
    """
    # Control: auto-approver can execute the move (proves world is seeded correctly).
    ctrl = world.call()  # event.userArn = _SESSION_ARN, role_arn = _ROLE_ARN
    assert ctrl["statusCode"] == 200, ctrl["json"]

    # Sim-operator session with the auto-approver role ARN: the session prefix does not
    # match the auto-approver role prefix, so is_internal_caller returns False → 403.
    sim_op_event = _iam_event(user_arn=_SIM_OP_SESSION_ARN)
    resp = world.call(event=sim_op_event)  # role_arn still defaults to _ROLE_ARN
    assert resp["statusCode"] == 403, resp["json"]
    assert "Not authorized" in resp["json"]["error"], resp["json"]
    # Only the control's move was written; sim-operator wrote nothing.
    assert len(world.moves()) == 1, world.moves()
