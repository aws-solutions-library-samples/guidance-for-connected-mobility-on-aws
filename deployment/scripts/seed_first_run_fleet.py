#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Give a fresh deploy's demo user one fleet of enrolled cars (the last step of ``make deploy-all``).

Issue: ``issues/2026-12-23-fresh-deploy-demo-user-sees-no-cars/``. Before this, ``FleetManager@example.com`` signed in to
an empty console: it is ``fleet-operator`` with no ``custom:fleetIds``, and ``deploy-all`` created no fleet or car.

What it makes, each step skipped when already done (safe to re-run):

1. A fleet named ``Getting Started Fleet`` (``POST /api/v1/fleets``), found again by that name on a re-run.
2. Three cars on three Meridian models, one per powertrain the seven models cover: an EV (Windrose), a gasoline car
   (Mistral) and a diesel (Sirocco). No model is a hybrid. Each through ``POST /api/v1/vehicles`` with
   ``campaignTemplateRef=cms-fleet-gps-10s``, which writes the vehicle row, mints the IoT certificate and Thing, and
   writes the car's RUNNING telemetry campaign (``cms-fleet-gps-10s-<VIN>``). A vehicles row alone fails "Start
   Agent" (see ``seed_public_demo_fleet.py``'s header); a car with no RUNNING campaign is refused 409
   ``no_telemetry_campaign``.
3. The cars' ``fleet-enrollment`` rows, which the create route does not write and fleet-scoped reads need, and one
   fleet location (``Seattle Depot``) each car is assigned to: agent and trip starts refuse a car with no location.
4. One active driver per car in the fleet: the Trip Simulator refuses to start while the drivers table is empty.
5. ``custom:fleetIds`` on ``FleetManager@example.com`` gains the fleet. Its groups are never changed: it stays
   ``fleet-operator`` and is never made ``platform-admin``.

The API calls invoke the deployed main API function (``cms-<stage>-ui`` ``FleetAPIFunction*``) directly with a
platform-admin claim set, so they run the same validation and writes as the console. That needs
``lambda:InvokeFunction``, which the deploying operator has; nothing is exposed through API Gateway.

Never writes ``connected`` or a ``lastSeenAt``: cars start ``disconnected`` until an agent reports.

Usage (``make seed-first-run-fleet`` runs it; ``FIRST_RUN_FLEET=0`` skips it in ``deploy-all``)::

    DEPLOYMENT_STAGE=<stage> AWS_REGION=<region> python3 deployment/scripts/seed_first_run_fleet.py [--dry-run]

Exit codes: 0 done (or nothing to do), 1 a step was refused or failed (the message says which), 2 bad arguments.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

FLEET_NAME = "Getting Started Fleet"
FLEET_DESCRIPTION = "Three enrolled Meridian cars for a first sign-in (made by make deploy-all)."
DEMO_USER = "FleetManager@example.com"
CAMPAIGN_TEMPLATE = "cms-fleet-gps-10s"
#: (VIN, model manifest, fuelType, vehicleType, display model, driver first name, driver last name)
CARS = (
    ("MRDN0000000100001", "MERIDIAN-WINDROSE", "electric", "SUV", "Windrose", "Avery", "Lin"),
    ("MRDN0000000100002", "MERIDIAN-MISTRAL", "gasoline", "Sedan", "Mistral", "Jordan", "Okafor"),
    ("MRDN0000000100003", "MERIDIAN-SIROCCO", "diesel", "Pickup", "Sirocco", "Riley", "Santos"),
)
SEED_CALLER = "deploy-all-first-run-seed"
CERT_METADATA_PROJECTION = "certificateId, certSecretArn, certSecretCertificateId"
#: The fleet's one location. Agent and trip starts refuse a car whose row names no fleetId + locationId in
#: cms-<stage>-storage-fleet-locations (409 vehicle_location_unknown); Seattle is one of the simulator's cities.
LOCATION = {
    "locationId": "loc-gs-seattle", "name": "Seattle Depot", "metro": "Seattle", "district": "district-west",
    "locationType": "depot", "latitude": "47.6062", "longitude": "-122.3321", "parkingSpaces": 4,
    "chargerPortsL2": 1, "chargerPortsDcFast": 0, "operatingHours": "00-24", "timeZone": "America/Los_Angeles",
}


def _is_ccfe(exc) -> bool:
    return (type(exc).__name__ == "ConditionalCheckFailedException"
            or getattr(exc, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException")


class SeedError(RuntimeError):
    """A step refused or failed; the message says which and what to do."""


def driver_id(vin: str) -> str:
    return f"DRV-GS-{vin[-4:]}"


def _scan_all(table, **kwargs) -> list[dict]:
    items: list[dict] = []
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


class Seeder:
    """The five steps. Clients are injected so the tests can fake them."""

    def __init__(self, *, stage, ddb, lambda_client, cognito, cfn, dry_run=False, log=print):
        self.stage = stage
        self.ddb = ddb
        self.lam = lambda_client
        self.cognito = cognito
        self.cfn = cfn
        self.dry_run = dry_run
        self.log = log
        self._function = None
        self._pool = None

    # ── lookups ─────────────────────────────────────────────────────────────
    def table(self, suffix):
        return self.ddb.Table(f"cms-{self.stage}-{suffix}")

    def ui_stack_resources(self):
        out, token = [], None
        while True:
            kw = {"StackName": f"cms-{self.stage}-ui"}
            if token:
                kw["NextToken"] = token
            resp = self.cfn.list_stack_resources(**kw)
            out.extend(resp.get("StackResourceSummaries", []))
            token = resp.get("NextToken")
            if not token:
                return out

    def function_name(self):
        if self._function is None:
            names = [r["PhysicalResourceId"] for r in self.ui_stack_resources()
                     if r.get("ResourceType") == "AWS::Lambda::Function"
                     and r.get("LogicalResourceId", "").startswith("FleetAPIFunction")]
            if len(names) != 1:
                raise SeedError(f"expected one FleetAPIFunction in cms-{self.stage}-ui, found {len(names)}")
            self._function = names[0]
        return self._function

    def user_pool_id(self):
        if self._pool is None:
            resp = self.cfn.describe_stacks(StackName=f"cms-{self.stage}-ui")
            outputs = resp["Stacks"][0].get("Outputs", [])
            ids = [o["OutputValue"] for o in outputs if o.get("OutputKey") == "UserPoolId"]
            if not ids or not ids[0]:
                raise SeedError(f"cms-{self.stage}-ui has no UserPoolId output")
            self._pool = ids[0]
        return self._pool

    def call_api(self, method, path, body=None):
        """Invoke the main API function with a platform-admin claim set. Returns (status, body dict).

        The function trusts ``requestContext.authorizer.claims`` (API Gateway sets it), so this works only for a
        principal that may invoke the function directly: the deploying operator. Never run it from a Lambda or CI
        role with a broad ``lambda:InvokeFunction`` grant.
        """
        event = {
            "httpMethod": method,
            "path": path,
            "resource": path,
            "pathParameters": None,
            "queryStringParameters": None,
            "headers": {},
            "body": json.dumps(body) if body is not None else None,
            "requestContext": {"authorizer": {"claims": {
                "cognito:groups": "platform-admin",
                "email": SEED_CALLER,
            }}},
        }
        resp = self.lam.invoke(FunctionName=self.function_name(), InvocationType="RequestResponse",
                               Payload=json.dumps(event).encode())
        payload = json.loads(resp["Payload"].read() or b"{}")
        if resp.get("FunctionError"):
            raise SeedError(f"{method} {path}: function error {payload.get('errorType')}: "
                            f"{payload.get('errorMessage')}")
        status = int(payload.get("statusCode", 0))
        try:
            parsed = json.loads(payload.get("body") or "{}")
        except (TypeError, ValueError):
            parsed = {"raw": payload.get("body")}
        return status, parsed

    # ── steps ───────────────────────────────────────────────────────────────
    def ensure_fleet(self):
        matches = [f for f in _scan_all(self.table("storage-fleets"),
                                        ProjectionExpression="fleetId, #n",
                                        ExpressionAttributeNames={"#n": "name"})
                   if f.get("name") == FLEET_NAME]
        if len(matches) > 1:
            raise SeedError(f"{len(matches)} fleets are named {FLEET_NAME!r}; keep one and re-run")
        if matches:
            fleet_id = matches[0]["fleetId"]
            self.log(f"  fleet: {fleet_id} exists")
            return fleet_id
        if self.dry_run:
            self.log(f"  fleet: would create {FLEET_NAME!r}")
            return None
        status, body = self.call_api("POST", "/api/v1/fleets", {"entry": {
            "name": FLEET_NAME, "description": FLEET_DESCRIPTION, "data_source": "vehicle-telemetry"}})
        if status != 201:
            raise SeedError(f"POST /api/v1/fleets returned {status}: {body.get('error', body)}")
        fleet_id = body["fleet"]["fleetId"]
        self.log(f"  fleet: created {fleet_id}")
        return fleet_id

    def ensure_car(self, fleet_id, car):
        vin, model, fuel, vtype, display, _, _ = car
        existing = self.table("storage-vehicles").get_item(Key={"vehicleId": vin}).get("Item")
        if existing:
            if fleet_id and existing.get("fleetId") != fleet_id:
                raise SeedError(f"{vin} exists in fleet {existing.get('fleetId')!r}, not {fleet_id}; "
                                "not moving it")
            # The vehicles row doesn't carry hasCertificate (only the create response does); the
            # certificate row is what agent starts read.
            # Metadata only, like agent starts (_CERT_ROW_METADATA_PROJECTION): a legacy or re-minting row
            # can still hold key material.
            cert = self.table("storage-vehicle-certificates").get_item(
                Key={"vehicleId": vin}, ProjectionExpression=CERT_METADATA_PROJECTION).get("Item") or {}
            if not (cert.get("certSecretArn") and cert.get("certificateId")
                    and cert.get("certSecretCertificateId") == cert.get("certificateId")):
                raise SeedError(f"{vin} exists without a certificate; run provision_vehicle_certificate.py "
                                f"--vehicle-id {vin} --apply --account-id <account>")
            campaign = self.table("campaigns").get_item(
                Key={"campaignId": f"{CAMPAIGN_TEMPLATE}-{vin}"}).get("Item")
            if not campaign or campaign.get("status") != "RUNNING":
                raise SeedError(f"{vin} exists without a RUNNING {CAMPAIGN_TEMPLATE}-{vin} campaign; "
                                "attach one from the vehicle's Campaigns tab")
            self.log(f"  car: {vin} ({model}) exists")
            return
        if self.dry_run:
            self.log(f"  car: would enrol {vin} ({model})")
            return
        status, body = self.call_api("POST", "/api/v1/vehicles", {"entry": {
            "vin": vin, "fleetId": fleet_id, "modelManifestName": model, "producer": "meridian",
            "dataSource": "vehicle-telemetry", "campaignTemplateRef": CAMPAIGN_TEMPLATE,
            "make": "Meridian", "model": display, "year": 2026, "fuelType": fuel, "vehicleType": vtype,
            "timeZone": LOCATION["timeZone"],
        }})
        if status != 201:
            raise SeedError(f"POST /api/v1/vehicles {vin} returned {status}: {body.get('error', body)}")
        vehicle = body.get("vehicle") or {}
        if not vehicle.get("hasCertificate"):
            raise SeedError(f"{vin} was created without a certificate ({vehicle.get('certificateError')}); "
                            f"run provision_vehicle_certificate.py --vehicle-id {vin} --apply "
                            "--account-id <account>")
        if body.get("campaignSkipped"):
            raise SeedError(f"{vin} was created but its campaign was skipped: {body['campaignSkipped']}")
        self.log(f"  car: enrolled {vin} ({model}), certificate and {CAMPAIGN_TEMPLATE}-{vin} written")

    def ensure_location(self, fleet_id, now_iso):
        if self.dry_run or not fleet_id:
            self.log(f"  location: would write {LOCATION['locationId']}")
            return
        from decimal import Decimal  # noqa: PLC0415
        item = dict(LOCATION, fleetId=fleet_id, createdAt=now_iso,
                    latitude=Decimal(LOCATION["latitude"]), longitude=Decimal(LOCATION["longitude"]))
        self._put_once(self.table("storage-fleet-locations"), item, "locationId",
                       f"location {LOCATION['locationId']}")

    def ensure_car_location(self, fleet_id, vin, now_iso):
        """Set the car's locationId (only when it has none, and only in this fleet)."""
        if self.dry_run or not fleet_id:
            self.log(f"  car location: would set {vin} -> {LOCATION['locationId']}")
            return
        try:
            self.table("storage-vehicles").update_item(
                Key={"vehicleId": vin},
                UpdateExpression="SET locationId = :lid, locationAssignedAt = :at",
                ConditionExpression="fleetId = :fid AND attribute_not_exists(locationId)",
                ExpressionAttributeValues={":lid": LOCATION["locationId"], ":at": now_iso, ":fid": fleet_id},
            )
            self.log(f"  car location: {vin} -> {LOCATION['locationId']}")
        except Exception as exc:  # noqa: BLE001
            if not _is_ccfe(exc):
                raise
            row = self.table("storage-vehicles").get_item(Key={"vehicleId": vin}).get("Item") or {}
            loc_id = row.get("locationId")
            if not loc_id or not self.table("storage-fleet-locations").get_item(
                    Key={"fleetId": fleet_id, "locationId": loc_id}).get("Item"):
                raise SeedError(f"{vin} names location {loc_id!r}, which is not in fleet {fleet_id}; "
                                "agent starts will refuse it")
            self.log(f"  car location: {vin} already has {loc_id}")

    def ensure_enrollment(self, fleet_id, vin, now_iso):
        if self.dry_run or not fleet_id:
            self.log(f"  enrollment: would write FLEET#{fleet_id}/VEHICLE#{vin}")
            return
        self._put_once(self.table("storage-fleet-enrollment"), {
            "PK": f"FLEET#{fleet_id}", "SK": f"VEHICLE#{vin}",
            "fleetId": fleet_id, "vehicleId": vin, "enrolledAt": now_iso,
        }, "PK", f"enrollment {vin}")

    def ensure_driver(self, fleet_id, car, now_iso):
        vin, _, _, _, _, first, last = car
        did = driver_id(vin)
        if self.dry_run or not fleet_id:
            self.log(f"  driver: would write {did}")
            return
        self._put_once(self.table("storage-drivers"), {
            "driverId": did, "firstName": first, "lastName": last,
            "email": f"{first}.{last}@example.com".lower(), "status": "active",
            "fleetId": fleet_id, "assignedVehicleId": vin,
            "hireDate": now_iso[:10], "createdAt": now_iso, "updatedAt": now_iso,
        }, "driverId", f"driver {did}")

    def _put_once(self, table, item, key, label):
        try:
            table.put_item(Item=item, ConditionExpression=f"attribute_not_exists({key})")
            self.log(f"  {label}: written")
        except Exception as exc:  # noqa: BLE001
            if not _is_ccfe(exc):
                raise
            self.log(f"  {label}: exists")

    def ensure_user_fleet(self, fleet_id):
        pool = self.user_pool_id()
        try:
            user = self.cognito.admin_get_user(UserPoolId=pool, Username=DEMO_USER)
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ == "UserNotFoundException":
                raise SeedError(f"{DEMO_USER} is not in pool {pool}") from exc
            raise
        attrs = {a["Name"]: a["Value"] for a in user.get("UserAttributes", [])}
        current = [f.strip() for f in attrs.get("custom:fleetIds", "").split(",") if f.strip()]
        if fleet_id in current:
            self.log(f"  user: {DEMO_USER} already holds {fleet_id}")
            return
        if self.dry_run or not fleet_id:
            self.log(f"  user: would add the fleet to {DEMO_USER}'s custom:fleetIds")
            return
        value = ",".join(current + [fleet_id])
        self.cognito.admin_update_user_attributes(
            UserPoolId=pool, Username=DEMO_USER,
            UserAttributes=[{"Name": "custom:fleetIds", "Value": value}])
        self.log(f"  user: {DEMO_USER} custom:fleetIds = {value} (groups unchanged)")

    def run(self):
        now_iso = datetime.now(timezone.utc).isoformat()
        self.log(f"First-run fleet for cms-{self.stage}{' (dry run)' if self.dry_run else ''}")
        fleet_id = self.ensure_fleet()
        self.ensure_location(fleet_id, now_iso)
        for car in CARS:
            self.ensure_car(fleet_id, car)
            self.ensure_car_location(fleet_id, car[0], now_iso)
            self.ensure_enrollment(fleet_id, car[0], now_iso)
            self.ensure_driver(fleet_id, car, now_iso)
        self.ensure_user_fleet(fleet_id)
        return fleet_id


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--stage", default=os.environ.get("DEPLOYMENT_STAGE"))
    parser.add_argument("--region", default=os.environ.get("AWS_REGION"))
    parser.add_argument("--profile", default=os.environ.get("AWS_PROFILE") or None)
    parser.add_argument("--dry-run", action="store_true", help="Read only: print what would be written.")
    args = parser.parse_args(argv)
    if not args.stage or not args.region:
        print("REFUSED: set DEPLOYMENT_STAGE and AWS_REGION (or --stage/--region)", file=sys.stderr)
        return 2

    import boto3  # noqa: PLC0415

    if not os.environ.get("AWS_PROFILE"):
        os.environ.pop("AWS_PROFILE", None)   # make passes AWS_PROFILE= when unset; boto3 reads "" as a profile name
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    seeder = Seeder(stage=args.stage, ddb=session.resource("dynamodb"), lambda_client=session.client("lambda"),
                    cognito=session.client("cognito-idp"), cfn=session.client("cloudformation"),
                    dry_run=args.dry_run)
    try:
        fleet_id = seeder.run()
    except SeedError as exc:
        print(f"❌ first-run fleet: {exc}", file=sys.stderr)
        return 1
    print(f"✅ First-run fleet ready: {fleet_id} with {len(CARS)} cars for {DEMO_USER}"
          if not args.dry_run else "Dry run done; nothing written.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
