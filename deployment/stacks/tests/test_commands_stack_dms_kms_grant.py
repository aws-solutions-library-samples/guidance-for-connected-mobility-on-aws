"""The commands API role may decrypt the DMS repair-orders table's key, and nothing wider.

DMS issue 2026-11-11-technician-sovd-cms-kms-denied: `dms-{stage}-repair-orders` is encrypted
with the DMS storage CMK (`alias/dms-{stage}-storage`). Without kms:Decrypt the technician
gate's Query fails and every dms-technician is told "no repair order exists".

Pinned exactly, for two (stage, region) pairs so a hardcoded stage or region fails, and
across every statement anywhere in the template (role DefaultPolicies, any
AWS::IAM::Policy/ManagedPolicy/RolePolicy, inline role Policies, resource policies):
  * exactly one statement in the stack can grant any KMS action, on the commands API role;
  * its action is kms:Decrypt alone, its resource the one key the alias lookup resolved
    (no key/*, no "*"), its conditions exactly ViaService + this table's encryption
    context + the alias;
  * a stage without the DMS alias synthesizes with no KMS grant at all, and says so.

Run with:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_commands_stack_dms_kms_grant.py -v
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
for _dir in (str(_HERE.parent.parent), str(_HERE.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_ACCOUNT = "123456789012"  # AWS documentation placeholder
_KEY_ID = "0f0e0d0c-1a1a-2b2b-3c3c-4d4e4f4a4b4c"  # test-only key id
_BASIC_EXECUTION = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
_APIGW_LOGS = "arn:aws:iam::aws:policy/service-role/AmazonAPIGatewayPushToCloudWatchLogs"


@dataclass(frozen=True)
class Case:
    stage: str
    region: str

    @property
    def alias(self) -> str:
        return f"alias/dms-{self.stage}-storage"

    @property
    def key_arn(self) -> str:
        return f"arn:aws:kms:{self.region}:{_ACCOUNT}:key/{_KEY_ID}"

    @property
    def ctx_key(self) -> str:
        return f"key-provider:account={_ACCOUNT}:aliasName={self.alias}:region={self.region}"

    @property
    def condition(self) -> dict:
        return {
            "StringEquals": {
                "kms:ViaService": f"dynamodb.{self.region}.amazonaws.com",
                "kms:EncryptionContext:aws:dynamodb:tableName": f"dms-{self.stage}-repair-orders",
            },
            "ForAnyValue:StringEquals": {"kms:ResourceAliases": [self.alias]},
        }


# The deployed pair, plus one sharing neither value (a cross-region clean-deploy region).
_CASES = [Case("staging", "us-west-2"), Case("dev", "ap-northeast-1")]


@dataclass
class Synth:
    case: Case
    template: dict
    missing: list
    warnings: list[str]


def _synth(case: Case, context: dict) -> Synth:
    from aws_cdk import App, Environment
    from stacks.commands_stack import CommandsStack
    os.environ["DEPLOYMENT_STAGE"] = case.stage
    app = App(context=context)
    CommandsStack(app, f"cms-{case.stage}-commands", env=Environment(account=_ACCOUNT, region=case.region))
    asm = app.synth()
    manifest = json.loads((Path(asm.directory) / "manifest.json").read_text())
    stack = asm.get_stack_by_name(f"cms-{case.stage}-commands")
    warnings = [str(m.entry.data) for m in stack.messages if str(m.level).lower().endswith("warning")]
    return Synth(case, json.loads(json.dumps(stack.template)), manifest.get("missing", []), warnings)


@pytest.fixture(scope="module", params=_CASES, ids=lambda c: f"{c.stage}-{c.region}")
def with_key(request) -> Synth:
    """The alias resolves (DMS is deployed): the lookup's cached answer is in context."""
    case = request.param
    return _synth(case, {case.ctx_key: {"keyId": _KEY_ID}})


@pytest.fixture(scope="module", params=_CASES, ids=lambda c: f"{c.stage}-{c.region}")
def without_key(request) -> Synth:
    """No cached answer: the lookup returns CDK's dummy key (as for a stage without DMS)."""
    return _synth(request.param, {})


def _resolve(node) -> str:
    if isinstance(node, str):
        return node
    if node == {"Ref": "AWS::Partition"}:
        return "aws"
    if isinstance(node, dict) and "Fn::Join" in node:
        sep, parts = node["Fn::Join"]
        return sep.join(_resolve(p) for p in parts)
    pytest.fail(f"unresolvable IAM value: {json.dumps(node)}")


def _as_list(x) -> list:
    return x if isinstance(x, list) else [x]


def _role_ids(roles) -> list[str]:
    out = []
    for r in roles or []:
        if not (isinstance(r, dict) and set(r) == {"Ref"}):
            pytest.fail(f"policy attached to a role this test cannot name: {json.dumps(r)}")
        out.append(r["Ref"])
    return out


def _all_statements(t: dict) -> list[tuple[str, dict]]:
    """Every (owning resource logical id, statement) pair anywhere in the template.

    Walks every resource's Properties for statement-shaped dicts, so no IAM route is
    skipped: role DefaultPolicies, AWS::IAM::Policy/ManagedPolicy/RolePolicy, inline role
    Policies, resource policies (bucket, key, Lambda) alike.
    """
    out: list[tuple[str, dict]] = []

    def walk(node, owner: str) -> None:
        if isinstance(node, dict):
            if "Effect" in node and ("Action" in node or "NotAction" in node):
                out.append((owner, node))
                return
            for v in node.values():
                walk(v, owner)
        elif isinstance(node, list):
            for v in node:
                walk(v, owner)

    for lid, r in t["Resources"].items():
        walk(r.get("Properties", {}), lid)
    assert out, "no IAM statements examined"
    return out


def _can_grant_kms(stmt: dict) -> bool:
    """True if the statement allows ANY kms: action, by name or by wildcard."""
    if stmt.get("Effect") != "Allow":
        return False
    if "NotAction" in stmt:
        return True  # an Allow NotAction grants every action it does not list
    for pat in (str(a).lower() for a in _as_list(stmt.get("Action", []))):
        service, sep, _ = pat.partition(":")
        if (fnmatchcase("kms", service) if sep else fnmatchcase("kms:x", pat)):
            return True
    return False


def _commands_api_role(t: dict) -> str:
    fns = [r for r in t["Resources"].values() if r["Type"] == "AWS::Lambda::Function"
           and r["Properties"].get("Handler") == "commands_lambda.handler"]
    assert len(fns) == 1
    return fns[0]["Properties"]["Role"]["Fn::GetAtt"][0]


def _kms_statements(t: dict) -> list[tuple[str, dict]]:
    return [(owner, s) for owner, s in _all_statements(t) if _can_grant_kms(s)]


def test_exactly_one_kms_statement_in_the_stack_on_the_commands_api_role(with_key):
    t = with_key.template
    kms = _kms_statements(t)
    assert len(kms) == 1, kms
    owner, _ = kms[0]
    res = t["Resources"][owner]
    assert res["Type"] == "AWS::IAM::Policy", (owner, res["Type"])
    assert _role_ids(res["Properties"].get("Roles")) == [_commands_api_role(t)]
    assert not res["Properties"].get("Users") and not res["Properties"].get("Groups")


def test_the_grant_is_kms_decrypt_alone(with_key):
    (_, s), = _kms_statements(with_key.template)
    assert "NotAction" not in s
    assert _as_list(s["Action"]) == ["kms:Decrypt"], s["Action"]


def test_the_resource_is_the_one_key_the_alias_resolved(with_key):
    (_, s), = _kms_statements(with_key.template)
    assert "NotResource" not in s
    assert [_resolve(r) for r in _as_list(s["Resource"])] == [with_key.case.key_arn], s["Resource"]


def test_the_conditions_are_exactly_dynamodb_this_table_and_the_alias(with_key):
    (_, s), = _kms_statements(with_key.template)
    assert s.get("Condition") == with_key.case.condition, s.get("Condition")


def test_no_managed_policy_beyond_the_lambda_and_apigw_logging_ones(with_key):
    seen = []
    for lid, r in with_key.template["Resources"].items():
        if r["Type"] == "AWS::IAM::Role":
            seen += [(lid, _resolve(a)) for a in r["Properties"].get("ManagedPolicyArns", [])]
    assert seen, "no managed policy ARNs examined"
    assert {a for _, a in seen} <= {_BASIC_EXECUTION, _APIGW_LOGS}, seen


def test_the_key_is_looked_up_by_this_stages_dms_alias(without_key):
    case = without_key.case
    keys = [m for m in without_key.missing if m["provider"] == "key-provider"]
    assert len(keys) == 1, without_key.missing
    props = keys[0]["props"]
    assert keys[0]["key"] == case.ctx_key
    assert props["aliasName"] == case.alias
    assert (props["account"], props["region"]) == (_ACCOUNT, case.region)
    # A stage with no DMS alias must still synthesize.
    assert props.get("ignoreErrorOnMissingContext") is True


def test_without_the_dms_key_there_is_no_kms_grant_at_all(without_key):
    assert _kms_statements(without_key.template) == []


def test_without_the_dms_key_synth_warns_that_the_grant_is_left_out(without_key, with_key):
    ack = "[ack: cms:commands:dmsKmsGrantOmitted]"  # the id docs/DEPLOYMENT.md tells operators to look for
    alias = without_key.case.alias
    assert [w for w in without_key.warnings if ack in w and alias in w], without_key.warnings
    # ...and only then: a resolved key gives no such warning.
    assert not [w for w in with_key.warnings if ack in w or with_key.case.alias in w], with_key.warnings
