# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Every sim role that can start the FWE agent can also describe its task definition.

Issue: issues/2026-12-13-sim-lambdas-describe-task-definition-denied/. The sim Lambda
code's `_launch_revision` calls ecs:DescribeTaskDefinition on the fwe-agent family
before run_task and refuses the start (503 agent_revision_unreadable) when it can't.
The unit tests stub the ECS client, so only the synthesized template shows the gap.

Run (from deployment/):
    mkdir -p ../modules/cms_ui/source/frontend/build && \\
    touch ../modules/cms_ui/source/frontend/build/index.html
    env -u AWS_PROFILE ../.venv/bin/python -m pytest \\
        stacks/tests/test_simulation_stack_describe_task_definition.py -q -p no:cacheprovider
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parent.parent
for _d in (str(_DEPLOYMENT), str(_HERE.parent)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_PREFIX = f"cms-{_STAGE}"

# Lambdas whose code reaches simulation_lambda._launch_revision: the sim API
# (_start/_agent_start), the live-tier dispatcher (sim._start/_agent_start) and the
# FWE host refresh (sl._agent_start). The planner never starts a task.
_STARTERS = ("simulation-api", "live-tier-dispatcher", "fwe-host-refresh")
_NON_STARTERS = ("live-tier-planner",)


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> dict:
    try:
        from aws_cdk import App, Environment
        from stacks.simulation_stack import SimulationStack
        import stacks._stage_config as stage_config
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"aws_cdk unavailable: {exc}")

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ["SIM_IMAGE_MODE_CMS_SIM_SERVICE"] = "asset"
    os.environ["SIM_IMAGE_ALLOW_STALE"] = "1"
    os.environ.setdefault("DEPLOY_SIMULATION", "true")
    saved_dir = stage_config.CONFIG_DIR
    stage_config.CONFIG_DIR = tmp_path_factory.mktemp("no-stage-config")
    try:
        app = App()
        SimulationStack(app, f"{_PREFIX}-simulation",
                        env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(
            app.synth().get_stack_by_name(f"{_PREFIX}-simulation").template))
    finally:
        stage_config.CONFIG_DIR = saved_dir


def _as_list(v):
    return v if isinstance(v, list) else [v]


def _role_statements(t: dict) -> dict[str, list[dict]]:
    """Role logical id -> every statement of every inline AWS::IAM::Policy on it."""
    out: dict[str, list[dict]] = {}
    for res in t["Resources"].values():
        if res["Type"] != "AWS::IAM::Policy":
            continue
        props = res["Properties"]
        for r in props.get("Roles", []):
            if isinstance(r, dict) and "Ref" in r:
                out.setdefault(r["Ref"], []).extend(_as_list(props["PolicyDocument"]["Statement"]))
    return out


def _fn_role(t: dict, fragment: str) -> str:
    for res in t["Resources"].values():
        if res["Type"] != "AWS::Lambda::Function":
            continue
        if json.dumps(res["Properties"].get("FunctionName", "")) == json.dumps(f"{_PREFIX}-{fragment}"):
            return res["Properties"]["Role"]["Fn::GetAtt"][0]
    pytest.fail(f"Lambda {_PREFIX}-{fragment} not in template")


def _is_region_capped_describe(stmt: dict) -> bool:
    return (stmt.get("Effect") == "Allow"
            and "ecs:DescribeTaskDefinition" in _as_list(stmt.get("Action", []))
            and _as_list(stmt.get("Resource")) == ["*"]
            and stmt.get("Condition") == {"StringEquals": {"aws:RequestedRegion": _REGION}})


def _runs_fwe_agent(stmt: dict) -> bool:
    actions = _as_list(stmt.get("Action", []))
    if stmt.get("Effect") != "Allow" or not any(a in ("ecs:RunTask", "ecs:*", "*") for a in actions):
        return False
    return any("fwe-agent" in json.dumps(r) for r in _as_list(stmt.get("Resource", [])))


@pytest.mark.parametrize("fragment", _STARTERS)
def test_starter_role_can_describe_the_agent_task_definition(template, fragment):
    stmts = _role_statements(template).get(_fn_role(template, fragment), [])
    assert any(_is_region_capped_describe(s) for s in stmts), (
        f"{fragment}: no region-capped ecs:DescribeTaskDefinition on '*'; "
        "_launch_revision refuses every agent start without it")


def test_every_role_that_runs_the_agent_can_describe_it(template):
    """Catches a future starter Lambda that gets RunTask but not the describe grant."""
    missing = [role for role, stmts in _role_statements(template).items()
               if any(_runs_fwe_agent(s) for s in stmts)
               and not any(_is_region_capped_describe(s) for s in stmts)]
    assert not missing, f"roles with RunTask on fwe-agent but no DescribeTaskDefinition: {missing}"


def test_every_describe_grant_is_region_capped(template):
    loose = [role for role, stmts in _role_statements(template).items() for s in stmts
             if "ecs:DescribeTaskDefinition" in _as_list(s.get("Action", []))
             and not _is_region_capped_describe(s)]
    assert not loose, f"ecs:DescribeTaskDefinition without the aws:RequestedRegion cap: {loose}"


@pytest.mark.parametrize("fragment", _NON_STARTERS)
def test_non_starter_has_no_describe_grant(template, fragment):
    stmts = _role_statements(template).get(_fn_role(template, fragment), [])
    assert not any("ecs:DescribeTaskDefinition" in _as_list(s.get("Action", [])) for s in stmts)


def test_describe_holders_are_exactly_the_starters_and_the_agent_counter(template):
    """A new holder (a task role, a non-starter Lambda) must be a deliberate test edit."""
    holders = {role for role, stmts in _role_statements(template).items()
               if any("ecs:DescribeTaskDefinition" in _as_list(s.get("Action", [])) for s in stmts)}
    expected = {_fn_role(template, f) for f in (*_STARTERS, "fwe-agent-counter")}
    assert holders == expected


def test_agent_runner_match_finds_every_starter(template):
    """Guards _runs_fwe_agent against silently matching nothing (e.g. a token resource)."""
    runners = {role for role, stmts in _role_statements(template).items()
               if any(_runs_fwe_agent(s) for s in stmts)}
    assert {_fn_role(template, f) for f in _STARTERS} <= runners


def test_only_the_sim_api_lambda_gets_cs_portal_client_id(template):
    """Prompt 302 (issues/2026-12-15-cs-portal-backends-aud-pin): the sim API pins connected-services to the CS
    portal's app client, read from the ``/platform/<stage>/auth/clients/cs-portal`` contract key (spec
    2026-12-17-platform-core-modules, Design § 1). No other Lambda in the stack authorizes users, so none gets it."""
    found = {}
    for res in template["Resources"].values():
        if res["Type"] != "AWS::Lambda::Function":
            continue
        props = res["Properties"]
        env = props.get("Environment", {}).get("Variables", {})
        if "CS_PORTAL_CLIENT_ID" in env:
            found[json.dumps(props.get("FunctionName"))] = (props.get("Handler"), env["CS_PORTAL_CLIENT_ID"])
    assert [h for h, _ in found.values()] == ["simulation_lambda.handler"], found
    (value,) = [v for _, v in found.values()]
    ref = value.get("Ref") if isinstance(value, dict) and len(value) == 1 else None
    param = template.get("Parameters", {}).get(ref, {})
    assert param.get("Type") == "AWS::SSM::Parameter::Value<String>", value
    assert param.get("Default") == f"/platform/{_STAGE}/auth/clients/cs-portal", param
