# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""StorageStack's platform contract keys point at the right tables (spec 2026-12-17-platform-core-modules, G3 T1).

The contract test only checks each /platform/<stage>/* parameter exists with its type. This file checks the values:
each stream key resolves to its own table's stream, each tables/<logical> key to that table, and the critical-events
keys equal the /cms/<stage>/critical-events/* values the stack already writes.

Run (from deployment/):
    .venv/bin/python -m pytest -q stacks/tests/test_storage_platform_keys.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_DEPLOYMENT = Path(__file__).resolve().parents[2]
for _d in (str(_DEPLOYMENT), str(_DEPLOYMENT / "tests")):
    if _d not in sys.path:
        sys.path.insert(0, _d)

pytest.importorskip("aws_cdk", reason="needs a CDK-enabled interpreter (use .venv/bin/python)")

_STAGE = "test"


@pytest.fixture(scope="module")
def template() -> dict:
    from platform_writers.data_writers import build_storage

    return build_storage(_STAGE)


def _params(template: dict) -> dict[str, object]:
    return {r["Properties"]["Name"]: r["Properties"]["Value"]
            for r in template["Resources"].values() if r["Type"] == "AWS::SSM::Parameter"}


def _table_name_of(template: dict, logical_id: str) -> str:
    resource = template["Resources"][logical_id]
    assert resource["Type"] == "AWS::DynamoDB::Table", logical_id
    return resource["Properties"]["TableName"]


def _stream_table(template: dict, value) -> str:
    """The TableName whose StreamArn a parameter value is."""
    assert isinstance(value, dict) and "Fn::GetAtt" in value, f"not a stream GetAtt: {value!r}"
    logical_id, attr = value["Fn::GetAtt"]
    assert attr == "StreamArn", value
    return _table_name_of(template, logical_id)


def _ref_table(template: dict, value) -> str:
    if isinstance(value, str):
        return value
    assert isinstance(value, dict) and set(value) == {"Ref"}, f"not a table Ref: {value!r}"
    return _table_name_of(template, value["Ref"])


def test_stream_keys_resolve_to_their_own_table(template):
    params = _params(template)
    root = f"/platform/{_STAGE}"
    assert _stream_table(template, params[f"{root}/streams/vehicles"]) == f"cms-{_STAGE}-storage-vehicles"
    assert _stream_table(template, params[f"{root}/streams/critical-events"]) == f"cms-{_STAGE}-critical-events"


@pytest.mark.parametrize("logical,table", [
    ("vehicles", "storage-vehicles"), ("commands", "storage-commands"), ("telemetry", "storage-telemetry"),
    ("maintenance-alerts", "storage-maintenance-alerts"), ("charging-sessions", "storage-charging-sessions"),
    ("fleets", "storage-fleets"), ("safety-events", "storage-safety-events"), ("critical-events", "critical-events"),
])
def test_table_keys_resolve_to_their_table(template, logical, table):
    value = _params(template)[f"/platform/{_STAGE}/tables/{logical}"]
    assert _ref_table(template, value) == f"cms-{_STAGE}-{table}"


def test_critical_events_keys_equal_the_cms_keys(template):
    params = _params(template)
    for name in ("table-name", "stream-arn"):
        assert params[f"/platform/{_STAGE}/critical-events/{name}"] == params[f"/cms/{_STAGE}/critical-events/{name}"]


def test_vehicle_attribute_keys_come_from_the_contract(template):
    from stacks._platform_keys import load_contract

    attrs = load_contract()["vehicleAttributes"]
    params = _params(template)
    assert params[f"/platform/{_STAGE}/vehicle-attributes/catalogue-version"] == str(attrs["catalogueVersion"])
    assert json.loads(params[f"/platform/{_STAGE}/events/vehicle-attributes-changed"]) == attrs["changeEvent"]
