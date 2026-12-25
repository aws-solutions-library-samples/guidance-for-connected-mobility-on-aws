# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Daily vehicle attribute coverage job (spec 2026-12-17-platform-core-modules, D12, Design § 10 "Coverage").

Run: deployment/.venv/bin/python -m pytest -q services/vehicle_attribute_coverage/tests

Mutant: read page 1 only (drop the LastEvaluatedKey loop) -> test_scan_follows_last_evaluated_key_to_the_end and
test_counts_cars_past_page_one fail.
"""
from __future__ import annotations

import ast
import datetime as dt
import json
import logging
import sys
from decimal import Decimal
from pathlib import Path

import pytest

_SERVICE = Path(__file__).resolve().parents[1]
_REPO = _SERVICE.parents[1]
if str(_SERVICE) not in sys.path:
    sys.path.insert(0, str(_SERVICE))

import handler as cov  # noqa: E402

_NOW = dt.datetime(2026, 12, 22, 5, 0, 0, tzinfo=dt.timezone.utc)


class FakeTable:
    """Scan pages (each a list of rows) and GetItem rows keyed by the JSON of the key; records every call."""

    def __init__(self, pages=None, items=None):
        self.pages = pages or [[]]
        self.items = items or {}
        self.scans: list[dict] = []
        self.gets: list[dict] = []
        self.puts: list[dict] = []

    def scan(self, **kwargs):
        self.scans.append(kwargs)
        index = kwargs.get("ExclusiveStartKey", {}).get("page", 0)
        page = {"Items": [dict(r) for r in self.pages[index]]}
        if index + 1 < len(self.pages):
            page["LastEvaluatedKey"] = {"page": index + 1}
        return page

    def get_item(self, Key):  # noqa: N803
        self.gets.append(Key)
        item = self.items.get(json.dumps(Key, sort_keys=True))
        return {"Item": dict(item)} if item is not None else {}

    def put_item(self, Item):  # noqa: N803
        self.puts.append(Item)
        return {}


class FakeDynamo:
    def __init__(self, tables: dict):
        self.tables = tables

    def Table(self, name):  # noqa: N802
        return self.tables[name]


def _model_key(name, version):
    return json.dumps({"pk": f"MODEL#{name}#{version}", "sk": f"MODEL#{name}"}, sort_keys=True)


def _fleet_key(fleet_id):
    return json.dumps({"fleetId": fleet_id}, sort_keys=True)


_MODEL_V1 = {"bodyType": "sedan", "powertrain": "EV", "batteryCapacityKwh": Decimal("82.5")}
_MODEL_V2 = {"bodyType": "suv", "powertrain": "ICE_GASOLINE"}


def _car(vin, **kw):
    return {"vin": vin, "make": "Meridian", "model": "Azimuth", "year": 2024, **kw}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("VEHICLES_TABLE_NAME", "veh")
    monkeypatch.setenv("MODEL_MANIFEST_TABLE_NAME", "models")
    monkeypatch.setenv("FLEETS_TABLE_NAME", "fleets")
    monkeypatch.setenv("DASHBOARD_METRICS_CACHE_TABLE", "cache")
    monkeypatch.setenv("DEPLOYMENT_STAGE", "test")


def _world(pages):
    tables = {
        "veh": FakeTable(pages=pages),
        "models": FakeTable(items={_model_key("Azimuth", "1"): _MODEL_V1, _model_key("Azimuth", "2"): _MODEL_V2}),
        "fleets": FakeTable(items={_fleet_key("f-rental"): {"fleetId": "f-rental", "fleetType": "rental"}}),
        "cache": FakeTable(),
    }
    return FakeDynamo(tables), tables


def _run(pages, emitted=None):
    dynamo, tables = _world(pages)
    sink = emitted if emitted is not None else []
    item = cov.run(dynamo, now=_NOW, emit=lambda name, stage: sink.append((name, stage)))
    return item, tables


# ── Scan ─────────────────────────────────────────────────────────────────────

def test_scan_follows_last_evaluated_key_to_the_end(env):
    pages = [[_car("V1")], [_car("V2")], [_car("V3")]]
    item, tables = _run(pages)
    scans = tables["veh"].scans
    assert len(scans) == 3
    assert "ExclusiveStartKey" not in scans[0]
    assert [s["ExclusiveStartKey"] for s in scans[1:]] == [{"page": 1}, {"page": 2}]
    assert item["totalCars"] == 3


def test_scan_is_projected_to_catalogue_fields_plus_join_keys(env):
    _item, tables = _run([[_car("V1")]])
    scan = tables["veh"].scans[0]
    assert scan["Select"] == "SPECIFIC_ATTRIBUTES"
    projected = sorted(scan["ExpressionAttributeNames"][a.strip()] for a in scan["ProjectionExpression"].split(","))
    assert projected == sorted([
        "attributes", "buildDate", "ecuHardware", "fleetId", "inServiceDate", "make", "market", "model",
        "modelManifestName", "modelManifestVersion", "plant", "silBench", "testVehicle", "trim", "vin", "year",
    ])
    assert projected == cov.projected_attributes(cov.load_catalogue())


# ── Join ─────────────────────────────────────────────────────────────────────

def test_join_reads_the_cars_own_model_version_and_caches_it(env):
    pages = [[
        _car("V1", modelManifestName="Azimuth", modelManifestVersion=Decimal("1")),
        _car("V2", modelManifestName="Azimuth", modelManifestVersion=1),
        _car("V3", modelManifestName="Azimuth", modelManifestVersion="2"),
        _car("V4", modelManifestName="Azimuth", modelManifestVersion="9"),  # no such version: absent
    ]]
    item, tables = _run(pages)
    attrs = item["attributes"]
    assert attrs["bodyType"] == {"carsWithValue": 3}
    assert attrs["powertrain"] == {"carsWithValue": 3}
    assert attrs["batteryCapacityKwh"] == {"carsWithValue": 2}  # v2 is ICE, no battery
    # One GetItem per model version, never per car.
    assert sorted(k["pk"] for k in tables["models"].gets) == ["MODEL#Azimuth#1", "MODEL#Azimuth#2",
                                                              "MODEL#Azimuth#9"]


def test_join_reads_fleet_row_once_per_fleet(env):
    pages = [[_car("V1", fleetId="f-rental"), _car("V2", fleetId="f-rental"), _car("V3", fleetId="f-gone")]]
    item, tables = _run(pages)
    assert item["attributes"]["usage"] == {"carsWithValue": 2}
    assert sorted(k["fleetId"] for k in tables["fleets"].gets) == ["f-gone", "f-rental"]


def test_counts_cars_past_page_one(env):
    pages = [[_car("V1", plant="P1")], [_car("V2", plant="P2", trim="LR")]]
    item, _ = _run(pages)
    assert item["attributes"]["plant"] == {"carsWithValue": 2}
    assert item["attributes"]["trim"] == {"carsWithValue": 1}


def test_family_counts_a_car_once(env):
    pages = [[_car("V1", ecuHardware={"TCU": "A1", "BMS": "B2"}), _car("V2")]]
    item, _ = _run(pages)
    assert item["attributes"]["hardwareRevision"] == {"carsWithValue": 1}


# ── Ambiguous owner value ────────────────────────────────────────────────────

def test_ambiguous_owner_value_is_logged_with_vin_and_metric_emitted(env, caplog):
    pages = [[
        _car("VAMBIG00000000001", attributes={"fleetType": "OEM-Owner"}),
        _car("VOWNER00000000002", attributes={"fleetType": "oem-owner"}),
        _car("VFLEET00000000003", attributes={"fleetType": "rental"}),
    ]]
    emitted: list = []
    with caplog.at_level(logging.WARNING):
        item, _ = _run(pages, emitted)
    lines = [r.getMessage() for r in caplog.records if "OwnerTypeAmbiguous" in r.getMessage()]
    assert lines == ["OwnerTypeAmbiguous vin=VAMBIG00000000001 attribute=ownerType"]
    assert emitted == [("OwnerTypeAmbiguous", "test")]
    assert item["attributes"]["ownerType"] == {"carsWithValue": 2}


def test_emf_line_shape(capsys):
    cov.emit_metric("OwnerTypeAmbiguous", "test")
    line = json.loads(capsys.readouterr().out.strip())
    directive = line["_aws"]["CloudWatchMetrics"][0]
    assert directive["Namespace"] == "Platform/VehicleAttributes"
    assert directive["Dimensions"] == [["stage"]]
    assert directive["Metrics"] == [{"Name": "OwnerTypeAmbiguous", "Unit": "Count"}]
    assert line["stage"] == "test" and line["OwnerTypeAmbiguous"] == 1


# ── Item shape ───────────────────────────────────────────────────────────────

def _routes_coverage_key() -> dict:
    src = (_REPO / "modules/cms_ui/source/handlers/main_api/vehicle_attribute_routes.py").read_text()
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "COVERAGE_KEY" for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError("COVERAGE_KEY not found in vehicle_attribute_routes.py")


def test_item_written_under_the_key_the_catalogue_route_reads(env):
    item, tables = _run([[_car("V1")]])
    assert tables["cache"].puts == [item]
    assert cov.COVERAGE_KEY == _routes_coverage_key()
    served = {k: v for k, v in item.items() if k not in _routes_coverage_key()}  # what get_catalogue returns
    assert set(served) == {"computedAt", "totalCars", "attributes"}
    assert served["computedAt"] == "2026-12-22T05:00:00Z"
    assert served["totalCars"] == 1
    catalogue = cov.load_catalogue()
    expected = {a["name"] for a in catalogue["attributes"]} | {f["name"] for f in catalogue["families"]}
    assert set(served["attributes"]) == expected
    assert all(set(v) == {"carsWithValue"} and isinstance(v["carsWithValue"], int)
               for v in served["attributes"].values())
    assert served["attributes"]["make"] == {"carsWithValue": 1}
    assert served["attributes"]["bodyType"] == {"carsWithValue": 0}


def test_empty_table_writes_zero_coverage(env):
    item, tables = _run([[]])
    assert item["totalCars"] == 0
    assert tables["cache"].puts and all(v == {"carsWithValue": 0} for v in item["attributes"].values())


def test_missing_table_env_fails_loudly(monkeypatch):
    monkeypatch.delenv("VEHICLES_TABLE_NAME", raising=False)
    monkeypatch.setenv("DASHBOARD_METRICS_CACHE_TABLE", "cache")
    with pytest.raises(RuntimeError):
        cov.run(FakeDynamo({"cache": FakeTable()}), now=_NOW)
