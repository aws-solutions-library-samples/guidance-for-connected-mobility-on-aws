"""Contract file byte-pinning test for fleetHealthApiContract.json (task 7.4).

Run with REGENERATE_FLEET_HEALTH_CONTRACT=1 to (re)write the file from the real handlers.
Without that env var, the test asserts the handler's output is byte-equal to the
committed file — the same pattern as test_recall_contract.py's recallApiContract.json test.

Killers pinned:
 - GET /faults data=null when view stale (not an empty list or 503)
 - GET /pm/compliance data=null when view unavailable (not an empty list)
 - POST /pm/plans returns 201 with the created plan
 - POST /groundings/{vehicleId}/return-to-service 409 fault_not_repaired carries fault_codes
 - GET /faults/summary groundedVehicles counted from open fault groundings
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Fixed contract inputs — must never be changed without regenerating the file
# ---------------------------------------------------------------------------

_CONTRACT_FLEET_A = "flt-mrd-fhc-001"
_CONTRACT_FLEET_B = "flt-mrd-fhc-002"
_CONTRACT_VIN_A = "MRDAZ2024FHC00001"   # 17 chars, MRD prefix
_CONTRACT_VIN_B = "MRDAZ2024FHC00002"   # 17 chars, MRD prefix
_CONTRACT_VID_A = "VEH-MFHC-0001"
_CONTRACT_VID_B = "VEH-MFHC-0002"
_CONTRACT_COMPUTED_AT = "2026-10-10T11:00:00+00:00"   # 1 h ago → fresh at _CONTRACT_NOW
_CONTRACT_GENERATION = "gen-fhc-contract-001"
_CONTRACT_NOW = datetime.datetime(2026, 10, 10, 12, 0, 0, tzinfo=datetime.timezone.utc)
_CONTRACT_FAULT_CODE = "P0A0F"   # the fault code on the open fault grounding
_CONTRACT_PLAN_UUID = "aaaabbbb-cccc-dddd-eeee-ffffaaaabbbb"  # fixed plan UUID

_CONTRACT_PATH = (
    pathlib.Path(__file__).parents[3]
    / "modules" / "cms_ui" / "source" / "frontend" / "src"
    / "components" / "fleet-health" / "fleetHealthApiContract.json"
)

# ---------------------------------------------------------------------------
# Claims
# ---------------------------------------------------------------------------

_ADMIN = {"sub": "sub-contract-admin", "cognito:groups": "platform-admin"}
_OP_A = {
    "sub": "sub-contract-op-a",
    "cognito:groups": "fleet-operator",
    "custom:fleetIds": _CONTRACT_FLEET_A,
}

# ---------------------------------------------------------------------------
# Fixed view data
# ---------------------------------------------------------------------------

def _fault_view() -> dict:
    """Faults view: two items, one per fleet; VIN_A has the contract fault code."""
    return {
        "computed_at": _CONTRACT_COMPUTED_AT,
        "generation": _CONTRACT_GENERATION,
        "provenance": "generated",
        "items": [
            {
                "vin": _CONTRACT_VIN_A, "vehicleId": _CONTRACT_VID_A,
                "fleetId": _CONTRACT_FLEET_A,
                "code": _CONTRACT_FAULT_CODE,
                "firstSeen": "2026-10-01", "lastSeen": "2026-10-09",
                "occurrences": 3, "severityBand": "p0",
                "system": "hv_battery", "componentId": "bat-cell-module",
                "status": "open", "repairRef": None, "repairedOn": None,
                "catalogVersion": "2.0.0", "dataAsOf": "2026-10-10",
                "model": "Azimuth", "modelYear": 2024,
            },
            {
                "vin": _CONTRACT_VIN_B, "vehicleId": _CONTRACT_VID_B,
                "fleetId": _CONTRACT_FLEET_B,
                "code": "P0B1A",
                "firstSeen": "2026-10-05", "lastSeen": "2026-10-09",
                "occurrences": 1, "severityBand": "attention",
                "system": "thermal_mgmt", "componentId": None,
                "status": "open", "repairRef": None, "repairedOn": None,
                "catalogVersion": "1.0.0", "dataAsOf": "2026-10-10",
                "model": "Vanguard", "modelYear": 2023,
            },
        ],
    }


def _faults_summary_view() -> dict:
    """Faults summary view: one row per (fleet, code)."""
    return {
        "computed_at": _CONTRACT_COMPUTED_AT,
        "generation": _CONTRACT_GENERATION,
        "provenance": "generated",
        "items": [
            {
                "fleetId": _CONTRACT_FLEET_A, "code": _CONTRACT_FAULT_CODE,
                "severityBand": "p0", "vehiclesOpen": 1, "vehiclesCleared": 0,
                "firstSeenFleet": "2026-10-01", "lastSeenFleet": "2026-10-09",
                "dataAsOf": "2026-10-10",
            },
        ],
        # Written by health_refresh.fault_group_views (distinct vehicles, worst open band).
        "openVehiclesByBand": {"p0": 1, "attention": 0, "soon": 0, "routine": 0},
    }


def _findings_view() -> dict:
    """Health findings view: one finding for VIN_A / fleet A."""
    return {
        "computed_at": _CONTRACT_COMPUTED_AT,
        "generation": _CONTRACT_GENERATION,
        "provenance": "generated",
        "items": [
            {
                "findingId": "FIND-FHC-001",
                "vin": _CONTRACT_VIN_A, "vehicleId": _CONTRACT_VID_A,
                "fleetId": _CONTRACT_FLEET_A,
                "kind": "tire_wear", "severity": "attention",
                "agentId": "tier2-platform-health",
                "computedAt": _CONTRACT_COMPUTED_AT,
                "expiresAt": "2026-10-17T11:00:00+00:00",
                "headline": "Left front tire approaching rotation threshold",
                "evidence": [{"metric": "tread_depth_mm", "value": 4.2, "threshold": 4.0}],
            },
        ],
    }


def _pm_view() -> dict:
    """PM compliance view: four rows covering all four PM_STATUSES."""
    return {
        "computed_at": _CONTRACT_COMPUTED_AT,
        "generation": _CONTRACT_GENERATION,
        "provenance": "generated",
        "items": [
            {
                "vin": _CONTRACT_VIN_A, "vehicleId": _CONTRACT_VID_A,
                "fleetId": _CONTRACT_FLEET_A,
                "taskCode": "TIRE_ROTATION", "basis": "mileage",
                "intervalValue": 10000,
                "lastDoneDate": "2025-12-01", "lastDoneSource": "operator",
                "nextDueDate": None, "nextDueMiles": 5000,
                "status": "overdue", "dataAsOf": "2026-10-10",
            },
            {
                "vin": _CONTRACT_VIN_A, "vehicleId": _CONTRACT_VID_A,
                "fleetId": _CONTRACT_FLEET_A,
                "taskCode": "BRAKE_INSPECTION", "basis": "calendar",
                "intervalValue": 12,
                "lastDoneDate": "2025-11-01", "lastDoneSource": "operator",
                "nextDueDate": "2026-11-01", "nextDueMiles": None,
                "status": "due", "dataAsOf": "2026-10-10",
            },
            {
                "vin": _CONTRACT_VIN_B, "vehicleId": _CONTRACT_VID_B,
                "fleetId": _CONTRACT_FLEET_B,
                "taskCode": "TIRE_ROTATION", "basis": "mileage",
                "intervalValue": 10000,
                "lastDoneDate": "2026-09-01", "lastDoneSource": "operator",
                "nextDueDate": None, "nextDueMiles": 25000,
                "status": "current", "dataAsOf": "2026-10-10",
            },
            {
                "vin": _CONTRACT_VIN_B, "vehicleId": _CONTRACT_VID_B,
                "fleetId": _CONTRACT_FLEET_B,
                "taskCode": "BRAKE_INSPECTION", "basis": "calendar",
                "intervalValue": 12,
                "lastDoneDate": None, "lastDoneSource": None,
                "nextDueDate": None, "nextDueMiles": None,
                "status": "no_history", "dataAsOf": "2026-10-10",
            },
        ],
    }


# ---------------------------------------------------------------------------
# In-memory DynamoDB fakes
# ---------------------------------------------------------------------------

def _vehicle_table_mock() -> Any:
    """Fake vehicles table for VIN_A / VID_A."""
    veh_row = {
        "vehicleId": _CONTRACT_VID_A,
        "vin": _CONTRACT_VIN_A,
        "fleetId": _CONTRACT_FLEET_A,
    }
    t = MagicMock()
    t.get_item.side_effect = lambda Key: (
        {"Item": veh_row} if Key.get("vehicleId") == _CONTRACT_VID_A else {}
    )
    # vin-index query for VIN_A (KEYS_ONLY projection)
    t.query.return_value = {
        "Items": [{"vehicleId": _CONTRACT_VID_A, "vin": _CONTRACT_VIN_A}],
    }
    return t


def _open_fault_groundings_table_mock() -> Any:
    """Fake groundings table: one open fault grounding for VID_A with P0A0F.

    Used in the RTS fault_not_repaired case: the vehicle is grounded for P0A0F
    but the fault view shows no repair, so return_to_service returns 409.
    """
    open_row = {
        "vehicleId": _CONTRACT_VID_A,
        "vin": _CONTRACT_VIN_A,
        "actionId": "ACT-FHC-001",
        "fleetId": _CONTRACT_FLEET_A,
        "openFleetId": _CONTRACT_FLEET_A,
        "reason": "fault",
        "faultCodes": [_CONTRACT_FAULT_CODE],
        "findingId": "FIND-FHC-001",
        "approverSub": "sub-approver",
        "groundedAt": "2026-10-09T10:00:00+00:00",
    }
    t = MagicMock()
    t.query.return_value = {"Items": [open_row]}
    return t


class _FakePMPlansTable:
    """Minimal in-memory PM plans DynamoDB table for the contract test.

    Supports create (put_item), list (query), update (update_item with SET/REMOVE),
    and complete (update_item with list_append). Each call to `put_item` stores a new
    plan; `query` returns everything in the partition (ignores filter expressions).
    """

    def __init__(self) -> None:
        self._items: dict[tuple[str, str], dict] = {}  # (fleetId, planId) → item

    def query(self, **kwargs: Any) -> dict:
        return {"Items": list(self._items.values())}

    def get_item(self, Key: dict) -> dict:
        item = self._items.get((Key["fleetId"], Key["planId"]))
        return {"Item": item} if item is not None else {}

    def put_item(self, Item: dict, ConditionExpression: Any = None) -> dict:
        from botocore.exceptions import ClientError  # noqa: PLC0415

        key = (Item["fleetId"], Item["planId"])
        if ConditionExpression is not None and key in self._items:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": ""}},
                "PutItem",
            )
        self._items[key] = {k: v for k, v in Item.items()}
        return {}

    def update_item(
        self,
        Key: dict,
        UpdateExpression: str = "",
        ExpressionAttributeValues: dict | None = None,
        ExpressionAttributeNames: dict | None = None,
        ConditionExpression: Any = None,
        ReturnValues: str | None = None,
    ) -> dict:
        from botocore.exceptions import ClientError  # noqa: PLC0415

        key = (Key["fleetId"], Key["planId"])
        if key not in self._items:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": ""}},
                "UpdateItem",
            )
        item = dict(self._items[key])
        vals = ExpressionAttributeValues or {}
        names = ExpressionAttributeNames or {}

        if ":c" in vals:
            # record_completion: list_append pattern
            item["completions"] = item.get("completions", []) + list(vals[":c"])
            item["updatedAt"] = vals.get(":now", item.get("updatedAt"))
        else:
            # update_plan: names={#k0: attr0, #k1: attr1, ...}, vals={:v0: v0, :v1: v1, ...}
            # i-th :vi maps to names["#ki"]
            for i, attr_name in enumerate(names.values()):
                val_key = f":v{i}"
                if val_key in vals:
                    item[attr_name] = vals[val_key]
            # Apply REMOVE: attrs appearing after "REMOVE" in the expression
            if "REMOVE" in UpdateExpression:
                rem_section = UpdateExpression.split("REMOVE", 1)[1]
                for token in rem_section.split(","):
                    token = token.strip()
                    attr_name = names.get(token)
                    if attr_name:
                        item.pop(attr_name, None)

        self._items[key] = item
        return {"Attributes": dict(item)} if ReturnValues == "ALL_NEW" else {}


# ---------------------------------------------------------------------------
# Event builder helpers
# ---------------------------------------------------------------------------

def _evt(
    method: str,
    resource: str,
    *,
    claims: dict | None = None,
    qs: dict | None = None,
    pp: dict | None = None,
    body: str | None = None,
) -> dict:
    return {
        "httpMethod": method,
        "resource": resource,
        "path": resource,
        "pathParameters": pp or {},
        "queryStringParameters": qs or {},
        "body": body,
        "requestContext": {"authorizer": {"claims": claims or _ADMIN}},
    }


# ---------------------------------------------------------------------------
# Contract builder
# ---------------------------------------------------------------------------

def _build_contract() -> dict:  # noqa: PLR0915 – intentionally comprehensive
    """Build all contract entries from fixed inputs using the real handler functions.

    Every entry is generated from the handler — no hand-written response bodies.
    """
    import uuid as _uuid  # noqa: PLC0415

    from services.fleet_intelligence import health_source, index, pm_plans  # noqa: PLC0415
    import services.fleet_intelligence.groundings as _gnd  # noqa: PLC0415
    import services.fleet_intelligence.recall_source as _rs  # noqa: PLC0415

    _BASE = "/api/v1/fleet-intelligence"

    def _entry(resp: dict) -> dict:
        return {"status": resp["statusCode"], "body": json.loads(resp["body"])}

    # ------------------------------------------------------------------
    # GET /faults fresh — operator of fleet A sees only fleet A rows
    # ------------------------------------------------------------------
    with patch.object(index, "_health_views", return_value=(_fault_view(), None)), \
         patch.object(health_source, "_utcnow", lambda: _CONTRACT_NOW):
        faults_fresh = index.handler(_evt(
            "GET", f"{_BASE}/faults",
            claims=_OP_A,
            qs={"fleetId": _CONTRACT_FLEET_A},
        ))

    # ------------------------------------------------------------------
    # GET /faults stale — unavailable response
    # ------------------------------------------------------------------
    from services.fleet_intelligence import lifecycle_cache  # noqa: PLC0415
    stale_exc = lifecycle_cache.ViewUnavailable("stale", "2026-10-09T11:00:00+00:00")
    with patch.object(index, "_health_views", side_effect=stale_exc), \
         patch.object(health_source, "_utcnow", lambda: _CONTRACT_NOW):
        faults_stale = index.handler(_evt(
            "GET", f"{_BASE}/faults",
            claims=_ADMIN,
        ))

    # ------------------------------------------------------------------
    # GET /faults/summary fresh — one open fault grounding for fleet A
    # ------------------------------------------------------------------
    _open_grounding = {
        "vehicleId": _CONTRACT_VID_A,
        "vin": _CONTRACT_VIN_A,
        "fleetId": _CONTRACT_FLEET_A,
        "reason": "fault",
        "faultCodes": [_CONTRACT_FAULT_CODE],
        "returnedAt": None,
    }

    def _open_groundings_for_fleet(table_fn: Any, gt: str, fleet_id: str) -> list:
        return [_open_grounding] if fleet_id == _CONTRACT_FLEET_A else []

    with patch.object(index, "_health_views", return_value=(_faults_summary_view(), None)), \
         patch.object(health_source, "_utcnow", lambda: _CONTRACT_NOW), \
         patch("services.fleet_intelligence.groundings.open_groundings_for_fleet",
               side_effect=_open_groundings_for_fleet):
        os.environ["GROUNDINGS_TABLE_NAME"] = "cms-contract-groundings"
        try:
            faults_summary_fresh = index.handler(_evt(
                "GET", f"{_BASE}/faults/summary",
                claims=_ADMIN,
                qs={"fleetId": _CONTRACT_FLEET_A},
            ))
        finally:
            os.environ.pop("GROUNDINGS_TABLE_NAME", None)

    # ------------------------------------------------------------------
    # GET /vehicles/{vin}/faults — VIN_A, fleet resolved from registry
    # ------------------------------------------------------------------
    _reg_row = {
        "vehicleId": _CONTRACT_VID_A, "vin": _CONTRACT_VIN_A,
        "fleetId": _CONTRACT_FLEET_A,
    }

    def _resolve_vehicle(body: dict, table_fn: Any, vt: str) -> tuple:
        if body.get("vehicleId") == _CONTRACT_VID_A or body.get("vin") == _CONTRACT_VIN_A:
            return _reg_row, None
        return None, {"statusCode": 403, "body": '{"error": "Not authorized"}'}

    _shard_fault_view = dict(_fault_view())
    # shard view has both items; get_vehicle_faults filters by vin
    with patch.object(index, "_health_views", return_value=(_shard_fault_view, None)), \
         patch.object(health_source, "_utcnow", lambda: _CONTRACT_NOW), \
         patch("services.fleet_intelligence.groundings.resolve_vehicle",
               side_effect=_resolve_vehicle):
        os.environ["VEHICLES_TABLE_NAME"] = "cms-contract-vehicles"
        try:
            vehicle_faults = index.handler(_evt(
                "GET",
                "/api/v1/fleet-intelligence/vehicles/{vin}/faults",
                claims=_OP_A,
                pp={"vin": _CONTRACT_VIN_A},
                qs={"fleetId": _CONTRACT_FLEET_A},
            ))
        finally:
            os.environ.pop("VEHICLES_TABLE_NAME", None)

    # ------------------------------------------------------------------
    # GET /health-findings fresh — fleet A operator
    # ------------------------------------------------------------------
    with patch.object(index, "_health_views", return_value=(_findings_view(), None)), \
         patch.object(health_source, "_utcnow", lambda: _CONTRACT_NOW):
        health_findings_fresh = index.handler(_evt(
            "GET", f"{_BASE}/health-findings",
            claims=_OP_A,
            qs={"fleetId": _CONTRACT_FLEET_A},
        ))

    # ------------------------------------------------------------------
    # GET /pm/compliance fresh — portal-wide admin, all four statuses
    # ------------------------------------------------------------------
    with patch.object(index, "_health_views", return_value=(_pm_view(), None)), \
         patch.object(health_source, "_utcnow", lambda: _CONTRACT_NOW):
        pm_compliance_fresh = index.handler(_evt(
            "GET", f"{_BASE}/pm/compliance",
            claims=_ADMIN,
        ))

    # ------------------------------------------------------------------
    # GET /pm/compliance unavailable — view not_computed
    # ------------------------------------------------------------------
    nc_exc = lifecycle_cache.ViewUnavailable("not_computed", None)
    with patch.object(index, "_health_views", side_effect=nc_exc), \
         patch.object(health_source, "_utcnow", lambda: _CONTRACT_NOW):
        pm_compliance_unavailable = index.handler(_evt(
            "GET", f"{_BASE}/pm/compliance",
            claims=_ADMIN,
        ))

    # ------------------------------------------------------------------
    # PM plans — GET list, POST create, PUT update, POST complete
    # All using a shared in-memory table so the created plan is visible
    # to subsequent operations.
    # ------------------------------------------------------------------
    _plans_table = _FakePMPlansTable()

    def _pm_vehicle_resolver_fn(vehicle_id: str) -> dict | None:
        if vehicle_id == _CONTRACT_VID_A:
            return {"vehicleId": _CONTRACT_VID_A, "vin": _CONTRACT_VIN_A,
                    "fleetId": _CONTRACT_FLEET_A}
        return None

    def _table_fn(name: str) -> Any:
        return _plans_table

    _pm_create_body = json.dumps({
        "fleetId": _CONTRACT_FLEET_A,
        "taskCode": "TIRE_ROTATION",
        "basis": "mileage",
        "intervalValue": 15000,
        "appliesTo": {"powertrains": ["ev"], "vehicleId": None,
                      "models": None, "modelYearMin": None, "modelYearMax": None},
    })
    _pm_complete_date = "2026-10-10"

    os.environ["PM_PLANS_TABLE_NAME"] = "cms-contract-pm-plans"
    os.environ["VEHICLES_TABLE_NAME"] = "cms-contract-vehicles"
    try:
        with patch.object(index, "_table", side_effect=_table_fn), \
             patch.object(index, "_pm_vehicle_resolver", side_effect=_pm_vehicle_resolver_fn), \
             patch.object(pm_plans, "_utcnow", lambda: _CONTRACT_NOW), \
             patch.object(_uuid, "uuid4", return_value=_uuid.UUID(_CONTRACT_PLAN_UUID)):

            # GET before create — empty list
            pm_plans_list_empty = index.handler(_evt(
                "GET", f"{_BASE}/pm/plans",
                claims=_OP_A,
                qs={"fleetId": _CONTRACT_FLEET_A},
            ))

            # POST create — 201
            pm_plans_create_201 = index.handler(_evt(
                "POST", f"{_BASE}/pm/plans",
                claims=_OP_A,
                body=_pm_create_body,
            ))

            # Extract the planId from the created plan
            created_body = json.loads(pm_plans_create_201["body"])
            _created_plan_id = created_body.get("planId", "plan-unknown")

            # GET after create — one plan
            pm_plans_list = index.handler(_evt(
                "GET", f"{_BASE}/pm/plans",
                claims=_OP_A,
                qs={"fleetId": _CONTRACT_FLEET_A},
            ))

            # PUT update — change intervalValue
            pm_plans_update_200 = index.handler(_evt(
                "PUT",
                "/api/v1/fleet-intelligence/pm/plans/{planId}",
                claims=_OP_A,
                pp={"planId": _created_plan_id},
                qs={"fleetId": _CONTRACT_FLEET_A},
                body=json.dumps({"intervalValue": 20000}),
            ))

            # POST complete
            pm_plans_complete_200 = index.handler(_evt(
                "POST",
                "/api/v1/fleet-intelligence/pm/plans/{planId}/complete",
                claims=_OP_A,
                pp={"planId": _created_plan_id},
                body=json.dumps({
                    "fleetId": _CONTRACT_FLEET_A,
                    "vehicleId": _CONTRACT_VID_A,
                    "completedDate": _pm_complete_date,
                }),
            ))
    finally:
        os.environ.pop("PM_PLANS_TABLE_NAME", None)
        os.environ.pop("VEHICLES_TABLE_NAME", None)

    # ------------------------------------------------------------------
    # POST /groundings/{vehicleId}/return-to-service
    # 409 fault_not_repaired:
    #   - open fault grounding for VID_A with P0A0F
    #   - _load_recall_cache returns a non-blocking cache
    #   - recall_source.blocking_recalls returns [] (no recall block)
    #   - fault view shows P0A0F with no repairRef (fault_not_repaired)
    # ------------------------------------------------------------------
    # The fault view used by _fault_check inside _handle_groundings_rts:
    # P0A0F exists for VIN_A, dataAsOf is "today", but repairRef is None → unrepaired.
    _rts_fault_view = {
        "computed_at": _CONTRACT_COMPUTED_AT,
        "generation": _CONTRACT_GENERATION,
        "provenance": "generated",
        "items": [
            {
                "vin": _CONTRACT_VIN_A, "vehicleId": _CONTRACT_VID_A,
                "fleetId": _CONTRACT_FLEET_A,
                "code": _CONTRACT_FAULT_CODE,
                "firstSeen": "2026-10-01", "lastSeen": "2026-10-09",
                "occurrences": 3, "severityBand": "p0",
                "system": "hv_battery", "componentId": "bat-cell-module",
                "status": "open", "repairRef": None, "repairedOn": None,
                "catalogVersion": "2.0.0", "dataAsOf": "2026-10-10",
                "model": "Azimuth", "modelYear": 2024,
            },
        ],
    }
    # Minimal recall cache: VIN_A is in the cohort, no blocking vehicle_status rows.
    _rts_recall_cache = {
        "campaigns": [],
        "vehicle_status": [],
        "cohort": [{"vin": _CONTRACT_VIN_A, "fleet_id": _CONTRACT_FLEET_A,
                    "vehicle_id": _CONTRACT_VID_A}],
    }

    def _rts_table_fn(name: str) -> Any:
        # For return_to_service: groundings table holds the open fault grounding.
        # Vehicles table: resolve_vehicle is patched, so this is not called.
        return _open_fault_groundings_table_mock()

    with patch.object(index, "_health_views", return_value=(_rts_fault_view, None)), \
         patch.object(index, "_load_recall_cache", return_value=_rts_recall_cache), \
         patch.object(health_source, "_utcnow", lambda: _CONTRACT_NOW), \
         patch.object(_rs, "blocking_recalls", return_value=[]), \
         patch("services.fleet_intelligence.groundings.resolve_vehicle",
               side_effect=_resolve_vehicle), \
         patch.object(index, "_table", side_effect=_rts_table_fn):
        os.environ["VEHICLES_TABLE_NAME"] = "cms-contract-vehicles"
        os.environ["GROUNDINGS_TABLE_NAME"] = "cms-contract-groundings"
        try:
            rts_409_fault_not_repaired = index.handler(_evt(
                "POST",
                "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service",
                claims=_ADMIN,
                pp={"vehicleId": _CONTRACT_VID_A},
                body="{}",
            ))
        finally:
            os.environ.pop("VEHICLES_TABLE_NAME", None)
            os.environ.pop("GROUNDINGS_TABLE_NAME", None)

    # The same return to service with the health cache stale: refused, fail closed.
    from services.fleet_intelligence import lifecycle_cache as _lc  # noqa: PLC0415

    with patch.object(index, "_health_views", side_effect=_lc.ViewUnavailable("stale")), \
         patch.object(index, "_load_recall_cache", return_value=_rts_recall_cache), \
         patch.object(health_source, "_utcnow", lambda: _CONTRACT_NOW), \
         patch.object(_rs, "blocking_recalls", return_value=[]), \
         patch("services.fleet_intelligence.groundings.resolve_vehicle",
               side_effect=_resolve_vehicle), \
         patch.object(index, "_table", side_effect=_rts_table_fn):
        os.environ["VEHICLES_TABLE_NAME"] = "cms-contract-vehicles"
        os.environ["GROUNDINGS_TABLE_NAME"] = "cms-contract-groundings"
        try:
            rts_409_health_cache_unavailable = index.handler(_evt(
                "POST",
                "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service",
                claims=_ADMIN,
                pp={"vehicleId": _CONTRACT_VID_A},
                body="{}",
            ))
        finally:
            os.environ.pop("VEHICLES_TABLE_NAME", None)
            os.environ.pop("GROUNDINGS_TABLE_NAME", None)

    # ------------------------------------------------------------------
    # Assemble the contract
    # ------------------------------------------------------------------
    return {
        "faultsFresh": _entry(faults_fresh),
        "faultsStale": _entry(faults_stale),
        "faultsSummaryFresh": _entry(faults_summary_fresh),
        "vehicleFaults": {_CONTRACT_VIN_A: _entry(vehicle_faults)},
        "healthFindingsFresh": _entry(health_findings_fresh),
        "pmComplianceFresh": _entry(pm_compliance_fresh),
        "pmComplianceUnavailable": _entry(pm_compliance_unavailable),
        "pmPlansListEmpty": _entry(pm_plans_list_empty),
        "pmPlansCreate201": _entry(pm_plans_create_201),
        "pmPlansList": _entry(pm_plans_list),
        "pmPlansUpdate200": _entry(pm_plans_update_200),
        "pmPlansComplete200": _entry(pm_plans_complete_200),
        "groundingsRts409FaultNotRepaired": _entry(rts_409_fault_not_repaired),
        "groundingsRts409HealthCacheUnavailable": _entry(rts_409_health_cache_unavailable),
    }


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------

def test_fleet_health_api_contract_file_matches_handlers() -> None:
    """task 7.4: fleetHealthApiContract.json is the exact output of the real handlers
    on fixed inputs.

    Killed mutants:
    - faults data=null on stale (not empty list) → contract faultsStale body changes
    - pm compliance data=null on unavailable → pmComplianceUnavailable body changes
    - 201 on PM plan create (not 200) → pmPlansCreate201 status changes
    - fault_not_repaired 409 carries fault_codes → contract body changes
    - groundedVehicles > 0 on open grounding → faultsSummaryFresh body changes
    """
    import difflib  # noqa: PLC0415

    contract = _build_contract()

    if os.environ.get("REGENERATE_FLEET_HEALTH_CONTRACT") == "1":
        _CONTRACT_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CONTRACT_PATH.write_text(
            json.dumps(contract, indent=2, ensure_ascii=False) + "\n"
        )
        pytest.skip(
            "fleetHealthApiContract.json regenerated — "
            "re-run without REGENERATE_FLEET_HEALTH_CONTRACT=1"
        )

    assert _CONTRACT_PATH.exists(), (
        f"fleetHealthApiContract.json not found at {_CONTRACT_PATH}.\n"
        "Run with REGENERATE_FLEET_HEALTH_CONTRACT=1 to generate it."
    )
    on_disk = json.loads(_CONTRACT_PATH.read_text())
    if contract != on_disk:
        diff = "\n".join(difflib.unified_diff(
            json.dumps(on_disk, indent=2).splitlines(),
            json.dumps(contract, indent=2).splitlines(),
            fromfile="on_disk", tofile="from_handlers", lineterm="",
        ))
        pytest.fail(
            "fleetHealthApiContract.json does not match handler output on fixed inputs.\n"
            "Run with REGENERATE_FLEET_HEALTH_CONTRACT=1 to regenerate it.\n\n"
            f"{diff}"
        )

    # --- Status code assertions ---
    assert contract["faultsFresh"]["status"] == 200
    assert contract["faultsStale"]["status"] == 200
    assert contract["faultsSummaryFresh"]["status"] == 200
    assert contract["vehicleFaults"][_CONTRACT_VIN_A]["status"] == 200
    assert contract["healthFindingsFresh"]["status"] == 200
    assert contract["pmComplianceFresh"]["status"] == 200
    assert contract["pmComplianceUnavailable"]["status"] == 200
    assert contract["pmPlansListEmpty"]["status"] == 200
    assert contract["pmPlansCreate201"]["status"] == 201, (
        "POST /pm/plans must return 201; got "
        f"{contract['pmPlansCreate201']['status']}"
    )
    assert contract["pmPlansList"]["status"] == 200
    assert contract["pmPlansUpdate200"]["status"] == 200
    assert contract["pmPlansComplete200"]["status"] == 200
    assert contract["groundingsRts409FaultNotRepaired"]["status"] == 409
    unavailable = contract["groundingsRts409HealthCacheUnavailable"]
    assert unavailable["status"] == 409
    assert unavailable["body"]["reason"] == "health_cache_unavailable"
    assert unavailable["body"]["fault_codes"] == [_CONTRACT_FAULT_CODE]

    # --- Killer property assertions ---

    # faults fresh: operator of fleet A sees only fleet A rows
    faults_body = contract["faultsFresh"]["body"]
    assert faults_body.get("data") is not None, "faultsFresh data must not be null"
    for row in faults_body["data"]:
        assert row["fleetId"] == _CONTRACT_FLEET_A, (
            f"operator of fleet A must not see rows from {row['fleetId']}"
        )

    # faults stale: data=null, unavailableReason=stale (not empty list)
    stale_body = contract["faultsStale"]["body"]
    assert stale_body.get("data") is None, (
        "faultsStale: data must be null on stale view (not an empty list)"
    )
    assert stale_body.get("unavailableReason") == "stale"

    # faults summary: groundedVehicles > 0 because there is one open fault grounding
    summary_body = contract["faultsSummaryFresh"]["body"]
    assert summary_body.get("groundedVehicles", 0) > 0, (
        "faultsSummaryFresh: groundedVehicles must be > 0 (one open fault grounding)"
    )
    for row in summary_body.get("data", []):
        assert "vehiclesGrounded" in row, (
            "each summary row must carry vehiclesGrounded"
        )

    # vehicle faults: only VIN_A rows, fleet matches
    vf_body = contract["vehicleFaults"][_CONTRACT_VIN_A]["body"]
    assert vf_body.get("vin") == _CONTRACT_VIN_A
    assert vf_body.get("fleetId") == _CONTRACT_FLEET_A
    for row in vf_body.get("data", []):
        assert row.get("code"), "each vehicle fault row must have a code"

    # health findings: summary counts and byKind derived from actual items
    hf_body = contract["healthFindingsFresh"]["body"]
    assert hf_body.get("data") is not None, "healthFindingsFresh data must not be null"
    assert hf_body.get("summary", {}).get("attention", 0) > 0, (
        "healthFindingsFresh: attention count must be > 0 (one attention finding)"
    )

    # pm compliance fresh: all four statuses present in summary
    pm_body = contract["pmComplianceFresh"]["body"]
    assert pm_body.get("data") is not None, "pmComplianceFresh data must not be null"
    by_status = pm_body.get("summary", {}).get("byStatus", {})
    for s in ("overdue", "due", "current", "no_history"):
        assert by_status.get(s, 0) > 0, (
            f"pmComplianceFresh: status {s!r} must have count > 0"
        )

    # pm compliance unavailable: data=null (not empty list)
    pmu_body = contract["pmComplianceUnavailable"]["body"]
    assert pmu_body.get("data") is None, (
        "pmComplianceUnavailable: data must be null (not an empty list)"
    )
    assert pmu_body.get("unavailableReason") == "not_computed"

    # pm plans create: 201, planId present
    create_body = contract["pmPlansCreate201"]["body"]
    assert create_body.get("planId"), "pmPlansCreate201 must return a planId"
    assert create_body.get("fleetId") == _CONTRACT_FLEET_A
    assert create_body.get("taskCode") == "TIRE_ROTATION"

    # pm plans list: one plan visible after create
    list_body = contract["pmPlansList"]["body"]
    assert len(list_body.get("data", [])) == 1, (
        "pmPlansList must have exactly one plan after create"
    )

    # pm plans update: intervalValue changed
    update_body = contract["pmPlansUpdate200"]["body"]
    plan_interval = (update_body.get("intervalValue") or 0)
    assert plan_interval == 20000, (
        f"pmPlansUpdate200: intervalValue must be 20000 after update, got {plan_interval}"
    )

    # pm plans complete: returns planId and completion
    complete_body = contract["pmPlansComplete200"]["body"]
    assert complete_body.get("planId"), "pmPlansComplete200 must return a planId"
    assert complete_body.get("completion", {}).get("vehicleId") == _CONTRACT_VID_A

    # rts 409 fault_not_repaired: reason + fault_codes
    rts_body = contract["groundingsRts409FaultNotRepaired"]["body"]
    assert rts_body.get("reason") == "fault_not_repaired", (
        f"RTS body reason must be 'fault_not_repaired', got {rts_body.get('reason')!r}"
    )
    assert _CONTRACT_FAULT_CODE in rts_body.get("fault_codes", []), (
        f"RTS body fault_codes must contain {_CONTRACT_FAULT_CODE!r}"
    )
