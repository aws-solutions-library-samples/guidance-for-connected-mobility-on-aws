# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""seed_first_run_fleet.py: a fresh deploy's demo user gets a fleet of enrolled cars it can simulate.

Issue: issues/2026-12-23-fresh-deploy-demo-user-sees-no-cars/.

Fakes stand in for DynamoDB, the main API function, Cognito and CloudFormation; the API fake
writes what the real create routes write (vehicle row with hasCertificate, the per-car campaign).

Run:
    deployment/.venv/bin/python -m pytest deployment/scripts/tests/test_seed_first_run_fleet.py -v
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys

import pytest

_SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEPLOYMENT = os.path.dirname(_SCRIPTS)
_REPO = os.path.dirname(_DEPLOYMENT)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import seed_first_run_fleet as s  # noqa: E402

STAGE = "dev"


class CCFE(Exception):
    """Named like botocore's modelled exception."""


CCFE.__name__ = "ConditionalCheckFailedException"


class FakeTable:
    def __init__(self, key):
        self.key = key
        self.items = {}
        self.puts = []

    def _k(self, d):
        if self.key == "PK":
            return (d["PK"], d["SK"])
        if self.key == "locationId":
            return (d["fleetId"], d["locationId"])
        return d[self.key]

    def get_item(self, Key, ProjectionExpression=None):  # noqa: N803
        item = self.items.get(self._k(Key))
        if self.key == "vehicleId" and "certSecretArn" in (item or {}):
            # The certificate table: the seed must read metadata fields only.
            assert ProjectionExpression == s.CERT_METADATA_PROJECTION, ProjectionExpression
            item = {k: item[k] for k in ("certificateId", "certSecretArn", "certSecretCertificateId") if k in item}
        return {"Item": dict(item)} if item else {}

    def update_item(self, Key, UpdateExpression, ConditionExpression, ExpressionAttributeValues):  # noqa: N803
        row = self.items.get(self._k(Key))
        assert ConditionExpression == "fleetId = :fid AND attribute_not_exists(locationId)"
        if not row or row.get("fleetId") != ExpressionAttributeValues[":fid"] or "locationId" in row:
            raise CCFE("condition")
        self.puts.append({"update": dict(Key)})
        row["locationId"] = ExpressionAttributeValues[":lid"]
        row["locationAssignedAt"] = ExpressionAttributeValues[":at"]

    def put_item(self, Item, ConditionExpression=None):
        k = self._k(Item)
        if ConditionExpression and k in self.items:
            raise CCFE("exists")
        self.puts.append(dict(Item))
        self.items[k] = dict(Item)

    def scan(self, **kwargs):
        return {"Items": [dict(i) for i in self.items.values()]}


class FakeDDB:
    def __init__(self):
        self.tables = {
            f"cms-{STAGE}-storage-fleets": FakeTable("fleetId"),
            f"cms-{STAGE}-storage-vehicles": FakeTable("vehicleId"),
            f"cms-{STAGE}-storage-fleet-enrollment": FakeTable("PK"),
            f"cms-{STAGE}-storage-drivers": FakeTable("driverId"),
            f"cms-{STAGE}-storage-fleet-locations": FakeTable("locationId"),
            f"cms-{STAGE}-storage-vehicle-certificates": FakeTable("vehicleId"),
            f"cms-{STAGE}-campaigns": FakeTable("campaignId"),
        }

    def Table(self, name):  # noqa: N802
        return self.tables[name]

    def t(self, suffix):
        return self.tables[f"cms-{STAGE}-{suffix}"]


class FakeLambda:
    """The create routes, as far as the seed depends on them."""

    def __init__(self, ddb, *, cert_ok=True):
        self.ddb = ddb
        self.cert_ok = cert_ok
        self.calls = []

    def invoke(self, FunctionName, InvocationType, Payload):  # noqa: N803
        event = json.loads(Payload)
        self.calls.append(event)
        claims = event["requestContext"]["authorizer"]["claims"]
        assert claims["cognito:groups"] == "platform-admin"
        entry = json.loads(event["body"])["entry"]
        if event["path"] == "/api/v1/fleets":
            fid = f"FLEET-{len(self.ddb.t('storage-fleets').items) + 1}"
            row = {"fleetId": fid, "name": entry["name"]}
            self.ddb.t("storage-fleets").put_item(Item=row)
            out = {"statusCode": 201, "body": json.dumps({"fleet": row})}
        else:
            vin = entry["vin"]
            row = {"vehicleId": vin, "vin": vin, "fleetId": entry["fleetId"], "connectionStatus": "disconnected"}
            self.ddb.t("storage-vehicles").put_item(Item=row)
            if self.cert_ok:
                self.ddb.t("storage-vehicle-certificates").put_item(Item={
                    "vehicleId": vin, "certificateId": "c1", "certSecretCertificateId": "c1",
                    "certSecretArn": "arn:secret"})
            # Like main_api: the response carries hasCertificate, the stored row does not.
            row = dict(row, hasCertificate=self.cert_ok)
            self.ddb.t("campaigns").put_item(Item={
                "campaignId": f"{entry['campaignTemplateRef']}-{vin}", "status": "RUNNING"})
            out = {"statusCode": 201, "body": json.dumps({"vehicle": row})}
        return {"Payload": io.BytesIO(json.dumps(out).encode())}


class FakeCognito:
    def __init__(self, fleet_ids=""):
        self.attrs = {"email": s.DEMO_USER}
        if fleet_ids:
            self.attrs["custom:fleetIds"] = fleet_ids
        self.groups = ["fleet-operator"]
        self.calls = []

    def admin_get_user(self, UserPoolId, Username):  # noqa: N803
        self.calls.append("admin_get_user")
        return {"UserAttributes": [{"Name": k, "Value": v} for k, v in self.attrs.items()]}

    def admin_update_user_attributes(self, UserPoolId, Username, UserAttributes):  # noqa: N803
        self.calls.append("admin_update_user_attributes")
        assert Username == s.DEMO_USER
        for a in UserAttributes:
            assert a["Name"] == "custom:fleetIds", "only custom:fleetIds may change"
            self.attrs[a["Name"]] = a["Value"]

    def __getattr__(self, name):
        # Any other Cognito call (a group change above all) is a failure.
        raise AssertionError(f"unexpected Cognito call {name}")


class FakeCfn:
    def list_stack_resources(self, StackName, **kw):  # noqa: N803
        return {"StackResourceSummaries": [
            {"LogicalResourceId": "FleetAPIFunction4040B319", "ResourceType": "AWS::Lambda::Function",
             "PhysicalResourceId": "cms-dev-ui-FleetAPIFunction-x"},
            {"LogicalResourceId": "FleetAPIFunctionRole", "ResourceType": "AWS::IAM::Role",
             "PhysicalResourceId": "role"},
        ]}

    def describe_stacks(self, StackName):  # noqa: N803
        return {"Stacks": [{"Outputs": [{"OutputKey": "UserPoolId", "OutputValue": "pool-1"}]}]}


def _seeder(ddb=None, lam=None, cognito=None, **kw):
    ddb = ddb or FakeDDB()
    lam = lam or FakeLambda(ddb)
    cognito = cognito or FakeCognito()
    seeder = s.Seeder(stage=STAGE, ddb=ddb, lambda_client=lam, cognito=cognito, cfn=FakeCfn(),
                      log=lambda *_: None, **kw)
    return seeder, ddb, lam, cognito


def test_fresh_deploy_gets_fleet_cars_enrollment_drivers_and_user_fleet():
    seeder, ddb, lam, cognito = _seeder()

    fleet_id = seeder.run()

    vins = [c[0] for c in s.CARS]
    assert [e["path"] for e in lam.calls] == ["/api/v1/fleets"] + ["/api/v1/vehicles"] * 3
    for e in lam.calls[1:]:
        entry = json.loads(e["body"])["entry"]
        assert entry["fleetId"] == fleet_id
        assert entry["campaignTemplateRef"] == "cms-fleet-gps-10s"
        assert entry["dataSource"] == "vehicle-telemetry"
    assert set(ddb.t("storage-fleet-enrollment").items) == {(f"FLEET#{fleet_id}", f"VEHICLE#{v}") for v in vins}
    locs = ddb.t("storage-fleet-locations").items
    assert list(locs) == [(fleet_id, s.LOCATION["locationId"])]
    loc = locs[(fleet_id, s.LOCATION["locationId"])]
    assert -90 <= float(loc["latitude"]) <= 90 and -180 <= float(loc["longitude"]) <= 180
    assert (float(loc["latitude"]), float(loc["longitude"])) != (0.0, 0.0)
    for v in vins:
        assert ddb.t("storage-vehicles").items[v]["locationId"] == s.LOCATION["locationId"]
    drivers = ddb.t("storage-drivers").items
    assert {d["assignedVehicleId"] for d in drivers.values()} == set(vins)
    assert all(d["fleetId"] == fleet_id and d["status"] == "active" for d in drivers.values())
    assert cognito.attrs["custom:fleetIds"] == fleet_id
    assert cognito.groups == ["fleet-operator"]


def test_rerun_writes_nothing():
    seeder, ddb, lam, cognito = _seeder()
    seeder.run()
    puts_before = {n: len(t.puts) for n, t in ddb.tables.items()}
    calls_before = len(lam.calls)

    again, *_ = _seeder(ddb=ddb, lam=lam, cognito=cognito)
    again.run()

    assert len(lam.calls) == calls_before, "a re-run must not call the create routes"
    assert {n: len(t.puts) for n, t in ddb.tables.items()} == puts_before
    assert cognito.calls.count("admin_update_user_attributes") == 1


def test_car_keeps_a_location_it_already_has():
    seeder, ddb, _, _ = _seeder()
    seeder.run()
    vin = s.CARS[0][0]
    fid = ddb.t("storage-vehicles").items[vin]["fleetId"]
    ddb.t("storage-vehicles").items[vin]["locationId"] = "loc-elsewhere"
    ddb.t("storage-fleet-locations").items[(fid, "loc-elsewhere")] = {"fleetId": fid, "locationId": "loc-elsewhere"}
    again, *_ = _seeder(ddb=ddb)
    again.run()
    assert ddb.t("storage-vehicles").items[vin]["locationId"] == "loc-elsewhere"


def test_user_keeps_its_other_fleets():
    seeder, _, _, cognito = _seeder(cognito=FakeCognito("FLEET-OTHER"))
    fleet_id = seeder.run()
    assert cognito.attrs["custom:fleetIds"] == f"FLEET-OTHER,{fleet_id}"


def test_car_in_another_fleet_is_refused_not_moved():
    seeder, ddb, lam, _ = _seeder()
    vin = s.CARS[0][0]
    ddb.t("storage-vehicles").items[vin] = {"vehicleId": vin, "fleetId": "FLEET-SOMEONE"}
    with pytest.raises(s.SeedError, match="not moving it"):
        seeder.run()
    assert ddb.t("storage-vehicles").items[vin]["fleetId"] == "FLEET-SOMEONE"


def test_car_created_without_certificate_fails_loudly():
    ddb = FakeDDB()
    seeder, *_ = _seeder(ddb=ddb, lam=FakeLambda(ddb, cert_ok=False))
    with pytest.raises(s.SeedError, match="without a certificate"):
        seeder.run()


def test_existing_car_without_certificate_row_fails_loudly():
    seeder, ddb, _, _ = _seeder()
    seeder.run()
    del ddb.t("storage-vehicle-certificates").items[s.CARS[2][0]]
    again, *_ = _seeder(ddb=ddb)
    with pytest.raises(s.SeedError, match="without a certificate"):
        again.run()


@pytest.mark.parametrize("change", [{"certSecretArn": None}, {"certSecretCertificateId": "c-old"}])
def test_existing_car_with_out_of_sync_certificate_row_fails_loudly(change):
    seeder, ddb, _, _ = _seeder()
    seeder.run()
    ddb.t("storage-vehicle-certificates").items[s.CARS[0][0]].update(change)
    again, *_ = _seeder(ddb=ddb)
    with pytest.raises(s.SeedError, match="without a certificate"):
        again.run()


def test_existing_car_pointing_at_a_missing_location_fails_loudly():
    seeder, ddb, _, _ = _seeder()
    fleet_id = seeder.run()
    ddb.t("storage-vehicles").items[s.CARS[1][0]]["locationId"] = "loc-gone"
    again, *_ = _seeder(ddb=ddb)
    with pytest.raises(s.SeedError, match="not in fleet"):
        again.run()
    assert fleet_id


def test_existing_car_without_running_campaign_fails_loudly():
    seeder, ddb, _, _ = _seeder()
    seeder.run()
    vin = s.CARS[1][0]
    ddb.t("campaigns").items[f"cms-fleet-gps-10s-{vin}"]["status"] = "SUSPENDED"
    again, *_ = _seeder(ddb=ddb)
    with pytest.raises(s.SeedError, match="RUNNING"):
        again.run()


def test_two_fleets_with_the_name_refused():
    seeder, ddb, _, _ = _seeder()
    for fid in ("FLEET-A", "FLEET-B"):
        ddb.t("storage-fleets").items[fid] = {"fleetId": fid, "name": s.FLEET_NAME}
    with pytest.raises(s.SeedError, match="named"):
        seeder.run()


def test_dry_run_writes_nothing():
    seeder, ddb, lam, cognito = _seeder(dry_run=True)
    seeder.run()
    assert lam.calls == []
    assert all(not t.puts for t in ddb.tables.values())
    assert "admin_update_user_attributes" not in cognito.calls


def test_three_models_three_powertrains_all_seeded_by_deploy_all():
    """Each car names a model seed_model_manifests.py creates, on a distinct powertrain."""
    src = open(os.path.join(_SCRIPTS, "seed_model_manifests.py")).read()
    powertrains = {}
    for name, pt in re.findall(r"'modelManifestName':\s+'([A-Z-]+)'.*?'powertrain':\s+'([A-Z_]+)'", src, re.S):
        powertrains.setdefault(name, pt)
    models = [c[1] for c in s.CARS]
    assert len(set(models)) == 3
    assert all(m in powertrains for m in models), models
    assert {powertrains[m] for m in models} == {"EV", "ICE_GASOLINE", "ICE_DIESEL"}
    assert len({c[0] for c in s.CARS}) == 3
    assert all(re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", c[0]) for c in s.CARS)


def _deps(mk, target):
    return re.search(rf"^{re.escape(target)}:([^#\n]*)", mk, re.M).group(1).split()


def test_both_deploy_paths_end_with_it_and_it_ships_in_a_public_clone():
    """deploy-all and the interactive `make deploy` both end with phase-finish, which ends with the seed."""
    mk = open(os.path.join(_DEPLOYMENT, "Makefile")).read()
    deploy_all = _deps(mk, "deploy-all")
    assert deploy_all[-1] == "phase-finish"
    assert _deps(mk, "phase-finish")[-1] == "seed-first-run-fleet"
    menu = re.search(r'^\tphases="([^"]+)"', mk, re.M).group(1).split()
    assert menu == deploy_all, "make deploy must offer exactly deploy-all's phases, in order"
    recipe = re.search(r"^seed-first-run-fleet:.*?\n((?:\t.*\n)+)", mk, re.M).group(1)
    assert "scripts/seed_first_run_fleet.py" in recipe
    # Nothing on its path is .publish-exclude'd (seed_driver_users.py was: issue 2026-12-15).
    for path in ("deployment/scripts/seed_first_run_fleet.py", "deployment/Makefile"):
        r = subprocess.run(["git", "-C", _REPO, "-c", f"core.excludesFile={os.path.join(_REPO, '.publish-exclude')}",
                            "check-ignore", "--no-index", "-q", path])
        assert r.returncode == 1, f"{path} is publish-excluded"
    imports = re.findall(r"^\s*(?:import|from)\s+([a-zA-Z_][\w.]*)", open(s.__file__).read(), re.M)
    local = [m for m in imports if os.path.exists(os.path.join(_SCRIPTS, m.split(".")[0] + ".py"))]
    assert local == [], f"imports local scripts that may be publish-excluded: {local}"


def test_demo_user_never_gets_a_group_change():
    src = open(s.__file__).read()
    assert "admin_add_user_to_group" not in src
    assert "admin_remove_user_from_group" not in src
