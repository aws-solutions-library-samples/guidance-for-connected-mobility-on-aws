# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""meridian_ota_car.py: only an OTA-enrolled car starts on the meridian-tcu-agent family, every refusal comes
before any write, and the task carries no key material (SDV spec 2026-12-10-sdv-ota-v1a T11.2/T11.3)."""
from __future__ import annotations

import base64
import copy
import json
import os
import re
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SCRIPTS))
import meridian_ota_car as m  # noqa: E402

STAGE, REGION, ACCOUNT = "staging", "us-west-2", "123456789012"
OTHER_ACCOUNT = "9" * 12  # a different caller account
VIN = "MRDN0000007345112"
FAMILY_ARN = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/cms-staging-meridian-tcu-agent:3"
SECRET = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:cms/staging/vehicle-cert/{VIN}-AbCdEf"
AUTH_SPKI = b"\x30\x59authorization"
REL_SPKI = b"\x30\x59release"


class Table:
    def __init__(self, items):
        self.items = items

    def get_item(self, Key, **_):
        item = self.items.get(Key["vehicleId"])
        return {"Item": copy.deepcopy(item)} if item is not None else {}


class Ddb:
    def __init__(self, vehicles, certs):
        self.tables = {"cms-staging-storage-vehicles": Table(vehicles),
                       "cms-staging-storage-vehicle-certificates": Table(certs)}

    def Table(self, name):  # noqa: N802
        return self.tables[name]


class Iot:
    def __init__(self, thing_type="MERIDIAN-AZIMUTH"):
        self.thing_type = thing_type

    def describe_thing(self, thingName):  # noqa: N803
        return {"thingName": thingName, "thingTypeName": self.thing_type} if self.thing_type else {"thingName": thingName}

    def describe_endpoint(self, endpointType):  # noqa: N803
        assert endpointType == "iot:Data-ATS"
        return {"endpointAddress": "abc-ats.iot.us-west-2.amazonaws.com"}


class Ecs:
    def __init__(self, tasks=(), containers=("cert-init", "ota-config", "meridian-tcu-agent", "vehicle-ecu"),
                 providers=("cms-staging-simulation-FweCapacityProvider-X",)):
        self.tasks, self.containers, self.providers = list(tasks), containers, list(providers)
        self.writes = []

    def list_tasks(self, cluster, desiredStatus, nextToken=None):  # noqa: N803
        """Pages of 2, as ECS pages (the claim and duplicate checks must read every page)."""
        assert cluster == "cms-staging-simulation"
        arns = [t["taskArn"] for t in self.tasks if t.get("desiredStatus", "RUNNING") == desiredStatus]
        start = int(nextToken or 0)
        page = {"taskArns": arns[start:start + 2]}
        if start + 2 < len(arns):
            page["nextToken"] = str(start + 2)
        return page

    def describe_tasks(self, cluster, tasks):
        return {"tasks": [copy.deepcopy(t) for t in self.tasks if t["taskArn"] in tasks]}

    def describe_task_definition(self, taskDefinition):  # noqa: N803
        assert taskDefinition == "cms-staging-meridian-tcu-agent"
        return {"taskDefinition": {"taskDefinitionArn": FAMILY_ARN,
                                   "containerDefinitions": [{"name": n} for n in self.containers]}}

    def describe_clusters(self, clusters):
        return {"clusters": [{"capacityProviders": self.providers}]}

    def run_task(self, **kw):
        self.writes.append(("run_task", kw))
        return {"tasks": [{"taskArn": "arn:task/new"}], "failures": []}

    def stop_task(self, **kw):
        self.writes.append(("stop_task", kw))
        return {}


class Cfn:
    def describe_stacks(self, StackName):  # noqa: N803
        assert StackName == "cms-staging-ota"
        return {"Stacks": [{"Outputs": [{"OutputKey": "OtaSigningKeyArn", "OutputValue": "rel"},
                                        {"OutputKey": "OtaAuthorizationKeyArn", "OutputValue": "auth"}]}]}


class Kms:
    def get_public_key(self, KeyId):  # noqa: N803
        return {"PublicKey": {"rel": REL_SPKI, "auth": AUTH_SPKI}[KeyId], "KeySpec": "ECC_NIST_P256",
                "KeyUsage": "SIGN_VERIFY", "SigningAlgorithms": ["ECDSA_SHA_256"]}


def _vehicle(**over):
    row = {"vehicleId": VIN, "vin": VIN, "modelManifestName": "MERIDIAN-AZIMUTH", "fuelType": "electric",
           "lastLatitude": "37.7769", "lastLongitude": "-122.4174", "timeZone": "Europe/Berlin"}
    row.update(over)
    return {k: v for k, v in row.items() if v is not None}


def _cert(**over):
    row = {"certSecretArn": SECRET, "certSecretCertificateId": "c" * 64, "certificateId": "c" * 64}
    row.update(over)
    return {k: v for k, v in row.items() if v is not None}


def _task(arn, *, vin="OTHER0000000000001", bus="vcan9", last="RUNNING", desired="RUNNING", family="fwe-agent"):
    return {"taskArn": arn, "lastStatus": last, "desiredStatus": desired,
            "taskDefinitionArn": f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/cms-staging-{family}:9",
            "overrides": {"containerOverrides": [{"name": "x", "environment": [
                {"name": "VEHICLE_NAME", "value": vin}, {"name": "CAN_BUS0", "value": bus}]}]}}


def _plan(vehicle=None, cert=None, iot=None, ecs=None):
    return m.plan_start(ddb=Ddb({VIN: vehicle if vehicle is not None else _vehicle()},
                                {VIN: cert if cert is not None else _cert()}),
                        iot=iot or Iot(), ecs=ecs or Ecs(), cloudformation=Cfn(), kms=Kms(),
                        stage=STAGE, region=REGION, account=ACCOUNT, vehicle_id=VIN)


def _overrides(kw):
    return {o["name"]: o for o in kw["overrides"]["containerOverrides"]}


def _env(o):
    return {e["name"]: e["value"] for e in o.get("environment", [])}


def test_plan_for_an_ota_car():
    ecs = Ecs(tasks=[_task("t1", bus="vcan9"), _task("t2", bus="vcan8", last="STOPPED", desired="STOPPED")])
    kw = _plan(ecs=ecs)
    assert kw["cluster"] == "cms-staging-simulation"
    assert kw["taskDefinition"] == FAMILY_ARN
    assert kw["startedBy"] == "cms-meridian-ota-car"
    o = _overrides(kw)
    assert set(o) == {"cert-init", "ota-config", "meridian-tcu-agent", "vehicle-ecu"}
    assert _env(o["cert-init"]) == {"CERT_SECRET_ARN": SECRET, "EXPECTED_CERTIFICATE_ID": "c" * 64}
    agent = _env(o["meridian-tcu-agent"])
    # vcan9 held by a running task; vcan8's task stopped, so it is free and the highest.
    assert agent == {"VEHICLE_NAME": VIN, "ENDPOINT_URL": "abc-ats.iot.us-west-2.amazonaws.com",
                     "CAN_BUS0": "vcan8", "TZ": "Europe/Berlin"}
    assert "command" not in o["meridian-tcu-agent"] and "entryPoint" not in o["meridian-tcu-agent"]
    ota = json.loads(_env(o["ota-config"])["MERIDIAN_OTA_CONFIG_JSON"])
    assert ota == {"model": "MERIDIAN-AZIMUTH", "stateDir": "/var/lib/meridian/ota",
                   "s3HostAllowlistPattern":
                       f"cms-staging-ota-artifacts-{REGION}-{ACCOUNT}.s3.{REGION}.amazonaws.com",
                   "authorizationPublicKeySpkiDerBase64": base64.b64encode(AUTH_SPKI).decode()}
    ecu = o["vehicle-ecu"]
    assert _env(ecu) == {"CAN_BUS0": "vcan8"}
    cmd = ecu["command"]
    assert "--presence-local" in cmd and "--commands-mqtt" not in cmd
    assert cmd[cmd.index("--city-lat") + 1] == "37.7769" and cmd[cmd.index("--city-lng") + 1] == "-122.4174"
    assert json.loads(cmd[cmd.index("--vehicle-config") + 1]) == [
        {"vehicleId": VIN, "vin": VIN, "fuelType": "electric"}]
    assert ecs.writes == []


def test_no_key_material_or_release_key_in_the_task():
    text = json.dumps(_plan())
    assert "PRIVATE" not in text.upper().replace("PRIVATE_KEY_FILE", "")
    assert "BEGIN" not in text
    assert base64.b64encode(REL_SPKI).decode() not in text  # no install section


@pytest.mark.parametrize("tz, expected", [("Europe/Berlin", "Europe/Berlin"), ("Mars/Olympus", "UTC"),
                                          ("../../etc/passwd", "UTC"), (None, "UTC"), (7, "UTC")])
def test_time_zone(tz, expected):
    o = _overrides(_plan(vehicle=_vehicle(timeZone=tz)))
    assert _env(o["meridian-tcu-agent"])["TZ"] == expected


@pytest.mark.parametrize("vehicle, why", [
    (_vehicle(modelManifestName="CMS-FLEET-MODEL"), "not an OTA car"),
    (_vehicle(modelManifestName=None), "not an OTA car"),
    (_vehicle(modelManifestName="MERIDIAN-az"), "not an OTA car"),
    (_vehicle(vin=None), "no valid VIN"),
    (_vehicle(vin="MRDN000000734511"), "no valid VIN"),
    (_vehicle(lastLatitude=None), "lastLatitude"),
    (_vehicle(lastLongitude="200"), "lastLatitude"),
    (_vehicle(lastLatitude="NaN"), "lastLatitude"),
])
def test_refuses_vehicle_rows(vehicle, why):
    ecs = Ecs()
    with pytest.raises(m.Refused, match=why):
        _plan(vehicle=vehicle, ecs=ecs)
    assert ecs.writes == []


def test_refuses_a_missing_row():
    with pytest.raises(m.Refused, match="no vehicle row"):
        m.plan_start(ddb=Ddb({}, {}), iot=Iot(), ecs=Ecs(), cloudformation=Cfn(), kms=Kms(),
                     stage=STAGE, region=REGION, account=ACCOUNT, vehicle_id=VIN)


@pytest.mark.parametrize("thing_type", ["MERIDIAN-MISTRAL", "tcu", None])
def test_refuses_a_thing_not_enrolled_for_its_model(thing_type):
    with pytest.raises(m.Refused, match="not OTA-enrolled"):
        _plan(iot=Iot(thing_type))


@pytest.mark.parametrize("cert", [_cert(certSecretArn=None), _cert(certSecretCertificateId="d" * 64), {},
                                  _cert(certificateId=None, certSecretCertificateId=None),
                                  _cert(certificateId="", certSecretCertificateId="")])
def test_refuses_a_certificate_out_of_sync(cert):
    with pytest.raises(m.Refused, match="certificate"):
        _plan(cert=cert)


@pytest.mark.parametrize("task", [_task("t", vin=VIN), _task("t", vin=VIN, family="meridian-tcu-agent"),
                                  _task("t", vin=VIN, last="PENDING")])
def test_refuses_when_the_vin_already_runs(task):
    ecs = Ecs(tasks=[task])
    with pytest.raises(m.Refused, match="already has a task"):
        _plan(ecs=ecs)
    assert ecs.writes == []


def test_a_stopping_task_for_the_vin_does_not_block():
    kw = _plan(ecs=Ecs(tasks=[_task("t", vin=VIN, desired="STOPPED", last="RUNNING", bus="vcan9")]))
    assert _env(_overrides(kw)["meridian-tcu-agent"])["CAN_BUS0"] == "vcan8"  # its bus is still held


def test_refuses_when_every_bus_is_held():
    ecs = Ecs(tasks=[_task(f"t{i}", bus=f"vcan{i}") for i in range(10)])
    with pytest.raises(m.Refused, match="CAN buses are in use"):
        _plan(ecs=ecs)


@pytest.mark.parametrize("ecs", [Ecs(containers=("fwe-agent", "cert-init", "vehicle-ecu")),
                                 Ecs(providers=()), Ecs(providers=("a", "b"))])
def test_refuses_an_unexpected_family_or_cluster(ecs):
    with pytest.raises(m.Refused):
        _plan(ecs=ecs)


def test_stop_lists_only_this_family_for_the_vin():
    ecs = Ecs(tasks=[_task("a", vin=VIN, family="meridian-tcu-agent"), _task("b", vin=VIN, family="fwe-agent"),
                     _task("c", family="meridian-tcu-agent")])
    assert m.plan_stop(ecs=ecs, stage=STAGE, vin=VIN) == ["a"]


class Session:
    def __init__(self, ecs, account=ACCOUNT):
        self.ecs, self.account = ecs, account

    def client(self, name):
        return {"sts": type("S", (), {"get_caller_identity": lambda _s: {"Account": self.account}})(),
                "ecs": self.ecs, "iot": Iot(), "cloudformation": Cfn(), "kms": Kms()}[name]

    def resource(self, name):
        assert name == "dynamodb"
        return Ddb({VIN: _vehicle()}, {VIN: _cert()})


def test_main_dry_run_writes_nothing(capsys):
    ecs = Ecs()
    assert m.main(["start", "--vehicle-id", VIN], session=Session(ecs)) == 0
    assert ecs.writes == []
    assert '"apply": false' in capsys.readouterr().out


def test_main_apply_needs_the_callers_account():
    ecs = Ecs()
    assert m.main(["start", "--vehicle-id", VIN, "--apply"], session=Session(ecs)) == 2
    assert m.main(["start", "--vehicle-id", VIN, "--apply", "--account-id", OTHER_ACCOUNT],
                  session=Session(ecs)) == 2
    assert ecs.writes == []
    assert m.main(["start", "--vehicle-id", VIN, "--apply", "--account-id", ACCOUNT], session=Session(ecs)) == 0
    assert [w[0] for w in ecs.writes] == ["run_task"]


def test_main_refusal_is_exit_1_with_no_write():
    ecs = Ecs(tasks=[_task("t", vin=VIN)])
    assert m.main(["start", "--vehicle-id", VIN, "--apply", "--account-id", ACCOUNT], session=Session(ecs)) == 1
    assert ecs.writes == []


def test_main_stop_apply():
    ecs = Ecs(tasks=[_task("a", vin=VIN, family="meridian-tcu-agent")])
    assert m.main(["stop", "--vehicle-id", VIN, "--apply", "--account-id", ACCOUNT], session=Session(ecs)) == 0
    assert ecs.writes == [("stop_task", {"cluster": "cms-staging-simulation", "task": "a",
                                         "reason": f"meridian_ota_car stop {VIN}"})]


# ── names agree with the stack and the simulation API ────────────────────────

_REPO = _SCRIPTS.parents[1]


def test_names_match_the_stack():
    text = (_REPO / "deployment/stacks/simulation_stack.py").read_text()
    assert 'MERIDIAN_AGENT_CONTAINER = "meridian-tcu-agent"' in text
    assert 'family=f"{prefix}-meridian-tcu-agent"' in text
    for name in ('"cert-init"', '"ota-config"', '"vehicle-ecu"'):
        assert f"meridian_task_def.add_container({name}" in text
    ota = (_REPO / "deployment/stacks/ota_stack.py").read_text()
    assert 'return f"cms-{stage}-ota-artifacts-{region}-{account}"' in ota


def test_bus_constants_match_the_simulation_api():
    text = (_REPO / "services/simulation/lambda/simulation_lambda.py").read_text()
    assert re.search(rf"^FWE_CAN_BUS_COUNT = {m.CAN_BUS_COUNT}$", text, re.M)
    assert "_BUS_FREE_STATUSES = " + repr(m.BUS_FREE_STATUSES).replace("'", '"') in text


def test_reads_every_page():
    """The VIN's task and the held buses sit on the last page (pages of 2)."""
    tasks = [_task(f"t{i}", bus=f"vcan{9 - i}") for i in range(5)]
    with pytest.raises(m.Refused, match="already has a task"):
        _plan(ecs=Ecs(tasks=tasks + [_task("last", vin=VIN, bus="vcan0")]))
    kw = _plan(ecs=Ecs(tasks=tasks))  # vcan9..vcan5 held across three pages
    assert _env(_overrides(kw)["meridian-tcu-agent"])["CAN_BUS0"] == "vcan4"
