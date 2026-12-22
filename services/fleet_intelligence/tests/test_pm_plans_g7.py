"""test_pm_plans_g7.py — Group-7 tests for pm_plans + index.handler PM routes.

Uses FakeTable (in-memory) instead of MagicMock so stored state is inspectable.
ADP whitelist constant copied from
  adp-wt-fi-health-d/platform-foundation/source/optional/cms_ingest/
  stream_transformer/projections.py  (_PM_PLANS_WHITELIST, lines 215–226).
"""
from __future__ import annotations
import json, os, re
from botocore.exceptions import ClientError
import pytest

# ADP whitelist — cross-referenced; TestWhitelist also reads the live file.
_ADP_PROJECTIONS = os.path.join(
    os.path.expanduser("~"),
    "adp-wt-fi-health-d", "platform-foundation", "source", "optional",
    "cms_ingest", "stream_transformer", "projections.py",
)
_PM_PLANS_WHITELIST = frozenset({
    "planId", "fleetId", "taskCode", "basis", "interval",
    "appliesTo", "vehicleId", "completions",
    "createdBySub", "updatedAt", "startDate",
})


class FakeTable:
    """In-memory DDB table (pk=fleetId, sk=planId).
    query by fleetId with optional paging; get_item; put_item honouring
    attribute_not_exists(planId); update_item applying SET/REMOVE; scan → error.
    """
    def __init__(self, *, page_size: int | None = None):
        self._items: dict[tuple, dict] = {}
        self.update_calls: list[dict] = []
        self._page_size = page_size

    def _fleet_items(self, fid: str) -> list[dict]:
        return [dict(v) for v in self._items.values() if v.get("fleetId") == fid]

    def get_item(self, Key, **_kw):
        k = (Key.get("fleetId"), Key.get("planId"))
        item = self._items.get(k)
        return {"Item": dict(item)} if item else {}

    def put_item(self, Item, ConditionExpression=None, **_kw):
        k = (Item.get("fleetId"), Item.get("planId"))
        if ConditionExpression is not None and k in self._items:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": ""}},
                "PutItem",
            )
        self._items[k] = dict(Item)

    def query(self, KeyConditionExpression=None, ExclusiveStartKey=None, **_kw):
        from boto3.dynamodb.conditions import ConditionExpressionBuilder  # noqa: PLC0415
        e = ConditionExpressionBuilder().build_expression(KeyConditionExpression)
        fid = list(e.attribute_value_placeholders.values())[0]
        items = self._fleet_items(fid)
        if self._page_size is None:
            return {"Items": items}
        start = 0
        if ExclusiveStartKey:
            pid = ExclusiveStartKey.get("planId")
            start = next((i + 1 for i, x in enumerate(items) if x.get("planId") == pid), 0)
        pg = items[start : start + self._page_size]
        res: dict = {"Items": pg}
        if start + self._page_size < len(items):
            res["LastEvaluatedKey"] = {"fleetId": fid, "planId": pg[-1]["planId"]}
        return res

    def update_item(self, Key, UpdateExpression="", ConditionExpression=None,
                    ExpressionAttributeNames=None, ExpressionAttributeValues=None,
                    ReturnValues=None, **_kw):
        self.update_calls.append({"Key": Key, "UE": UpdateExpression,
            "Names": ExpressionAttributeNames, "Values": ExpressionAttributeValues})
        k = (Key.get("fleetId"), Key.get("planId"))
        if k not in self._items:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": ""}},
                "UpdateItem")
        item = dict(self._items[k])
        nm = ExpressionAttributeNames or {}
        vs = ExpressionAttributeValues or {}
        for m, rm in [(re.search(r"SET (.+?)(?:\s+REMOVE|$)", UpdateExpression), False),
                      (re.search(r"REMOVE (.+)$", UpdateExpression), True)]:
            if not m:
                continue
            for p in m.group(1).split(","):
                p = p.strip()
                if rm:
                    item.pop(nm.get(p, p.lstrip("#")), None)
                elif "=" in p:
                    n, v = [x.strip() for x in p.split("=", 1)]
                    item[nm.get(n, n.lstrip("#"))] = vs.get(v, v)
        self._items[k] = item
        return {"Attributes": dict(item)} if ReturnValues == "ALL_NEW" else {}

    def scan(self, **_kw):
        raise AssertionError("scan must never be called on the pm-plans table")


# ---------------------------------------------------------------------------
# Constants, resolver stand-in, body templates, and _decode helper
# ---------------------------------------------------------------------------
_FLEET_A = "flt-meridian-range-001"
_FLEET_B = "flt-meridian-range-002"
_VEH_A1  = "MRDN0000000000001"
_VEH_B1  = "VEH-MRDN-9001"   # fleet B vehicle — _resolve returns None for this

_CLAIMS_OP_A = {"sub": "sub-op-a", "cognito:groups": "fleet-operator",
                "custom:fleetIds": _FLEET_A}
_CLAIMS_OP_B = {"sub": "sub-op-b", "cognito:groups": "fleet-operator",
                "custom:fleetIds": _FLEET_B}
_CLAIMS_ADM  = {"sub": "sub-adm",  "cognito:groups": "platform-admin"}


def _resolve(vehicle_id: str) -> dict | None:
    """Registry stand-in: MRDN0000000000001 and MRDN0000000000002 belong to fleet A."""
    if vehicle_id in (_VEH_A1, "MRDN0000000000002"):
        return {"vehicleId": vehicle_id,
                "vin": f"MRD{vehicle_id[-4:].zfill(14)}",
                "fleetId": _FLEET_A}
    return None


_BODY_FLEET_WIDE = {
    "fleetId": _FLEET_A, "taskCode": "TIRE_ROTATION", "basis": "calendar",
    "intervalValue": 90,
    "appliesTo": {"powertrains": ["ev"], "models": None,
                  "modelYearMin": None, "modelYearMax": None, "vehicleId": None},
}
_BODY_SINGLE_VEH = {
    "fleetId": _FLEET_A, "taskCode": "BRAKE_INSPECTION", "basis": "mileage",
    "intervalValue": 15000,
    "appliesTo": {"powertrains": None, "models": None,
                  "modelYearMin": None, "modelYearMax": None, "vehicleId": _VEH_A1},
}
_BODY_COMPLETE = {
    "fleetId": _FLEET_A, "vehicleId": _VEH_A1, "completedDate": "2026-10-10",
}


def _decode(r: dict) -> tuple[int, dict]:
    status = r.get("statusCode", 200)
    body = r.get("body", r)
    return status, json.loads(body) if isinstance(body, str) else body


# ---------------------------------------------------------------------------
# 1. Stored attribute names ⊆ ADP whitelist; shape rules for fleet-wide vs
#    single-vehicle plans; interval stored, never intervalValue (G7-D4)
# ---------------------------------------------------------------------------
class TestWhitelist:
    def test_fleet_wide_keys_subset_of_whitelist(self):
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        r = pm_plans.create_plan(_CLAIMS_OP_A, _BODY_FLEET_WIDE, table, resolve_vehicle=_resolve)
        assert _decode(r)[0] == 201
        stored_keys = frozenset(list(table._items.values())[0].keys())
        extra = stored_keys - _PM_PLANS_WHITELIST
        assert not extra, f"Keys not in ADP whitelist: {extra}"

    def test_fleet_wide_has_applies_to_no_vehicle_id(self):
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        pm_plans.create_plan(_CLAIMS_OP_A, _BODY_FLEET_WIDE, table, resolve_vehicle=_resolve)
        item = list(table._items.values())[0]
        assert "appliesTo" in item
        assert "vehicleId" not in item

    def test_single_vehicle_has_vehicle_id_no_applies_to(self):
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        pm_plans.create_plan(_CLAIMS_OP_A, _BODY_SINGLE_VEH, table, resolve_vehicle=_resolve)
        item = list(table._items.values())[0]
        assert "vehicleId" in item
        assert "appliesTo" not in item

    def test_interval_stored_not_interval_value(self):
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        pm_plans.create_plan(_CLAIMS_OP_A, _BODY_FLEET_WIDE, table, resolve_vehicle=_resolve)
        item = list(table._items.values())[0]
        assert "interval" in item
        assert "intervalValue" not in item
        assert item["interval"] == _BODY_FLEET_WIDE["intervalValue"]

    def test_whitelist_matches_adp_file_if_it_exists(self):
        """When the ADP file is present, extract its frozenset keys and compare."""
        if not os.path.exists(_ADP_PROJECTIONS):
            pytest.skip("ADP repo not at expected path")
        src = open(_ADP_PROJECTIONS).read()
        m = re.search(
            r"_PM_PLANS_WHITELIST\s*:.*?frozenset\(\s*\{([^}]+)\}",
            src, re.DOTALL,
        )
        assert m, "Could not find _PM_PLANS_WHITELIST frozenset in ADP file"
        adp_set = frozenset(re.findall(r'"([^"]+)"', m.group(1)))
        assert adp_set == _PM_PLANS_WHITELIST, (
            f"whitelist drifted\n  local={sorted(_PM_PLANS_WHITELIST)}\n"
            f"  ADP  ={sorted(adp_set)}"
        )


# ---------------------------------------------------------------------------
# 2. Completion stores exactly {vehicleId, vin, completedOn, operatorSub,
#    source, recordedAt}; operatorSub = token sub even when body has completedBySub
# ---------------------------------------------------------------------------
_COMPLETION_KEYS = frozenset({"vehicleId", "vin", "completedOn",
                               "operatorSub", "source", "recordedAt"})


class TestCompletionFields:
    def _fleet_wide_plan_id(self) -> tuple[FakeTable, str]:
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        r = pm_plans.create_plan(_CLAIMS_OP_A, _BODY_FLEET_WIDE, table, resolve_vehicle=_resolve)
        return table, _decode(r)[1]["planId"]

    def test_completion_entry_has_exact_keys(self):
        from services.fleet_intelligence import pm_plans
        table, plan_id = self._fleet_wide_plan_id()
        r = pm_plans.record_completion(
            _CLAIMS_OP_A, plan_id, _BODY_COMPLETE, table, resolve_vehicle=_resolve
        )
        assert _decode(r)[0] == 200
        entry = table.update_calls[-1]["Values"][":c"][0]
        assert frozenset(entry.keys()) == _COMPLETION_KEYS, (
            f"entry keys {set(entry.keys())} != {_COMPLETION_KEYS}"
        )

    def test_operator_sub_from_token_not_body(self):
        from services.fleet_intelligence import pm_plans
        table, plan_id = self._fleet_wide_plan_id()
        body_with_spoof = {**_BODY_COMPLETE, "completedBySub": "body-sub-spoofed"}
        r = pm_plans.record_completion(
            _CLAIMS_OP_A, plan_id, body_with_spoof, table, resolve_vehicle=_resolve
        )
        assert _decode(r)[0] == 200
        entry = table.update_calls[-1]["Values"][":c"][0]
        assert entry["operatorSub"] == _CLAIMS_OP_A["sub"], (
            f"operatorSub must be token sub {_CLAIMS_OP_A['sub']!r}; "
            f"got {entry['operatorSub']!r}"
        )
        assert entry.get("operatorSub") != "body-sub-spoofed"

    def test_source_is_operator(self):
        from services.fleet_intelligence import pm_plans
        table, plan_id = self._fleet_wide_plan_id()
        r = pm_plans.record_completion(
            _CLAIMS_OP_A, plan_id, _BODY_COMPLETE, table, resolve_vehicle=_resolve
        )
        entry = table.update_calls[-1]["Values"][":c"][0]
        assert entry["source"] == "operator"

    def test_completion_has_completed_on_not_completed_date(self):
        """Stored key is completedOn (DDB name), not completedDate (API name)."""
        from services.fleet_intelligence import pm_plans
        table, plan_id = self._fleet_wide_plan_id()
        pm_plans.record_completion(
            _CLAIMS_OP_A, plan_id, _BODY_COMPLETE, table, resolve_vehicle=_resolve
        )
        entry = table.update_calls[-1]["Values"][":c"][0]
        assert "completedOn" in entry
        assert "completedDate" not in entry


# ---------------------------------------------------------------------------
# 3. Vehicle in another fleet → 400; unknown vehicle → 400; nothing written
# ---------------------------------------------------------------------------
class TestCrossFleetVehicle:
    @staticmethod
    def _resolve_b(vehicle_id: str) -> dict | None:
        if vehicle_id == _VEH_B1:
            return {"vehicleId": _VEH_B1, "vin": "MRDB000000000001",
                    "fleetId": _FLEET_B}
        return None

    def test_create_single_vehicle_wrong_fleet_is_400(self):
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        body = {**_BODY_SINGLE_VEH, "appliesTo": {
            "powertrains": None, "models": None,
            "modelYearMin": None, "modelYearMax": None, "vehicleId": _VEH_B1,
        }}
        r = pm_plans.create_plan(_CLAIMS_OP_A, body, table,
                                  resolve_vehicle=self._resolve_b)
        assert _decode(r)[0] == 400

    def test_create_nothing_written_on_cross_fleet_400(self):
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        body = {**_BODY_SINGLE_VEH, "appliesTo": {
            "powertrains": None, "models": None,
            "modelYearMin": None, "modelYearMax": None, "vehicleId": _VEH_B1,
        }}
        pm_plans.create_plan(_CLAIMS_OP_A, body, table, resolve_vehicle=self._resolve_b)
        assert not table._items, "no item written after 400"

    def test_completion_cross_fleet_vehicle_is_400(self):
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        r0 = pm_plans.create_plan(_CLAIMS_OP_A, _BODY_FLEET_WIDE, table,
                                   resolve_vehicle=_resolve)
        plan_id = _decode(r0)[1]["planId"]
        complete_body = {"fleetId": _FLEET_A, "vehicleId": _VEH_B1,
                         "completedDate": "2026-10-10"}
        r = pm_plans.record_completion(
            _CLAIMS_OP_A, plan_id, complete_body, table,
            resolve_vehicle=self._resolve_b,
        )
        assert _decode(r)[0] == 400

    def test_completion_nothing_written_on_cross_fleet_400(self):
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        r0 = pm_plans.create_plan(_CLAIMS_OP_A, _BODY_FLEET_WIDE, table,
                                   resolve_vehicle=_resolve)
        plan_id = _decode(r0)[1]["planId"]
        complete_body = {"fleetId": _FLEET_A, "vehicleId": _VEH_B1,
                         "completedDate": "2026-10-10"}
        pm_plans.record_completion(_CLAIMS_OP_A, plan_id, complete_body,
                                    table, resolve_vehicle=self._resolve_b)
        assert not table.update_calls, "update_item must not be called after 400"

    def test_unknown_vehicle_create_is_400(self):
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        body = {**_BODY_SINGLE_VEH, "appliesTo": {
            "powertrains": None, "models": None,
            "modelYearMin": None, "modelYearMax": None, "vehicleId": "VEH-UNKWN-9999",
        }}
        r = pm_plans.create_plan(_CLAIMS_OP_A, body, table,
                                  resolve_vehicle=lambda _: None)
        assert _decode(r)[0] == 400

    # --- two-fleet caller (A+B): B vehicle must still be refused on an A plan ---
    _CLAIMS_OP_AB = {"sub": "sub-op-ab", "cognito:groups": "fleet-operator",
                     "custom:fleetIds": f"{_FLEET_A},{_FLEET_B}"}

    @staticmethod
    def _resolve_ab(vehicle_id: str) -> dict | None:
        """Resolver that knows VEH_A1 (fleet A) and VEH_B1 (fleet B)."""
        if vehicle_id == _VEH_A1:
            return {"vehicleId": _VEH_A1, "vin": "MRDA000000000001", "fleetId": _FLEET_A}
        if vehicle_id == _VEH_B1:
            return {"vehicleId": _VEH_B1, "vin": "MRDB000000000001", "fleetId": _FLEET_B}
        return None

    def test_two_fleet_create_b_vehicle_in_a_plan_is_400(self):
        """C1: two-fleet operator (A+B) creates in fleet A naming B's vehicle → 400, nothing written."""
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        body = {**_BODY_SINGLE_VEH, "appliesTo": {
            "powertrains": None, "models": None,
            "modelYearMin": None, "modelYearMax": None, "vehicleId": _VEH_B1,
        }}
        r = pm_plans.create_plan(self._CLAIMS_OP_AB, body, table,
                                  resolve_vehicle=self._resolve_ab)
        assert _decode(r)[0] == 400, "B vehicle in A plan must be 400 for two-fleet caller"
        assert not table._items, "nothing must be written after 400"

    def test_two_fleet_edit_b_vehicle_in_a_plan_is_400(self):
        """C1: two-fleet operator (A+B) edits fleet-A plan to assign B's vehicle → 400."""
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        r0 = pm_plans.create_plan(self._CLAIMS_OP_AB, _BODY_FLEET_WIDE, table,
                                   resolve_vehicle=self._resolve_ab)
        plan_id = _decode(r0)[1]["planId"]
        r = pm_plans.update_plan(
            self._CLAIMS_OP_AB, plan_id, _FLEET_A,
            {"appliesTo": {"vehicleId": _VEH_B1, "powertrains": None,
                           "models": None, "modelYearMin": None, "modelYearMax": None}},
            table, resolve_vehicle=self._resolve_ab,
        )
        assert _decode(r)[0] == 400, "edit to B vehicle in A plan must be 400"

    def test_two_fleet_completion_b_vehicle_on_a_plan_is_400(self):
        """C1: two-fleet operator (A+B) records completion on A plan naming B's vehicle → 400."""
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        r0 = pm_plans.create_plan(self._CLAIMS_OP_AB, _BODY_FLEET_WIDE, table,
                                   resolve_vehicle=self._resolve_ab)
        plan_id = _decode(r0)[1]["planId"]
        r = pm_plans.record_completion(
            self._CLAIMS_OP_AB, plan_id,
            {"fleetId": _FLEET_A, "vehicleId": _VEH_B1, "completedDate": "2026-10-10"},
            table, resolve_vehicle=self._resolve_ab,
        )
        assert _decode(r)[0] == 400, "completion for B vehicle on A plan must be 400"
        assert not table.update_calls, "update_item must not be called after 400"


# ---------------------------------------------------------------------------
# 4. update_plan: REMOVE appliesTo on switch to single-vehicle; taskCode/basis
#    in body → 400; duplicate task+scope → 409; non-existent plan → 404
# ---------------------------------------------------------------------------
class TestUpdateSemantics:
    def _fleet_wide_plan(self) -> tuple[FakeTable, str]:
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        r = pm_plans.create_plan(_CLAIMS_OP_A, _BODY_FLEET_WIDE, table,
                                  resolve_vehicle=_resolve)
        return table, _decode(r)[1]["planId"]

    def test_switch_to_single_vehicle_removes_applies_to(self):
        from services.fleet_intelligence import pm_plans
        table, plan_id = self._fleet_wide_plan()
        r = pm_plans.update_plan(
            _CLAIMS_OP_A, plan_id, _FLEET_A,
            {"appliesTo": {"vehicleId": _VEH_A1, "powertrains": None,
                           "models": None, "modelYearMin": None, "modelYearMax": None}},
            table, resolve_vehicle=_resolve,
        )
        assert _decode(r)[0] == 200
        stored = list(table._items.values())[0]
        assert "vehicleId" in stored
        assert "appliesTo" not in stored, "REMOVE appliesTo must fire on switch to single-vehicle"

    def test_task_code_in_update_body_is_400(self):
        from services.fleet_intelligence import pm_plans
        table, plan_id = self._fleet_wide_plan()
        r = pm_plans.update_plan(_CLAIMS_OP_A, plan_id, _FLEET_A,
                                  {"taskCode": "OIL_CHANGE"}, table,
                                  resolve_vehicle=_resolve)
        assert _decode(r)[0] == 400

    def test_basis_in_update_body_is_400(self):
        from services.fleet_intelligence import pm_plans
        table, plan_id = self._fleet_wide_plan()
        r = pm_plans.update_plan(_CLAIMS_OP_A, plan_id, _FLEET_A,
                                  {"basis": "mileage"}, table,
                                  resolve_vehicle=_resolve)
        assert _decode(r)[0] == 400

    def test_update_to_duplicate_scope_is_409(self):
        """Update plan 2 so its scope matches plan 1 (same task) → 409."""
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        # plan 1: TIRE_ROTATION fleet-wide (powertrains=ev)
        pm_plans.create_plan(_CLAIMS_OP_A, _BODY_FLEET_WIDE, table, resolve_vehicle=_resolve)
        # plan 2: TIRE_ROTATION single-vehicle
        r2 = pm_plans.create_plan(_CLAIMS_OP_A, {**_BODY_FLEET_WIDE, "appliesTo": {
            "vehicleId": _VEH_A1, "powertrains": None, "models": None,
            "modelYearMin": None, "modelYearMax": None}}, table, resolve_vehicle=_resolve)
        plan2_id = _decode(r2)[1]["planId"]
        # Try to switch plan 2 back to the same fleet-wide scope as plan 1
        r = pm_plans.update_plan(_CLAIMS_OP_A, plan2_id, _FLEET_A,
                                  {"appliesTo": _BODY_FLEET_WIDE["appliesTo"]},
                                  table, resolve_vehicle=_resolve)
        assert _decode(r)[0] == 409

    def test_update_condition_requires_plan_to_exist(self):
        """ConditionExpression must make update return 404 for missing plan."""
        from services.fleet_intelligence import pm_plans
        table = FakeTable()  # empty — no plans
        r = pm_plans.update_plan(_CLAIMS_OP_A, "plan-no-such-plan", _FLEET_A,
                                  {"intervalValue": 180}, table,
                                  resolve_vehicle=_resolve)
        assert _decode(r)[0] == 404


# ---------------------------------------------------------------------------
# 5. Duplicate create → 409; different scope same task → 201
# ---------------------------------------------------------------------------
class TestDuplicateCreate:
    def test_second_identical_create_is_409(self):
        """The FakeTable ConditionExpression on planId fires on the real duplicate path."""
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        r1 = pm_plans.create_plan(_CLAIMS_OP_A, _BODY_FLEET_WIDE, table, resolve_vehicle=_resolve)
        assert _decode(r1)[0] == 201
        r2 = pm_plans.create_plan(_CLAIMS_OP_A, _BODY_FLEET_WIDE, table, resolve_vehicle=_resolve)
        assert _decode(r2)[0] == 409, "second identical create must be 409"
        assert len(table._items) == 1, "only one item stored after duplicate 409"

    def test_different_scope_same_task_is_201(self):
        """Same task, different scope → distinct plan → 201."""
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        r1 = pm_plans.create_plan(_CLAIMS_OP_A, _BODY_FLEET_WIDE, table, resolve_vehicle=_resolve)
        assert _decode(r1)[0] == 201
        body2 = {**_BODY_FLEET_WIDE, "appliesTo": {
            "vehicleId": _VEH_A1, "powertrains": None, "models": None,
            "modelYearMin": None, "modelYearMax": None,
        }}
        r2 = pm_plans.create_plan(_CLAIMS_OP_A, body2, table, resolve_vehicle=_resolve)
        assert _decode(r2)[0] == 201, "different scope for same task must be 201"
        assert len(table._items) == 2

    def test_fake_table_condition_raises_conditional_check_failed(self):
        """FakeTable.put_item raises ConditionalCheckFailedException on duplicate planId."""
        from boto3.dynamodb.conditions import Attr  # noqa: PLC0415
        table = FakeTable()
        item = {"fleetId": _FLEET_A, "planId": "plan-dup-check", "taskCode": "OIL_CHANGE"}
        table.put_item(Item=item, ConditionExpression=Attr("planId").not_exists())
        with pytest.raises(ClientError) as exc_info:
            table.put_item(Item=item, ConditionExpression=Attr("planId").not_exists())
        assert exc_info.value.response["Error"]["Code"] == "ConditionalCheckFailedException"


# ---------------------------------------------------------------------------
# 6. list_plans: query only (scan raises), pages through 3 pages,
#    vehicleId filter keeps that vehicle's single-vehicle plans + fleet-wide
# ---------------------------------------------------------------------------
class TestListPlansPaging:
    _TASK_CODES = ["TIRE_ROTATION", "BRAKE_INSPECTION", "SCHEDULED_MAINTENANCE",
                   "HV_BATTERY_CHECK", "CABIN_FILTER", "OIL_CHANGE"]

    def _make_plans(self, table: FakeTable, count: int) -> list[str]:
        from services.fleet_intelligence import pm_plans
        plan_ids = []
        for i in range(count):
            body = {**_BODY_FLEET_WIDE,
                    "taskCode": self._TASK_CODES[i % len(self._TASK_CODES)],
                    "appliesTo": {**_BODY_FLEET_WIDE["appliesTo"],
                                  "modelYearMin": 2020 + i}}
            r = pm_plans.create_plan(_CLAIMS_OP_A, body, table, resolve_vehicle=_resolve)
            plan_ids.append(_decode(r)[1]["planId"])
        return plan_ids

    def test_query_only_scan_never_called(self):
        """scan raises AssertionError; list_plans must not call it."""
        from services.fleet_intelligence import pm_plans
        table = FakeTable(page_size=10)
        self._make_plans(table, 3)
        pm_plans.list_plans(_CLAIMS_ADM, _FLEET_A, table)  # must not raise

    def test_pages_through_three_pages(self):
        """With page_size=2 and 6 plans, list_plans must page through all 3 pages."""
        from services.fleet_intelligence import pm_plans
        table = FakeTable(page_size=2)
        plan_ids = self._make_plans(table, 6)
        r = pm_plans.list_plans(_CLAIMS_ADM, _FLEET_A, table)
        status, body = _decode(r)
        assert status == 200
        returned_ids = {p["planId"] for p in body["data"]}
        assert returned_ids == set(plan_ids), (
            "list_plans must return all 6 plans across 3 pages of 2"
        )

    def test_vehicle_id_filter_excludes_other_vehicle_single_plans(self):
        """vehicleId filter: VEH_A1's plan + fleet-wide yes; MRDN0000000000002's plan no."""
        from services.fleet_intelligence import pm_plans
        table = FakeTable()
        # Fleet-wide plan
        pm_plans.create_plan(_CLAIMS_OP_A, _BODY_FLEET_WIDE, table, resolve_vehicle=_resolve)
        # Single-vehicle plan for VEH_A1
        pm_plans.create_plan(_CLAIMS_OP_A, _BODY_SINGLE_VEH, table, resolve_vehicle=_resolve)
        # Single-vehicle plan for MRDN0000000000002
        body_veh2 = {**_BODY_SINGLE_VEH, "taskCode": "CABIN_FILTER",
                     "appliesTo": {**_BODY_SINGLE_VEH["appliesTo"],
                                   "vehicleId": "MRDN0000000000002"}}
        pm_plans.create_plan(_CLAIMS_OP_A, body_veh2, table, resolve_vehicle=_resolve)
        r = pm_plans.list_plans(_CLAIMS_ADM, _FLEET_A, table, vehicle_id=_VEH_A1)
        status, body = _decode(r)
        assert status == 200
        applies_to_vids = [p["appliesTo"]["vehicleId"] for p in body["data"]]
        # fleet-wide (None) and VEH_A1's plan must be included
        assert None in applies_to_vids or _VEH_A1 in applies_to_vids
        # MRDN0000000000002's plan must be excluded
        assert "MRDN0000000000002" not in applies_to_vids, (
            "another vehicle's single-vehicle plan must not appear"
        )


# ---------------------------------------------------------------------------
# 7. Through index.handler with _pm_plans_table and _pm_vehicle_resolver patched
# ---------------------------------------------------------------------------
_PM_PLANS_TABLE_NAME = "cms-test-pm-plans"
_PLANS_RES    = "/api/v1/fleet-intelligence/pm/plans"
_PLAN_RES     = "/api/v1/fleet-intelligence/pm/plans/{planId}"
_COMPLETE_RES = "/api/v1/fleet-intelligence/pm/plans/{planId}/complete"


def _h_event(method: str, resource: str, body: dict | None = None,
             qs: dict | None = None, params: dict | None = None,
             claims: dict | None = None) -> dict:
    return {
        "httpMethod": method, "resource": resource,
        "pathParameters": params or {}, "queryStringParameters": qs or {},
        "body": json.dumps(body) if body else None,
        "requestContext": {"authorizer": {"claims": claims or _CLAIMS_ADM}},
    }


@pytest.fixture()
def _fi(monkeypatch):
    from services.fleet_intelligence import index
    fake = FakeTable()
    monkeypatch.setenv("PM_PLANS_TABLE_NAME", _PM_PLANS_TABLE_NAME)
    monkeypatch.setattr(index, "_pm_vehicle_resolver", _resolve)
    monkeypatch.setattr(index, "_pm_plans_table", lambda: fake)
    return fake


class TestIndexHandlerPMPlans:
    def test_post_creates_plan(self, _fi):
        from services.fleet_intelligence import index
        ev = _h_event("POST", _PLANS_RES, body=_BODY_FLEET_WIDE, claims=_CLAIMS_OP_A)
        r = index.handler(ev, {})
        status, body = _decode(r)
        assert status == 201
        assert "planId" in body

    def test_get_lists_plans(self, _fi):
        from services.fleet_intelligence import index
        index.handler(_h_event("POST", _PLANS_RES, body=_BODY_FLEET_WIDE,
                                claims=_CLAIMS_OP_A), {})
        r = index.handler(_h_event("GET", _PLANS_RES,
                                    qs={"fleetId": _FLEET_A},
                                    claims=_CLAIMS_ADM), {})
        status, body = _decode(r)
        assert status == 200
        assert len(body["data"]) == 1

    def test_put_updates_plan(self, _fi):
        from services.fleet_intelligence import index
        _, post_body = _decode(index.handler(
            _h_event("POST", _PLANS_RES, body=_BODY_FLEET_WIDE, claims=_CLAIMS_OP_A), {}
        ))
        plan_id = post_body["planId"]
        r = index.handler(_h_event("PUT", _PLAN_RES, body={"intervalValue": 60},
                                    qs={"fleetId": _FLEET_A},
                                    params={"planId": plan_id},
                                    claims=_CLAIMS_OP_A), {})
        assert _decode(r)[0] == 200

    def test_post_complete_records_completion(self, _fi):
        from services.fleet_intelligence import index
        _, post_body = _decode(index.handler(
            _h_event("POST", _PLANS_RES, body=_BODY_FLEET_WIDE, claims=_CLAIMS_OP_A), {}
        ))
        plan_id = post_body["planId"]
        r = index.handler(_h_event("POST", _COMPLETE_RES,
                                    body={**_BODY_COMPLETE, "fleetId": _FLEET_A},
                                    params={"planId": plan_id},
                                    claims=_CLAIMS_OP_A), {})
        assert _decode(r)[0] == 200

    def test_operator_b_gets_403_on_post_nothing_written(self, _fi):
        from services.fleet_intelligence import index
        r = index.handler(_h_event("POST", _PLANS_RES, body=_BODY_FLEET_WIDE,
                                    claims=_CLAIMS_OP_B), {})
        assert _decode(r)[0] == 403
        assert not _fi._items, "nothing written after 403"

    def test_operator_b_gets_403_on_put_nothing_changed(self, _fi):
        from services.fleet_intelligence import index
        _, post_body = _decode(index.handler(
            _h_event("POST", _PLANS_RES, body=_BODY_FLEET_WIDE, claims=_CLAIMS_OP_A), {}
        ))
        plan_id = post_body["planId"]
        r = index.handler(_h_event("PUT", _PLAN_RES, body={"intervalValue": 60},
                                    qs={"fleetId": _FLEET_A},
                                    params={"planId": plan_id},
                                    claims=_CLAIMS_OP_B), {})
        assert _decode(r)[0] == 403
        assert not _fi.update_calls, "update_item must not be called after 403"
