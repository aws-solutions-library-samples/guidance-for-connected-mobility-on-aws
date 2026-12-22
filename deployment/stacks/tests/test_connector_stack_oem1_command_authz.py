"""Synth test: the OEM1 command Lambda carries what its fleet check needs
(issues/2026-12-15-remote-command-authz-gaps/ gap 1).

The handler resolves VIN -> vehicleId on storage-vehicles' vin-index and vehicleId -> fleet on
fleet-enrollment's vehicleId-index, and fails closed on any read error. Without the Query grant or
the table env vars every fleet-operator call would be refused (fail closed, but broken), so pin
both. The grant must be exactly Query on those two index ARNs: no table-wide or wildcard resource.

The route exists only when CMS_USER_POOL_ID is set, so the fixture sets a synthetic pool id.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
for _dir in (str(_HERE.parent.parent), str(_HERE.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"   # synthetic placeholder
_REGION = "us-west-2"
_EXPECTED_RESOURCES = {
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-storage-vehicles/index/vin-index",
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-storage-fleet-enrollment/index/vehicleId-index",
}


@pytest.fixture(scope="module")
def template() -> dict:
    try:
        from aws_cdk import App, Environment
        from stacks.connector_stack import ConnectorStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")
    saved = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "CONNECTOR_NAME", "CONNECTOR_TYPE", "CMS_USER_POOL_ID")}
    os.environ.update({
        "DEPLOYMENT_STAGE": _STAGE,
        "CONNECTOR_NAME": "oem1",
        "CONNECTOR_TYPE": "grpc_streaming",
        "CMS_USER_POOL_ID": f"{_REGION}_TESTPOOL1",
    })
    try:
        app = App()
        ConnectorStack(app, "ConnectorStack", env=Environment(account=_ACCOUNT, region=_REGION))
        raw = app.synth().get_stack_by_name("ConnectorStack").template
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return json.loads(json.dumps(raw))


def _resolve(value):
    """Fn::Join of plain strings / AWS pseudo refs -> a string with placeholders filled."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and "Fn::Join" in value:
        sep, parts = value["Fn::Join"]
        return sep.join(_resolve(p) for p in parts)
    if isinstance(value, dict) and "Ref" in value:
        return {"AWS::Region": _REGION, "AWS::AccountId": _ACCOUNT, "AWS::Partition": "aws"}.get(value["Ref"], f"<{value['Ref']}>")
    return json.dumps(value)


def _command_fn(t):
    fns = [r for r in t["Resources"].values()
           if r["Type"] == "AWS::Lambda::Function"
           and r["Properties"].get("FunctionName") == f"cms-{_STAGE}-oem1-admin-command"]
    assert len(fns) == 1, "OEM1 command Lambda not synthesised"
    return fns[0]


def _command_role_logical_id(t):
    role = _command_fn(t)["Properties"]["Role"]
    return role["Fn::GetAtt"][0]


def _role_statements(t, role_id):
    out = []
    for r in t["Resources"].values():
        if r["Type"] != "AWS::IAM::Policy":
            continue
        if {"Ref": role_id} not in r["Properties"].get("Roles", []):
            continue
        out.extend(r["Properties"]["PolicyDocument"]["Statement"])
    return out


def test_command_fn_env_names_both_tables(template):
    env = _command_fn(template)["Properties"]["Environment"]["Variables"]
    assert env["VEHICLES_TABLE_NAME"] == f"cms-{_STAGE}-storage-vehicles"
    assert env["FLEET_ENROLLMENT_TABLE_NAME"] == f"cms-{_STAGE}-storage-fleet-enrollment"


def test_command_role_dynamodb_is_query_on_the_two_indexes_only(template):
    stmts = _role_statements(template, _command_role_logical_id(template))
    ddb = []
    for s in stmts:
        actions = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
        if any(a.startswith("dynamodb:") for a in actions):
            resources = s["Resource"] if isinstance(s["Resource"], list) else [s["Resource"]]
            ddb.append((set(actions), {_resolve(r) for r in resources}))
    assert ddb, "no DynamoDB grant: every fleet-operator call would fail closed"
    actions = set().union(*(a for a, _ in ddb))
    resources = set().union(*(r for _, r in ddb))
    assert actions == {"dynamodb:Query"}, actions
    assert resources == _EXPECTED_RESOURCES, resources
