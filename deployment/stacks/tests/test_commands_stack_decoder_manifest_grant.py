"""CDK synth test: commands Lambda holds exactly dynamodb:GetItem on decoder-manifest table.

T3.5 (spec § D6): the commands Lambda reads CURRENT_BUILD from the decoder-manifest table
to name the car's current manifest build in actuator_command.decoder_manifest_sync_id.
The IAM grant must be:
  - action: exactly dynamodb:GetItem
  - resource: exactly arn:aws:dynamodb:{region}:{account}:table/{prefix}-decoder-manifest
  - no index wildcard, no table wildcard

Modelled after test_commands_stack_dtc_clear_grant.py.

Run with:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_commands_stack_decoder_manifest_grant.py -v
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
_ACCOUNT = "123456789012"   # AWS documentation placeholder
_REGION = "us-west-2"
_TABLE_ARN = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-decoder-manifest"
)


@pytest.fixture(scope="module")
def template() -> dict:
    from aws_cdk import App, Environment
    from stacks.commands_stack import CommandsStack
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App()
    CommandsStack(
        app,
        f"cms-{_STAGE}-commands",
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    return json.loads(
        json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-commands").template)
    )


# ---------------------------------------------------------------------------
# Helpers (same pattern as test_commands_stack_dtc_clear_grant.py)
# ---------------------------------------------------------------------------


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


def _commands_api_role(t: dict) -> str:
    """Return the logical ID of the commands API Lambda's IAM role."""
    fns = [
        r for r in t["Resources"].values()
        if r["Type"] == "AWS::Lambda::Function"
        and r["Properties"].get("Handler") == "commands_lambda.handler"
    ]
    assert len(fns) == 1, f"Expected exactly 1 commands API Lambda, found {len(fns)}"
    return fns[0]["Properties"]["Role"]["Fn::GetAtt"][0]


def _statements(t: dict, role_id: str) -> list[dict]:
    out = []
    for r in t["Resources"].values():
        if r["Type"] == "AWS::IAM::Policy" and {"Ref": role_id} in r["Properties"].get(
            "Roles", []
        ):
            out += r["Properties"]["PolicyDocument"]["Statement"]
    return out


def _env_vars(t: dict) -> dict[str, str]:
    """Return the environment dict of the commands API Lambda."""
    fns = [
        r for r in t["Resources"].values()
        if r["Type"] == "AWS::Lambda::Function"
        and r["Properties"].get("Handler") == "commands_lambda.handler"
    ]
    assert len(fns) == 1
    env = fns[0]["Properties"].get("Environment", {}).get("Variables", {})
    return {k: _resolve(v) for k, v in env.items()}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_decoder_manifest_table_env_var_present(template):
    """DECODER_MANIFEST_TABLE env var must be set on the commands API Lambda."""
    env = _env_vars(template)
    assert "DECODER_MANIFEST_TABLE" in env, (
        "DECODER_MANIFEST_TABLE must be in the commands Lambda environment"
    )
    assert f"cms-{_STAGE}-decoder-manifest" in env["DECODER_MANIFEST_TABLE"], (
        f"Expected table name 'cms-{_STAGE}-decoder-manifest', got {env['DECODER_MANIFEST_TABLE']!r}"
    )


def test_exactly_one_get_item_statement_on_decoder_manifest(template):
    """Exactly one IAM statement grants dynamodb:GetItem on the decoder-manifest table."""
    role_id = _commands_api_role(template)
    stmts = _statements(template, role_id)

    matching = [
        s for s in stmts
        if _as_list(s.get("Action")) == ["dynamodb:GetItem"]
        and any(
            "decoder-manifest" in _resolve(r)
            for r in _as_list(s.get("Resource", []))
        )
    ]
    assert len(matching) == 1, (
        f"Expected exactly 1 GetItem statement on the decoder-manifest table, "
        f"found {len(matching)}: {matching}"
    )


def test_grant_resource_is_exactly_the_table_arn(template):
    """The grant resource must be exactly the table ARN — no index, no wildcard."""
    role_id = _commands_api_role(template)
    stmts = _statements(template, role_id)

    decoder_resources = set()
    for s in stmts:
        for r in _as_list(s.get("Resource", [])):
            resolved = _resolve(r)
            if "decoder-manifest" in resolved:
                decoder_resources.add(resolved)

    assert decoder_resources == {_TABLE_ARN}, (
        f"decoder-manifest resources must be exactly {{{_TABLE_ARN!r}}}, "
        f"got {decoder_resources!r}"
    )


def test_no_wildcard_on_decoder_manifest(template):
    """No IAM statement on the decoder-manifest table may use a wildcard resource."""
    role_id = _commands_api_role(template)
    stmts = _statements(template, role_id)

    for s in stmts:
        for r in _as_list(s.get("Resource", [])):
            resolved = _resolve(r)
            if "decoder-manifest" in resolved:
                assert "*" not in resolved, (
                    f"Wildcard found in decoder-manifest resource: {resolved!r}"
                )


def test_grant_action_is_exactly_get_item(template):
    """The statement covering the decoder-manifest table must allow only dynamodb:GetItem."""
    role_id = _commands_api_role(template)
    stmts = _statements(template, role_id)

    for s in stmts:
        for r in _as_list(s.get("Resource", [])):
            if "decoder-manifest" in _resolve(r):
                actions = _as_list(s.get("Action", []))
                assert actions == ["dynamodb:GetItem"], (
                    f"decoder-manifest statement must allow only dynamodb:GetItem, "
                    f"got {actions!r}"
                )
