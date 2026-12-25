# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Resolved vehicle attribute view (spec 2026-12-17-platform-core-modules, D12, Design § 10)."""
from decimal import Decimal

import pytest

from cms_platform_runtime.vehicle_attributes import (
    OWNER_TYPE_AMBIGUOUS, TYPE_DROPPED, load_catalogue, resolve,
)

CATALOGUE = load_catalogue()
USAGE_TYPES = ["rental", "delivery", "field", "field_service", "public", "city"]


def run(vehicle, model=None, fleet=None):
    metrics = []
    view = resolve(vehicle, model, fleet, CATALOGUE, metric=lambda name, attr: metrics.append((name, attr)))
    return view, metrics


def test_full_view_and_sources():
    vehicle = {
        "vin": "MRSYN00000000001", "make": "Meridian", "model": "Aurora", "year": Decimal("2025"),
        "plant": "MRD-01", "buildDate": "2025-03-01", "market": "US", "trim": "LR",
        "inServiceDate": "2025-04-10", "testVehicle": False, "silBench": True,
        "ecuHardware": {"TCU": "B2", "BMS": "rev.4"},
        "attributes": {"fleetType": "rental", "primaryUse": "x"},
    }
    model = {"bodyType": "suv", "powertrain": "EV", "batteryCapacityKwh": Decimal("77.4")}
    fleet = {"fleetId": "fleet-syn-1", "fleetType": "delivery"}
    view, metrics = run(vehicle, model, fleet)
    assert view["values"] == {
        "make": "Meridian", "model": "Aurora", "modelYear": 2025, "plant": "MRD-01", "buildDate": "2025-03-01",
        "market": "US", "trim": "LR", "inServiceDate": "2025-04-10", "testVehicle": False, "silBench": True,
        "ownerType": "fleet", "bodyType": "suv", "powertrain": "EV", "batteryCapacityKwh": 77.4,
        "usage": "delivery", "hardwareRevision.BMS": "rev.4", "hardwareRevision.TCU": "B2",
    }
    assert view["source"]["make"] == "row"
    assert view["source"]["bodyType"] == "model"
    assert view["source"]["usage"] == "fleet"
    assert view["source"]["hardwareRevision.TCU"] == "row"
    assert view["catalogueVersion"] == CATALOGUE["catalogueVersion"]
    assert metrics == []


def test_absent_is_never_none_or_empty():
    view, _ = run({"vin": "V", "make": "", "plant": None, "market": "   "}, None, None)
    assert view["values"] == {}
    assert view["source"] == {}
    assert None not in view["values"].values()


def test_whole_decimal_becomes_int_fraction_becomes_float():
    view, _ = run({"year": Decimal("2024")}, {"batteryCapacityKwh": Decimal("80")})
    assert view["values"]["modelYear"] == 2024 and type(view["values"]["modelYear"]) is int
    assert type(view["values"]["batteryCapacityKwh"]) is int
    view, _ = run({}, {"batteryCapacityKwh": Decimal("77.4")})
    assert view["values"]["batteryCapacityKwh"] == 77.4 and type(view["values"]["batteryCapacityKwh"]) is float


def test_legacy_string_year_of_digits_becomes_int():
    view, _ = run({"year": "2023"})
    assert view["values"]["modelYear"] == 2023


@pytest.mark.parametrize("vehicle,model,attr", [
    ({"year": "MY23"}, None, "modelYear"),
    ({"year": Decimal("1970")}, None, "modelYear"),
    ({"year": Decimal("2024.5")}, None, "modelYear"),
    ({"buildDate": "2025-3-1"}, None, "buildDate"),
    ({"buildDate": "2025-02-30"}, None, "buildDate"),
    ({"inServiceDate": "2025-04-10T08:00:00Z"}, None, "inServiceDate"),
    ({"market": "usa"}, None, "market"),
    ({"plant": "mrd 1"}, None, "plant"),
    ({"testVehicle": "true"}, None, "testVehicle"),
    ({}, {"bodyType": "limousine"}, "bodyType"),
    ({}, {"powertrain": "electric"}, "powertrain"),
    ({}, {"batteryCapacityKwh": Decimal("0")}, "batteryCapacityKwh"),
    ({}, {"batteryCapacityKwh": Decimal("301")}, "batteryCapacityKwh"),
    ({}, {"batteryCapacityKwh": True}, "batteryCapacityKwh"),
])
def test_wrong_type_is_dropped_and_counted(vehicle, model, attr):
    view, metrics = run(vehicle, model)
    assert attr not in view["values"]
    assert (TYPE_DROPPED, attr) in metrics


def test_trim_battery_overrides_model_battery():
    model = {"batteryCapacityKwh": Decimal("77.4"), "trims": {"SR": {"batteryCapacityKwh": Decimal("58")},
                                                               "2.0T": {"batteryCapacityKwh": Decimal("60.5")}}}
    assert run({"trim": "SR"}, model)[0]["values"]["batteryCapacityKwh"] == 58
    assert run({"trim": "2.0T"}, model)[0]["values"]["batteryCapacityKwh"] == 60.5
    assert run({"trim": "LR"}, model)[0]["values"]["batteryCapacityKwh"] == 77.4
    assert run({}, model)[0]["values"]["batteryCapacityKwh"] == 77.4


def test_hardware_revision_family_reads_ecu_hardware_map():
    view, metrics = run({"ecuHardware": {"TCU": "B2", "bad key!": "x", "ADAS": "has space", "IVI": ""}})
    assert view["values"] == {"hardwareRevision.TCU": "B2"}
    assert (TYPE_DROPPED, "hardwareRevision") in metrics
    assert not any("bad key" in attr for _name, attr in metrics)
    assert (TYPE_DROPPED, "hardwareRevision.ADAS") in metrics
    view, _ = run({})
    assert not [k for k in view["values"] if k.startswith("hardwareRevision")]


@pytest.mark.parametrize("raw,expected", [
    ("oem-owner", "customer"),
    ("company", "company"),
    ("cs-demo", "company"),
    ("test", "company"),
    ("fleet", "fleet"),
    ("rental", "fleet"),
    ("anything-else", "fleet"),
])
def test_owner_type_read_map(raw, expected):
    view, metrics = run({"attributes": {"fleetType": raw}})
    assert view["values"]["ownerType"] == expected
    assert view["source"]["ownerType"] == "row"
    assert metrics == []


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_owner_type_blank_is_absent_not_counted(raw):
    view, metrics = run({"attributes": {"fleetType": raw}})
    assert "ownerType" not in view["values"]
    assert metrics == []


@pytest.mark.parametrize("raw", ["OEM-Owner", " oem-owner ", "oem-owner\n", "OEM - OWNER"])
def test_owner_type_ambiguous_is_absent_and_counted(raw):
    view, metrics = run({"attributes": {"fleetType": raw}})
    assert "ownerType" not in view["values"]
    assert metrics == [(OWNER_TYPE_AMBIGUOUS, "ownerType")]


def test_owner_type_missing_attributes_map_is_absent():
    assert "ownerType" not in run({})[0]["values"]
    assert "ownerType" not in run({"attributes": "not-a-map"})[0]["values"]


@pytest.mark.parametrize("fleet_type", USAGE_TYPES)
def test_usage_for_the_six_fleet_types(fleet_type):
    view, _ = run({}, None, {"fleetType": fleet_type})
    assert view["values"]["usage"] == fleet_type


@pytest.mark.parametrize("fleet_type", ["company", "corporate", "oem-owner", "Rental"])
def test_usage_other_fleet_types_absent_and_not_counted(fleet_type):
    view, metrics = run({}, None, {"fleetType": fleet_type})
    assert "usage" not in view["values"]
    assert metrics == []


def test_usage_catalogue_lists_exactly_six():
    usage = next(a for a in CATALOGUE["attributes"] if a["name"] == "usage")
    assert usage["values"] == USAGE_TYPES


def test_no_fleet_or_model_row_means_absent():
    view, _ = run({"make": "Meridian"}, None, None)
    assert view["values"] == {"make": "Meridian"}


def test_legacy_fields_are_ignored():
    vehicle = {
        "purchaseDate": "2024-01-01", "batteryCapacityKwh": Decimal("99"), "vehicleType": "SUV", "fuelType": "EV",
        "attributes": {"fuelType": "EV"},
        "startingFacts": {"make": "X", "model": "Y", "bodyType": "sedan", "powertrain": "electric",
                          "batteryCapacityKwh": 70, "inServiceDate": "2024-02-02"},
    }
    view, _ = run(vehicle, None, None)
    assert view["values"] == {}


def test_accepts_whole_contract_too():
    import json
    from cms_platform_runtime.vehicle_attributes import CONTRACT_PATH
    contract = json.loads(CONTRACT_PATH.read_text())
    assert resolve({"make": "M"}, None, None, contract)["values"] == {"make": "M"}


def test_float_input_and_non_finite():
    assert run({}, {"batteryCapacityKwh": 80.0})[0]["values"]["batteryCapacityKwh"] == 80
    assert "batteryCapacityKwh" not in run({}, {"batteryCapacityKwh": Decimal("NaN")})[0]["values"]
    assert "batteryCapacityKwh" not in run({}, {"batteryCapacityKwh": float("inf")})[0]["values"]


@pytest.mark.parametrize("raw", ["2025\n", "\uff12\uff10\uff12\uff15", " 2025", "2025 ", "\u0662\u0660\u0662\u0665"])
def test_digit_string_year_needs_ascii_digits_only(raw):
    view, metrics = run({"year": raw})
    assert "modelYear" not in view["values"]
    assert (TYPE_DROPPED, "modelYear") in metrics


@pytest.mark.parametrize("key", ["TCU\n", "bad key!", "x" * 200, "\uff34CU"])
def test_hardware_revision_bad_key_is_counted_under_the_family_name(key):
    view, metrics = run({"ecuHardware": {key: "B2"}})
    assert not any(name.startswith("hardwareRevision") for name in view["values"])
    assert metrics == [(TYPE_DROPPED, "hardwareRevision")]
