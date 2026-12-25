# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The Value of every platform contract key each core writer stack writes (spec 2026-12-17-platform-core-modules,
Design § 1; review p464 G3 A cycle 1, W4).

``test_platform_contract.py`` checks each key's name and SSM type. This file checks what each key carries: the same
expression as the stack's existing export where one exists, else a Ref or GetAtt of the named resource (checked by
resource type and a stable property such as ``TableName`` or ``GroupName``), else the contract value or
``writerDefault``. Every ``/platform/<stage>/`` parameter in a writer's template must have an expectation here.

Swap mutants (one per writer; each swaps two keys' Values in the writer's synthesized template, in process, and was
run red, 2026-12-22):
  ui                    auth/user-pool-id <-> auth/clients/fleet-console
  ui-analytics          analytics/workgroup <-> analytics/results-bucket
  storage               tables/vehicles <-> tables/commands
  data-processing       tables/vehicle-models <-> data-processing/api-url
  msk                   msk/vpc-id <-> msk/security-group-id
  telemetry-integration iot/vpc-destination-arn <-> msk/scram-bootstrap
  flink                 flink/jar-bucket <-> flink/role-arn
  lks                   tables/lks-vehicle-state <-> tables/state-templates
  iot, simulation, commands, fleetwise write one key each: mutant = a literal value -> red.
The builder's ui has no separate CS portal client, so ``cs-portal`` and ``fleet-console`` carry the same Ref and can't
catch a swap of each other; ``test_cs_portal_client_override.py`` and ``test_ui_stack_platform_keys.py`` cover that.

Run:
  cd deployment && .venv/bin/python -m pytest tests/test_platform_key_values.py -v
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent))

from platform_writers import build_all  # noqa: E402

STAGE = "test"
_ROOT = f"/platform/{STAGE}/"
_CONTRACT = json.loads((_HERE.parents[1] / "shared" / "contract" / "platform-contract.json").read_text())


# --- expectation kinds: each is fn(templates, writer) -> expected Value (or an AssertionError) ----------------------

def output(output_id: str):
    """The Value of the writer stack's own CloudFormation output ``output_id`` (its export, where it has one)."""
    def expect(templates, writer):
        outputs = templates[writer].get("Outputs", {})
        assert output_id in outputs, f"{writer} has no output {output_id}"
        return outputs[output_id]["Value"]
    expect.label = f"output {output_id}"
    return expect


def _resource(templates, writer, rtype, **props):
    matches = [lid for lid, r in templates[writer]["Resources"].items()
               if r.get("Type") == rtype and all(r.get("Properties", {}).get(k) == v for k, v in props.items())]
    assert len(matches) == 1, f"{writer}: expected one {rtype} with {props}, found {matches}"
    return matches[0]


def ref(rtype: str, **props):
    def expect(templates, writer):
        return {"Ref": _resource(templates, writer, rtype, **props)}
    expect.label = f"Ref {rtype} {props}"
    return expect


def getatt(rtype: str, attr: str, **props):
    def expect(templates, writer):
        return {"Fn::GetAtt": [_resource(templates, writer, rtype, **props), attr]}
    expect.label = f"GetAtt {rtype}.{attr} {props}"
    return expect


def literal(value):
    def expect(templates, writer):
        return value
    expect.label = f"literal {value!r}"
    return expect


def same_as(other_writer: str, key: str):
    """The value another writer writes for the same key (a mirror)."""
    def expect(templates, writer):
        return _key_values(templates[other_writer])[_ROOT + key]
    expect.label = f"{other_writer}'s {key}"
    return expect


def writer_default(key: str):
    (spec,) = [k for k in _CONTRACT["synthTimeCoreKeys"] if k["name"] == key]
    value = spec["writerDefault"]
    return literal(",".join(value) if isinstance(value, list) else value)


_TABLE = "AWS::DynamoDB::Table"
_GROUPS = sorted(k["name"] for k in _CONTRACT["keys"] if k["name"].startswith("groups/") and k.get("milestone") == "M1")

EXPECTED: dict[str, dict] = {
    "ui": {
        "auth/user-pool-id": output("UserPoolId"),
        "auth/user-pool-arn": output("UserPoolArnExport"),
        "auth/clients/fleet-console": output("UserPoolClientId"),
        "auth/clients/cs-portal": output("CsPortalClientId"),
        "ws/url": output("WebSocketEndpoint"),
        "auth/domain": literal("none"),  # the builder attaches no Hosted UI domain
        "contract-version": literal(_CONTRACT["contractVersion"]),
        "analytics/workgroup": same_as("ui-analytics", "analytics/workgroup"),
        "analytics/results-bucket": same_as("ui-analytics", "analytics/results-bucket"),
        **{g: ref("AWS::Cognito::UserPoolGroup", GroupName=g.split("/", 1)[1]) for g in _GROUPS},
    },
    "ui-analytics": {
        "analytics/workgroup": output("FleetIntelligenceWorkGroupName"),
        "analytics/results-bucket": output("FleetIntelligenceAthenaResultsBucket"),
    },
    "storage": {
        "tables/vehicles": output("VehiclesTableName"),
        "tables/commands": output("CommandsTableName"),
        "tables/telemetry": output("TelemetryTableName"),
        "tables/maintenance-alerts": output("MaintenanceEventsTableName"),
        "tables/charging-sessions": output("ChargingSessionsTableName"),
        "tables/fleets": output("FleetsTableName"),
        "tables/safety-events": output("SafetyEventsTableName"),
        "tables/critical-events": ref(_TABLE, TableName=f"cms-{STAGE}-critical-events"),
        "critical-events/table-name": literal(f"cms-{STAGE}-critical-events"),
        "critical-events/stream-arn": getatt(_TABLE, "StreamArn", TableName=f"cms-{STAGE}-critical-events"),
        "streams/vehicles": output("VehiclesTableStreamArn"),
        "streams/critical-events": getatt(_TABLE, "StreamArn", TableName=f"cms-{STAGE}-critical-events"),
        "vehicle-attributes/catalogue-version": literal(str(_CONTRACT["vehicleAttributes"]["catalogueVersion"])),
        "events/vehicle-attributes-changed": literal(json.dumps(
            _CONTRACT["vehicleAttributes"]["changeEvent"], separators=(",", ":"), sort_keys=True)),
    },
    "data-processing": {
        "data-processing/api-url": output("APIEndpoint"),
        "tables/vehicle-models": ref(_TABLE, TableName=f"cms-{STAGE}-model-manifest"),
        "signal-extension-branch": writer_default("signal-extension-branch"),
    },
    "iot": {
        "mqtt/topic-schemes": writer_default("mqtt/topic-schemes"),
    },
    "msk": {
        "msk/cluster-arn": output("MSKClusterArn"),
        "msk/vpc-id": output("MSKVpcId"),
        "msk/security-group-id": output("MSKSecurityGroupId"),
        "msk/subnet-ids": output("MSKPrivateSubnetIds"),
        "msk/iot-user-secret-arn": output("IoTUserSecretArn"),
    },
    "telemetry-integration": {
        "iot/vpc-destination-arn": output("VpcDestinationArn"),
        "msk/scram-bootstrap": output("BootstrapServersOutput"),
    },
    "flink": {
        "flink/jar-bucket": output("FlinkJarBucketOutput"),
        "flink/role-arn": output("FlinkRoleArn"),
    },
    "lks": {
        "tables/lks-vehicle-state": ref(_TABLE, TableName=f"cms-{STAGE}-lks-vehicle-state"),
        "tables/state-templates": ref(_TABLE, TableName=f"cms-{STAGE}-state-templates"),
    },
    "simulation": {
        "simulation/api-url": output("SimulationApiUrl"),
    },
    "commands": {
        "commands/api-url": output("CommandsApiUrl"),
    },
    "fleetwise": {
        "iot/ats-endpoint": output("IoTATSEndpoint"),
    },
}


def _key_values(template: dict) -> dict:
    """``{parameter name: Value}`` for every ``/platform/<stage>/`` SSM parameter in a template."""
    out = {}
    for r in template.get("Resources", {}).values():
        if r.get("Type") == "AWS::SSM::Parameter":
            name = r["Properties"].get("Name")
            if isinstance(name, str) and name.startswith(_ROOT):
                assert name not in out, f"two parameters named {name}"
                out[name] = r["Properties"]["Value"]
    return out


@pytest.fixture(scope="module")
def templates() -> dict:
    return build_all(STAGE)


def test_every_writer_has_expectations(templates):
    assert set(templates) == set(EXPECTED)


@pytest.mark.parametrize("writer", sorted(EXPECTED))
def test_writer_key_set_is_exactly_the_expected_keys(templates, writer):
    assert set(_key_values(templates[writer])) == {_ROOT + k for k in EXPECTED[writer]}


@pytest.mark.parametrize("writer,key", [(w, k) for w, keys in sorted(EXPECTED.items()) for k in sorted(keys)])
def test_key_value_is_its_source(templates, writer, key):
    expect = EXPECTED[writer][key]
    actual = _key_values(templates[writer])[_ROOT + key]
    assert actual == expect(templates, writer), f"{writer} {key}: {actual!r} is not {expect.label}"
