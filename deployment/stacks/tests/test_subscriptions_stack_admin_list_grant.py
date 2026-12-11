"""`GET /admin/subscriptions` — the operator roster Lambda's role and route.

Issue: `issues/2026-10-02-cs-operator-screens-call-subscriber-only-routes/`.

This Lambda reads every consumer's subscription rows, so its grant is the
part that matters. Assertions are exact-set, never `in`, per
`~/.kiro/steering/testing.md` § "Mutation testing at the green boundary":

* the role holds exactly one DynamoDB action, `dynamodb:Scan`
* on exactly one resource, the subscription table's own ARN (no index, no
  wildcard, no other table)
* the role is not shared with the caller-scoped `GET /subscriptions` Lambda
* the route exists as `GET /admin/subscriptions` behind the Cognito authorizer

Expectations are written longhand, not imported from the stack.

Run with (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_subscriptions_stack_admin_list_grant.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"   # AWS-documentation placeholder
_REGION = "us-west-2"
_STACK = f"cms-{_STAGE}-subscriptions"

_ADMIN_LIST_FN = f"cms-{_STAGE}-subscriptions-admin-list-subscriptions"
_CRUD_LIST_FN = f"cms-{_STAGE}-subscriptions-crud-list"


@pytest.fixture(scope="module")
def template() -> dict:
    from aws_cdk import App, Environment

    from stacks.subscriptions_stack import SubscriptionsStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App(context={})
    SubscriptionsStack(
        app, _STACK, stage=_STAGE,
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    raw = app.synth().get_stack_by_name(_STACK).template
    return json.loads(json.dumps(raw))


def _of_type(template: dict, cfn_type: str) -> dict:
    return {k: v for k, v in template["Resources"].items() if v["Type"] == cfn_type}


def _fn_id(template: dict, name: str) -> str:
    ids = [k for k, v in _of_type(template, "AWS::Lambda::Function").items()
           if v["Properties"].get("FunctionName") == name]
    assert len(ids) == 1, f"expected one Lambda named {name!r}, found {ids}"
    return ids[0]


def _role_id(template: dict, fn_name: str) -> str:
    role = template["Resources"][_fn_id(template, fn_name)]["Properties"]["Role"]
    assert "Fn::GetAtt" in role, role
    return role["Fn::GetAtt"][0]


def _statements(template: dict, role_id: str) -> list[dict]:
    out: list[dict] = []
    for pol in _of_type(template, "AWS::IAM::Policy").values():
        if role_id in json.dumps(pol["Properties"].get("Roles", [])):
            out.extend(pol["Properties"]["PolicyDocument"]["Statement"])
    return out


def _as_list(node) -> list:
    return node if isinstance(node, list) else [node]


def _subscription_table_id(template: dict) -> str:
    ids = [k for k, v in _of_type(template, "AWS::DynamoDB::Table").items()
           if "storage-subscriptions" in json.dumps(v["Properties"].get("TableName", ""))]
    assert len(ids) == 1, f"expected one subscription table, found {ids}"
    return ids[0]


def _dynamodb_statements(template: dict) -> list[dict]:
    return [
        s for s in _statements(template, _role_id(template, _ADMIN_LIST_FN))
        if any(str(a).startswith("dynamodb:") for a in _as_list(s.get("Action", [])))
    ]


def test_dynamodb_actions_are_exactly_scan(template: dict) -> None:
    actions: set[str] = set()
    for s in _dynamodb_statements(template):
        actions |= set(_as_list(s["Action"]))
    assert actions == {"dynamodb:Scan"}, (
        f"admin list role DynamoDB actions are {sorted(actions)}; expected exactly "
        "['dynamodb:Scan']. A write action would let a read-only roster mutate "
        "every consumer's subscriptions."
    )


def test_scan_resource_is_exactly_the_subscription_table(template: dict) -> None:
    table_id = _subscription_table_id(template)
    resources: list = []
    for s in _dynamodb_statements(template):
        resources.extend(_as_list(s["Resource"]))
    assert resources == [{"Fn::GetAtt": [table_id, "Arn"]}], (
        f"Scan resources are {resources!r}; expected only the subscription table's "
        "base ARN. An index ARN, a wildcard, or a second table widens what one "
        "Cognito group can read."
    )


def test_no_wildcard_anywhere_on_the_role(template: dict) -> None:
    for s in _statements(template, _role_id(template, _ADMIN_LIST_FN)):
        for a in _as_list(s.get("Action", [])):
            assert "*" not in str(a), f"wildcard action {a!r}"
        is_dynamodb = any(str(a).startswith("dynamodb:") for a in _as_list(s.get("Action", [])))
        for r in _as_list(s.get("Resource", [])):
            # Bare "*" anywhere, in string or list form, is never acceptable.
            assert r != "*", f"wildcard resource on {s.get('Action')}"
            # On DynamoDB, no wildcard at all (no table prefix, no index/*). The
            # log-group statement's `:*` log-stream suffix is the standard shape and
            # is left alone.
            if is_dynamodb:
                assert "*" not in json.dumps(r), f"wildcard in DynamoDB resource {r!r}"


def test_role_not_shared_with_caller_scoped_list(template: dict) -> None:
    assert _role_id(template, _ADMIN_LIST_FN) != _role_id(template, _CRUD_LIST_FN), (
        "the operator roster and the caller-scoped GET /subscriptions share a role, "
        "so the Scan grant would reach the subscriber-facing Lambda too."
    )


def test_caller_scoped_list_holds_no_scan(template: dict) -> None:
    """The subscriber-facing list must stay a GSI Query keyed on the caller."""
    for s in _statements(template, _role_id(template, _CRUD_LIST_FN)):
        assert "dynamodb:Scan" not in _as_list(s.get("Action", [])), (
            "GET /subscriptions' role gained dynamodb:Scan — it could read other "
            "subscribers' rows."
        )


def test_route_is_get_admin_subscriptions_with_cognito_auth(template: dict) -> None:
    resources = _of_type(template, "AWS::ApiGateway::Resource")
    by_id = {k: v["Properties"] for k, v in resources.items()}

    def path_of(rid: str) -> str:
        parts = []
        while rid in by_id:
            parts.append(by_id[rid]["PathPart"])
            parent = by_id[rid]["ParentId"]
            rid = parent.get("Ref") if isinstance(parent, dict) else parent
        return "/" + "/".join(reversed(parts))

    fn_id = _fn_id(template, _ADMIN_LIST_FN)
    matches = []
    for m in _of_type(template, "AWS::ApiGateway::Method").values():
        p = m["Properties"]
        if fn_id not in json.dumps(p.get("Integration", {})):
            continue
        rid = p["ResourceId"]["Ref"] if isinstance(p["ResourceId"], dict) else p["ResourceId"]
        matches.append((p["HttpMethod"], path_of(rid), p.get("AuthorizationType")))
    assert matches == [("GET", "/admin/subscriptions", "COGNITO_USER_POOLS")], matches
