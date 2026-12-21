"""Internal groundings route — POST /internal/groundings (AVX simulated fleet operator).

Spec: 2026-11-02-fi-ground-book-return D10 Decision 4, D10f.
Brief: records/11/briefs/cms-a-internal-groundings.md.

An IAM-signed call from the AVX simulated fleet operator session creates a grounding on
behalf of a demo fleet without a Cognito user being present. Every check runs before any
write; the caller identity and the Action's content together define the expected request body.
"""
from __future__ import annotations

import json
from typing import Any

# Lazy to avoid AWS SDK import at module load (deterministic-seam tests).
try:
    from services.fleet_intelligence import groundings, moves
except ModuleNotFoundError:  # pragma: no cover - Lambda runtime path
    import groundings  # type: ignore
    import moves  # type: ignore

#: The internal route's resource on its own IAM-authorized REST API (spec D10f).
INTERNAL_GROUNDINGS_RESOURCE = "/api/v1/fleet-intelligence/internal/groundings"

#: Demo fleet IDs eligible for simulated-operator groundings (never from config/env).
DEMO_FLEET_IDS: frozenset[str] = frozenset({
    "demo-lastmile-delivery",
    "demo-field-service",
    "demo-city-public",
    "demo-rental-carshare",
})

_APPROVER_SUB = "simulated-fleet-operator"
_DECIDED_BY = {"kind": "simulated_fleet_operator", "id": "simulated-fleet-operator"}
_CORS = {"Content-Type": "application/json", "Access-Control-Allow-Origin": "*"}


def _err(status: int, message: str) -> dict[str, Any]:
    return {"statusCode": status, "headers": _CORS, "body": json.dumps({"error": message})}


def create_internal_grounding(
    event: Any,
    body: Any,
    *,
    table_fn: Any,
    tables: dict,
    role_arn: str,
    now: Any,  # noqa: ARG001 — reserved for idempotency / timestamps if needed
) -> dict[str, Any]:
    """POST /internal/groundings — simulated-fleet-operator path (D10f).

    ``tables`` must supply ``avx_actions``, ``vehicles``, and ``groundings`` as non-empty
    strings; any missing table returns 503 before any read.

    Checks (each runs before any write):
    1. IAM caller matches ``role_arn`` (same logic as moves.is_internal_caller).
    2. Body is a dict and ``actionId`` matches the AVX-ACT UUID pattern.
    3. Action exists in ``avx_actions`` (consistent read); read error → 503; missing → 404.
    4. ``action_kind == "ground_vehicle"``; ``status == "pending_execution"``.
    5. ``decision == "approved"``; ``decided_by`` is exactly ``_DECIDED_BY`` (no extra keys).
    6. Action's top-level ``fleet_id`` is in ``DEMO_FLEET_IDS``.
    7. Rebuild expected body from Action parameters; body must equal it exactly.
    8. VIN resolved in ``vehicles`` table; vehicle's ``fleetId`` must match Action's fleet.
    9. Write via ``groundings.create_grounding`` or ``groundings.create_fault_grounding``
       with ``approver_sub="simulated-fleet-operator"`` and
       ``grounded_by_kind="simulated_fleet_operator"``.
    """
    # ── Check 1: IAM caller ──────────────────────────────────────────────────
    if not moves.is_internal_caller(event, role_arn):
        return _err(403, "Not authorized for the requested fleet scope")

    # ── Table configuration ───────────────────────────────────────────────────
    needed = ("avx_actions", "vehicles", "groundings")
    if not all(isinstance(tables.get(k), str) and tables.get(k) for k in needed):
        return _err(503, "The internal groundings route is not configured.")

    # ── Check 2: body shape + actionId ───────────────────────────────────────
    if not isinstance(body, dict):
        return _err(400, "Request body is required.")
    action_id = body.get("actionId", "")
    if not isinstance(action_id, str) or not moves._ACTION_ID_RE.match(action_id):
        return _err(400, "actionId must match AVX-ACT-<uuid>.")

    # ── Check 3: fetch the Action ─────────────────────────────────────────────
    try:
        resp = table_fn(tables["avx_actions"]).get_item(
            Key={"action_id": action_id}, ConsistentRead=True
        )
        act_row = resp.get("Item")
    except Exception:  # noqa: BLE001
        return _err(503, "Could not read Action.")
    if act_row is None:
        return _err(404, "Action not found.")

    # ── Check 4: kind and status ──────────────────────────────────────────────
    if act_row.get("action_kind") != "ground_vehicle":
        return _err(400, "Action is not a ground_vehicle action.")
    if act_row.get("status") != "pending_execution":
        return _err(409, "Action is not pending execution.")

    # ── Check 5: decision and decided_by ─────────────────────────────────────
    decided_by = act_row.get("decided_by")
    if (
        act_row.get("decision") != "approved"
        or not isinstance(decided_by, dict)
        or decided_by != _DECIDED_BY
    ):
        return _err(409, "Action was not approved by the simulated fleet operator.")

    # ── Check 6: demo fleet ───────────────────────────────────────────────────
    fleet_id = act_row.get("fleet_id")
    if fleet_id not in DEMO_FLEET_IDS:
        return _err(409, "Action fleet is not a demo fleet.")

    # ── Check 7: rebuild expected body and compare ────────────────────────────
    params = act_row.get("parameters") or {}
    vin = params.get("vehicle_vin")
    finding_id = act_row.get("finding_id")
    act_action_id = act_row.get("action_id")
    recall_id = params.get("recall_id")
    fault_codes_raw = params.get("fault_codes")

    has_fault = isinstance(fault_codes_raw, list) and bool(fault_codes_raw)
    has_recall = isinstance(recall_id, str) and bool(recall_id)

    if has_fault == has_recall:  # both or neither
        return _err(409, "Action parameters must specify exactly one of fault_codes or recall_id.")

    if not isinstance(vin, str) or not moves._VIN_RE.match(vin.strip()):
        return _err(409, "Action is missing a valid vehicle_vin.")
    if has_recall and not groundings._CAMPAIGN_ID_RE.match(recall_id.strip()):
        return _err(409, "Action recall_id is not a valid campaign id.")
    if not isinstance(finding_id, str) or not finding_id.strip():
        return _err(409, "Action is missing finding_id.")
    if not isinstance(act_action_id, str) or not act_action_id.strip():
        return _err(409, "Action is missing action_id.")

    if has_fault:
        validated_codes = groundings.validate_fault_codes(fault_codes_raw)
        if validated_codes is None:
            return _err(409, "Action fault_codes are invalid.")
        expected_body: dict[str, Any] = {
            "vin": vin.strip(),
            "findingId": finding_id.strip(),
            "actionId": act_action_id.strip(),
            "faultCodes": list(fault_codes_raw),  # same order as Action, per spec
        }
    else:
        expected_body = {
            "vin": vin.strip(),
            "findingId": finding_id.strip(),
            "actionId": act_action_id.strip(),
            "campaignId": recall_id.strip(),
        }

    if body != expected_body:
        return _err(400, "Request body does not match the Action's parameters.")

    # ── Check 8: resolve VIN, verify fleet ───────────────────────────────────
    row, err = groundings.resolve_vehicle({"vin": vin.strip()}, table_fn, tables["vehicles"])
    if err is not None or row is None:
        return _err(409, "Vehicle not found or not in expected fleet.")
    if row.get("fleetId") != fleet_id:
        return _err(409, "Vehicle fleet does not match Action fleet.")

    vehicle_id = str(row["vehicleId"])
    vin_resolved = str(row["vin"])
    gt = tables["groundings"]

    # ── Check 9: write ────────────────────────────────────────────────────────
    if has_fault:
        result = groundings.create_fault_grounding(
            table_fn, gt, vehicle_id, action_id, vin_resolved, fleet_id,
            fault_codes_raw, finding_id.strip(), _APPROVER_SUB,
            grounded_by_kind="simulated_fleet_operator",
        )
    else:
        result = groundings.create_grounding(
            table_fn, gt, vehicle_id, action_id, vin_resolved, fleet_id,
            recall_id.strip(), finding_id.strip(), _APPROVER_SUB,
            grounded_by_kind="simulated_fleet_operator",
        )
    result["headers"] = _CORS
    return result
