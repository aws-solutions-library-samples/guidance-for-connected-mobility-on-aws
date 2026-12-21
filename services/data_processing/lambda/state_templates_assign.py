# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Handler for POST/DELETE /state-templates/{name}/assign.

Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D4, Design B, tasks T2.1c.

Called by state_templates_api._dispatch after require_access has passed and
name has been validated.  Never imports data_processing_api.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

import state_templates_store as sst
from _shared.lks_items import (
    F_AUTO_DEPLOY,
    F_BUILT_IN,
    F_FLEET_ID,
    F_OWNER,
    F_VIN,
    TEMPLATE_PK_PREFIX,
    TEMPLATES_PK,
    VIN_INDEX,
)
from _shared.state_template_ids import validate_strategy

_VIN_RE = re.compile(r"[A-Za-z0-9:_\-]{1,128}\Z")


def handle_assign(event: dict, deps: Any, name: str) -> dict:
    """Handle POST/DELETE /state-templates/{name}/assign.

    state_templates_api has already called deps.require_access(event) and
    validated ``name`` before dispatching here.  This function performs all
    remaining validation, then executes an all-or-nothing write.
    """
    method = (event.get("httpMethod") or "").upper()

    if method not in ("POST", "DELETE"):
        return deps.response(405, {"error": f"Method {method} not allowed"})

    body = _parse_body(event)
    if body is None:
        return deps.response(400, {"error": "Invalid or missing JSON body"})

    allowed_keys = {"vehicles", "strategy"} if method == "POST" else {"vehicles"}
    unknown = set(body.keys()) - allowed_keys
    if unknown:
        return deps.response(400, {"error": f"unknown fields: {sorted(unknown)}"})

    # Validate vehicles list.
    raw_vehicles = body.get("vehicles")
    if raw_vehicles is None:
        return deps.response(400, {"error": "vehicles is required"})
    if not isinstance(raw_vehicles, list):
        return deps.response(400, {"error": "vehicles must be a list"})
    if not raw_vehicles:
        return deps.response(400, {"error": "vehicles must be non-empty"})
    if len(raw_vehicles) > 100:
        return deps.response(400, {"error": "vehicles must have at most 100 entries"})
    for vin in raw_vehicles:
        if not isinstance(vin, str):
            return deps.response(
                400, {"error": f"VIN must be a string; got {type(vin).__name__}"}
            )
        if not _VIN_RE.fullmatch(vin):
            return deps.response(
                400,
                {"error": f"invalid VIN {vin!r}: must match [A-Za-z0-9:_-]{{1,128}}"},
            )

    # Deduplicate, preserve order.
    vehicles: list[str] = list(dict.fromkeys(raw_vehicles))

    # POST requires strategy; validate it and check periodMs against settings.
    strategy = None
    if method == "POST":
        if "strategy" not in body:
            return deps.response(400, {"error": "strategy is required"})
        strategy = body["strategy"]
        err = validate_strategy(strategy)
        if err:
            return deps.response(400, {"error": f"strategy: {err}"})
        if "periodic" in strategy:
            period_ms = strategy["periodic"]["periodMs"]
            min_p = int(deps.settings.get("minPeriodMs", 1000))
            max_p = int(deps.settings.get("maxPeriodMs", 86_400_000))
            if not (min_p <= period_ms <= max_p):
                return deps.response(
                    400,
                    {"error": f"periodMs must be in {min_p}..{max_p}; got {period_ms}"},
                )

    try:
        return _dispatch_assign(event, deps, name, method, vehicles, strategy)
    except Exception as exc:
        if isinstance(exc, deps.Unauthorized):
            return deps.response(403, {"error": "Forbidden"})
        return deps.response(500, {"error": "internal error"})


# ── Core logic (separated so the top-level function can wrap it) ───────────

def _dispatch_assign(
    event: dict,
    deps: Any,
    name: str,
    method: str,
    vehicles: list[str],
    strategy: dict | None,
) -> dict:
    """Execute all I/O-bound checks and writes for handle_assign.

    Called from the top-level handle_assign wrapper which catches any
    unexpected exception and returns 500 without leaking text.
    """
    fleet_ids = deps.caller_fleet_ids(event)

    # Template must exist and be visible to the caller.
    template = sst.get_template(deps.templates_table, name)
    if template is None or not _is_visible(template, fleet_ids):
        return deps.response(404, {"error": "Not found"})

    # Built-in templates cannot be assigned manually.
    if template.get(F_BUILT_IN):
        return deps.response(
            409, {"error": "built-in templates are deployed to every FWE car"}
        )

    # Retrieve actor; require_access already passed in state_templates_api.handle
    # but we need the return value for the assignment row's assignedBy field.
    actor = deps.require_access(event)

    # W1: Fleet-owned templates (fleet:<X>) may only be assigned (POST) to cars
    # in fleet X, whoever the caller is — admin included.  OEM-owned templates
    # may go to any fleet the caller may act on.  DELETE is unchanged.
    owner_fleet: str | None = None
    if method == "POST":
        owner = template.get(F_OWNER, "")
        if owner.startswith("fleet:"):
            owner_fleet = owner[len("fleet:"):]

    # All-or-nothing pre-write checks: resolve all VINs before writing any.
    vin_checks: list[tuple[str, str, str]] = []  # (vin, vehicle_id, fleet_id)
    for vin in vehicles:
        vehicle_id = deps.lookup_vin_vehicle_id(vin)
        if vehicle_id is None:
            return deps.response(404, {"error": f"vehicle {vin!r} not found"})
        fleet_id = deps.lookup_vin_fleet(vin)
        if fleet_id is None:
            return deps.response(404, {"error": f"vehicle {vin!r} has no fleet"})
        # Restricted caller: the vehicle must belong to one of the caller's fleets.
        if fleet_ids is not None and fleet_id not in fleet_ids:
            return deps.response(403, {"error": "Forbidden"})
        # W1: Fleet-owned templates may only go to cars in their owning fleet.
        if owner_fleet is not None and fleet_id != owner_fleet:
            return deps.response(
                403, {"error": f"vehicle {vin!r} is not in fleet {owner_fleet!r}"}
            )
        vin_checks.append((vin, vehicle_id, fleet_id))

    # POST: per-car template limit — check every VIN before writing any.
    if method == "POST":
        max_per_car = int(deps.settings.get("maxTemplatesPerCar", 20))
        all_templates = sst.list_templates(deps.templates_table)
        auto_deploy_count = sum(1 for t in all_templates if t.get(F_AUTO_DEPLOY))
        for vin, vehicle_id, fleet_id in vin_checks:
            # Existing assignments on this VIN, excluding this template
            # (put_assignment overwrites, so it must not be double-counted).
            existing = _count_vin_assignments(deps.templates_table, vin, name)
            total = existing + auto_deploy_count + 1
            if total > max_per_car:
                return deps.response(
                    409,
                    {
                        "error": (
                            f"vehicle {vin!r} would exceed the per-car template "
                            f"limit of {max_per_car}"
                        )
                    },
                )

    # Writes — only reached when every check above passed.
    now_iso = _ms_to_iso(deps.now_ms())
    if method == "POST":
        for vin, vehicle_id, fleet_id in vin_checks:
            a_item = sst.assign_item(
                name=name,
                vehicle_id=vehicle_id,
                vin=vin,
                strategy=strategy,
                assigned_by=actor,
                assigned_at=now_iso,
            )
            a_item[F_FLEET_ID] = fleet_id
            sst.put_assignment(deps.templates_table, a_item)
        return deps.response(
            200,
            {"assigned": [v for v, _, _ in vin_checks], "strategy": strategy},
        )
    else:  # DELETE
        for vin, vehicle_id, fleet_id in vin_checks:
            sst.delete_assignment(deps.templates_table, name, vehicle_id)
        return deps.response(200, {"removed": [v for v, _, _ in vin_checks]})


# ── Helpers ────────────────────────────────────────────────────────────────

def _parse_body(event: dict) -> dict | None:
    """Return parsed JSON body, {} for absent body, None on parse error."""
    raw = event.get("body")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, TypeError):
        return None


def _is_visible(item: dict, fleet_ids: Any) -> bool:
    """Mirror of state_templates_api._is_visible.

    Returns True if the caller identified by fleet_ids may see this template.
    fleet_ids=None means the caller is unrestricted.
    """
    if fleet_ids is None:
        return True
    if item.get(F_BUILT_IN):
        return True
    owner = item.get(F_OWNER, "")
    if owner == "oem":
        return True
    if owner and owner.startswith("fleet:"):
        fleet_id = owner[len("fleet:"):]
        return fleet_id in fleet_ids
    return False


def _ms_to_iso(ms: int) -> str:
    """Convert epoch milliseconds to ISO-8601 UTC string."""
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat()


def _count_vin_assignments(table: Any, vin: str, exclude_name: str) -> int:
    """Count assignment rows for a VIN on the templates table, excluding one template.

    Queries via the VIN_INDEX GSI (IndexName=lks_items.VIN_INDEX), paginated.
    The named template is excluded because put_assignment overwrites an existing
    row; counting it would inflate the per-car total.
    """
    from boto3.dynamodb.conditions import Key as _Key

    count = 0
    kwargs: dict[str, Any] = {
        "IndexName": VIN_INDEX,
        "KeyConditionExpression": _Key(F_VIN).eq(vin),
    }
    while True:
        resp = table.query(**kwargs)
        for a_item in resp.get("Items", []):
            pk = a_item.get(TEMPLATES_PK, "")
            t_name = (
                pk[len(TEMPLATE_PK_PREFIX):]
                if pk.startswith(TEMPLATE_PK_PREFIX)
                else pk
            )
            if t_name != exclude_name:
                count += 1
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return count
