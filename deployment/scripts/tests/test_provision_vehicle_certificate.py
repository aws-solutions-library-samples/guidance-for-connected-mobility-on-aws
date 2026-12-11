# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""provision_vehicle_certificate.py, the operator CLI (spec 2026-10-09-provision-vehicle-certificate D8).

Each case runs the CLI's ``main`` in a child process on moto: the dry run installs the
process-wide read-only guard, which must not leak into this pytest process, and moto
needs the real boto3. The child gets no AWS credentials or profile from this process.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACCOUNT = "123456789012"  # moto's account (AWS documentation placeholder)
VID = "VEH-CLI-1"
VIN = "MRDAZ01S1SR000009"

_DRIVER = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
import botocore.client, boto3
from moto import mock_aws

seed = json.loads(sys.argv[2])
argv = json.loads(sys.argv[3])
calls = []
real = botocore.client.BaseClient._make_api_call
def recording(self, op, params):
    calls.append(op)
    return real(self, op, params)
botocore.client.BaseClient._make_api_call = recording

with mock_aws():
    ddb = boto3.resource("dynamodb", region_name="us-west-2")
    for name, keys in (("cms-staging-storage-vehicles", ["vehicleId"]),
                       ("cms-staging-storage-vehicle-certificates", ["vehicleId"]),
                       ("cms-staging-model-manifest", ["pk", "sk"])):
        ddb.create_table(TableName=name,
                         KeySchema=[{"AttributeName": k, "KeyType": t} for k, t in zip(keys, ["HASH", "RANGE"])],
                         AttributeDefinitions=[{"AttributeName": k, "AttributeType": "S"} for k in keys],
                         BillingMode="PAY_PER_REQUEST")
    ddb.Table("cms-staging-model-manifest").put_item(Item={
        "pk": "MODEL#M#1", "sk": "MODEL#M", "modelManifestName": "M", "modelManifestVersion": "1",
        "status": "ACTIVE", "decoderManifestRef": "DM-1"})
    ddb.Table("cms-staging-storage-vehicles").put_item(Item=seed["vehicle"])
    if seed.get("cert_row"):
        ddb.Table("cms-staging-storage-vehicle-certificates").put_item(Item=seed["cert_row"])
    calls.clear()

    import provision_vehicle_certificate as cli
    rc = cli.main(argv)
    guarded = None
    import readonly_guard
    if readonly_guard.process_guard_installed():
        try:
            boto3.client("iot", region_name="us-west-2").create_thing(thingName="probe")
            guarded = False
        except readonly_guard.ReadOnlyViolation:
            guarded = True
        botocore.client.BaseClient._make_api_call = recording  # lift the guard for the summary
    iot = boto3.client("iot", region_name="us-west-2")
    active = [c for c in iot.list_certificates()["certificates"] if c["status"] == "ACTIVE"]
    row = ddb.Table("cms-staging-storage-vehicle-certificates").get_item(Key={"vehicleId": seed["vehicle"]["vehicleId"]}).get("Item")
    reads = ("Get", "Describe", "List", "Scan", "Query", "BatchGet")
    writes = [op for op in calls if not op.startswith(reads)]
    print("SUMMARY:" + json.dumps({"rc": rc, "writes": writes, "active": len(active),
                                   "row": bool(row), "guarded": guarded,
                                   "manifest": ddb.Table("cms-staging-storage-vehicles").get_item(
                                       Key={"vehicleId": seed["vehicle"]["vehicleId"]})["Item"].get("modelManifestName"),
                                   "dataSource": ddb.Table("cms-staging-storage-vehicles").get_item(
                                       Key={"vehicleId": seed["vehicle"]["vehicleId"]})["Item"].get("dataSource")}))
'''


def _vehicle(**over):
    v = {"vehicleId": VID, "vin": VIN, "dataSource": "vehicle-telemetry", "fleetId": "demo-field-service",
         "modelManifestName": "M", "modelManifestVersion": "1"}
    v.update(over)
    return {k: val for k, val in v.items() if val is not None}


def run_cli(argv, vehicle=None, cert_row=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update({"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                "AWS_REGION": "us-west-2", "AWS_DEFAULT_REGION": "us-west-2",
                "DEPLOYMENT_STAGE": "staging", "PYTHONDONTWRITEBYTECODE": "1"})
    seed = {"vehicle": vehicle or _vehicle(), "cert_row": cert_row}
    proc = subprocess.run([sys.executable, "-c", _DRIVER, SCRIPTS_DIR, json.dumps(seed), json.dumps(argv)],
                          env=env, capture_output=True, text=True, timeout=300)
    lines = [l for l in proc.stdout.splitlines() if l.startswith("SUMMARY:")]
    assert lines, proc.stdout[-4000:] + proc.stderr[-4000:]
    return json.loads(lines[-1][len("SUMMARY:"):]), proc.stdout + proc.stderr


def test_dry_run_is_guarded_and_writes_nothing():
    summary, out = run_cli(["--vehicle-id", VID])
    assert summary["rc"] == 0, out
    assert summary["writes"] == [] and summary["active"] == 0 and summary["row"] is False
    assert summary["guarded"] is True
    assert '"plan"' in out and "Dry run: nothing was written" in out


def test_apply_provisions_a_vehicle_that_already_has_a_manifest():
    """The retired backfill script exited 'Nothing to do' for exactly this vehicle."""
    summary, out = run_cli(["--vehicle-id", VID, "--vin", VIN, "--apply", "--account-id", ACCOUNT])
    assert summary["rc"] == 0, out
    assert summary["active"] == 1 and summary["row"] is True
    assert '"provisioned"' in out
    for marker in ("PRIVATE KEY", "BEGIN CERTIFICATE"):
        assert marker not in out


def test_apply_assigns_a_manifest_when_the_vehicle_has_none():
    vehicle = _vehicle(modelManifestName=None, modelManifestVersion=None)
    summary, out = run_cli(["--vehicle-id", VID, "--model-manifest-name", "M", "--apply",
                            "--account-id", ACCOUNT], vehicle=vehicle)
    assert summary["rc"] == 0, out
    assert summary["manifest"] == "M" and summary["active"] == 1


def test_no_manifest_and_none_named_is_refused():
    vehicle = _vehicle(modelManifestName=None, modelManifestVersion=None)
    summary, out = run_cli(["--vehicle-id", VID, "--apply", "--account-id", ACCOUNT], vehicle=vehicle)
    assert summary["rc"] == 1 and "model_manifest_required" in out
    assert summary["writes"] == [] and summary["active"] == 0


def test_already_has_a_certificate_is_refused():
    summary, out = run_cli(["--vehicle-id", VID, "--apply", "--account-id", ACCOUNT],
                           cert_row={"vehicleId": VID, "vin": VIN, "certificateId": "c" * 64})
    assert summary["rc"] == 1 and "already_has_certificate" in out
    assert summary["writes"] == [] and summary["active"] == 0


@pytest.mark.parametrize("argv", [
    ["--vehicle-id", VID, "--apply"],                                  # no --account-id
    ["--vehicle-id", VID, "--apply", "--account-id", "9" * 12],          # wrong account
    ["--vehicle-id", VID, "--vin", "MRDAZ01S1SR000000", "--apply", "--account-id", ACCOUNT],
])
def test_apply_refused_without_the_right_account_or_vin(argv):
    summary, out = run_cli(argv)
    assert summary["rc"] == 2, out
    assert summary["writes"] == [] and summary["active"] == 0


def test_cloud_vehicle_needs_allow_cloud_telemetry_and_keeps_its_data_source():
    """The CS portal simulator's step 3 (docs/cs-portal-simulator-path-b.md). The retired
    script provisioned it but overwrote dataSource to vehicle-telemetry."""
    vehicle = _vehicle(dataSource="cloud-telemetry")
    summary, out = run_cli(["--vehicle-id", VID, "--apply", "--account-id", ACCOUNT], vehicle=vehicle)
    assert summary["rc"] == 1 and "not_onboard" in out and summary["active"] == 0
    summary, out = run_cli(["--vehicle-id", VID, "--allow-cloud-telemetry", "--apply",
                            "--account-id", ACCOUNT], vehicle=vehicle)
    assert summary["rc"] == 0, out
    assert summary["active"] == 1 and summary["dataSource"] == "cloud-telemetry"


def test_unexpected_error_exits_3_without_a_traceback():
    """A wrong --stage names tables that don't exist: ResourceNotFoundException, not a refusal."""
    summary, out = run_cli(["--vehicle-id", VID, "--stage", "nostage"])
    assert summary["rc"] == 3, out
    assert '"status": "error"' in out and "Traceback" not in out
    assert summary["writes"] == []
