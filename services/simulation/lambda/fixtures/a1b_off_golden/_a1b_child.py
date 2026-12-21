#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Child runner for record_start_goldens.py.  Run by the recorder in a fresh subprocess.
# Reads JSON from stdin; writes {"calls": [...], "status": N} to stdout.
import sys
import os
import json
from decimal import Decimal

data = json.loads(sys.stdin.read())
tree = data["tree"]
case = data["case"]
cfg = data["case_config"]
settings_item = data.get("settings_item")
settings_error = data.get("settings_error", False)
settings_env = data.get("settings_env", False)

# sys.path: tree's lambda dir and connector root first
_lambda_dir = os.path.join(tree, "services", "simulation", "lambda")
_conn_dir = os.path.join(tree, "services", "connectors", "oem1")
_sim_dir = os.path.join(tree, "services", "simulation")
_svc_dir = os.path.join(tree, "services")
for _d in (_lambda_dir, _conn_dir, _sim_dir, _svc_dir):
    if _d not in sys.path:
        sys.path.insert(0, _d)

# Environment
os.environ.update({
    "ECS_CLUSTER": "test-cluster",
    "WORKER_TASK_DEF": (
        "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-worker:1"
    ),
    "WORKER_SUBNETS": "subnet-aaa,subnet-bbb",
    "WORKER_SECURITY_GROUP": "sg-zzz",
    "SIMULATIONS_TABLE": "cms-test-simulations",
    "DEPLOYMENT_STAGE": "test",
    "AWS_REGION": "us-west-2",
    "AWS_DEFAULT_REGION": "us-west-2",
    "FWE_TASK_DEF": "cms-test-fwe-agent",
    "FWE_SIM_TASK_DEF": "cms-test-fwe-simulator",
    "AWS_ACCESS_KEY_ID": "test",
    "AWS_SECRET_ACCESS_KEY": "test",
    "AWS_SESSION_TOKEN": "test",
})
if settings_item is not None or settings_error or settings_env:
    os.environ["SIM_SETTINGS_TABLE"] = "cms-test-simulation-settings"
else:
    os.environ.pop("SIM_SETTINGS_TABLE", None)

# Determinism: fixed uuid4 sequence
import uuid as _uuid_mod
_uuid4_counter = [0]


def _det_uuid4():
    _uuid4_counter[0] += 1
    h = _uuid4_counter[0]
    return _uuid_mod.UUID(int=h + 0x00010203040506070809101112131415)


_uuid_mod.uuid4 = _det_uuid4

# Determinism: fixed clock, no real sleeps
import time as _time_mod
_FIXED_TS = 1704067200.0   # 2024-01-01T00:00:00Z
_time_mod.time = lambda: _FIXED_TS
_time_mod.sleep = lambda s: None

# Determinism: fixed datetime
import datetime as _dt_module

_FIXED_DT = _dt_module.datetime(2024, 1, 1, 0, 0, 0, tzinfo=_dt_module.timezone.utc)


class _PatchedDatetime(_dt_module.datetime):
    @classmethod
    def now(cls, tz=None):
        return _FIXED_DT


_dt_module.datetime = _PatchedDatetime

# Constants used in fakes
_VIN = "VINTEST0001"
_VID = "MRDN0000000000014"
_RUNNING_ARN = "arn:aws:ecs:us-west-2:111:task/cl/agent-running"
_NEW_AGENT = "arn:aws:ecs:us-west-2:111:task/cl/agent-aaa"
_SIM_TASK = "arn:aws:ecs:us-west-2:111:task/cl/sim-aab"
_CI_ARN = "arn:aws:ecs:us-west-2:111:container-instance/cl/ci-ccc"
_EC2_ID = "i-aabbccdd11223344"
_CERT_ROW = {
    "vehicleId": _VID,
    "vin": _VIN,
    "thingName": "cms-test-thing",
    "certificateId": "abc1234567890abcdef",
    "certificateArn": (
        "arn:aws:iot:us-west-2:111111111111:cert/abc1234567890abcdef"
    ),
    "certSecretArn": (
        "arn:aws:secretsmanager:us-west-2:111111111111:secret:"
        "cms/test/vehicle-cert/" + _VID + "-AbCdEf"
    ),
    "certSecretCertificateId": "abc1234567890abcdef",
}
_FLEET_ID = "demo-fleet-test"
_LOCATION = {"latitude": Decimal("45.49"), "longitude": Decimal("-122.66")}
_VEHICLE_ROW = {
    "vehicleId": _VID,
    "vin": _VIN,
    "fleetId": _FLEET_ID,
    "locationId": "loc-pdx-south",
    "fuelType": "electric",
    "totalTrips": 42,
}
_CAMPAIGN_ITEM = {
    "campaignId": "camp-test-01",
    "status": "RUNNING",
    "targetArn": "vehicle:" + _VIN,
    "signalsToCollect": [{"name": "Vehicle.CurrentLocation.Latitude"}],
}

running_agent = cfg.get("running_agent")

# Serialiser: deep-copy to JSON-safe types


def _ser(obj):
    if isinstance(obj, dict):
        return {k: _ser(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_ser(v) for v in obj]
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, bytes):
        return obj.hex()
    if isinstance(obj, (set, frozenset)):
        return sorted(str(x) for x in obj)
    return obj


# Recording list
calls = []


def _rec(service, resource, op, kwargs):
    entry = {
        "service": service,
        "resource": resource,
        "op": op,
        "kwargs": _ser(kwargs),
    }
    if resource and "simulation-settings" in resource:
        entry["settings"] = True
    calls.append(entry)


# ECS recording proxy
class _RecECS:
    def list_tasks(self, **kw):
        _rec("ecs", None, "list_tasks", kw)
        # _check_running_tasks: no desiredStatus, no family
        if not kw.get("desiredStatus") and not kw.get("family"):
            if running_agent:
                return {"taskArns": [running_agent]}
            return {"taskArns": []}
        # vcan_claims and presence-refusal checks
        return {"taskArns": []}

    def describe_tasks(self, **kw):
        _rec("ecs", None, "describe_tasks", kw)
        tasks_in = kw.get("tasks", [])
        result = []
        for arn in tasks_in:
            if arn == running_agent:
                result.append({
                    "taskArn": arn,
                    "taskDefinitionArn": (
                        "arn:aws:ecs:us-west-2:111:task-definition/"
                        "cms-test-fwe-agent:1"
                    ),
                    "lastStatus": "RUNNING",
                    "desiredStatus": "RUNNING",
                    "containerInstanceArn": _CI_ARN,
                    "overrides": {"containerOverrides": [
                        {
                            "name": "vehicle-ecu",
                            "environment": [
                                {"name": "VEHICLE_NAME", "value": _VIN},
                                {"name": "CAN_BUS0", "value": "vcan0"},
                            ],
                        },
                        {
                            "name": "fwe-agent",
                            "environment": [
                                {"name": "VEHICLE_NAME", "value": _VIN},
                                {"name": "CAN_BUS0", "value": "vcan0"},
                                {"name": "ENDPOINT_URL", "value": "test.iot.test"},
                            ],
                        },
                    ]},
                })
            elif arn == _NEW_AGENT:
                result.append({
                    "taskArn": arn,
                    "taskDefinitionArn": (
                        "arn:aws:ecs:us-west-2:111:task-definition/"
                        "cms-test-fwe-agent:1"
                    ),
                    "lastStatus": "RUNNING",
                    "desiredStatus": "RUNNING",
                    "containerInstanceArn": _CI_ARN,
                    "overrides": {"containerOverrides": [
                        {
                            "name": "fwe-agent",
                            "environment": [
                                {"name": "CAN_BUS0", "value": "vcan0"},
                            ],
                        },
                    ]},
                })
        return {"tasks": result, "failures": []}

    def describe_task_definition(self, **kw):
        # Spec 2026-12-10-one-cloud-connection-per-car (F4.1): launches read the revision
        # first. Not recorded (the goldens predate it); answers as the old revision, with
        # the ARN equal to the requested name so run_task's taskDefinition is unchanged.
        name = kw.get("taskDefinition")
        return {"taskDefinition": {"taskDefinitionArn": name, "containerDefinitions": [
            {"name": "fwe-agent", "environment": []}, {"name": "vehicle-ecu", "environment": []}]}}

    def run_task(self, **kw):
        _rec("ecs", None, "run_task", kw)
        td = kw.get("taskDefinition", "")
        if "fwe-simulator" in td:
            return {"tasks": [{"taskArn": _SIM_TASK}], "failures": []}
        return {"tasks": [{"taskArn": _NEW_AGENT}], "failures": []}

    def describe_container_instances(self, **kw):
        _rec("ecs", None, "describe_container_instances", kw)
        return {"containerInstances": [
            {
                "containerInstanceArn": _CI_ARN,
                "ec2InstanceId": _EC2_ID,
                "agentConnected": True,
            }
        ]}

    def list_container_instances(self, **kw):
        _rec("ecs", None, "list_container_instances", kw)
        return {"containerInstanceArns": [_CI_ARN]}

    def stop_task(self, **kw):
        _rec("ecs", None, "stop_task", kw)
        return {}


# IoT recording proxy
class _RecIoT:
    def describe_endpoint(self, **kw):
        _rec("iot", None, "describe_endpoint", kw)
        return {"endpointAddress": "test.iot.test"}


# DynamoDB recording proxy
class _RecTable:
    def __init__(self, name):
        self._name = name

    def _r(self, op, kw):
        _rec("dynamodb", self._name, op, kw)

    def get_item(self, **kw):
        self._r("get_item", kw)
        n = self._name
        if "simulation-settings" in n:
            if settings_error:
                import botocore.exceptions
                raise botocore.exceptions.ClientError(
                    {"Error": {
                        "Code": "InternalServerError",
                        "Message": "simulated error",
                    }},
                    "GetItem",
                )
            if settings_item is not None:
                return {"Item": settings_item}
            return {}
        if "vehicle-certificates" in n:
            return {"Item": _CERT_ROW}
        if "storage-fleet-locations" in n:
            return {"Item": _LOCATION}
        if "storage-vehicles" in n:
            vid = kw.get("Key", {}).get("vehicleId", _VID)
            row = dict(_VEHICLE_ROW, vehicleId=vid)
            if vid != _VID:
                row["vin"] = "VIN-" + vid
            return {"Item": row}
        return {}

    def put_item(self, **kw):
        self._r("put_item", kw)
        return {}

    def update_item(self, **kw):
        self._r("update_item", kw)
        return {}

    def query(self, **kw):
        self._r("query", kw)
        n = self._name
        if "campaigns" in n:
            return {"Items": [_CAMPAIGN_ITEM]}
        return {"Items": []}

    def scan(self, **kw):
        self._r("scan", kw)
        return {"Items": []}


class _RecDDB:
    def Table(self, name):
        return _RecTable(name)


# Import and patch simulation_lambda from the tree.
# Suppress Lambda's print() calls during import and execution:
# redirect stdout so only our final JSON line reaches the parent.
import io as _io
_real_stdout = sys.stdout
sys.stdout = _io.StringIO()

import simulation_lambda as sl  # noqa: E402

assert tree in sl.__file__, (
    "wrong tree: sl.__file__=%r not under %r" % (sl.__file__, tree)
)

sl.ecs = _RecECS()
sl.iot = _RecIoT()
sl.ddb = _RecDDB()
sl.SIM_TABLE = _RecTable("cms-test-simulations")
if hasattr(sl, "_RECENT_BUS_STARTS"):
    sl._RECENT_BUS_STARTS.clear()

# Run the case
config = cfg["config"]
live_tier_kw = cfg.get("live_tier")

if live_tier_kw is not None:
    resp = sl._start(config, live_tier=live_tier_kw)
else:
    resp = sl._start(config)

# Restore stdout so we can write JSON to the parent
sys.stdout = _real_stdout

status = resp.get("statusCode")
if status != 200:
    _real_stdout  # already restored
    sys.stderr.write(
        "WARNING: _start returned %d: %s\n" % (status, resp.get("body", ""))
    )

# Output


def _out_default(o):
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, bytes):
        return o.hex()
    if isinstance(o, (set, frozenset)):
        return sorted(str(x) for x in o)
    raise TypeError(type(o))


print(json.dumps({"calls": calls, "status": status}, default=_out_default))
