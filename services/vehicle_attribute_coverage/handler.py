# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Daily vehicle attribute coverage (spec 2026-12-17-platform-core-modules, D12 and Design § 10 "Coverage").

Scans the vehicles table (paged, projected to the catalogue's stored fields plus the join keys), joins each car's
model row (name and version) and fleet row, runs ``cms_platform_runtime.vehicle_attributes.resolve`` and writes one
item to ``dashboard_metrics_cache`` under ``COVERAGE_KEY``:

    {"metricKey": "vehicle-attributes-coverage", "computedAt": "<ISO UTC>", "totalCars": n,
     "attributes": {name: {"carsWithValue": k}}}

which ``GET /api/v1/vehicle-attributes/catalogue`` serves as ``coverage`` (main_api ``vehicle_attribute_routes``).

Every ambiguous owner value (``attributes.fleetType`` that equals ``oem-owner`` ignoring case and spaces but isn't
exactly ``oem-owner``) logs one line naming the VIN and emits the ``OwnerTypeAmbiguous`` EMF metric (namespace
``Platform/VehicleAttributes``, dimension ``stage``); the storage stack alarms on any value above 0.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import os
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterable

from cms_platform_runtime import vehicle_attributes

LOG = logging.getLogger()
LOG.setLevel(logging.INFO)

# Must equal main_api vehicle_attribute_routes.COVERAGE_KEY (the test checks it).
COVERAGE_KEY = {"metricKey": "vehicle-attributes-coverage"}
METRIC_NAMESPACE = "Platform/VehicleAttributes"
# Join keys read alongside the catalogue's stored fields; ``vin`` names the car in the ambiguous-owner log line.
JOIN_KEYS = ("vin", "modelManifestName", "modelManifestVersion", "fleetId")

_CONTRACT_PATH = Path(__file__).resolve().parent / "platform-contract.json"


def load_catalogue() -> dict:
    return vehicle_attributes.load_catalogue(_CONTRACT_PATH)


def projected_attributes(catalogue: dict) -> list[str]:
    """Top-level vehicle-row names the scan projects: each vehicles-table attribute's (and family's) stored field
    root, plus ``JOIN_KEYS``. Sorted, so the stack's IAM condition and the scan use one list."""
    names = set(JOIN_KEYS)
    for spec in list(catalogue["attributes"]) + list(catalogue.get("families", [])):
        if spec["stored"]["table"] == "vehicles":
            names.add(spec["stored"]["field"].split(".", 1)[0])
    return sorted(names)


def _version_text(version: Any) -> str | None:
    if version is None or isinstance(version, bool):
        return None
    if isinstance(version, Decimal) and version == version.to_integral_value():
        version = int(version)
    text = str(version).strip()
    return text or None


def scan_vehicles(table, names: list[str]) -> Iterable[dict]:
    """Every vehicle row, projected to ``names``; follows ``LastEvaluatedKey`` to the end."""
    aliases = {f"#a{i}": n for i, n in enumerate(names)}
    kwargs: dict = {
        "ProjectionExpression": ", ".join(aliases),
        "ExpressionAttributeNames": aliases,
        # Explicit, so the IAM condition on dynamodb:Select sees it.
        "Select": "SPECIFIC_ATTRIBUTES",
    }
    while True:
        page = table.scan(**kwargs)
        yield from page.get("Items", [])
        last = page.get("LastEvaluatedKey")
        if not last:
            return
        kwargs["ExclusiveStartKey"] = last


class _Joiner:
    """Model and fleet rows, cached per model version and per fleet for one run."""

    def __init__(self, model_table, fleets_table):
        self._model_table, self._fleets_table = model_table, fleets_table
        self._models: dict[tuple[str, str], dict | None] = {}
        self._fleets: dict[str, dict | None] = {}

    def model(self, vehicle: dict) -> dict | None:
        name, version = vehicle.get("modelManifestName"), _version_text(vehicle.get("modelManifestVersion"))
        if self._model_table is None or not isinstance(name, str) or not name or version is None:
            return None
        key = (name, version)
        if key not in self._models:
            self._models[key] = self._model_table.get_item(
                Key={"pk": f"MODEL#{name}#{version}", "sk": f"MODEL#{name}"}).get("Item")
        return self._models[key]

    def fleet(self, vehicle: dict) -> dict | None:
        fleet_id = vehicle.get("fleetId")
        if self._fleets_table is None or not isinstance(fleet_id, str) or not fleet_id:
            return None
        if fleet_id not in self._fleets:
            self._fleets[fleet_id] = self._fleets_table.get_item(Key={"fleetId": fleet_id}).get("Item")
        return self._fleets[fleet_id]


def emit_metric(name: str, stage: str, value: int = 1) -> None:
    """One CloudWatch EMF line on stdout."""
    print(json.dumps({
        "_aws": {"Timestamp": int(_dt.datetime.now(_dt.timezone.utc).timestamp() * 1000),
                 "CloudWatchMetrics": [{"Namespace": METRIC_NAMESPACE, "Dimensions": [["stage"]],
                                        "Metrics": [{"Name": name, "Unit": "Count"}]}]},
        "stage": stage,
        name: value,
    }))


def compute_coverage(vehicles: Iterable[dict], joiner: _Joiner, catalogue: dict, *, stage: str,
                     now: _dt.datetime, emit: Callable[[str, str], None] = emit_metric) -> dict:
    """The coverage item (without writing it)."""
    names = [a["name"] for a in catalogue["attributes"]] + [f["name"] for f in catalogue.get("families", [])]
    counts = {n: 0 for n in names}
    families = {f["name"] for f in catalogue.get("families", [])}
    total = 0
    for vehicle in vehicles:
        total += 1
        vin = vehicle.get("vin")

        def hook(metric: str, attribute: str, _vin=vin) -> None:
            if metric == vehicle_attributes.OWNER_TYPE_AMBIGUOUS:
                LOG.warning("OwnerTypeAmbiguous vin=%s attribute=%s", _vin, attribute)
            emit(metric, stage)

        values = vehicle_attributes.resolve(vehicle, joiner.model(vehicle), joiner.fleet(vehicle), catalogue,
                                            metric=hook)["values"]
        seen = set()
        for key in values:
            root = key.split(".", 1)[0] if key.split(".", 1)[0] in families else key
            if root in counts and root not in seen:
                seen.add(root)
                counts[root] += 1
    return {
        **COVERAGE_KEY,
        "computedAt": now.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "totalCars": total,
        "attributes": {n: {"carsWithValue": counts[n]} for n in names},
    }


def _tables(dynamodb):
    def table(env: str):
        name = os.environ.get(env)
        return dynamodb.Table(name) if name else None

    return (table("VEHICLES_TABLE_NAME"), table("MODEL_MANIFEST_TABLE_NAME"), table("FLEETS_TABLE_NAME"),
            table("DASHBOARD_METRICS_CACHE_TABLE"))


def run(dynamodb, *, now: _dt.datetime | None = None, emit: Callable[[str, str], None] = emit_metric) -> dict:
    vehicles_table, model_table, fleets_table, cache_table = _tables(dynamodb)
    if vehicles_table is None or cache_table is None:
        raise RuntimeError("VEHICLES_TABLE_NAME and DASHBOARD_METRICS_CACHE_TABLE must be set")
    catalogue = load_catalogue()
    item = compute_coverage(scan_vehicles(vehicles_table, projected_attributes(catalogue)),
                            _Joiner(model_table, fleets_table), catalogue,
                            stage=os.environ.get("DEPLOYMENT_STAGE", ""),
                            now=now or _dt.datetime.now(_dt.timezone.utc), emit=emit)
    cache_table.put_item(Item=item)
    LOG.info("vehicle attribute coverage written: totalCars=%s", item["totalCars"])
    return item


def handler(event, context):  # noqa: ARG001
    import boto3  # noqa: PLC0415

    item = run(boto3.resource("dynamodb"))
    return {"totalCars": item["totalCars"], "computedAt": item["computedAt"]}
