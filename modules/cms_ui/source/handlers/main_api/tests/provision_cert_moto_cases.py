# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Provisioning cases on moto (IoT, Secrets Manager, DynamoDB) with real boto3.

Spec: .kiro/specs/2026-10-09-provision-vehicle-certificate/spec.md.

NOT collected by a normal pytest run (the file name doesn't match ``test_*.py``): other
main_api test files replace ``boto3`` in ``sys.modules`` with a MagicMock, and moto needs
the real one. ``test_provision_vehicle_certificate.py`` runs this file in a child pytest
process with AWS credentials unset. To run it alone::

    cd modules/cms_ui/source/handlers/main_api
    env -u AWS_PROFILE AWS_ACCESS_KEY_ID=testing AWS_SECRET_ACCESS_KEY=testing \\
        python -m pytest -q tests/provision_cert_moto_cases.py

Why moto: IoT refuses to delete an ACTIVE or attached certificate, DynamoDB evaluates the
claim's ConditionExpressions for real, and every client is a real botocore client, so a
mutant that widens a condition or skips a retire step fails on the service, not on an
assertion about call order.
"""

from __future__ import annotations

import io
import json
import os
import sys
from contextlib import contextmanager, redirect_stdout
from types import SimpleNamespace
from unittest import mock

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
HANDLER_DIR = os.path.dirname(HERE)
sys.path.insert(0, HANDLER_DIR)

REGION = "us-west-2"
STAGE = "staging"
os.environ.update({
    "AWS_REGION": REGION,
    "AWS_DEFAULT_REGION": REGION,
    "AWS_ACCESS_KEY_ID": "testing",
    "AWS_SECRET_ACCESS_KEY": "testing",
    "DEPLOYMENT_STAGE": STAGE,
    "REDIS_ENDPOINT": "",
    "VEHICLES_TABLE_NAME": f"cms-{STAGE}-storage-vehicles",
    "VEHICLE_CERTIFICATES_TABLE_NAME": f"cms-{STAGE}-storage-vehicle-certificates",
    "MODEL_MANIFEST_TABLE_NAME": f"cms-{STAGE}-model-manifest",
    "FLEETS_TABLE_NAME": f"cms-{STAGE}-storage-fleets",
    "SAFETY_EVENTS_TABLE_NAME": f"cms-{STAGE}-storage-safety-events",
    "DASHBOARD_METRICS_CACHE_TABLE": f"cms-{STAGE}-storage-dashboard-metrics-cache",
    "DRIVERS_TABLE_NAME": f"cms-{STAGE}-storage-drivers",
    "SERVICE_HISTORY_TABLE_NAME": f"cms-{STAGE}-storage-service-history",
    "FLEET_ENROLLMENT_TABLE_NAME": f"cms-{STAGE}-storage-fleet-enrollment",
})
os.environ.pop("AWS_PROFILE", None)
os.environ.pop("AWS_SESSION_TOKEN", None)
os.environ.pop("AWS_ENDPOINT_URL", None)  # moto matches the real endpoints only

import boto3  # noqa: E402  (real boto3: this file runs in its own process)
from botocore.exceptions import ClientError  # noqa: E402
from moto import mock_aws  # noqa: E402

assert not isinstance(boto3, mock.MagicMock), "run this file in its own process"

sys.modules.setdefault("cache_client", mock.MagicMock())
sys.modules.setdefault("event_catalog_helper", mock.MagicMock())

import vehicle_cert_provision as vcp  # noqa: E402
import index  # noqa: E402

TABLES = vcp.table_names(STAGE)
VID = "VEH-P-1"
VIN = "MRDAZ01S1SR000001"
OTHER_VID = "VEH-P-2"
OTHER_VIN = "MRDAZ01S1SR000002"
MANIFEST = "MERIDIAN-WINDROSE"
NOW = 1_800_000_000
KEY_MARKERS = ("PRIVATE KEY", "BEGIN CERTIFICATE", "BEGIN RSA")


def _err(code, op="Op"):
    return ClientError({"Error": {"Code": code, "Message": code}}, op)


@pytest.fixture
def aws():
    with moto_env() as env:
        yield env


@contextmanager
def moto_env():
    """A fresh moto account with the three tables, two manifest versions and a call log."""
    with mock_aws():
        boto3.setup_default_session(region_name=REGION)
        calls = []
        faults = {}  # "service:Operation" -> list of error codes, one raised per call

        def _record(event_name, params, model, **_kw):
            op = f"{model.service_model.service_name}:{model.name}"
            calls.append((op, params))
            queued = faults.get(op)
            if queued:
                raise _err(queued.pop(0), model.name)

        boto3.DEFAULT_SESSION.events.register("before-parameter-build.*.*", _record)
        ddb = boto3.resource("dynamodb", region_name=REGION)
        # Vehicles table with vin-index GSI (KEYS_ONLY, vin HASH) — mirrors
        # storage_stack.py:864-870.  Required by handler()'s VIN resolver (spec § D8):
        # without the index, the Query raises ResourceNotFoundException, the except
        # swallows it, and test_route_accepts_the_vin_in_the_path gets 404.  C1.
        ddb.create_table(
            TableName=TABLES["vehicles"],
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId", "AttributeType": "S"},
                {"AttributeName": "vin", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "vin-index",
                "KeySchema": [{"AttributeName": "vin", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            }],
            BillingMode="PAY_PER_REQUEST",
        )
        for name, keys in (
            (TABLES["certificates"], [("vehicleId", "HASH")]),
            (TABLES["model_manifest"], [("pk", "HASH"), ("sk", "RANGE")]),
        ):
            ddb.create_table(
                TableName=name,
                KeySchema=[{"AttributeName": k, "KeyType": t} for k, t in keys],
                AttributeDefinitions=[{"AttributeName": k, "AttributeType": "S"} for k, _ in keys],
                BillingMode="PAY_PER_REQUEST",
            )
        env = SimpleNamespace(
            ddb=ddb,
            iot=boto3.client("iot", region_name=REGION),
            sm=boto3.client("secretsmanager", region_name=REGION),
            vehicles=ddb.Table(TABLES["vehicles"]),
            certs=ddb.Table(TABLES["certificates"]),
            manifests=ddb.Table(TABLES["model_manifest"]),
            calls=calls,
            faults=faults,
        )
        put_manifest(env, MANIFEST, "1", decoder="DM-WINDROSE-1")
        put_manifest(env, MANIFEST, "2", decoder="DM-WINDROSE-2", ecu="ECU-CONFIG-W")
        calls.clear()
        yield env


def put_manifest(env, name, version, *, decoder="", status="ACTIVE", ecu=None):
    item = {"pk": f"MODEL#{name}#{version}", "sk": f"MODEL#{name}", "modelManifestName": name,
            "modelManifestVersion": version, "status": status, "decoderManifestRef": decoder}
    if ecu:
        item["ecuConfigId"] = ecu
    env.manifests.put_item(Item=item)


def put_vehicle(env, vid=VID, vin=VIN, fleet="FLEET-A", ds="vehicle-telemetry", manifest=MANIFEST,
                **extra):
    # vin is omitted when empty: a table with vin-index can't hold vin = "" (an
    # empty key value is rejected), so an absent vin is the only shape the real
    # table can have. The "" case of test_refuses_vin_that_cannot_name_a_thing
    # therefore covers the absent-attribute branch (409 invalid_vin).
    item = {"vehicleId": vid, "dataSource": ds, "make": "Meridian", **extra}
    if vin:
        item["vin"] = vin
    if fleet is not None:
        item["fleetId"] = fleet
    if manifest is not None:
        item["modelManifestName"] = manifest
        item["modelManifestVersion"] = "1"
    env.vehicles.put_item(Item=item)
    return item


def ops(env):
    return [op for op, _ in env.calls]


def writes(env):
    """Every non-read call made since the last clear."""
    reads = ("Get", "Describe", "List", "Scan", "Query", "BatchGet")
    return [op for op in ops(env) if not op.split(":", 1)[1].startswith(reads)]


def active_certs(env):
    return [c for c in env.iot.list_certificates()["certificates"] if c["status"] == "ACTIVE"]


def provision(env, vid=VID, *, issue=None, manifest_name=None, fleet=None, dry_run=False,
              now=NOW, log=None, allow_cloud=False, clock=None):
    writer = issue or vcp.make_shared_helper_writer(
        iot=env.iot, sm=env.sm, cert_table=env.certs, stage=STAGE, log=log or (lambda *_: None))
    return vcp.provision_vehicle_certificate(
        iot=env.iot, sm=env.sm, vehicles_table=env.vehicles, cert_table=env.certs, stage=STAGE,
        vehicle_id=vid, issue=writer,
        load_model_manifest=vcp.make_model_manifest_loader(env.manifests),
        model_manifest_name=manifest_name, expected_fleet_id=fleet, dry_run=dry_run,
        allow_cloud_telemetry=allow_cloud,
        now=lambda: now, clock=clock or (lambda: 0.0), sleep=lambda _s: None,
        log=log or (lambda *_: None),
    )


def refusal(env, **kw):
    with pytest.raises(vcp.ProvisionError) as info:
        provision(env, **kw)
    return info.value


def mint_attached(env, vin=VIN, vid=VID):
    """A working certificate on the vehicle's thing with no certificate row (a leftover)."""
    from iot_device_policy import post_mint_provision
    c = env.iot.create_keys_and_certificate(setAsActive=True)
    post_mint_provision(env.iot, STAGE, vin, vid, c["certificateArn"], thing_type_name=MANIFEST,
                        sim_clients=True)
    return c["certificateArn"]



# ── Success ───────────────────────────────────────────────────────────────────

def test_success_issues_one_certificate_through_the_key_delivery_path(aws):
    put_vehicle(aws)
    result = provision(aws)

    assert set(result) == set(vcp.RESULT_FIELDS)
    assert result["vehicleId"] == VID and result["hasCertificate"] is True
    assert result["modelManifestAssigned"] is None
    row = aws.certs.get_item(Key={"vehicleId": VID})["Item"]
    assert row["certificateId"] == result["certificateId"] and row["status"] == "ACTIVE"
    assert row["certSecretArn"] and row["certSecretCertificateId"] == result["certificateId"]
    assert not any(f in row for f in vcp.PLAINTEXT_ROW_FIELDS)
    secret = json.loads(aws.sm.get_secret_value(SecretId=row["certSecretArn"])["SecretString"])
    assert secret["certificateId"] == result["certificateId"]
    assert "PRIVATE KEY" in secret["privateKey"]
    # One certificate in the account, on the thing, with exactly the two CMS device
    # policies (CMS stores the key, so the sim policy too).
    assert [c["certificateArn"] for c in active_certs(aws)] == [row["certificateArn"]]
    assert aws.iot.list_thing_principals(thingName=VIN)["principals"] == [row["certificateArn"]]
    policies = aws.iot.list_attached_policies(target=row["certificateArn"])["policies"]
    assert sorted(p["policyName"] for p in policies) == [
        "CMS-Vehicle-IoT-Policy-Scoped", "CMS-Vehicle-IoT-Policy-Sim"]
    thing = aws.iot.describe_thing(thingName=VIN)
    assert thing["attributes"]["vehicleId"] == VID
    # The claim is released.
    assert vcp.CLAIM_ATTRIBUTE not in aws.vehicles.get_item(Key={"vehicleId": VID})["Item"]


def test_attach_uses_exclusive_thing(aws):
    put_vehicle(aws)
    provision(aws)
    attaches = [p for op, p in aws.calls if op == "iot:AttachThingPrincipal"]
    assert [p.get("thingPrincipalType") for p in attaches] == ["EXCLUSIVE_THING"]


def test_vehicle_without_manifest_gets_the_named_one_like_creation(aws):
    put_vehicle(aws, manifest=None)
    result = provision(aws, manifest_name=MANIFEST)
    v = aws.vehicles.get_item(Key={"vehicleId": VID})["Item"]
    # Highest ACTIVE version, with its decoder and ECU config.
    assert (v["modelManifestName"], v["modelManifestVersion"]) == (MANIFEST, "2")
    assert v["decoderManifestRef"] == "DM-WINDROSE-2" and v["ecuConfigId"] == "ECU-CONFIG-W"
    assert result["modelManifestAssigned"] == MANIFEST


def test_onboard_fwe_legacy_data_source_is_onboard(aws):
    put_vehicle(aws, ds="onboard-fwe")
    assert provision(aws)["hasCertificate"] is True


# ── Refusals before anything is written ───────────────────────────────────────

def _refused_without_writes(env, reason, status, **kw):
    env.calls.clear()
    err = refusal(env, **kw)
    assert (err.status, err.reason) == (status, reason), err.body()
    assert writes(env) == [], writes(env)
    assert active_certs(env) == []
    return err


def test_refuses_a_vehicle_that_already_has_a_certificate(aws):
    put_vehicle(aws)
    aws.certs.put_item(Item={"vehicleId": VID, "vin": VIN, "certificateId": "c" * 64})
    _refused_without_writes(aws, "already_has_certificate", 409)


def test_refuses_missing_vehicle(aws):
    _refused_without_writes(aws, "vehicle_not_found", 404)


@pytest.mark.parametrize("ds", ["cloud-telemetry", "cloud-oem1", None, "something"])
def test_refuses_vehicle_that_is_not_onboard(aws, ds):
    put_vehicle(aws, ds=ds)
    if ds is None:
        aws.vehicles.update_item(Key={"vehicleId": VID}, UpdateExpression="REMOVE dataSource")
    _refused_without_writes(aws, "not_onboard", 409)


@pytest.mark.parametrize("vin", ["", "MRDAZ01S1SR00000", "MRDAZ-1S1SR000001", "MRDAZ01S1SR00000I"])
def test_refuses_vin_that_cannot_name_a_thing(aws, vin):
    put_vehicle(aws, vin=vin)
    _refused_without_writes(aws, "invalid_vin", 409)


def test_manifest_required_when_vehicle_has_none(aws):
    put_vehicle(aws, manifest=None)
    _refused_without_writes(aws, "model_manifest_required", 400)


def test_unknown_or_inactive_manifest_refused(aws):
    put_vehicle(aws, manifest=None)
    put_manifest(aws, "RETIRED", "1", decoder="DM", status="DEPRECATED")
    _refused_without_writes(aws, "unknown_model_manifest", 400, manifest_name="NOPE")
    _refused_without_writes(aws, "unknown_model_manifest", 400, manifest_name="RETIRED")


def test_manifest_without_decoder_refused(aws):
    put_vehicle(aws, manifest=None)
    put_manifest(aws, "NO-DECODER", "1", decoder="")
    _refused_without_writes(aws, "model_manifest_not_onboard", 400, manifest_name="NO-DECODER")


def test_different_manifest_on_a_vehicle_with_one_refused(aws):
    put_vehicle(aws)
    _refused_without_writes(aws, "model_manifest_already_set", 409, manifest_name="OTHER")
    # Naming the vehicle's own manifest is fine.
    assert provision(aws, manifest_name=MANIFEST)["hasCertificate"] is True


def test_refuses_when_another_thing_carries_the_vehicle_id(aws):
    put_vehicle(aws)
    aws.iot.create_thing(thingName=OTHER_VIN, attributePayload={"attributes": {"vehicleId": VID}})
    _refused_without_writes(aws, "vehicle_id_on_other_thing", 409)


def test_refuses_thing_bound_to_another_vehicle(aws):
    put_vehicle(aws)
    aws.iot.create_thing(thingName=VIN, attributePayload={"attributes": {"vehicleId": OTHER_VID}})
    _refused_without_writes(aws, "thing_bound_to_other_vehicle", 409)


def test_refuses_unbound_thing_holding_certificates(aws):
    put_vehicle(aws)
    aws.iot.create_thing(thingName=VIN)
    c = aws.iot.create_keys_and_certificate(setAsActive=True)
    aws.iot.attach_thing_principal(thingName=VIN, principal=c["certificateArn"])
    aws.calls.clear()
    err = refusal(aws)
    assert err.reason == "thing_not_bound_to_vehicle" and writes(aws) == []
    assert len(active_certs(aws)) == 1  # left alone


def test_unbound_thing_without_certificates_is_bound_and_used(aws):
    put_vehicle(aws)
    aws.iot.create_thing(thingName=VIN)
    provision(aws)
    assert aws.iot.describe_thing(thingName=VIN)["attributes"]["vehicleId"] == VID


def test_refuses_a_certificate_on_the_thing_that_no_claim_recorded(aws):
    put_vehicle(aws)
    foreign = mint_attached(aws)
    aws.calls.clear()
    err = refusal(aws)
    assert err.reason == "unrecorded_certificate_on_thing" and writes(aws) == []
    # The foreign certificate is not touched, and no second one was added.
    assert [c["certificateArn"] for c in active_certs(aws)] == [foreign]


def test_refuses_when_the_secret_is_scheduled_for_deletion(aws):
    put_vehicle(aws)
    aws.sm.create_secret(Name=f"cms/{STAGE}/vehicle-cert/{VID}", SecretString="{}")
    aws.sm.delete_secret(SecretId=f"cms/{STAGE}/vehicle-cert/{VID}", RecoveryWindowInDays=7)
    _refused_without_writes(aws, "secret_scheduled_for_deletion", 409)


def test_scoped_caller_refused_when_vehicle_is_not_in_the_checked_fleet(aws):
    put_vehicle(aws, fleet="FLEET-B")
    _refused_without_writes(aws, "vehicle_changed", 409, fleet="FLEET-A")
    assert provision(aws, fleet="FLEET-B")["hasCertificate"] is True



# ── The claim: one attempt at a time ──────────────────────────────────────────

def _claim(env, vid=VID, **fields):
    env.vehicles.update_item(Key={"vehicleId": vid}, UpdateExpression="SET #cp = :c",
                             ExpressionAttributeNames={"#cp": vcp.CLAIM_ATTRIBUTE},
                             ExpressionAttributeValues={":c": fields})


def test_live_claim_refuses_a_second_attempt(aws):
    put_vehicle(aws)
    _claim(aws, attemptId="other", claimedAt=NOW - 60, mintedCertificateArns=[])
    err = _refused_without_writes(aws, "provisioning_in_progress", 409)
    assert err.body()["retryAfterSeconds"] == vcp.CLAIM_LEASE_SECONDS - 60


def test_claim_just_inside_the_lease_is_still_live(aws):
    put_vehicle(aws)
    _claim(aws, attemptId="other", claimedAt=NOW - vcp.CLAIM_LEASE_SECONDS, mintedCertificateArns=[])
    _refused_without_writes(aws, "provisioning_in_progress", 409)


def test_concurrent_attempt_during_a_mint_is_refused_and_one_certificate_results(aws):
    put_vehicle(aws)
    second = {}
    base = vcp.make_shared_helper_writer(iot=aws.iot, sm=aws.sm, cert_table=aws.certs, stage=STAGE,
                                         log=lambda *_: None)

    def writer(item, manifest, on_minted, checkpoint=None):
        def hooked(arn):
            on_minted(arn)
            try:  # a second request arrives while the first holds the claim
                provision(aws)
            except vcp.ProvisionError as e:
                second["reason"] = e.reason
        base(item, manifest, hooked, checkpoint)

    provision(aws, issue=writer)
    assert second["reason"] == "provisioning_in_progress"
    assert len(active_certs(aws)) == 1


def test_claim_write_race_is_refused(aws):
    """Another attempt claims between this one's preflight read and its claim write."""
    put_vehicle(aws)
    real_loader = vcp.make_model_manifest_loader(aws.manifests)
    orig = vcp.resolve_model_manifest

    def racing(vehicle, requested, loader, **kw):
        _claim(aws, attemptId="racer", claimedAt=NOW, mintedCertificateArns=[])
        return orig(vehicle, requested, real_loader, **kw)

    with mock.patch.object(vcp, "resolve_model_manifest", racing):
        err = refusal(aws)
    assert err.reason == "provisioning_in_progress"
    assert active_certs(aws) == []
    claim = aws.vehicles.get_item(Key={"vehicleId": VID})["Item"][vcp.CLAIM_ATTRIBUTE]
    assert claim["attemptId"] == "racer"  # untouched


def test_vehicle_moved_out_of_the_checked_fleet_before_the_claim_is_refused(aws):
    put_vehicle(aws, fleet="FLEET-A")
    orig = vcp.resolve_model_manifest

    def moving(vehicle, requested, loader, **kw):
        aws.vehicles.update_item(Key={"vehicleId": VID}, UpdateExpression="SET fleetId = :f",
                                 ExpressionAttributeValues={":f": "FLEET-B"})
        return orig(vehicle, requested, loader, **kw)

    with mock.patch.object(vcp, "resolve_model_manifest", moving):
        err = refusal(aws, fleet="FLEET-A")
    assert err.reason == "vehicle_changed" and active_certs(aws) == []
    assert vcp.CLAIM_ATTRIBUTE not in aws.vehicles.get_item(Key={"vehicleId": VID})["Item"]


def test_manifest_assigned_concurrently_is_refused_not_overwritten(aws):
    put_vehicle(aws, manifest=None)
    orig = vcp.resolve_model_manifest

    def assigning(vehicle, requested, loader, **kw):
        out = orig(vehicle, requested, loader, **kw)
        aws.vehicles.update_item(Key={"vehicleId": VID}, UpdateExpression="SET modelManifestName = :m",
                                 ExpressionAttributeValues={":m": "SOMEONE-ELSE"})
        return out

    with mock.patch.object(vcp, "resolve_model_manifest", assigning):
        err = refusal(aws, manifest_name=MANIFEST)
    assert err.reason == "vehicle_changed"
    assert aws.vehicles.get_item(Key={"vehicleId": VID})["Item"]["modelManifestName"] == "SOMEONE-ELSE"


# ── Partial failures and retries never leave two active certificates ─────────

FAIL_POINTS = [
    "secretsmanager:CreateSecret",
    "iot:CreateThing",
    "iot:CreatePolicy",
    "iot:AttachThingPrincipal",
    "iot:AttachPrincipalPolicy",
    "dynamodb:PutItem",
]


@pytest.mark.parametrize("fail_at", FAIL_POINTS)
def test_failed_attempt_retires_what_it_minted_then_a_retry_succeeds(aws, fail_at):
    put_vehicle(aws)
    aws.faults[fail_at] = ["InternalFailure"]
    err = refusal(aws)
    assert (err.status, err.reason) == (502, "certificate_issue_failed")
    assert active_certs(aws) == [], fail_at
    assert aws.certs.get_item(Key={"vehicleId": VID}).get("Item") is None
    assert vcp.CLAIM_ATTRIBUTE not in aws.vehicles.get_item(Key={"vehicleId": VID})["Item"]

    result = provision(aws)
    actives = [c["certificateArn"] for c in active_certs(aws)]
    assert len(actives) == 1 and actives[0].endswith(result["certificateId"])
    assert aws.iot.list_thing_principals(thingName=VIN)["principals"] == actives


@pytest.mark.parametrize("fail_at", FAIL_POINTS)
def test_failed_attempt_with_the_creation_writer_also_cleans_up(aws, fail_at):
    put_vehicle(aws)
    aws.faults[fail_at] = ["InternalFailure"]
    with mock.patch.object(index, "dynamodb", aws.ddb), redirect_stdout(io.StringIO()):
        err = refusal(aws, issue=lambda item, m, cb, _ck: index._issue_vehicle_certificate(
            aws.iot, aws.ddb, item, m, on_minted=cb))
    assert err.reason == "certificate_issue_failed"
    assert active_certs(aws) == [], fail_at


def test_recording_the_mint_fails_so_the_attempt_fails_and_retires_it(aws):
    put_vehicle(aws)
    real = vcp._record_mint

    def failing(*a, **kw):
        raise _err("ProvisionedThroughputExceededException", "UpdateItem")

    with mock.patch.object(vcp, "_record_mint", failing):
        aws.calls.clear()
        err = refusal(aws)
    assert err.reason == "certificate_issue_failed"
    assert active_certs(aws) == []
    # The mint is recorded before the key is stored: a failed record stores no key.
    assert not [op for op in ops(aws) if op.startswith("secretsmanager:") and "Secret" in op
                and not op.endswith("DescribeSecret")]
    assert vcp._record_mint is real


def test_a_writer_that_skips_on_minted_cannot_report_success(aws):
    put_vehicle(aws)
    base = vcp.make_shared_helper_writer(iot=aws.iot, sm=aws.sm, cert_table=aws.certs, stage=STAGE,
                                         log=lambda *_: None)
    err = refusal(aws, issue=lambda item, m, cb, ck: base(item, m, None, ck))
    assert err.reason == "certificate_issue_failed"


def test_cleanup_failure_keeps_the_claim_and_the_next_attempt_retires_it(aws):
    put_vehicle(aws)
    aws.faults["iot:AttachPrincipalPolicy"] = ["InternalFailure"]
    aws.faults["iot:UpdateCertificate"] = ["InternalFailure"]
    err = refusal(aws)
    assert err.reason == "certificate_issue_failed"
    claim = aws.vehicles.get_item(Key={"vehicleId": VID})["Item"][vcp.CLAIM_ATTRIBUTE]
    stranded = list(claim["mintedCertificateArns"])
    assert len(stranded) == 1 and len(active_certs(aws)) == 1

    # Inside the lease: refused, nothing minted.
    assert refusal(aws, now=NOW + 60).reason == "provisioning_in_progress"
    assert len(active_certs(aws)) == 1
    # After the lease: the recorded certificate is retired first, then one new one.
    result = provision(aws, now=NOW + vcp.CLAIM_LEASE_SECONDS + 1)
    actives = [c["certificateArn"] for c in active_certs(aws)]
    assert actives != stranded and len(actives) == 1 and actives[0].endswith(result["certificateId"])


def test_takeover_of_a_dead_attempt_retires_its_working_certificate(aws):
    """A Lambda that died after attaching a certificate and policy, before the row."""
    put_vehicle(aws)
    dead = mint_attached(aws)
    _claim(aws, attemptId="dead", claimedAt=NOW - vcp.CLAIM_LEASE_SECONDS - 1,
           mintedCertificateArns=[dead])
    plan = provision(aws, dry_run=True)
    assert plan["staleClaim"] is True and plan["certificatesToRetire"] == 1

    result = provision(aws)
    actives = [c["certificateArn"] for c in active_certs(aws)]
    assert dead not in actives and len(actives) == 1 and actives[0].endswith(result["certificateId"])
    assert aws.iot.list_thing_principals(thingName=VIN)["principals"] == actives


def test_takeover_never_retires_the_certificate_a_row_names(aws):
    """A dead attempt that got as far as the row: the vehicle already has its certificate."""
    put_vehicle(aws)
    good = mint_attached(aws)
    aws.certs.put_item(Item={"vehicleId": VID, "vin": VIN, "certificateArn": good,
                             "certificateId": good.rsplit("/", 1)[-1]})
    _claim(aws, attemptId="dead", claimedAt=NOW - vcp.CLAIM_LEASE_SECONDS - 1,
           mintedCertificateArns=[good])
    assert refusal(aws).reason == "already_has_certificate"
    assert [c["certificateArn"] for c in active_certs(aws)] == [good]


def test_dry_run_makes_no_writes(aws):
    put_vehicle(aws, manifest=None)
    aws.calls.clear()
    plan = provision(aws, manifest_name=MANIFEST, dry_run=True)
    assert writes(aws) == [] and active_certs(aws) == []
    assert plan == {"vehicleId": VID, "vin": VIN, "modelManifestToAssign": MANIFEST,
                    "staleClaim": False, "certificatesToRetire": 0}



# ── The route: who may provision (spec D2), and what it returns ──────────────

def call(env, groups=None, fleet_ids=None, vid=VID, body=None, raw_body=None, driver_id=None):
    claims = {"email": "user@example.com"}
    if groups:
        claims["cognito:groups"] = groups
    if fleet_ids is not None:
        claims["custom:fleetIds"] = fleet_ids
    if driver_id:
        claims["custom:driverId"] = driver_id
    event = {
        "httpMethod": "POST",
        "path": f"/api/v1/vehicles/{vid}/certificate",
        "body": raw_body if raw_body is not None else (json.dumps(body) if body is not None else None),
        "requestContext": {"authorizer": {"claims": claims}},
    }
    out = io.StringIO()
    with mock.patch.object(index, "dynamodb", env.ddb), redirect_stdout(out):
        resp = index.handler(event, None)
    return resp["statusCode"], json.loads(resp["body"]), out.getvalue()


def _assert_no_key_material(*texts):
    for text in texts:
        for marker in KEY_MARKERS:
            assert marker not in text, f"{marker!r} leaked"


def test_route_admin_provisions_any_vehicle_and_returns_only_named_fields(aws):
    put_vehicle(aws, fleet="FLEET-Z")
    status, body, stdout = call(aws, "platform-admin")
    assert status == 201, body
    assert set(body) == {"vehicleId", "hasCertificate", "certificateId", "modelManifestAssigned"}
    assert body["hasCertificate"] is True and body["vehicleId"] == VID
    assert len(active_certs(aws)) == 1
    _assert_no_key_material(json.dumps(body), stdout)


def test_route_operator_provisions_a_vehicle_in_their_fleet(aws):
    put_vehicle(aws, fleet="FLEET-A")
    status, body, _ = call(aws, "fleet-operator", "FLEET-X,FLEET-A")
    assert status == 201, body
    assert len(active_certs(aws)) == 1


def _route_refused(env, status_expected, **kw):
    before = env.vehicles.get_item(Key={"vehicleId": VID}).get("Item")
    env.calls.clear()
    status, body, _ = call(env, **kw)
    assert status == status_expected, body
    assert writes(env) == [], writes(env)
    assert active_certs(env) == []
    assert env.vehicles.get_item(Key={"vehicleId": VID}).get("Item") == before
    return body


def test_route_operator_refused_on_another_fleets_vehicle(aws):
    put_vehicle(aws, fleet="FLEET-B")
    # Control: the same operator provisions a vehicle in their own fleet.
    put_vehicle(aws, vid=OTHER_VID, vin=OTHER_VIN, fleet="FLEET-A")
    assert call(aws, "fleet-operator", "FLEET-A", vid=OTHER_VID)[0] == 201
    aws.calls.clear()
    assert call(aws, "fleet-operator", "FLEET-A")[0] == 403
    assert [op for op in writes(aws)] == []
    assert len(active_certs(aws)) == 1  # only the control's


def test_route_operator_refused_on_a_fleetless_vehicle(aws):
    put_vehicle(aws, fleet=None)
    _route_refused(aws, 403, groups="fleet-operator", fleet_ids="FLEET-A")


def test_route_operator_with_no_fleets_refused(aws):
    put_vehicle(aws, fleet="FLEET-A")
    _route_refused(aws, 403, groups="fleet-operator", fleet_ids="")


def test_route_operator_refused_on_a_missing_vehicle_without_revealing_it(aws):
    assert call(aws, "fleet-operator", "FLEET-A")[0] == 403
    assert call(aws, "platform-admin")[0] == 404


@pytest.mark.parametrize("groups", [
    "fleet-viewer", "fleet-guest", "dispatcher", "service-advisor", "connected-services",
    "platform-admin,fleet-viewer", None,
])
def test_route_everyone_else_refused(aws, groups):
    put_vehicle(aws, fleet="FLEET-A")
    _route_refused(aws, 403, groups=groups, fleet_ids="FLEET-A")


def test_route_driver_acting_for_themself_refused(aws, monkeypatch):
    monkeypatch.setenv("DRIVER_SELF_GUARD_ENABLED", "1")
    put_vehicle(aws, fleet="FLEET-A")
    _route_refused(aws, 403, fleet_ids="FLEET-A", driver_id="DRV-1")


def test_route_refuses_a_vehicle_that_already_has_a_certificate(aws):
    put_vehicle(aws)
    aws.certs.put_item(Item={"vehicleId": VID, "vin": VIN, "certificateId": "c" * 64})
    status, body, _ = call(aws, "platform-admin")
    assert (status, body["reason"]) == (409, "already_has_certificate")
    assert active_certs(aws) == []


def test_route_passes_the_manifest_from_the_body(aws):
    put_vehicle(aws, manifest=None)
    status, body, _ = call(aws, "platform-admin")
    assert (status, body["reason"]) == (400, "model_manifest_required")
    status, body, _ = call(aws, "platform-admin", body={"modelManifestName": MANIFEST})
    assert status == 201 and body["modelManifestAssigned"] == MANIFEST


def test_route_rejects_a_body_that_is_not_an_object(aws):
    put_vehicle(aws)
    assert call(aws, "platform-admin", raw_body="[1]")[0] == 400
    assert call(aws, "platform-admin", raw_body="{not json")[0] == 400
    assert active_certs(aws) == []


def test_route_accepts_the_vin_in_the_path(aws):
    put_vehicle(aws)
    status, body, _ = call(aws, "platform-admin", vid=VIN)
    assert status == 201 and body["vehicleId"] == VID


def test_route_failure_is_generic_and_cleans_up(aws):
    put_vehicle(aws)
    aws.faults["iot:AttachPrincipalPolicy"] = ["InternalFailure"]
    status, body, stdout = call(aws, "platform-admin")
    assert (status, body["reason"]) == (502, "certificate_issue_failed")
    assert set(body) == {"error", "reason"}
    assert active_certs(aws) == []
    _assert_no_key_material(json.dumps(body), stdout)


# ── The creation writer and the shared-helper writer do the same thing ───────

def _run_writer(env, use_creation_writer):
    put_vehicle(env)
    env.calls.clear()
    if use_creation_writer:
        with mock.patch.object(index, "dynamodb", env.ddb), redirect_stdout(io.StringIO()):
            provision(env, issue=lambda item, m, cb, _ck: index._issue_vehicle_certificate(
                env.iot, env.ddb, item, m, on_minted=cb))
    else:
        provision(env)
    row = env.certs.get_item(Key={"vehicleId": VID})["Item"]
    shape = {k: v for k, v in row.items()
             if k not in ("certificateId", "certificateArn", "publicKey", "certSecretArn",
                          "certSecretCertificateId", "createdAt", "updatedAt")}
    sequence = [op for op in ops(env) if op.split(":")[0] in ("iot", "secretsmanager")]
    attach = [(p["thingName"], p.get("thingPrincipalType")) for op, p in env.calls
              if op == "iot:AttachThingPrincipal"]
    return sequence, shape, sorted(row), attach


def test_shared_helper_writer_matches_the_creation_writer():
    """Same IoT and Secrets Manager calls in the same order, and the same row shape."""
    with moto_env() as env:
        creation = _run_writer(env, True)
    with moto_env() as env:
        shared = _run_writer(env, False)
    assert creation == shared
    sequence = creation[0]
    # The key-delivery order: mint, secret, then the thing, then the row (spec D4).
    assert sequence.index("iot:CreateKeysAndCertificate") < sequence.index("secretsmanager:CreateSecret") \
        < sequence.index("iot:CreateThing") < sequence.index("iot:AttachThingPrincipal")


def test_module_logs_no_key_material_on_success_or_failure(aws):
    put_vehicle(aws)
    put_vehicle(aws, vid=OTHER_VID, vin=OTHER_VIN)
    logs = []
    provision(aws, log=logs.append)
    aws.faults["iot:AttachThingPrincipal"] = ["InternalFailure"]
    with pytest.raises(vcp.ProvisionError):
        provision(aws, vid=OTHER_VID, log=logs.append)
    assert logs  # the failure was logged
    _assert_no_key_material("\n".join(map(str, logs)))



@pytest.mark.parametrize("stage", ["staging", "prod"])
def test_operator_path_policy_document_is_rendered_for_its_stage(aws, stage):
    """The shared-helper writer creates the scoped policy from render_device_policy(stage)
    (replaces the retired backfill script's TestBackfillParity runtime checks)."""
    from iot_device_policy import SCOPED_POLICY_NAME, render_device_policy
    put_vehicle(aws)
    item = {"vehicleId": VID, "vin": VIN, "modelManifestName": MANIFEST}
    minted = []
    vcp.make_shared_helper_writer(iot=aws.iot, sm=aws.sm, cert_table=aws.certs, stage=stage,
                                  log=lambda *_: None)(item, None, minted.append)
    assert item["hasCertificate"] is True and len(minted) == 1
    doc = json.loads(aws.iot.get_policy(policyName=SCOPED_POLICY_NAME)["policyDocument"])
    assert doc == render_device_policy(stage)
    from iot_device_policy import SIM_POLICY_NAME, render_sim_policy
    sim = json.loads(aws.iot.get_policy(policyName=SIM_POLICY_NAME)["policyDocument"])
    assert sim == render_sim_policy(stage)
    assert aws.sm.describe_secret(SecretId=f"cms/{stage}/vehicle-cert/{VID}")["ARN"]



# ── Races the preflight read can't see ────────────────────────────────────────

def _during_preflight(action):
    """Run ``action`` after the preflight's reads, before the claim write."""
    orig = vcp.resolve_model_manifest

    def hooked(vehicle, requested, loader, **kw):
        out = orig(vehicle, requested, loader, **kw)
        action()
        return out

    return mock.patch.object(vcp, "resolve_model_manifest", hooked)


def test_route_operator_refused_when_the_vehicle_leaves_their_fleet_mid_request(aws):
    put_vehicle(aws, fleet="FLEET-A")

    def move():
        aws.vehicles.update_item(Key={"vehicleId": VID}, UpdateExpression="SET fleetId = :f",
                                 ExpressionAttributeValues={":f": "FLEET-B"})

    with _during_preflight(move):
        status, body, _ = call(aws, "fleet-operator", "FLEET-A")
    assert (status, body["reason"]) == (409, "vehicle_changed")
    assert active_certs(aws) == []


def test_a_certificate_row_that_appears_under_the_claim_is_refused(aws):
    put_vehicle(aws)

    def row():
        aws.certs.put_item(Item={"vehicleId": VID, "vin": VIN, "certificateId": "c" * 64})

    with _during_preflight(row):
        err = refusal(aws)
    assert err.reason == "already_has_certificate" and active_certs(aws) == []
    assert "iot:CreateKeysAndCertificate" not in ops(aws)


def test_settle_never_retires_the_certificate_a_row_names(aws):
    put_vehicle(aws)
    good = mint_attached(aws)
    _claim(aws, attemptId="dead", claimedAt=NOW - vcp.CLAIM_LEASE_SECONDS - 1,
           mintedCertificateArns=[good])

    def row():  # the dead attempt's row lands late
        aws.certs.put_item(Item={"vehicleId": VID, "vin": VIN, "certificateArn": good,
                                 "certificateId": good.rsplit("/", 1)[-1]})

    with _during_preflight(row):
        err = refusal(aws)
    assert err.reason == "already_has_certificate"
    assert [c["certificateArn"] for c in active_certs(aws)] == [good]


# ── Operator opt-in: a cloud-telemetry vehicle (CS portal simulator) ─────────

def test_cloud_vehicle_needs_the_operator_opt_in_and_keeps_its_data_source(aws):
    put_vehicle(aws, ds="cloud-telemetry", manifest=None)
    put_manifest(aws, "CLOUD-MODEL", "1", decoder="")  # cloud vehicles need no decoder
    assert refusal(aws, manifest_name="CLOUD-MODEL").reason == "not_onboard"
    result = provision(aws, manifest_name="CLOUD-MODEL", allow_cloud=True)
    assert result["hasCertificate"] is True and len(active_certs(aws)) == 1
    assert aws.vehicles.get_item(Key={"vehicleId": VID})["Item"]["dataSource"] == "cloud-telemetry"


def test_the_opt_in_admits_cloud_telemetry_only(aws):
    put_vehicle(aws, ds="cloud-oem1")
    assert refusal(aws, allow_cloud=True).reason == "not_onboard"


def test_route_never_admits_a_cloud_vehicle(aws):
    put_vehicle(aws, ds="cloud-telemetry")
    status, body, _ = call(aws, "platform-admin")
    assert (status, body["reason"]) == (409, "not_onboard") and active_certs(aws) == []



def test_takeover_that_cannot_retire_keeps_the_dead_attempts_certificate_on_record(aws):
    """The new claim inherits the stale claim's certificates, so a failed retire loses none."""
    put_vehicle(aws)
    dead = mint_attached(aws)
    _claim(aws, attemptId="dead", claimedAt=NOW - vcp.CLAIM_LEASE_SECONDS - 1,
           mintedCertificateArns=[dead])
    # Fails in the pre-issue retire and again in the cleanup retry.
    aws.faults["iot:UpdateCertificate"] = ["InternalFailure", "InternalFailure"]
    aws.calls.clear()
    err = refusal(aws)
    assert (err.status, err.reason) == (502, "cleanup_failed")
    claim = aws.vehicles.get_item(Key={"vehicleId": VID})["Item"][vcp.CLAIM_ATTRIBUTE]
    assert claim["attemptId"] != "dead" and list(claim["mintedCertificateArns"]) == [dead]
    assert "iot:CreateKeysAndCertificate" not in ops(aws)

    later = NOW + vcp.CLAIM_LEASE_SECONDS + 1
    result = provision(aws, now=later)
    actives = [c["certificateArn"] for c in active_certs(aws)]
    assert dead not in actives and len(actives) == 1 and actives[0].endswith(result["certificateId"])



# ── Review cycle 1 (W1, W3, W6) ───────────────────────────────────────────────

def _key_writes(env):
    return [op for op in ops(env) if op in ("secretsmanager:CreateSecret", "secretsmanager:PutSecretValue")]


def _just_before_claim(action):
    """Run ``action`` after the preflight's last read (the secret check), before the claim."""
    orig = vcp._check_secret_usable

    def hooked(*a, **kw):
        out = orig(*a, **kw)
        action()
        return out

    return mock.patch.object(vcp, "_check_secret_usable", hooked)


def test_a_certificate_attached_under_the_claim_is_refused(aws):
    """W3: a non-claim writer attaches one between the preflight read and the claim."""
    put_vehicle(aws)
    foreign = []
    with _just_before_claim(lambda: foreign.append(mint_attached(aws))):
        aws.calls.clear()
        err = refusal(aws)
    assert err.reason == "unrecorded_certificate_on_thing"
    assert [c["certificateArn"] for c in active_certs(aws)] == foreign
    assert ops(aws).count("iot:CreateKeysAndCertificate") == 1  # the foreign one only
    assert vcp.CLAIM_ATTRIBUTE not in aws.vehicles.get_item(Key={"vehicleId": VID})["Item"]


def test_route_checks_a_driver_acting_for_themself_even_past_the_guard(aws, monkeypatch):
    """W6: spec D2's own route check, not only the driver-self allowlist in front of it."""
    monkeypatch.setenv("DRIVER_SELF_GUARD_ENABLED", "1")
    monkeypatch.setattr(index, "_driver_self_guard", lambda *a, **k: None)
    put_vehicle(aws, fleet="FLEET-A")
    _route_refused(aws, 403, fleet_ids="FLEET-A", driver_id="DRV-1")


def test_takeover_fails_when_the_stalled_attempt_records_a_mint_after_the_read(aws):
    """W1(a): the takeover is conditional on the recorded list too, so no mint drops off it."""
    put_vehicle(aws)
    _claim(aws, attemptId="stalled", claimedAt=NOW - vcp.CLAIM_LEASE_SECONDS - 1,
           mintedCertificateArns=[])
    late = []

    def stalled_attempt_records():
        # Minted and recorded, not yet attached: B's checks can't see it on the thing.
        late.append(aws.iot.create_keys_and_certificate(setAsActive=True)["certificateArn"])
        aws.vehicles.update_item(
            Key={"vehicleId": VID}, UpdateExpression="SET #cp.#m = list_append(#cp.#m, :a)",
            ExpressionAttributeNames={"#cp": vcp.CLAIM_ATTRIBUTE, "#m": "mintedCertificateArns"},
            ExpressionAttributeValues={":a": late})

    with _just_before_claim(stalled_attempt_records):
        aws.calls.clear()
        err = refusal(aws)
    assert err.reason == "vehicle_changed"
    assert ops(aws).count("iot:CreateKeysAndCertificate") == 1  # the stalled attempt's only
    claim = aws.vehicles.get_item(Key={"vehicleId": VID})["Item"][vcp.CLAIM_ATTRIBUTE]
    assert claim["attemptId"] == "stalled" and list(claim["mintedCertificateArns"]) == late
    assert [c["certificateArn"] for c in active_certs(aws)] == late


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def expire(self):
        self.t = float(vcp.CLAIM_LEASE_SECONDS)


def _stalling_writer(env, clock, *, before_on_minted):
    base = vcp.make_shared_helper_writer(iot=env.iot, sm=env.sm, cert_table=env.certs, stage=STAGE,
                                         log=lambda *_: None)

    def writer(item, manifest, on_minted, checkpoint):
        def hooked(arn):
            if before_on_minted:
                clock.expire()
            on_minted(arn)
            clock.expire()
        base(item, manifest, hooked, checkpoint)

    return writer


@pytest.mark.parametrize("before_on_minted", [True, False])
def test_an_attempt_past_its_deadline_stores_no_key_and_retires_its_mint(aws, before_on_minted):
    """W1(b): a stalled operator run stops before the secret, so it can't overwrite a newer key."""
    put_vehicle(aws)
    clock = _Clock()
    aws.calls.clear()
    err = refusal(aws, clock=clock, issue=_stalling_writer(aws, clock, before_on_minted=before_on_minted))
    assert err.reason == "certificate_issue_failed"
    assert _key_writes(aws) == []
    assert active_certs(aws) == []
    assert aws.certs.get_item(Key={"vehicleId": VID}).get("Item") is None


def test_an_attempt_past_its_deadline_before_issuing_is_refused(aws):
    put_vehicle(aws)
    clock = _Clock()

    def expire_then_continue():
        clock.expire()

    with _during_preflight(expire_then_continue):
        err = refusal(aws, clock=clock)
    assert (err.status, err.reason) == (502, "attempt_expired")
    assert active_certs(aws) == []
    assert vcp.CLAIM_ATTRIBUTE not in aws.vehicles.get_item(Key={"vehicleId": VID})["Item"]


def test_shared_writer_never_replaces_an_existing_row(aws):
    """W1(c): its row write is conditional, so a late writer can't overwrite another's row."""
    put_vehicle(aws)
    other = f"arn:aws:iot:{REGION}:123456789012:cert/{'f' * 64}"
    base = vcp.make_shared_helper_writer(iot=aws.iot, sm=aws.sm, cert_table=aws.certs, stage=STAGE,
                                         log=lambda *_: None)

    def writer(item, manifest, on_minted, checkpoint):
        aws.certs.put_item(Item={"vehicleId": VID, "vin": VIN, "certificateArn": other,
                                 "certificateId": "f" * 64})
        base(item, manifest, on_minted, checkpoint)

    err = refusal(aws, issue=writer)
    assert err.reason == "certificate_issue_failed"
    assert aws.certs.get_item(Key={"vehicleId": VID})["Item"]["certificateArn"] == other
    assert active_certs(aws) == []


def test_an_empty_manifest_name_counts_as_none(aws):
    put_vehicle(aws, manifest=None, modelManifestName="")
    assert refusal(aws).reason == "model_manifest_required"
    assert provision(aws, manifest_name=MANIFEST)["modelManifestAssigned"] == MANIFEST
    assert aws.vehicles.get_item(Key={"vehicleId": VID})["Item"]["modelManifestName"] == MANIFEST



# ── Security review cycle 1 (W1, W2, S5, S6) ─────────────────────────────────

def test_route_ignores_a_cloud_opt_in_in_the_body(aws):
    """W1: the cloud-telemetry opt-in is the CLI's only; a body flag never reaches it."""
    put_vehicle(aws, ds="cloud-telemetry")
    for body in ({"allowCloudTelemetry": True}, {"allow_cloud_telemetry": True}):
        aws.calls.clear()
        status, resp, _ = call(aws, "platform-admin", body=body)
        assert (status, resp["reason"]) == (409, "not_onboard")
        assert writes(aws) == [] and active_certs(aws) == []


def test_release_removes_only_its_own_attempts_claim(aws):
    """W2: a late release from an attempt that was taken over leaves the newer claim alone."""
    put_vehicle(aws)
    _claim(aws, attemptId="newer", claimedAt=NOW, mintedCertificateArns=[])
    vcp._release_claim(aws.vehicles, VID, "older", lambda *_: None)
    claim = aws.vehicles.get_item(Key={"vehicleId": VID})["Item"][vcp.CLAIM_ATTRIBUTE]
    assert claim["attemptId"] == "newer"
    vcp._release_claim(aws.vehicles, VID, "newer", lambda *_: None)
    assert vcp.CLAIM_ATTRIBUTE not in aws.vehicles.get_item(Key={"vehicleId": VID})["Item"]


def test_creation_writer_past_its_deadline_at_the_mint_stores_no_key(aws):
    """S5: the route's writer has no checkpoints, so on_minted's deadline check is its guard."""
    put_vehicle(aws)
    clock = _Clock()

    def writer(item, manifest, on_minted, _checkpoint):
        def hooked(arn):
            clock.expire()
            on_minted(arn)
        with mock.patch.object(index, "dynamodb", aws.ddb), redirect_stdout(io.StringIO()):
            index._issue_vehicle_certificate(aws.iot, aws.ddb, item, manifest, on_minted=hooked)

    aws.calls.clear()
    err = refusal(aws, clock=clock, issue=writer)
    assert err.reason == "certificate_issue_failed"
    assert _key_writes(aws) == [] and active_certs(aws) == []


def test_route_operator_who_is_also_a_viewer_provisions_in_their_fleet(aws):
    """S6: fleet-operator takes precedence over fleet-viewer (is_viewer), scoped to their fleets."""
    put_vehicle(aws, fleet="FLEET-A")
    put_vehicle(aws, vid=OTHER_VID, vin=OTHER_VIN, fleet="FLEET-B")
    assert call(aws, "fleet-operator,fleet-viewer", "FLEET-A")[0] == 201
    assert call(aws, "fleet-operator,fleet-viewer", "FLEET-A", vid=OTHER_VID)[0] == 403
    assert len(active_certs(aws)) == 1


# ── SDV OTA D4: the thing is typed by its model ───────────────────────────────

def test_provisioned_thing_is_typed_by_its_model_and_still_found_by_vehicle_id(aws):
    put_vehicle(aws)
    assert provision(aws)["hasCertificate"] is True
    assert aws.iot.describe_thing(thingName=VIN)["thingTypeName"] == MANIFEST
    tt = aws.iot.describe_thing_type(thingTypeName=MANIFEST)
    assert tt["thingTypeProperties"]["searchableAttributes"] == ["vehicleId"]
    from iot_device_policy import list_things_with_vehicle_id
    assert [t["thingName"] for t in list_things_with_vehicle_id(aws.iot, VID)] == [VIN]


def test_existing_untyped_thing_is_given_the_model_type(aws):
    put_vehicle(aws)
    aws.iot.create_thing(thingName=VIN)
    assert provision(aws)["hasCertificate"] is True
    assert aws.iot.describe_thing(thingName=VIN)["thingTypeName"] == MANIFEST


@pytest.mark.parametrize("name", [None, "", "MERIDIAN.AZIMUTH", "a/b", "-X", "M:A", "M" * 65])
def test_writer_refuses_an_invalid_model_name_before_any_iot_call(aws, name):
    item = {"vehicleId": VID, "vin": VIN, "modelManifestName": name}
    aws.calls.clear()
    vcp.make_shared_helper_writer(iot=aws.iot, sm=aws.sm, cert_table=aws.certs, stage=STAGE,
                                  log=lambda *_: None)(item, None, lambda _a: None)
    assert item["hasCertificate"] is False
    assert [op for op in ops(aws) if op.startswith("iot:")] == []


@pytest.mark.parametrize("name", ["MERIDIAN.AZIMUTH", None])
def test_create_path_refuses_an_invalid_model_name_before_any_iot_call(aws, name):
    import index
    item = {"vehicleId": VID, "vin": VIN, "modelManifestName": name}
    aws.calls.clear()
    index._issue_vehicle_certificate(aws.iot, aws.ddb, item, None)
    assert item["hasCertificate"] is False
    assert [op for op in ops(aws) if op.startswith("iot:")] == []
