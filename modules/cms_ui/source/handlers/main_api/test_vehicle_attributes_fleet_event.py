# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fleet routes put one vehicle-attributes-changed event after a successful write (spec
2026-12-17-platform-core-modules, Design § 10 "Change events").

Detail ``{"scope": "fleet", "fleetId": ...}`` on the default bus, Source and DetailType from the contract's
``vehicleAttributes.changeEvent``. A PutEvents failure is logged and counted (EMF ``VehicleAttributesEventPutFailed``,
namespace ``Platform/VehicleAttributes``, dimension ``stage``) and the fleet write still succeeds. No event when the
write didn't happen. The events client is a fake; nothing reaches AWS.

Run (from the repo root):
    deployment/.venv/bin/python -m pytest modules/cms_ui/source/handlers/main_api/test_vehicle_attributes_fleet_event.py -q
"""
import importlib
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

MAIN_API = Path(__file__).resolve().parent
CONTRACT = MAIN_API / "platform-contract.json"
FLEET_ID = "fleet-syn-1"


class FakeEvents:
    def __init__(self, fail: str = ""):
        self.entries = []
        self.fail = fail

    def put_events(self, Entries):  # noqa: N803 - boto3 name
        self.entries.extend(Entries)
        if self.fail == "raise":
            raise RuntimeError("synthetic PutEvents failure")
        if self.fail == "refused":
            return {"FailedEntryCount": 1, "Entries": [{"ErrorCode": "AccessDeniedException"}]}
        return {"FailedEntryCount": 0, "Entries": [{"EventId": "e-1"}]}


@pytest.fixture
def api(monkeypatch):
    for key, value in {
        "AWS_REGION": "us-west-2", "AWS_DEFAULT_REGION": "us-west-2",
        "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_ENDPOINT_URL": "http://127.0.0.1:9", "REDIS_ENDPOINT": "", "DEPLOYMENT_STAGE": "test",
        "FLEETS_TABLE_NAME": "test-fleets", "VEHICLES_TABLE_NAME": "test-vehicles",
        "FLEET_ENROLLMENT_TABLE_NAME": "test-enrollment", "DASHBOARD_METRICS_CACHE_TABLE": "test-cache",
        "MODEL_MANIFEST_TABLE_NAME": "test-model-manifest", "SAFETY_EVENTS_TABLE_NAME": "test-safety-events",
        "DRIVERS_TABLE_NAME": "test-drivers", "SERVICE_HISTORY_TABLE_NAME": "test-service-history",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("ROUTE_OWNER", raising=False)
    monkeypatch.syspath_prepend(str(MAIN_API))
    index = importlib.import_module("index")
    writes = importlib.import_module("vehicle_attribute_writes")

    def make(fail: str = "", fleet_exists: bool = True):
        table = MagicMock()
        table.get_item.return_value = {"Item": {"fleetId": FLEET_ID, "name": "n"}} if fleet_exists else {}
        table.update_item.return_value = {"Attributes": {"fleetId": FLEET_ID, "name": "renamed"}}
        table.scan.return_value = {"Items": []}
        resource = MagicMock()
        resource.Table.return_value = table
        monkeypatch.setattr(index, "dynamodb", resource, raising=False)
        events = FakeEvents(fail)
        monkeypatch.setattr(writes, "_events_client", events)
        return index, table, events

    return make


def _invoke(index, method: str, path: str, body=None, groups: str = "platform-admin") -> dict:
    return index.handler({
        "httpMethod": method, "path": path, "resource": "/{proxy+}", "headers": {},
        "queryStringParameters": None, "pathParameters": {"proxy": path.lstrip("/")},
        "body": json.dumps(body) if body is not None else None,
        "requestContext": {"authorizer": {"claims": {"cognito:groups": groups, "email": "syn@example.com"}}},
    }, None)


def test_event_constants_equal_the_contract():
    sys.path.insert(0, str(MAIN_API))
    writes = importlib.import_module("vehicle_attribute_writes")
    change_event = json.loads(CONTRACT.read_text())["vehicleAttributes"]["changeEvent"]
    assert writes.VEHICLE_ATTRIBUTES_EVENT_SOURCE == change_event["source"]
    assert writes.VEHICLE_ATTRIBUTES_EVENT_DETAIL_TYPE == change_event["detailType"]


WRITES = [
    ("create", "POST", "/api/v1/fleets", {"entry": {"name": "Syn"}}, 201),
    ("update", "PUT", f"/api/v1/fleets/{FLEET_ID}", {"name": "renamed"}, 200),
    ("delete", "DELETE", f"/api/v1/fleets/{FLEET_ID}", None, 200),
]


@pytest.mark.parametrize("case, method, path, body, status", WRITES, ids=[w[0] for w in WRITES])
def test_a_fleet_write_puts_one_fleet_event(api, case, method, path, body, status):
    index, _, events = api()
    response = _invoke(index, method, path, body)
    assert response["statusCode"] == status, response
    assert len(events.entries) == 1, events.entries
    entry = events.entries[0]
    change_event = json.loads(CONTRACT.read_text())["vehicleAttributes"]["changeEvent"]
    assert entry["Source"] == change_event["source"] and entry["DetailType"] == change_event["detailType"]
    assert "EventBusName" not in entry  # the default bus
    detail = json.loads(entry["Detail"])
    if case == "create":
        assert detail == {"scope": "fleet", "fleetId": json.loads(response["body"])["fleet"]["fleetId"]}
    else:
        assert detail == {"scope": "fleet", "fleetId": FLEET_ID}


@pytest.mark.parametrize("fail", ["raise", "refused"])
@pytest.mark.parametrize("case, method, path, body, status", WRITES, ids=[w[0] for w in WRITES])
def test_a_put_events_failure_is_counted_and_the_write_succeeds(api, capsys, fail, case, method, path, body, status):
    index, _, events = api(fail)
    response = _invoke(index, method, path, body)
    assert response["statusCode"] == status, response
    assert len(events.entries) == 1
    emf = [json.loads(line) for line in capsys.readouterr().out.splitlines()
           if line.startswith("{") and "VehicleAttributesEventPutFailed" in line]
    assert len(emf) == 1, emf
    metric = emf[0]
    assert metric["_aws"]["CloudWatchMetrics"] == [{
        "Namespace": "Platform/VehicleAttributes", "Dimensions": [["stage"]],
        "Metrics": [{"Name": "VehicleAttributesEventPutFailed", "Unit": "Count"}]}]
    assert metric["stage"] == "test" and metric["VehicleAttributesEventPutFailed"] == 1


@pytest.mark.parametrize("case, method, path, body", [
    ("update-missing", "PUT", f"/api/v1/fleets/{FLEET_ID}", {"name": "x"}),
    ("delete-missing", "DELETE", f"/api/v1/fleets/{FLEET_ID}", None),
])
def test_no_event_when_the_fleet_is_not_found(api, case, method, path, body):
    index, _, events = api(fleet_exists=False)
    assert _invoke(index, method, path, body)["statusCode"] == 404
    assert events.entries == []


@pytest.mark.parametrize("case, method, path, body, status", WRITES, ids=[w[0] for w in WRITES])
def test_no_event_when_the_caller_may_not_write(api, case, method, path, body, status):
    index, table, events = api()
    assert _invoke(index, method, path, body, groups="fleet-operator")["statusCode"] == 403
    assert events.entries == [] and not table.put_item.called and not table.delete_item.called


def test_no_event_when_the_fleet_write_fails(api):
    index, table, events = api()
    table.put_item.side_effect = RuntimeError("synthetic write failure")
    assert _invoke(index, "POST", "/api/v1/fleets", {"entry": {"name": "Syn"}})["statusCode"] >= 400
    assert events.entries == []
