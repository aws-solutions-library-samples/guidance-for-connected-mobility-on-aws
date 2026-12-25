#!/usr/bin/env python3
"""Pin the IoT lifecycle processor's vehicles-table grants (spec D7, task T3.3).

Spec: ``.kiro/specs/2026-12-10-one-cloud-connection-per-car/spec.md`` § D7 "Grants":
``dynamodb:Query`` on ``table/<vehicles>/index/vin-index`` only, and
``dynamodb:UpdateItem`` on the vehicles table scoped by ``dynamodb:Attributes`` to
``vehicleId`` plus the five connection attributes, ``ReturnValues`` ``NONE``.

Pinned by set equality over every statement on the processor's role, so a widened
resource (``table/*``), a dropped condition or an extra action fails.

The synth runs in a child interpreter started in ``deployment/`` (CWD-relative asset
path), as the other ``test_iot_*`` tests do.
"""
from __future__ import annotations

import fnmatch
import json
import subprocess
import sys
from pathlib import Path

import pytest

_DEPLOYMENT = Path(__file__).resolve().parents[2]

pytest.importorskip("aws_cdk", reason="needs a CDK-enabled interpreter (use .venv/bin/python3)")

_STACK_ID = "cms-test-iot"
_VEHICLES = "arn:aws:dynamodb:${AWS::Region}:${AWS::AccountId}:table/cms-test-storage-vehicles"
_SYNTH = (
    "import json, sys\n"
    "from aws_cdk import App, assertions\n"
    "from stacks.iot_stack import IoTStack\n"
    f"stack = IoTStack(App(), {_STACK_ID!r})\n"
    "json.dump(assertions.Template.from_stack(stack).to_json(), sys.stdout)\n"
)


@pytest.fixture(scope="module")
def template() -> dict:
    proc = subprocess.run([sys.executable, "-c", _SYNTH], cwd=_DEPLOYMENT,
                          capture_output=True, text=True, timeout=600)
    assert proc.returncode == 0, f"IoT stack synth failed:\n{proc.stderr[-2000:]}"
    return json.loads(proc.stdout[proc.stdout.index("{"):])


def _resolve(val):
    """Render CloudFormation intrinsics as strings (Join / Ref / GetAtt)."""
    if isinstance(val, str):
        return val
    if isinstance(val, dict):
        if "Fn::Join" in val:
            sep, parts = val["Fn::Join"]
            return sep.join(_resolve(p) for p in parts)
        if "Ref" in val:
            return "${" + val["Ref"] + "}"
        if "Fn::GetAtt" in val:
            return "${GetAtt:" + ".".join(val["Fn::GetAtt"]) + "}"
    return json.dumps(val, sort_keys=True)


def _as_list(v):
    return v if isinstance(v, list) else [v]


def _processor_role_id(template) -> str:
    for res in template["Resources"].values():
        if res["Type"] != "AWS::Lambda::Function":
            continue
        props = res["Properties"]
        if props.get("Handler") == "lambda_function.lambda_handler":
            return props["Role"]["Fn::GetAtt"][0]
    raise AssertionError("IoT lifecycle processor not found in the template")


def _processor_statements(template):
    role = _processor_role_id(template)
    out = []
    for res in template["Resources"].values():
        if res["Type"] != "AWS::IAM::Policy":
            continue
        if {"Ref": role} not in res["Properties"].get("Roles", []):
            continue
        out.extend(res["Properties"]["PolicyDocument"]["Statement"])
    return out


def _vehicles_statements(template):
    """Every statement on the processor role naming the vehicles table, normalised."""
    result = set()
    for st in _processor_statements(template):
        resources = tuple(sorted(_resolve(r) for r in _as_list(st["Resource"])))
        # IAM-style wildcard match (security/review cycle 1, Suggestion 1): a statement on
        # `table/cms-test-*`, `table/*`, `*` or `...:*` covers the vehicles table too.
        if not any(
            "storage-vehicles" in r
            or fnmatch.fnmatchcase(_VEHICLES, r)
            or fnmatch.fnmatchcase(f"{_VEHICLES}/index/vin-index", r)
            for r in resources
        ):
            continue
        result.add((
            st["Effect"],
            tuple(sorted(_as_list(st["Action"]))),
            resources,
            json.dumps(st.get("Condition"), sort_keys=True),
        ))
    return result


_ATTRS = sorted([
    "vehicleId",
    "connectionStatus",
    "lastSeenAt",
    "connectionSource",
    "lifecycleEventMs",
    "lifecycleSessionId",
])


def test_processor_env_names_the_vehicles_table(template):
    role = _processor_role_id(template)
    envs = [
        r["Properties"]["Environment"]["Variables"]
        for r in template["Resources"].values()
        if r["Type"] == "AWS::Lambda::Function" and r["Properties"]["Role"]["Fn::GetAtt"][0] == role
    ]
    assert [e.get("VEHICLES_TABLE") for e in envs] == ["cms-test-storage-vehicles"]


def test_vehicles_grants_are_exactly_query_on_vin_index_and_scoped_update(template):
    stmts = _vehicles_statements(template)
    normalised = set()  # attribute list order as synthesised does not matter
    for effect, actions, resources, cond in stmts:
        c = json.loads(cond)
        if c and "ForAllValues:StringEquals" in c:
            attrs = c["ForAllValues:StringEquals"].get("dynamodb:Attributes")
            c["ForAllValues:StringEquals"]["dynamodb:Attributes"] = sorted(_as_list(attrs))
        normalised.add((effect, actions, resources, json.dumps(c, sort_keys=True)))

    assert normalised == {
        ("Allow", ("dynamodb:Query",), (f"{_VEHICLES}/index/vin-index",), "null"),
        (
            "Allow",
            ("dynamodb:UpdateItem",),
            (_VEHICLES,),
            json.dumps({
                "ForAllValues:StringEquals": {"dynamodb:Attributes": _ATTRS},
                "StringEquals": {"dynamodb:ReturnValues": "NONE"},
            }, sort_keys=True),
        ),
    }


def test_no_processor_statement_grants_dynamodb_on_a_wildcard_table(template):
    wide = {
        (tuple(_as_list(st["Action"])), _resolve(r))
        for st in _processor_statements(template)
        for r in _as_list(st["Resource"])
        if any(str(a).startswith("dynamodb:") or a == "*" for a in _as_list(st["Action"]))
        and (_resolve(r) == "*" or "table/*" in _resolve(r) or "storage-*" in _resolve(r))
    }
    assert wide == set()
