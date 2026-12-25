# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Vehicle attribute read routes (spec 2026-12-17-platform-core-modules, D12 and Design § 10).

- ``GET /api/v1/vehicles/{id}/attributes``: the resolved view from ``cms_platform_runtime.vehicle_attributes``,
  joined on the car's own model row (name and version) and fleet row. Attributes "about the owner" (catalogue
  ``personal == "about-owner"``) are returned only to ``platform-admin``.
- ``GET /api/v1/vehicle-attributes/catalogue``: the catalogue plus per-attribute coverage from the
  ``dashboard_metrics_cache`` table (``COVERAGE_KEY``); ``coverage`` is ``null`` until the coverage job writes it.
- ``strip_owner_attributes``: removes the owner fields from a vehicle row returned by the vehicle detail and list
  routes for every caller but ``platform-admin`` (issues/2026-12-22-vehicle-routes-return-owner-attributes).

The fleet scope check is the caller's (``index.py``); this module never decides who may read a car.
Python 3.9 (main_api runtime).
"""
from __future__ import annotations

import copy
import json
import os
import time
from decimal import Decimal
from typing import Any, Callable, Iterable, Optional, Union

PLATFORM_ADMIN = "platform-admin"
OWNER_PERSONAL = "about-owner"

# dashboard_metrics_cache item the daily coverage job writes (partition key ``metricKey``, storage_stack.py).
COVERAGE_KEY = {"metricKey": "vehicle-attributes-coverage"}

_catalogue_cache: Optional[dict] = None
# A committed symlink into shared/contract; the main_api asset follows symlinks, so the Lambda bundle carries the file.
_CONTRACT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "platform-contract.json")


def _resolver():
    # Imported on first use so the owner-attribute strip (detail and list routes) never depends on the shared package.
    from cms_platform_runtime import vehicle_attributes
    return vehicle_attributes


def _catalogue() -> dict:
    global _catalogue_cache
    if _catalogue_cache is None:
        _catalogue_cache = _resolver().load_catalogue(_CONTRACT_PATH)
    return _catalogue_cache


def _groups(groups: Union[str, Iterable[str], None]) -> set:
    if not groups:
        return set()
    if isinstance(groups, str):
        groups = groups.split(",")
    return {g.strip() for g in groups if isinstance(g, str) and g.strip()}


def is_platform_admin(groups: Union[str, Iterable[str], None]) -> bool:
    return PLATFORM_ADMIN in _groups(groups)


def owner_attribute_names(catalogue: Optional[dict] = None) -> frozenset:
    section = catalogue or _catalogue()
    return frozenset(a["name"] for a in section["attributes"] if a.get("personal") == OWNER_PERSONAL)


# Owner facts a vehicle row carries outside ``platform-admin``'s view: ``inServiceDate`` and its aliases
# (``purchaseDate``, ``in_service_date``; the backfill reads them as the same fact) plus the owner-financial fields
# the owner persona car carries. Removed top level and under ``startingFacts``.
OWNER_ROW_FIELDS = frozenset({"inServiceDate", "purchaseDate", "in_service_date", "purchasePrice",
                              "annualInsurancePremium"})
# The ``attributes`` keys the fleet console reads (frontend real-fleet-client.ts, FleetDetailsPage.tsx,
# vehicles-table.tsx). Every other key (``fleetType``, ``primaryUse``, ...) may describe the owner, so it is dropped.
VEHICLE_ATTRIBUTE_KEYS_SERVED = frozenset({"make", "model", "year", "licensePlate", "color", "fuel_type",
                                           "transmission"})
# Row keys a non-admin may not sort the vehicle list on: sorting leaks the stripped values' relative order.
# ``attributes`` and ``startingFacts`` sort by their string form, which includes stripped keys.
OWNER_SORT_KEYS = OWNER_ROW_FIELDS | {"attributes", "startingFacts"}


def is_owner_sort_key(sort_by: Any, groups: Union[str, Iterable[str], None]) -> bool:
    """True when ``sort_by`` would order the vehicle list on a field the strip removes for this caller."""
    return not is_platform_admin(groups) and sort_by in OWNER_SORT_KEYS


def strip_owner_attributes(vehicle: dict, groups: Union[str, Iterable[str], None]) -> dict:
    """A copy of ``vehicle`` for callers outside ``platform-admin``: without ``OWNER_ROW_FIELDS`` (top level and
    under ``startingFacts``), and with ``attributes`` cut to ``VEHICLE_ATTRIBUTE_KEYS_SERVED``. The row (often a
    cached one) is never mutated."""
    if not isinstance(vehicle, dict) or is_platform_admin(groups):
        return vehicle
    out = {k: v for k, v in vehicle.items() if k not in OWNER_ROW_FIELDS}
    facts = out.get("startingFacts")
    if isinstance(facts, dict):
        out["startingFacts"] = {k: v for k, v in facts.items() if k not in OWNER_ROW_FIELDS}
    if "attributes" in out:
        attrs = out["attributes"]
        if isinstance(attrs, dict):
            out["attributes"] = {k: v for k, v in attrs.items() if k in VEHICLE_ATTRIBUTE_KEYS_SERVED}
        else:
            out.pop("attributes")  # not a map: nothing to allowlist, so serve none of it
    return out


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return int(obj) if obj == obj.to_integral_value() else float(obj)
    raise TypeError(f"not JSON serializable: {type(obj).__name__}")


def _response(status: int, body: dict, headers: dict) -> dict:
    return {"statusCode": status, "headers": headers, "body": json.dumps(body, default=_json_default)}


def _version_text(version: Any) -> Optional[str]:
    if version is None or isinstance(version, bool):
        return None
    if isinstance(version, Decimal):
        version = int(version) if version == version.to_integral_value() else version
    text = str(version).strip()
    return text or None


def _model_row(dynamodb, vehicle: dict) -> Optional[dict]:
    """The car's own model version row (``MODEL#<name>#<version>``), or None."""
    name = vehicle.get("modelManifestName")
    version = _version_text(vehicle.get("modelManifestVersion"))
    table_name = os.environ.get("MODEL_MANIFEST_TABLE_NAME")
    if not isinstance(name, str) or not name or version is None or not table_name:
        return None
    resp = dynamodb.Table(table_name).get_item(Key={"pk": f"MODEL#{name}#{version}", "sk": f"MODEL#{name}"})
    return resp.get("Item")


def _fleet_row(dynamodb, vehicle: dict) -> Optional[dict]:
    fleet_id = vehicle.get("fleetId")
    table_name = os.environ.get("FLEETS_TABLE_NAME")
    if not isinstance(fleet_id, str) or not fleet_id or not table_name:
        return None
    return dynamodb.Table(table_name).get_item(Key={"fleetId": fleet_id}).get("Item")


def _emit_metric(name: str, attribute: str) -> None:
    # CloudWatch EMF on stdout, namespace and dimension per D12.
    print(json.dumps({
        "_aws": {"CloudWatchMetrics": [{"Namespace": "Platform/VehicleAttributes", "Dimensions": [["stage"]],
                                        "Metrics": [{"Name": name, "Unit": "Count"}]}],
                 "Timestamp": int(time.time() * 1000)},
        "stage": os.environ.get("DEPLOYMENT_STAGE", ""),
        "attribute": attribute,
        name: 1,
    }))


def get_vehicle_attributes(vehicle_id: str, *, dynamodb, groups, deny_out_of_scope: Callable[[Optional[dict]],
                           Optional[dict]], headers: dict) -> dict:
    """``GET /api/v1/vehicles/{id}/attributes``. ``deny_out_of_scope(vehicle_row)`` returns the caller's refusal
    (the vehicle detail route's fleet check) or None."""
    vehicles = dynamodb.Table(os.environ.get("VEHICLES_TABLE_NAME"))
    vehicle = vehicles.get_item(Key={"vehicleId": vehicle_id}).get("Item")
    denied = deny_out_of_scope(vehicle)
    if denied is not None:
        return denied
    if vehicle is None:
        return _response(404, {"error": "Vehicle not found"}, headers)

    catalogue = _catalogue()
    view = _resolver().resolve(vehicle, _model_row(dynamodb, vehicle), _fleet_row(dynamodb, vehicle),
                               catalogue, metric=_emit_metric)
    if not is_platform_admin(groups):
        for name in owner_attribute_names(catalogue):
            view["values"].pop(name, None)
            view["source"].pop(name, None)
    return _response(200, {"vehicleId": vehicle_id, "values": view["values"], "source": view["source"],
                           "catalogueVersion": view["catalogueVersion"]}, headers)


def get_catalogue(*, dynamodb, headers: dict) -> dict:
    """``GET /api/v1/vehicle-attributes/catalogue``: any signed-in user."""
    coverage = None
    table_name = os.environ.get("DASHBOARD_METRICS_CACHE_TABLE")
    if table_name:
        item = dynamodb.Table(table_name).get_item(Key=dict(COVERAGE_KEY)).get("Item")
        if item is not None:
            coverage = {k: v for k, v in item.items() if k not in COVERAGE_KEY}
    return _response(200, {"catalogue": copy.deepcopy(_catalogue()), "coverage": coverage}, headers)
