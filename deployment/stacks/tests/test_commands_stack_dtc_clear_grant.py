"""The command response handler may Query the dtc-history table and its GSI, nothing wider.

issues/2026-10-05-remote-clear-misses-legacy-active-rows: the remote clear now reads the
vehicle's partition (the table) filtered on `code`, so the handler needs Query on the table
as well as on `active-code-index` (the write path's dedup lookup). Pinned exactly: the
table, that one index, no `index/*`, no other table; and the response handler is the role
that holds it.

Run with:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_commands_stack_dtc_clear_grant.py -v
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
_ACCOUNT = "123456789012"  # AWS documentation placeholder
_REGION = "us-west-2"
_TABLE = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-storage-dtc-history"


@pytest.fixture(scope="module")
def template() -> dict:
    from aws_cdk import App, Environment
    from stacks.commands_stack import CommandsStack
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App()
    CommandsStack(app, f"cms-{_STAGE}-commands", env=Environment(account=_ACCOUNT, region=_REGION))
    return json.loads(json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-commands").template))


def _resolve(node):
    if isinstance(node, str):
        return node
    if isinstance(node, dict) and "Fn::Join" in node:
        sep, parts = node["Fn::Join"]
        return sep.join(_resolve(p) for p in parts)
    if node == {"Ref": "AWS::Partition"}:
        return "aws"
    return json.dumps(node)


def _as_list(x):
    return x if isinstance(x, list) else [x]


def _handler_role(t):
    fns = [r for r in t["Resources"].values() if r["Type"] == "AWS::Lambda::Function"
           and r["Properties"].get("Handler") == "command_response_handler.handler"]
    assert len(fns) == 1
    return fns[0]["Properties"]["Role"]["Fn::GetAtt"][0]


def _statements(t, role_id):
    out = []
    for r in t["Resources"].values():
        if r["Type"] == "AWS::IAM::Policy" and {"Ref": role_id} in r["Properties"].get("Roles", []):
            out += r["Properties"]["PolicyDocument"]["Statement"]
    return out


def test_response_handler_queries_exactly_the_table_and_its_active_code_index(template):
    stmts = _statements(template, _handler_role(template))
    query = set()
    for s in stmts:
        if "dynamodb:Query" in _as_list(s["Action"]):
            assert s["Effect"] == "Allow" and "Condition" not in s
            query |= {_resolve(r) for r in _as_list(s["Resource"])}
    dtc = {r for r in query if "storage-dtc-history" in r}
    assert dtc == {_TABLE, f"{_TABLE}/index/active-code-index"}, sorted(dtc)


def test_no_dynamodb_grant_on_a_dtc_history_wildcard(template):
    for s in _statements(template, _handler_role(template)):
        for r in (_resolve(x) for x in _as_list(s["Resource"])):
            if "storage-dtc-history" in r:
                assert "*" not in r, (s, r)
