# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""I/O layer for CS data products: vehicle facts and entitlement evaluation.

Spec: `.kiro/specs/2026-11-09-cs-data-products/interfaces.md` § Group 3, _lib/gate.py
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Optional

from boto3.dynamodb.types import TypeDeserializer

try:
    from _lib import consent as _consent_mod
    from _lib import grants as _grants_mod
    from _lib.entitlement import VehicleFacts, VinEntitlement, evaluate_vin
except ModuleNotFoundError:  # pragma: no cover – Lambda path
    import consent as _consent_mod  # type: ignore
    import grants as _grants_mod  # type: ignore
    from entitlement import VehicleFacts, VinEntitlement, evaluate_vin  # type: ignore

_DES = TypeDeserializer()
_BATCH_SIZE = 100


def _des_item(item: dict) -> dict:
    return {k: _DES.deserialize(v) for k, v in item.items()}


# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GateTables:
    vehicles: str
    grants: str
    consent: str


# ---------------------------------------------------------------------------
# BatchGet helper (vehicles table)
# ---------------------------------------------------------------------------

def _batch_get_vehicles(
    client, table_name: str, vehicle_ids: list[str]
) -> list[dict]:
    """BatchGet vehicle rows, 100 at a time, loops on UnprocessedKeys."""
    if not vehicle_ids:
        return []
    results: list[dict] = []
    pending = vehicle_ids[:]
    while pending:
        batch_ids, pending = pending[:_BATCH_SIZE], pending[_BATCH_SIZE:]
        keys = [{"vehicleId": {"S": vid}} for vid in batch_ids]
        while True:
            resp = client.batch_get_item(
                RequestItems={
                    table_name: {
                        "Keys": keys,
                        "ProjectionExpression": "vin, vehicleId, fleetId, sold_to",
                    }
                }
            )
            for raw in resp.get("Responses", {}).get(table_name, []):
                results.append(_des_item(raw))
            unproc = resp.get("UnprocessedKeys", {}).get(table_name, {})
            if unproc:
                keys = list(unproc.get("Keys", []))
            else:
                break
    return results


# ---------------------------------------------------------------------------
# load_vehicle_facts
# ---------------------------------------------------------------------------

def load_vehicle_facts(
    *, client, tables: GateTables, resolved: Mapping[str, str]
) -> dict[str, VehicleFacts]:
    """Load VehicleFacts for every VIN that has a vehicle row.

    resolved: VIN → vehicleId. A VIN whose vehicle row is absent is omitted from
    the result; the caller (entitlements_for) assigns REASON_NOT_GRANTED for it.
    """
    if not resolved:
        return {}

    # 1. BatchGet vehicle rows by vehicleId
    vehicle_ids = list(resolved.values())
    rows = _batch_get_vehicles(client, tables.vehicles, vehicle_ids)
    by_vehicle_id: dict[str, dict] = {row["vehicleId"]: row for row in rows}

    # 2. Load owner registry for all VINs (registry owner beats fleet as subject)
    all_vins = list(resolved.keys())
    registry = _consent_mod.load_registry(
        client=client, table_name=tables.consent, vins=all_vins
    )

    # 3. Build VehicleFacts (only for VINs whose vehicle row exists)
    result: dict[str, VehicleFacts] = {}
    for vin, vehicle_id in resolved.items():
        row = by_vehicle_id.get(vehicle_id)
        if row is None:
            continue  # vehicle row missing → absent from result
        fleet_id: Optional[str] = row.get("fleetId") or None
        sold_to: Optional[str] = row.get("sold_to") or None
        subject_key = _consent_mod.resolve_subject(
            vin=vin,
            fleet_id=fleet_id,
            registry_owner_id=registry.get(vin),
        )
        result[vin] = VehicleFacts(
            vin=vin,
            fleet_id=fleet_id,
            sold_to=sold_to,
            subject_key=subject_key,
        )
    return result


# ---------------------------------------------------------------------------
# entitlements_for
# ---------------------------------------------------------------------------

def entitlements_for(
    *,
    client,
    tables: GateTables,
    product: Mapping,
    subscription: Mapping,
    resolved: Mapping[str, str],
    restrictions: Mapping,
    now: datetime,
) -> dict[str, VinEntitlement]:
    """Evaluate entitlement for every VIN in resolved.

    Every VIN in resolved gets an entry. VINs without a vehicle row receive
    REASON_NOT_GRANTED (evaluate_vin produces this when vehicle=None and grants=[]).
    """
    facts = load_vehicle_facts(client=client, tables=tables, resolved=resolved)

    fleet_ids = list({v.fleet_id for v in facts.values() if v.fleet_id is not None})
    all_vins = list(resolved.keys())

    grant_rows = _grants_mod.load_grants(
        client=client,
        table_name=tables.grants,
        product_id=str(product.get("product_id", "")),
        vins=all_vins,
        fleet_ids=fleet_ids,
    )

    # Consent for this product's purpose only (D7)
    subject_keys = list({v.subject_key for v in facts.values() if v.subject_key is not None})
    purpose = str(product.get("purpose") or "")
    consents = _consent_mod.load_consents(
        client=client,
        table_name=tables.consent,
        subject_keys=subject_keys,
        purpose=purpose,
    )

    # Evaluate per VIN — every resolved VIN gets an entry
    result: dict[str, VinEntitlement] = {}
    for vin in resolved:
        vehicle = facts.get(vin)
        consent = (
            consents.get(vehicle.subject_key)
            if (vehicle and vehicle.subject_key)
            else None
        )
        result[vin] = evaluate_vin(
            product=product,
            subscription=subscription,
            vin=vin,
            vehicle=vehicle,
            grants=grant_rows,
            consent=consent,
            restrictions=restrictions,
            now=now,
        )
    return result
