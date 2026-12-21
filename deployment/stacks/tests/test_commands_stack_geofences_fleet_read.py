"""Synth tests for GET /api/geofences?fleetId= (spec 2026-12-12-geofencing T1.3).

The commands Lambda reads a fleet's enrolled cars (Query on the fleet-enrollment base table) and
checks an admin-named fleet exists (GetItem on fleets). Both grants are read-only and on the exact
table ARN; a write action or an index wildcard on either would widen the role.

Mutations (mutation-record-g1.md): add 'dynamodb:PutItem' to either statement, or change a
resource to '.../fleet-enrollment*' -> the matching test fails.

Run: cd deployment && .venv/bin/python -m pytest stacks/tests/test_commands_stack_geofences_fleet_read.py -v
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
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_ENROLL_ARN = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-storage-fleet-enrollment"
_FLEETS_ARN = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-storage-fleets"


@pytest.fixture(scope="module")
def template() -> dict:
    try:
        from aws_cdk import App, Environment
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")
    from stacks.commands_stack import CommandsStack  # an import error here must fail, not skip
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App()
    CommandsStack(app, f"cms-{_STAGE}-commands", env=Environment(account=_ACCOUNT, region=_REGION))
    raw = app.synth().get_stack_by_name(f"cms-{_STAGE}-commands").template
    return json.loads(json.dumps(raw))


def _statements(t: dict) -> list[dict]:
    out = []
    for res in t["Resources"].values():
        if res["Type"] == "AWS::IAM::Policy":
            out.extend(res["Properties"]["PolicyDocument"]["Statement"])
    return out


def _as_list(v) -> list:
    return v if isinstance(v, list) else [v]


def _naming(t: dict, arn: str) -> list[dict]:
    return [s for s in _statements(t) if arn in _as_list(s.get("Resource", []))]


def test_fleet_enrollment_base_table_grant_is_query_only(template: dict) -> None:
    stmts = _naming(template, _ENROLL_ARN)
    assert len(stmts) == 1, stmts
    assert _as_list(stmts[0]["Action"]) == ["dynamodb:Query"]
    assert _as_list(stmts[0]["Resource"]) == [_ENROLL_ARN]


def test_fleets_table_grant_is_getitem_only(template: dict) -> None:
    stmts = _naming(template, _FLEETS_ARN)
    assert len(stmts) == 1, stmts
    assert _as_list(stmts[0]["Action"]) == ["dynamodb:GetItem"]
    assert _as_list(stmts[0]["Resource"]) == [_FLEETS_ARN]


def test_no_statement_names_fleet_tables_with_a_wildcard(template: dict) -> None:
    for s in _statements(template):
        for r in _as_list(s.get("Resource", [])):
            text = json.dumps(r)
            if "storage-fleet" in text:
                assert "*" not in text, s


def test_commands_lambda_env_names_the_fleets_table(template: dict) -> None:
    fns = [r for r in template["Resources"].values() if r["Type"] == "AWS::Lambda::Function"
           and "commands-api" in r["Properties"].get("FunctionName", "")]
    assert len(fns) == 1
    assert fns[0]["Properties"]["Environment"]["Variables"]["FLEETS_TABLE_NAME"] == f"cms-{_STAGE}-storage-fleets"


def test_get_method_on_geofences_collection_is_cognito_authorized(template: dict) -> None:
    res = template["Resources"]
    gf_ids = [k for k, v in res.items() if v["Type"] == "AWS::ApiGateway::Resource"
              and v["Properties"].get("PathPart") == "geofences"]
    assert len(gf_ids) == 1
    methods = [v["Properties"] for v in res.values() if v["Type"] == "AWS::ApiGateway::Method"
               and v["Properties"].get("ResourceId") == {"Ref": gf_ids[0]}]
    by_verb = {m["HttpMethod"]: m for m in methods}
    assert set(by_verb) >= {"GET", "POST"}
    assert by_verb["GET"]["AuthorizationType"] == "COGNITO_USER_POOLS"
