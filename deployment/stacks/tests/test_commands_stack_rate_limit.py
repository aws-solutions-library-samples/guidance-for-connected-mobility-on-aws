"""Synth tests for the CommandRateLimit table and its Lambda IAM grant.

Verifies:
  - table name is cms-{stage}-command-rate-limit
  - partition key is 'pk' (string / HASH)
  - TTL attribute is 'expiresAt'
  - commands Lambda env COMMAND_RATE_LIMIT_TABLE names the table
  - the IAM statement that names the table grants EXACTLY ['dynamodb:UpdateItem']
    on EXACTLY the table ARN (no index, no wildcard)

Run:
  cd deployment
  .venv/bin/python -m pytest stacks/tests/test_commands_stack_rate_limit.py -v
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
_TABLE_NAME = f"cms-{_STAGE}-command-rate-limit"
_TABLE_ARN = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_TABLE_NAME}"


@pytest.fixture(scope="module")
def template() -> dict:
    try:
        from aws_cdk import App, Environment
        from stacks.commands_stack import CommandsStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App()
    CommandsStack(app, f"cms-{_STAGE}-commands",
                  env=Environment(account=_ACCOUNT, region=_REGION))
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


def _commands_api_env(t: dict) -> dict:
    fns = [r for r in t["Resources"].values()
           if r["Type"] == "AWS::Lambda::Function"
           and "commands-api" in r["Properties"].get("FunctionName", "")]
    assert len(fns) == 1, "expected exactly one commands-api Lambda"
    return fns[0]["Properties"]["Environment"]["Variables"]


def _all_ddb_tables(t: dict) -> list[dict]:
    return [r for r in t["Resources"].values()
            if r["Type"] == "AWS::DynamoDB::Table"]


def _rate_limit_table(t: dict) -> dict:
    tables = [r for r in _all_ddb_tables(t)
              if r["Properties"].get("TableName") == _TABLE_NAME]
    assert len(tables) == 1, \
        f"expected exactly one table named {_TABLE_NAME}, got {tables}"
    return tables[0]


# ── Table tests ───────────────────────────────────────────────────────────────

def test_rate_limit_table_exists(template: dict) -> None:
    _rate_limit_table(template)  # raises if not found


def test_rate_limit_table_pk_is_pk_string(template: dict) -> None:
    tbl = _rate_limit_table(template)
    props = tbl["Properties"]
    keys = props["KeySchema"]
    assert len(keys) == 1, "table should have only a hash key"
    assert keys[0]["AttributeName"] == "pk"
    assert keys[0]["KeyType"] == "HASH"
    attr_defs = {a["AttributeName"]: a["AttributeType"]
                 for a in props["AttributeDefinitions"]}
    assert attr_defs.get("pk") == "S", "pk must be a String attribute"


def test_rate_limit_table_ttl_attribute(template: dict) -> None:
    tbl = _rate_limit_table(template)
    spec = tbl["Properties"].get("TimeToLiveSpecification", {})
    assert spec.get("AttributeName") == "expiresAt", \
        f"TTL attribute should be 'expiresAt', got {spec}"
    assert spec.get("Enabled") is True


def test_rate_limit_table_removal_policy_destroy(template: dict) -> None:
    """Counters are ephemeral; the table must be DESTROY so stacks tear down cleanly."""
    tbl = _rate_limit_table(template)
    policy = tbl.get("DeletionPolicy")
    update_policy = tbl.get("UpdateReplacePolicy")
    assert policy == "Delete", f"DeletionPolicy should be Delete (DESTROY), got {policy}"
    assert update_policy == "Delete", \
        f"UpdateReplacePolicy should be Delete (DESTROY), got {update_policy}"


# ── Env var tests ─────────────────────────────────────────────────────────────

def test_commands_lambda_env_names_the_rate_limit_table(template: dict) -> None:
    env = _commands_api_env(template)
    assert env.get("COMMAND_RATE_LIMIT_TABLE") == _TABLE_NAME, \
        f"COMMAND_RATE_LIMIT_TABLE should be {_TABLE_NAME!r}, got {env.get('COMMAND_RATE_LIMIT_TABLE')!r}"


# ── IAM tests ─────────────────────────────────────────────────────────────────

def test_rate_limit_table_grant_is_exactly_updateitem_on_table_arn(template: dict) -> None:
    """The IAM statement for the rate-limit table must be EXACTLY UpdateItem on
    the literal table ARN — nothing more, nothing less.

    Mutation-tested: MA (grant also names storage-vehicles) must FAIL here because
    the Resource list would not equal [_TABLE_ARN].
    """
    matching = [s for s in _statements(template)
                if s.get("Sid") == "CommandRateLimitUpdateItem"]

    assert len(matching) == 1, \
        f"expected exactly one IAM statement with Sid=CommandRateLimitUpdateItem, got: {matching}"
    stmt = matching[0]
    assert stmt["Effect"] == "Allow"
    actions = _as_list(stmt["Action"])
    assert actions == ["dynamodb:UpdateItem"], \
        f"rate-limit table grant must be exactly ['dynamodb:UpdateItem'], got {actions}"
    # Resource must be EXACTLY the literal table ARN — not a wildcard, not an index,
    # and not any other table alongside it.
    assert _as_list(stmt["Resource"]) == [_TABLE_ARN], (
        f"rate-limit grant Resource must be exactly [{_TABLE_ARN!r}], "
        f"got {_as_list(stmt['Resource'])}"
    )


def test_no_other_statement_names_rate_limit_table(template: dict) -> None:
    """No IAM statement other than CommandRateLimitUpdateItem may reference the
    rate-limit table.  Prevents inadvertent widening via shared statements.
    """
    table_name = _TABLE_NAME  # e.g. "cms-staging-command-rate-limit"
    for stmt in _statements(template):
        if stmt.get("Sid") == "CommandRateLimitUpdateItem":
            continue
        resources = _as_list(stmt.get("Resource", []))
        for r in resources:
            r_str = json.dumps(r) if not isinstance(r, str) else r
            assert table_name not in r_str, (
                f"Statement other than CommandRateLimitUpdateItem names the "
                f"rate-limit table {table_name!r}: {stmt}"
            )


def test_rate_limit_table_grant_has_no_wildcard_resource(template: dict) -> None:
    """No DynamoDB statement should use '*' as a resource."""
    for stmt in _statements(template):
        actions = _as_list(stmt.get("Action", []))
        if any(a.startswith("dynamodb:") for a in actions):
            resources = _as_list(stmt.get("Resource", []))
            assert "*" not in resources, \
                f"DynamoDB statement must not use '*' resource: {stmt}"


def test_commands_lambda_is_created_after_the_rate_limit_table(template: dict) -> None:
    """The env var and the grant name the table by a literal, so only an explicit DependsOn orders
    the table first; without it the new code can run against a missing table and 503 every POST.
    Mutant caught: `commands_lambda.node.add_dependency(rate_limit_table)` removed."""
    res = template["Resources"]
    table_ids = [rid for rid, r in res.items() if r["Type"] == "AWS::DynamoDB::Table"
                 and r["Properties"].get("TableName") == _TABLE_NAME]
    assert len(table_ids) == 1, table_ids
    fns = [r for r in res.values() if r["Type"] == "AWS::Lambda::Function"
           and r["Properties"].get("FunctionName") == f"cms-{_STAGE}-commands-api"]
    assert len(fns) == 1, len(fns)
    assert table_ids[0] in _as_list(fns[0].get("DependsOn") or []), fns[0].get("DependsOn")
