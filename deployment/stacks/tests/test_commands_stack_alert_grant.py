"""Response handler may Query only the alerts GSI and UpdateItem only the alerts table.

spec: .kiro/specs/2026-11-12-dtc-clear-completes-alert/spec.md  task: B

Pinned exactly:
  - dynamodb:Query on the vehicleId-timestamp-index GSI only (NOT the table, NOT index/*)
  - dynamodb:UpdateItem on the table only (NOT on any index)
  - Response handler role only — commands API role gains nothing
  - No wildcard in any maintenance-alerts resource ARN
  - MAINTENANCE_ALERTS_TABLE env var present on the response handler Lambda

Mutants each caught:
  - Widen Query resource to index/*: test_response_handler_queries_only_the_alerts_gsi
  - Add Scan: test_no_scan_on_maintenance_alerts
  - Response handler: by _handler_role() scoping both tests
  - Commands API role gains nothing: test_commands_api_role_gains_no_maintenance_alerts_grant

Run with:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_commands_stack_alert_grant.py -v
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

_STAGE   = "staging"
_ACCOUNT = "123456789012"   # AWS documentation placeholder
_REGION  = "us-west-2"
_ALERTS_TABLE = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-storage-maintenance-alerts"
)
_ALERTS_GSI = f"{_ALERTS_TABLE}/index/vehicleId-timestamp-index"


@pytest.fixture(scope="module")
def template() -> dict:
    from aws_cdk import App, Environment
    from stacks.commands_stack import CommandsStack
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App()
    CommandsStack(app, f"cms-{_STAGE}-commands",
                  env=Environment(account=_ACCOUNT, region=_REGION))
    return json.loads(
        json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-commands").template)
    )


# ── Helpers ───────────────────────────────────────────────────────────────────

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
    fns = [r for r in t["Resources"].values()
           if r["Type"] == "AWS::Lambda::Function"
           and r["Properties"].get("Handler") == "command_response_handler.handler"]
    assert len(fns) == 1
    return fns[0]["Properties"]["Role"]["Fn::GetAtt"][0]


def _api_role(t):
    """The commands API Lambda's role (handler commands_lambda.handler)."""
    fns = [r for r in t["Resources"].values()
           if r["Type"] == "AWS::Lambda::Function"
           and r["Properties"].get("Handler") == "commands_lambda.handler"]
    assert len(fns) == 1
    return fns[0]["Properties"]["Role"]["Fn::GetAtt"][0]


def _alerts_grants(t, role_id):
    """Every (action, resource) pair on the role that names the alerts table."""
    out = set()
    for s in _statements(t, role_id):
        assert s["Effect"] == "Allow"
        for r in (_resolve(x) for x in _as_list(s["Resource"])):
            if "maintenance-alerts" in r or r == "*":
                out |= {(a, r) for a in _as_list(s["Action"])}
    return out


def _statements(t, role_id):
    out = []
    for r in t["Resources"].values():
        if (r["Type"] == "AWS::IAM::Policy"
                and {"Ref": role_id} in r["Properties"].get("Roles", [])):
            out += r["Properties"]["PolicyDocument"]["Statement"]
    return out


# ── Grant tests ───────────────────────────────────────────────────────────────

def test_response_handler_queries_only_the_alerts_gsi(template):
    """Catches mutant: widen Query resource to index/*.

    Query is allowed ONLY on the vehicleId-timestamp-index GSI, not on the table
    and not on a wildcard index path.
    """
    stmts = _statements(template, _handler_role(template))
    query_resources: set[str] = set()
    for s in stmts:
        if "dynamodb:Query" in _as_list(s["Action"]):
            assert s["Effect"] == "Allow" and "Condition" not in s
            query_resources |= {_resolve(r) for r in _as_list(s["Resource"])}
    alerts_query = {r for r in query_resources if "storage-maintenance-alerts" in r}
    assert alerts_query == {_ALERTS_GSI}, (
        f"Expected only {_ALERTS_GSI!r}, got {sorted(alerts_query)}"
    )


def test_response_handler_updates_only_the_alerts_table(template):
    """UpdateItem is allowed ONLY on the table, not on any index."""
    stmts = _statements(template, _handler_role(template))
    update_resources: set[str] = set()
    for s in stmts:
        if "dynamodb:UpdateItem" in _as_list(s["Action"]):
            update_resources |= {_resolve(r) for r in _as_list(s["Resource"])}
    alerts_update = {r for r in update_resources if "storage-maintenance-alerts" in r}
    assert alerts_update == {_ALERTS_TABLE}, (
        f"Expected only {_ALERTS_TABLE!r}, got {sorted(alerts_update)}"
    )


def test_no_wildcard_on_maintenance_alerts(template):
    for s in _statements(template, _handler_role(template)):
        for r in (_resolve(x) for x in _as_list(s["Resource"])):
            if "storage-maintenance-alerts" in r:
                assert "*" not in r, f"Wildcard found in alerts resource: {r!r}"


def test_no_scan_on_maintenance_alerts(template):
    """Catches mutant: add Scan."""
    for s in _statements(template, _handler_role(template)):
        for r in (_resolve(x) for x in _as_list(s["Resource"])):
            if "storage-maintenance-alerts" in r:
                assert "dynamodb:Scan" not in _as_list(s["Action"]), (
                    f"Unexpected Scan on alerts resource: {r!r}"
                )


def test_response_handler_alert_grants_are_exactly_query_on_the_index_and_update_on_the_table(template):
    """The whole set of grants naming the alerts table: no other action, no other resource,
    no `*` resource on the role (mutants: add DeleteItem/PutItem, widen to index/*)."""
    assert _alerts_grants(template, _handler_role(template)) == {
        ("dynamodb:Query", _ALERTS_GSI),
        ("dynamodb:UpdateItem", _ALERTS_TABLE),
    }


def test_commands_api_role_gains_no_maintenance_alerts_grant(template):
    """Catches mutant: grant also added to the API Lambda role."""
    for s in _statements(template, _api_role(template)):
        for r in (_resolve(x) for x in _as_list(s["Resource"])):
            assert "storage-maintenance-alerts" not in r, (
                f"API role must not have alerts grant, found: {r!r}"
            )


def test_response_handler_has_maintenance_alerts_table_env(template):
    fns = [r for r in template["Resources"].values()
           if r["Type"] == "AWS::Lambda::Function"
           and r["Properties"].get("Handler") == "command_response_handler.handler"]
    assert len(fns) == 1
    env_vars = fns[0]["Properties"]["Environment"]["Variables"]
    assert env_vars.get("MAINTENANCE_ALERTS_TABLE") == f"cms-{_STAGE}-storage-maintenance-alerts", env_vars
