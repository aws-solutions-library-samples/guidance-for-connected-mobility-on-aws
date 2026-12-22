#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Start or stop one OTA-enrolled car on the ``cms-<stage>-meridian-tcu-agent`` task family (operator CLI).

SDV spec ``2026-12-10-sdv-ota-v1a`` T11.2/T11.3. The family runs the SDV-built OTA agent image
(``meridian-tcu-agent``, pinned by digest in ``deployment/stacks/_sim_image_config.py``). Only cars whose IoT
thing has the thing type of their model (``MERIDIAN-<MODEL>``, the OTA enrolment: campaigns target thing
types) are admitted; every other car stays on ``cms-<stage>-fwe-agent`` and the simulation API.

The simulation API does not know this family: it does not count, refresh or stop these tasks, and its per-VIN agent
lookup sees only ``fwe-agent`` tasks. So while a car runs here, don't start a trip or an agent for it through the
UI, ``/agent/start`` or the live tier: the API would start a second agent with the same certificate and the two MQTT
sessions would disconnect each other. Keep the car in a fleet no live-tier plan uses. The car has no command
responder and no SOVD service (its sidecar is the presence loop only), so remote commands and SOVD requests to it
time out.

``start`` reads, and refuses before any write unless all hold:
  * the vehicle row exists with a VIN, ``modelManifestName`` ``MERIDIAN-<MODEL>`` and a usable
    ``lastLatitude``/``lastLongitude`` (where the presence sidecar idles);
  * the IoT thing named by the VIN has exactly that thing type;
  * the certificate row has ``certSecretArn`` and ``certSecretCertificateId == certificateId`` (cert-init reads
    the key from Secrets Manager inside the task; this script never reads key material);
  * no task in the cluster (any family) carries this VIN as ``VEHICLE_NAME``;
  * a CAN bus vcan0..vcan9 is free (claims read as the simulation API reads them; the highest free bus is
    taken, the API takes the lowest).
Then it builds the car's OTA section (model, artifact host, the wave-authorization public key from
``ota_car_trust_config``; no ``install`` section: the simulated car has no flashable controller) and, with
``--apply``, starts one task. Without ``--apply`` it prints the plan (ids, names and public keys only).

``stop`` stops this family's tasks for the VIN (``--apply``; dry run lists them).

Usage::

    python3 deployment/scripts/meridian_ota_car.py start --vehicle-id <VIN> [--apply --account-id <ACCOUNT>]
    python3 deployment/scripts/meridian_ota_car.py stop --vehicle-id <VIN> [--apply --account-id <ACCOUNT>]

Exit codes: 0 done (or dry run passed), 1 refused (the reason is printed), 2 argument or account mismatch.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from decimal import Decimal, InvalidOperation

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ota_car_trust_config import TrustConfigError, trust_config  # noqa: E402

AGENT_CONTAINER = "meridian-tcu-agent"
STARTED_BY = "cms-meridian-ota-car"
CAN_BUS_COUNT = 10  # simulation_lambda.FWE_CAN_BUS_COUNT
BUS_FREE_STATUSES = ("STOPPED", "DEPROVISIONING", "DELETED")  # simulation_lambda._BUS_FREE_STATUSES
MODEL_RE = re.compile(r"MERIDIAN-[A-Z0-9_-]{1,55}")
VIN_RE = re.compile(r"[A-HJ-NPR-Z0-9]{17}")


class Refused(Exception):
    """A check failed; nothing was written."""


def family(stage: str) -> str:
    return f"cms-{stage}-meridian-tcu-agent"


def cluster_name(stage: str) -> str:
    return f"cms-{stage}-simulation"


def artifact_host(stage: str, region: str, account: str) -> str:
    """The OTA artifact bucket's virtual-hosted name (ota_stack.artifact_bucket_name)."""
    return f"cms-{stage}-ota-artifacts-{region}-{account}.s3.{region}.amazonaws.com"


def _coord(value, lo: float, hi: float) -> str | None:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or not (lo <= d <= hi):
        return None
    return format(d, "f")


def _time_zone(value) -> str:
    """The row's IANA ``timeZone`` if this machine's tz database knows it, else UTC."""
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+)*", value):
        try:
            from zoneinfo import ZoneInfo  # noqa: PLC0415
            ZoneInfo(value)
            return value
        except Exception:  # noqa: BLE001  (any lookup failure means "unknown zone")
            pass
    return "UTC"


def _list_all_tasks(ecs, cluster: str, desired: tuple[str, ...] = ("RUNNING", "STOPPED")) -> list[dict]:
    arns: list[str] = []
    for status in desired:
        kwargs = {"cluster": cluster, "desiredStatus": status}
        while True:
            resp = ecs.list_tasks(**kwargs)
            arns.extend(resp.get("taskArns", []))
            if not resp.get("nextToken"):
                break
            kwargs["nextToken"] = resp["nextToken"]
    arns = list(dict.fromkeys(arns))
    tasks: list[dict] = []
    for i in range(0, len(arns), 100):
        tasks.extend(ecs.describe_tasks(cluster=cluster, tasks=arns[i:i + 100]).get("tasks", []))
    return tasks


def _override_env(task: dict, name: str) -> list[str]:
    return [e.get("value", "") for c in task.get("overrides", {}).get("containerOverrides", [])
            for e in c.get("environment", []) if e.get("name") == name]


def bus_claims(tasks: list[dict]) -> set[int]:
    held = set()
    for t in tasks:
        if t.get("lastStatus") in BUS_FREE_STATUSES:
            continue
        for val in _override_env(t, "CAN_BUS0"):
            if val.startswith("vcan") and val[4:].isdecimal():
                held.add(int(val[4:]))
    return held


def tasks_for_vin(tasks: list[dict], vin: str) -> list[dict]:
    return [t for t in tasks if t.get("lastStatus") not in BUS_FREE_STATUSES
            and t.get("desiredStatus") != "STOPPED" and vin in _override_env(t, "VEHICLE_NAME")]


def plan_start(*, ddb, iot, ecs, cloudformation, kms, stage: str, region: str, account: str,
               vehicle_id: str) -> dict:
    """Every read and check; returns the ``run_task`` keyword arguments. Raises Refused."""
    row = ddb.Table(f"cms-{stage}-storage-vehicles").get_item(Key={"vehicleId": vehicle_id}).get("Item")
    if not row:
        raise Refused(f"no vehicle row {vehicle_id}")
    vin = row.get("vin")
    if not isinstance(vin, str) or not VIN_RE.fullmatch(vin):
        raise Refused(f"vehicle {vehicle_id} has no valid VIN")
    model = row.get("modelManifestName")
    if not isinstance(model, str) or not MODEL_RE.fullmatch(model):
        raise Refused(f"vehicle {vehicle_id} model {model!r} is not MERIDIAN-<MODEL>: not an OTA car")
    lat = _coord(row.get("lastLatitude"), -90, 90)
    lng = _coord(row.get("lastLongitude"), -180, 180)
    if lat is None or lng is None:
        raise Refused(f"vehicle {vehicle_id} has no usable lastLatitude/lastLongitude")

    thing = iot.describe_thing(thingName=vin)
    if thing.get("thingTypeName") != model:
        raise Refused(f"thing {vin} has thing type {thing.get('thingTypeName')!r}, not {model}: "
                      "not OTA-enrolled")

    cert = ddb.Table(f"cms-{stage}-storage-vehicle-certificates").get_item(
        Key={"vehicleId": vehicle_id},
        ProjectionExpression="certSecretArn, certSecretCertificateId, certificateId").get("Item") or {}
    cert_id = cert.get("certificateId")
    if (not cert.get("certSecretArn") or not isinstance(cert_id, str) or not cert_id
            or cert.get("certSecretCertificateId") != cert_id):
        raise Refused(f"vehicle {vehicle_id} has no Secrets Manager certificate in sync "
                      "(provision_vehicle_certificate.py)")

    cluster = cluster_name(stage)
    tasks = _list_all_tasks(ecs, cluster)
    running = tasks_for_vin(tasks, vin)
    if running:
        raise Refused(f"{vin} already has a task: {[t.get('taskArn') for t in running]}; stop it first")
    held = bus_claims(tasks)
    free = [i for i in range(CAN_BUS_COUNT - 1, -1, -1) if i not in held]
    if not free:
        raise Refused(f"all {CAN_BUS_COUNT} CAN buses are in use")
    bus = f"vcan{free[0]}"

    try:
        keys = trust_config(cloudformation, kms, f"cms-{stage}-ota")
    except TrustConfigError as exc:
        raise Refused(f"OTA trust keys: {exc}") from None
    ota = {"model": model, "s3HostAllowlistPattern": artifact_host(stage, region, account),
           "stateDir": "/var/lib/meridian/ota",
           "authorizationPublicKeySpkiDerBase64": keys["authorizationPublicKeySpkiDerBase64"]}

    td = ecs.describe_task_definition(taskDefinition=family(stage))["taskDefinition"]
    names = {c["name"] for c in td.get("containerDefinitions", [])}
    if names != {"cert-init", "ota-config", AGENT_CONTAINER, "vehicle-ecu"}:
        raise Refused(f"{td.get('taskDefinitionArn')} has containers {sorted(names)}, not the family's four")
    cluster_desc = ecs.describe_clusters(clusters=[cluster])["clusters"][0]
    providers = cluster_desc.get("capacityProviders") or []
    if len(providers) != 1:
        raise Refused(f"cluster {cluster} has capacity providers {providers}, expected one")
    endpoint = iot.describe_endpoint(endpointType="iot:Data-ATS")["endpointAddress"]

    vehicle_config = json.dumps([{"vehicleId": vehicle_id, "vin": vin,
                                  "fuelType": row.get("fuelType") if isinstance(row.get("fuelType"), str) else ""}])
    return {
        "cluster": cluster,
        "taskDefinition": td["taskDefinitionArn"],
        "capacityProviderStrategy": [{"capacityProvider": providers[0], "weight": 1, "base": 1}],
        "startedBy": STARTED_BY,
        "overrides": {"containerOverrides": [
            {"name": "cert-init", "environment": [
                {"name": "CERT_SECRET_ARN", "value": cert["certSecretArn"]},
                {"name": "EXPECTED_CERTIFICATE_ID", "value": cert["certificateId"]}]},
            {"name": "ota-config", "environment": [
                {"name": "MERIDIAN_OTA_CONFIG_JSON", "value": json.dumps(ota, sort_keys=True)}]},
            {"name": AGENT_CONTAINER, "environment": [
                {"name": "VEHICLE_NAME", "value": vin},
                {"name": "ENDPOINT_URL", "value": endpoint},
                {"name": "CAN_BUS0", "value": bus},
                {"name": "TZ", "value": _time_zone(row.get("timeZone"))}]},
            {"name": "vehicle-ecu",
             "command": ["python3", "realtime_telemetry_simulator.py", "--mode", "can", "--skip-mqtt",
                         "--presence-local", "--trips", "0", "--vehicles", "1",
                         "--vehicle-config", vehicle_config, "--city-lat", lat, "--city-lng", lng],
             "environment": [{"name": "CAN_BUS0", "value": bus}]},
        ]},
    }


def plan_stop(*, ecs, stage: str, vin: str) -> list[str]:
    tasks = _list_all_tasks(ecs, cluster_name(stage), desired=("RUNNING",))
    fam = f":task-definition/{family(stage)}:"
    return [t["taskArn"] for t in tasks_for_vin(tasks, vin) if fam in t.get("taskDefinitionArn", "")]


def main(argv: list[str] | None = None, session=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("action", choices=("start", "stop"))
    ap.add_argument("--vehicle-id", required=True)
    ap.add_argument("--stage", default=os.environ.get("DEPLOYMENT_STAGE", "staging"))
    ap.add_argument("--region", default=os.environ.get("AWS_REGION", "us-west-2"))
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    ap.add_argument("--account-id", default=None, help="required with --apply; must be the caller's")
    args = ap.parse_args(argv)
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,19}", args.stage):
        print(f"meridian_ota_car: bad stage {args.stage!r}", file=sys.stderr)
        return 2

    if session is None:
        import boto3  # noqa: PLC0415  (lazy: tests pass a fake session)
        session = boto3.session.Session(region_name=args.region)
    account = session.client("sts").get_caller_identity()["Account"]
    if args.apply and args.account_id != account:
        print(f"meridian_ota_car: --apply needs --account-id {account} (the caller's account)", file=sys.stderr)
        return 2
    ecs = session.client("ecs")

    try:
        if args.action == "stop":
            vin = args.vehicle_id
            arns = plan_stop(ecs=ecs, stage=args.stage, vin=vin)
            print(json.dumps({"stop": arns, "apply": args.apply}))
            if args.apply:
                for arn in arns:
                    ecs.stop_task(cluster=cluster_name(args.stage), task=arn,
                                  reason=f"meridian_ota_car stop {vin}")
            return 0
        kwargs = plan_start(ddb=session.resource("dynamodb"), iot=session.client("iot"), ecs=ecs,
                            cloudformation=session.client("cloudformation"), kms=session.client("kms"),
                            stage=args.stage, region=args.region, account=account,
                            vehicle_id=args.vehicle_id)
    except Refused as exc:
        print(f"meridian_ota_car: refused: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"apply": args.apply, "run_task": kwargs}, indent=1))
    if not args.apply:
        return 0
    resp = ecs.run_task(**kwargs)
    if resp.get("failures") or not resp.get("tasks"):
        print(f"meridian_ota_car: run_task failed: {resp.get('failures')}", file=sys.stderr)
        return 1
    print(json.dumps({"taskArn": resp["tasks"][0]["taskArn"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
