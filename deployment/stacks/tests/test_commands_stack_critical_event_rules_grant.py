"""Synth tests: the commands Lambda may GetItem the critical-event rule catalog, exactly.

Every geofence schema 2 POST/PUT reads `cms-<stage>-critical-event-rules` for each rule type
(`_fence_rule_bounds`, spec 2026-12-12-geofencing D3/D11). Without the grant each write gets
AccessDenied and returns 503 (review-g3-cms-python-cycle1 Critical). The grant is its own
statement: GetItem only, the exact base table ARN, no index ARN, no glob.

Mutations: remove the statement -> test_rules_table_has_getitem fails; change the resource to
'table/cms-<stage>-critical-event-rules*' or add '/index/*' -> test_rules_table_has_getitem and
test_no_glob_or_index_on_rules_table fail; drop the env var -> test_env_var_names_the_rules_table fails.

Run: cd deployment && .venv/bin/python -m pytest stacks/tests/test_commands_stack_critical_event_rules_grant.py -v
"""
from __future__ import annotations

import json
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
_RULES_TABLE = "cms-staging-critical-event-rules"
_RULES_ARN = "arn:aws:dynamodb:us-west-2:123456789012:table/cms-staging-critical-event-rules"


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


def _commands_api_fn(t: dict) -> dict:
    fn = [r for r in t["Resources"].values() if r["Type"] == "AWS::Lambda::Function"
          and "commands-api" in r["Properties"].get("FunctionName", "")]
    assert len(fn) == 1
    return fn[0]


def _commands_api_statements(t: dict) -> list[dict]:
    role_ref = _commands_api_fn(t)["Properties"]["Role"]["Fn::GetAtt"][0]
    out = []
    for res in t["Resources"].values():
        if res["Type"] != "AWS::IAM::Policy":
            continue
        roles = [r.get("Ref") for r in res["Properties"].get("Roles", [])]
        if role_ref in roles:
            out.extend(res["Properties"]["PolicyDocument"]["Statement"])
    assert out, "no policy attached to the commands-api role"
    return out


def test_rules_table_has_getitem(template: dict) -> None:
    stmts = [s for s in _commands_api_statements(template)
             if _RULES_ARN in _as_list(s["Resource"])]
    assert len(stmts) == 1, stmts
    assert _as_list(stmts[0]["Action"]) == ["dynamodb:GetItem"]
    assert _as_list(stmts[0]["Resource"]) == [_RULES_ARN]
    assert stmts[0].get("Effect", "Allow") == "Allow"


def test_no_glob_or_index_on_rules_table(template: dict) -> None:
    """Any commands-api resource naming the rules table is exactly the base table ARN."""
    for s in _commands_api_statements(template):
        for r in _as_list(s["Resource"]):
            text = json.dumps(r)
            if "critical-event-rules" in text:
                assert r == _RULES_ARN, s
            assert not (isinstance(r, str) and r.endswith("table/cms-staging-*")), s


def test_env_var_names_the_rules_table(template: dict) -> None:
    env = _commands_api_fn(template)["Properties"]["Environment"]["Variables"]
    assert env.get("CRITICAL_EVENT_RULES_TABLE") == _RULES_TABLE
