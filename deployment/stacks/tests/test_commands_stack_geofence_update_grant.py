"""Synth tests: the commands Lambda may UpdateItem the geofences table, and nothing else new.

DELETE /api/geofences/{id} soft-deletes with UpdateItem (SET active = false); without the grant
every delete returned 500 (issues/2026-09-26-commands-api-delete-geofence-missing-updateitem/).
The grant is its own statement on the geofences base table: UpdateItem on storage-commands,
signal-catalog, storage-vehicles or any index would widen the role.

Mutations (issue summary.md): remove the statement -> test_geofences_table_has_updateitem fails;
add 'dynamodb:UpdateItem' to the shared PutItem/GetItem/Query/Scan statement ->
test_updateitem_is_only_on_the_geofences_table fails; add the '/index/*' ARN or a
'table/{prefix}-*' glob to the new statement -> test_geofences_table_has_updateitem fails.

Run: cd deployment && .venv/bin/python -m pytest stacks/tests/test_commands_stack_geofence_update_grant.py -v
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
_GEOFENCES_ARN = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-storage-geofences"


@pytest.fixture(scope="module")
def template() -> dict:
    try:
        from aws_cdk import App, Environment
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")
    from stacks.commands_stack import CommandsStack  # an import error here must fail, not skip
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("DEPLOYMENT_STAGE", _STAGE)
        app = App()
        CommandsStack(app, f"cms-{_STAGE}-commands", env=Environment(account=_ACCOUNT, region=_REGION))
        raw = app.synth().get_stack_by_name(f"cms-{_STAGE}-commands").template
    return json.loads(json.dumps(raw))


def _as_list(v) -> list:
    return v if isinstance(v, list) else [v]


def _commands_api_statements(t: dict) -> list[dict]:
    """Statements on policies attached to the commands-api Lambda's role."""
    fn = [r for r in t["Resources"].values() if r["Type"] == "AWS::Lambda::Function"
          and "commands-api" in r["Properties"].get("FunctionName", "")]
    assert len(fn) == 1
    role_ref = fn[0]["Properties"]["Role"]["Fn::GetAtt"][0]
    out = []
    for res in t["Resources"].values():
        if res["Type"] != "AWS::IAM::Policy":
            continue
        roles = [r.get("Ref") for r in res["Properties"].get("Roles", [])]
        if role_ref in roles:
            out.extend(res["Properties"]["PolicyDocument"]["Statement"])
    assert out, "no policy attached to the commands-api role"
    return out


def test_geofences_table_has_updateitem(template: dict) -> None:
    stmts = [s for s in _commands_api_statements(template)
             if "dynamodb:UpdateItem" in _as_list(s["Action"])
             and _GEOFENCES_ARN in _as_list(s["Resource"])]
    assert len(stmts) == 1, stmts
    assert _as_list(stmts[0]["Action"]) == ["dynamodb:UpdateItem"]
    assert _as_list(stmts[0]["Resource"]) == [_GEOFENCES_ARN]
    assert stmts[0].get("Effect", "Allow") == "Allow"


def test_updateitem_is_only_on_the_geofences_table(template: dict) -> None:
    """Every commands-api UpdateItem resource that names a storage-geofences / storage-commands /
    signal-catalog / storage-vehicles table is exactly the geofences base table."""
    watched = ("storage-geofences", "storage-commands", "signal-catalog", "storage-vehicles")
    for s in _commands_api_statements(template):
        if "dynamodb:UpdateItem" not in _as_list(s["Action"]):
            continue
        for r in _as_list(s["Resource"]):
            text = json.dumps(r)
            if any(w in text for w in watched):
                assert r == _GEOFENCES_ARN, s
