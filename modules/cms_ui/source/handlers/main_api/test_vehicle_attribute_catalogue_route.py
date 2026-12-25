# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""GET /api/v1/vehicle-attributes/catalogue (spec 2026-12-17-platform-core-modules, Design § 10).

The catalogue from the shared contract plus coverage read from the dashboard_metrics_cache item
``vehicle_attribute_routes.COVERAGE_KEY``; no item means ``coverage: null``. Any signed-in user may read it.
Also pins ``strip_owner_attributes`` as a copy that never mutates the (cached) row.
"""
import copy
import importlib
import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
sys.path.insert(0, str(REPO / "shared" / "python"))
sys.path.insert(0, str(HERE))

CACHE = "test-dashboard-metrics"


class _Table:
    def __init__(self, key_field, items=()):
        self.key_field = key_field
        self.items = [copy.deepcopy(i) for i in items]
        self.reads = []

    def get_item(self, Key, **_):  # noqa: N803
        if set(Key) != {self.key_field}:
            raise AssertionError(f"wrong key schema: {Key}")
        self.reads.append(Key)
        for item in self.items:
            if item.get(self.key_field) == Key[self.key_field]:
                return {"Item": copy.deepcopy(item)}
        return {}

    def query(self, **_):
        return {"Items": []}

    def scan(self, **_):
        return {"Items": [], "Count": 0}


class _Resource:
    def __init__(self, tables):
        self.tables = tables

    def Table(self, name):  # noqa: N802
        return self.tables.setdefault(name, _Table("id"))


@pytest.fixture
def api(monkeypatch):
    for key, value in {
        "AWS_REGION": "us-west-2", "AWS_DEFAULT_REGION": "us-west-2",
        "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_ENDPOINT_URL": "http://127.0.0.1:9", "REDIS_ENDPOINT": "", "DEPLOYMENT_STAGE": "test",
        "VEHICLES_TABLE_NAME": "test-vehicles", "FLEET_ENROLLMENT_TABLE_NAME": "test-enrollment",
        "DASHBOARD_METRICS_CACHE_TABLE": CACHE,
        # index.py refuses requests before routing unless these are set (it never reads them on this route).
        "SAFETY_EVENTS_TABLE_NAME": "test-safety-events", "FLEETS_TABLE_NAME": "test-fleets",
        "DRIVERS_TABLE_NAME": "test-drivers", "SERVICE_HISTORY_TABLE_NAME": "test-service-history",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("ROUTE_OWNER", raising=False)
    index = importlib.import_module("index")
    routes = importlib.import_module("vehicle_attribute_routes")

    def make(cache_items=()):
        cache = _Table("metricKey", cache_items)
        monkeypatch.setattr(index, "dynamodb", _Resource({CACHE: cache, "test-vehicles": _Table("vehicleId")}))
        return index, routes, cache

    return make


def _get(index, groups="fleet-guest", signed_in=True):
    authorizer = {"claims": {"cognito:groups": groups, "email": "syn@example.com", "custom:fleetIds": ""}} \
        if signed_in else {}
    event = {"httpMethod": "GET", "path": "/api/v1/vehicle-attributes/catalogue", "resource": "/{proxy+}",
             "headers": {}, "queryStringParameters": None, "body": None,
             "requestContext": {"authorizer": authorizer}}
    return index.handler(event, None)


def _contract_section():
    return json.loads((REPO / "shared" / "contract" / "platform-contract.json").read_text())["vehicleAttributes"]


@pytest.mark.parametrize("groups", ["platform-admin", "fleet-operator", "fleet-viewer", "fleet-guest", "agent", ""])
def test_catalogue_is_served_to_any_signed_in_user(api, groups):
    index, _, _ = api()
    response = _get(index, groups)
    assert response["statusCode"] == 200, response
    body = json.loads(response["body"])
    assert body["catalogue"] == _contract_section()
    names = {a["name"] for a in body["catalogue"]["attributes"]}
    assert {"plant", "ownerType", "inServiceDate", "usage"} <= names


def test_catalogue_refuses_a_caller_with_no_claims(api):
    index, _, _ = api()
    response = _get(index, signed_in=False)
    assert response["statusCode"] == 401, response
    assert "catalogue" not in (response.get("body") or "")


def test_coverage_is_null_until_the_job_writes_it(api):
    index, routes, cache = api()
    body = json.loads(_get(index)["body"])
    assert body["coverage"] is None
    assert cache.reads == [routes.COVERAGE_KEY]


def test_coverage_is_read_from_the_metrics_cache_item(api):
    routes = importlib.import_module("vehicle_attribute_routes")
    item = dict(routes.COVERAGE_KEY, computedAt="2026-12-22T03:00:00Z", totalCars=Decimal("40"),
                attributes={"plant": {"carsWithValue": Decimal("12")}, "bodyType": {"carsWithValue": Decimal("0")}})
    index, routes, _ = api([item, {"metricKey": "fleets_list", "computedAt": "other"}])
    body = json.loads(_get(index)["body"])
    assert body["coverage"] == {"computedAt": "2026-12-22T03:00:00Z", "totalCars": 40,
                                "attributes": {"plant": {"carsWithValue": 12}, "bodyType": {"carsWithValue": 0}}}


def test_coverage_key_is_a_dashboard_cache_partition_key():
    routes = importlib.import_module("vehicle_attribute_routes")
    assert set(routes.COVERAGE_KEY) == {"metricKey"}  # storage_stack.py dashboard_metrics_cache partition key


@pytest.mark.parametrize("groups", ["fleet-operator", "fleet-viewer", "", ["fleet-viewer"], None])
def test_strip_copies_and_never_mutates_the_row(groups):
    routes = importlib.import_module("vehicle_attribute_routes")
    owner = {"inServiceDate": "2025-01-15", "purchaseDate": "2025-01-15", "in_service_date": "2025-01-15",
             "purchasePrice": 41234, "annualInsurancePremium": 1789}
    row = dict(owner, vehicleId="MRSYN00000000001", startingFacts=dict(owner, make="Meridian"),
               attributes={"fleetType": "oem-owner", "primaryUse": "personal", "make": "Meridian", "model": "M1",
                           "year": 2024, "licensePlate": "SYN-1", "color": "red", "fuel_type": "EV",
                           "transmission": "auto"})
    before = copy.deepcopy(row)
    out = routes.strip_owner_attributes(row, groups)
    assert row == before
    assert out == {"vehicleId": "MRSYN00000000001", "startingFacts": {"make": "Meridian"},
                   "attributes": {"make": "Meridian", "model": "M1", "year": 2024, "licensePlate": "SYN-1",
                                  "color": "red", "fuel_type": "EV", "transmission": "auto"}}


@pytest.mark.parametrize("groups", ["fleet-viewer", None])
def test_strip_serves_no_attributes_that_are_not_a_map(groups):
    routes = importlib.import_module("vehicle_attribute_routes")
    assert routes.strip_owner_attributes({"vehicleId": "V", "attributes": "fleetType=oem-owner"}, groups) == {
        "vehicleId": "V"}


@pytest.mark.parametrize("key", ["inServiceDate", "purchaseDate", "in_service_date", "purchasePrice",
                                 "annualInsurancePremium", "attributes", "startingFacts"])
def test_owner_sort_keys_are_refused_outside_platform_admin(key):
    routes = importlib.import_module("vehicle_attribute_routes")
    assert routes.is_owner_sort_key(key, "fleet-viewer") and routes.is_owner_sort_key(key, None)
    assert not routes.is_owner_sort_key(key, "fleet-viewer,platform-admin")
    assert not routes.is_owner_sort_key("createdAt", "fleet-viewer")


@pytest.mark.parametrize("groups", ["platform-admin", ["platform-admin", "fleet-viewer"], "fleet-viewer,platform-admin"])
def test_strip_keeps_the_row_for_platform_admin(groups):
    routes = importlib.import_module("vehicle_attribute_routes")
    row = {"inServiceDate": "2025-01-15", "purchaseDate": "2025-01-15", "purchasePrice": 41234,
           "attributes": {"fleetType": "oem-owner", "primaryUse": "personal"}}
    assert routes.strip_owner_attributes(row, groups) == row


def test_attribute_metric_emf_timestamp_is_now(monkeypatch, capsys):
    # CloudWatch drops EMF data points more than two weeks old, so a fixed Timestamp (e.g. 0) is never counted.
    import time
    monkeypatch.setenv("DEPLOYMENT_STAGE", "test")
    routes = importlib.import_module("vehicle_attribute_routes")
    routes._emit_metric("VehicleAttributeTypeDropped", "bodyType")
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert abs(line["_aws"]["Timestamp"] - int(time.time() * 1000)) < 60_000
    assert line["VehicleAttributeTypeDropped"] == 1 and line["attribute"] == "bodyType"
