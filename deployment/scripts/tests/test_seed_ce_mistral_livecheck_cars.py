# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for ``seed_ce_mistral_livecheck_cars.py`` (critical-events stage 2, plan § 4 option B).

Tables are moto DynamoDB (stubbed; no AWS). moto applies ``TransactWriteItems`` conditions atomically, like the
service. This group still needs a live read-back after the real ``--apply`` (plan § 4 step 6).

Mutation checks (2026-12-12, each mutant run against this file, then reverted):
  * Refusal: dropped ``ConditionExpression`` from ``transact_items``'s puts ->
    ``test_apply_refuses_when_id_exists_even_past_precheck``, ``test_existing_enrollment_refuses_with_zero_writes``
    and ``test_transact_puts_are_all_conditional`` failed (existing rows overwritten / condition missing).
  * Refusal, pre-check: made ``existing_ids`` return ``[]`` -> ``test_existing_id_refuses_with_zero_writes`` still
    passed (the transaction refuses on its own) and ``test_precheck_reports_existing_id`` failed.
  * Owner-field guard: made ``_has_owner_field`` return ``False`` ->
    ``test_owner_field_guard_refuses[ownerDriverId]``, ``[ownerId]`` and ``[nested]`` failed.
"""
from __future__ import annotations

import os
import sys

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import seed_ce_mistral_livecheck_cars as s  # noqa: E402

REGION = "us-west-2"
STAGE = "staging"
VEH = f"cms-{STAGE}-storage-vehicles"
ENR = f"cms-{STAGE}-storage-fleet-enrollment"
MODEL = f"cms-{STAGE}-model-manifest"


@pytest.fixture
def aws(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                 "AWS_SESSION_TOKEN": "testing", "AWS_DEFAULT_REGION": REGION, "AWS_REGION": REGION,
                 "DEPLOYMENT_STAGE": STAGE}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        session = boto3.Session(region_name=REGION)
        c = session.client("dynamodb")
        c.create_table(TableName=VEH, BillingMode="PAY_PER_REQUEST",
                       KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                       AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}])
        for name, (h, r) in {ENR: ("PK", "SK"), MODEL: ("pk", "sk")}.items():
            c.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                           KeySchema=[{"AttributeName": h, "KeyType": "HASH"},
                                      {"AttributeName": r, "KeyType": "RANGE"}],
                           AttributeDefinitions=[{"AttributeName": h, "AttributeType": "S"},
                                                 {"AttributeName": r, "AttributeType": "S"}])
        session.resource("dynamodb").Table(MODEL).put_item(Item={
            "pk": "MODEL#MERIDIAN-MISTRAL#1", "sk": "MODEL#MERIDIAN-MISTRAL", "status": "ACTIVE",
            "modelManifestVersion": "1", "powertrain": "ICE_GASOLINE", "decoderManifestRef": "meridian-mistral-v1"})
        yield session


def _scan(session, table):
    return session.resource("dynamodb").Table(table).scan()["Items"]


def test_dry_run_writes_nothing(aws):
    assert s.main([], session=aws) == 0
    assert _scan(aws, VEH) == [] and _scan(aws, ENR) == []


def test_apply_writes_exactly_four_rows(aws):
    assert s.main(["--apply"], session=aws) == 0
    vehicles, enrollments = _scan(aws, VEH), _scan(aws, ENR)
    assert sorted(v["vehicleId"] for v in vehicles) == list(s.VEHICLE_IDS)
    assert sorted((e["PK"], e["SK"]) for e in enrollments) == [
        (f"FLEET#{s.FLEET_ID}", f"VEHICLE#{vid}") for vid in s.VEHICLE_IDS]
    for v in vehicles:
        assert (v["model"], v["modelManifestName"], v["modelManifestVersion"], v["fuelType"], v["dataSource"]) == (
            "Mistral", "MERIDIAN-MISTRAL", "1", "gasoline", "vehicle-telemetry")
        assert v["vin"] == v["vehicleId"] and v["fleetId"] == s.FLEET_ID


def test_existing_id_refuses_with_zero_writes(aws):
    aws.resource("dynamodb").Table(VEH).put_item(Item={"vehicleId": s.VEHICLE_IDS[1], "marker": "pre-existing"})
    assert s.main(["--apply"], session=aws) == 1
    assert _scan(aws, VEH) == [{"vehicleId": s.VEHICLE_IDS[1], "marker": "pre-existing"}]
    assert _scan(aws, ENR) == []


def test_precheck_reports_existing_id(aws):
    aws.resource("dynamodb").Table(VEH).put_item(Item={"vehicleId": s.VEHICLE_IDS[0]})
    assert s.existing_ids(aws.resource("dynamodb").Table(VEH)) == [s.VEHICLE_IDS[0]]


def test_apply_refuses_when_id_exists_even_past_precheck(aws):
    """A row that appears after the pre-check (a race) is still refused by the conditional transaction."""
    ddb = aws.resource("dynamodb")
    ddb.Table(VEH).put_item(Item={"vehicleId": s.VEHICLE_IDS[0], "marker": "pre-existing"})
    vehicles, enrollments = s.build_rows("2026-12-12T00:00:00+00:00")
    with pytest.raises(s.Refused):
        s.apply(aws.client("dynamodb"), ddb.Table(MODEL), STAGE, vehicles, enrollments)
    assert _scan(aws, VEH) == [{"vehicleId": s.VEHICLE_IDS[0], "marker": "pre-existing"}]
    assert _scan(aws, ENR) == []


def test_existing_enrollment_refuses_with_zero_writes(aws):
    aws.resource("dynamodb").Table(ENR).put_item(Item={"PK": f"FLEET#{s.FLEET_ID}",
                                                      "SK": f"VEHICLE#{s.VEHICLE_IDS[0]}"})
    assert s.main(["--apply"], session=aws) == 1
    assert _scan(aws, VEH) == [] and len(_scan(aws, ENR)) == 1


def test_transact_puts_are_all_conditional():
    vehicles, enrollments = s.build_rows("t")
    items = s.transact_items(STAGE, vehicles, enrollments)
    assert len(items) == 4
    for it in items:
        put = it["Put"]
        assert put["ConditionExpression"] == "attribute_not_exists(#k)"
        assert put["ExpressionAttributeNames"]["#k"] in ("vehicleId", "PK")


def test_inactive_model_refuses_with_zero_writes(aws):
    aws.resource("dynamodb").Table(MODEL).update_item(
        Key={"pk": "MODEL#MERIDIAN-MISTRAL#1", "sk": "MODEL#MERIDIAN-MISTRAL"},
        UpdateExpression="SET #s = :r", ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":r": "RETIRED"})
    assert s.main(["--apply"], session=aws) == 1
    assert _scan(aws, VEH) == [] and _scan(aws, ENR) == []


def test_rows_have_no_owner_fields():
    vehicles, enrollments = s.build_rows("t")
    for row in vehicles + enrollments:
        assert not ({"ownerDriverId", "ownerId"} & set(row))
        assert not ({"ownerDriverId", "ownerId"} & set(row.get("attributes", {})))


@pytest.mark.parametrize("where", ["ownerDriverId", "ownerId", "nested"])
def test_owner_field_guard_refuses(where):
    vehicles, enrollments = s.build_rows("t")
    if where == "nested":
        vehicles[0]["attributes"]["ownerDriverId"] = "DRV-1"
    else:
        vehicles[1][where] = "DRV-1"
    with pytest.raises(s.Refused, match="owner field"):
        s.check_rows(vehicles, enrollments)


def test_fleet_is_not_a_demo_fleet():
    assert s.FLEET_ID not in s.DEMO_FLEETS
    assert s.DEMO_FLEETS == {"demo-rental-carshare", "demo-lastmile-delivery", "demo-field-service",
                             "demo-city-public"}
    vehicles, enrollments = s.build_rows("t")
    assert {r["fleetId"] for r in vehicles + enrollments} == {s.FLEET_ID}


def test_demo_fleet_guard_refuses():
    vehicles, enrollments = s.build_rows("t")
    enrollments[0]["fleetId"] = "demo-field-service"
    with pytest.raises(s.Refused, match="demo fleet"):
        s.check_rows(vehicles, enrollments)


def test_never_the_two_forbidden_cars():
    assert not (set(s.VEHICLE_IDS) & {"MRDN0000000000009", "MRDN0000000000015"})
    vehicles, enrollments = s.build_rows("t")
    vehicles[0]["vehicleId"] = "MRDN0000000000009"
    with pytest.raises(s.Refused):
        s.check_rows(vehicles, enrollments)
