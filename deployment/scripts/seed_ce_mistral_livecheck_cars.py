#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Seed two Mistral (ICE gasoline) cars for the critical-events live check.

Spec ``.kiro/specs/2026-12-10-critical-events-stage-2``, plan ``run/t1_6_azimuth_mistral_plan.md`` § 4,
option B (T5.1 steps 1-3): two new Meridian Mistral cars, onboard (``dataSource: vehicle-telemetry``), in a test
fleet outside the four demo fleets, so the live-tier roster never picks them and the demo-fleet figures don't move.

Writes exactly four rows, in one DynamoDB transaction:
  * ``cms-{stage}-storage-vehicles``: one row per car (``vehicleId`` = VIN).
  * ``cms-{stage}-storage-fleet-enrollment``: ``PK=FLEET#ce-livecheck``, ``SK=VEHICLE#<id>`` per car.

Every put carries ``attribute_not_exists``. If either id (or either enrollment row) already exists the transaction is
cancelled, nothing is written, and the script exits 1. No fleet row is written for ``ce-livecheck`` (scope: vehicle
and enrollment rows only; staging had no such fleet row on 2026-12-12).

Override, recorded: ``seed_demo_population.py`` states MERIDIAN-MISTRAL is cloud-to-cloud. These two cars carry
``dataSource: vehicle-telemetry`` on purpose (plan § 4, option B); that is the user's decision for the live check,
not a change to the model's capability.

Rows carry no ``ownerDriverId``/``ownerId`` (stage 1's S9 gate). ``MRDN0000000000009`` and ``MRDN0000000000015``
are never written. NOT in this script: certificate provisioning, the FWE campaign row, the live-tier roster.

Ids: ``MRDN0000009000001`` and ``MRDN0000009000002``, sequence 9_000_001..2, outside every block ``revin_map`` uses
(low CMS ids, 1M csp, 2M dem, 3M 5yj, 4M gen). Both absent from ``cms-staging-storage-vehicles`` on 2026-12-12.

Usage (dry run is the default; read-only):
  DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 python3 deployment/scripts/seed_ce_mistral_livecheck_cars.py
  DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 python3 deployment/scripts/seed_ce_mistral_livecheck_cars.py --apply
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _lib.model_check import ModelNotActive, require_active_model  # noqa: E402

import boto3  # noqa: E402
from boto3.dynamodb.types import TypeSerializer  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402

VEHICLE_IDS = ("MRDN0000009000001", "MRDN0000009000002")
FLEET_ID = "ce-livecheck"
MODEL_NAME = "MERIDIAN-MISTRAL"
MODEL_VERSION = "1"

# The four demo fleets (live_tier_roster.SIZE_SPLIT). A live-check car in one of them could be ranked onto the tier.
DEMO_FLEETS = frozenset({"demo-rental-carshare", "demo-lastmile-delivery", "demo-field-service", "demo-city-public"})
# Cars the live check must never touch (plan § 4 step 7).
FORBIDDEN_IDS = frozenset({"MRDN0000000000009", "MRDN0000000000015"})
OWNER_FIELDS = ("ownerDriverId", "ownerId")

_BASE_LAT, _BASE_LON = 37.7749, -122.4194  # San Francisco, as seed_demo_population.py


class Refused(Exception):
    """The seed refuses to write; nothing was written."""


def vehicle_row(seq: int, vehicle_id: str, now: str) -> dict:
    """One Mistral row, shaped as ``seed_demo_population._new_mistral_vehicles`` except fleet and dataSource."""
    mileage = 15_000 + seq * 1_337
    return {
        "vehicleId": vehicle_id,
        "vin": vehicle_id,
        "fleetId": FLEET_ID,
        "name": f"Meridian Mistral CE live check #{seq}",
        "make": "Meridian",
        "model": "Mistral",
        "year": 2024,
        "vehicleType": "Sedan",
        "fuelType": "gasoline",
        "status": "active",
        "connectionStatus": "disconnected",
        "enrollmentStatus": "ACTIVE",
        "color": "CS Graphite",
        "licensePlate": f"CE-LC-{seq:04d}",
        "mileage": mileage,
        "odometer": mileage,
        "fuelLevel": 60,
        "lastSpeed": Decimal("0.0"),
        "totalTrips": 0,
        "lastLatitude": Decimal(str(round(_BASE_LAT + seq / 500.0, 6))),
        "lastLongitude": Decimal(str(round(_BASE_LON + seq / 500.0, 6))),
        "dataSource": "vehicle-telemetry",
        "modelManifestName": MODEL_NAME,
        "modelManifestVersion": MODEL_VERSION,
        "producer": "meridian",
        "attributes": {
            "fleetType": "test",
            "fuelType": "gasoline",
            "operationalCity": "San Francisco",
            "primaryUse": "critical-events-live-check",
        },
        "tenantType": "external",
        "isDemoVehicle": True,
        "vehicleEnvironment": "demo",
        "telemetryTier": "standard",
        "createdAt": now,
        "updatedAt": now,
    }


def enrollment_row(vehicle_id: str, now: str) -> dict:
    """Same shape as ``seed_generic_fleets.put_enrollment`` / ``enroll_demo_fleets_stage1.enrollment_item``."""
    return {"PK": f"FLEET#{FLEET_ID}", "SK": f"VEHICLE#{vehicle_id}", "fleetId": FLEET_ID,
            "vehicleId": vehicle_id, "enrolledAt": now}


def build_rows(now: str) -> tuple[list[dict], list[dict]]:
    vehicles = [vehicle_row(i + 1, vid, now) for i, vid in enumerate(VEHICLE_IDS)]
    enrollments = [enrollment_row(vid, now) for vid in VEHICLE_IDS]
    return vehicles, enrollments


def _has_owner_field(obj) -> bool:
    if isinstance(obj, dict):
        return any(k in OWNER_FIELDS or _has_owner_field(v) for k, v in obj.items())
    if isinstance(obj, list):
        return any(_has_owner_field(x) for x in obj)
    return False


def check_rows(vehicles: list[dict], enrollments: list[dict]) -> None:
    """Refuse rows that break the plan's guards. Runs before any read or write, dry run included."""
    if len(vehicles) != 2 or len(enrollments) != 2:
        raise Refused(f"expected 2 vehicles + 2 enrollments, got {len(vehicles)} + {len(enrollments)}")
    for row in vehicles + enrollments:
        vid = row["vehicleId"]
        if vid in FORBIDDEN_IDS:
            raise Refused(f"{vid} is a car the live check must never touch")
        if _has_owner_field(row):
            raise Refused(f"{vid}: row carries an owner field ({', '.join(OWNER_FIELDS)} are forbidden)")
        if row["fleetId"] in DEMO_FLEETS:
            raise Refused(f"{vid}: fleet {row['fleetId']!r} is a demo fleet; the live-tier roster could pick it")
    for v in vehicles:
        want = {"model": "Mistral", "modelManifestName": MODEL_NAME, "modelManifestVersion": MODEL_VERSION,
                "fuelType": "gasoline", "dataSource": "vehicle-telemetry"}
        bad = {k: v.get(k) for k, w in want.items() if v.get(k) != w}
        if bad:
            raise Refused(f"{v['vehicleId']}: unexpected values {bad}")


def existing_ids(vehicles_table) -> list[str]:
    """Read-only: which of the ids already have a vehicle row."""
    return [vid for vid in VEHICLE_IDS
            if "Item" in vehicles_table.get_item(Key={"vehicleId": vid}, ProjectionExpression="vehicleId",
                                                 ConsistentRead=True)]


def transact_items(stage: str, vehicles: list[dict], enrollments: list[dict]) -> list[dict]:
    ser = TypeSerializer()

    def put(table: str, item: dict, key_attr: str) -> dict:
        return {"Put": {"TableName": table, "Item": {k: ser.serialize(v) for k, v in item.items()},
                        "ConditionExpression": "attribute_not_exists(#k)",
                        "ExpressionAttributeNames": {"#k": key_attr}}}

    return ([put(f"cms-{stage}-storage-vehicles", v, "vehicleId") for v in vehicles]
            + [put(f"cms-{stage}-storage-fleet-enrollment", e, "PK") for e in enrollments])


def apply(client, model_table, stage: str, vehicles: list[dict], enrollments: list[dict]) -> None:
    """Write the four rows atomically, or raise :class:`Refused` with nothing written."""
    try:
        row = require_active_model(model_table, MODEL_NAME)
    except ModelNotActive as exc:
        raise Refused(str(exc)) from exc
    if str(row.get("modelManifestVersion")) != MODEL_VERSION:
        raise Refused(f"{MODEL_NAME} highest ACTIVE version is {row.get('modelManifestVersion')!r}, "
                      f"not {MODEL_VERSION!r}")
    try:
        client.transact_write_items(TransactItems=transact_items(stage, vehicles, enrollments))
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "TransactionCanceledException":
            reasons = [r.get("Code") for r in exc.response.get("CancellationReasons", [])]
            raise Refused(f"a row already exists; transaction cancelled, nothing written (reasons: {reasons})") from exc
        raise


def main(argv=None, session=None) -> int:
    p = argparse.ArgumentParser(description="Seed two Mistral live-check cars (dry run unless --apply).")
    p.add_argument("--apply", action="store_true", help="write the four rows (default: dry run)")
    args = p.parse_args(argv)

    stage = os.environ.get("DEPLOYMENT_STAGE", "staging")
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-west-2"
    now = datetime.now(timezone.utc).isoformat()
    vehicles, enrollments = build_rows(now)

    print(f"=== CE Mistral live-check cars ({'APPLY' if args.apply else 'dry run'}) stage={stage} region={region}")
    print(f"  fleet {FLEET_ID}; ids {', '.join(VEHICLE_IDS)}; model {MODEL_NAME} v{MODEL_VERSION}")
    try:
        check_rows(vehicles, enrollments)
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1

    session = session or boto3.Session(region_name=region)
    ddb = session.resource("dynamodb")
    taken = existing_ids(ddb.Table(f"cms-{stage}-storage-vehicles"))
    if taken:
        print(f"REFUSED: already in cms-{stage}-storage-vehicles: {', '.join(taken)}; nothing written",
              file=sys.stderr)
        return 1

    if not args.apply:
        print(f"  would write {len(vehicles)} vehicle rows + {len(enrollments)} enrollment rows")
        print("[dry run] nothing written; pass --apply to write")
        return 0

    try:
        apply(session.client("dynamodb"), ddb.Table(f"cms-{stage}-model-manifest"), stage, vehicles, enrollments)
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {len(vehicles)} vehicle rows + {len(enrollments)} enrollment rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
