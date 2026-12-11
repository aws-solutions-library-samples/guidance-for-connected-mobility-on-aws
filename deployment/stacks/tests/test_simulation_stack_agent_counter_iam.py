"""The FWE agent counter's role must be able to DescribeTasks on the simulation cluster's tasks.

`ecs:DescribeTasks` is authorised against the task ARN
(`arn:aws:ecs:<region>:<account>:task/<cluster>/<id>`). The counter's statement listed only the
cluster ARN and `container-instance/<cluster>/*`, so every run since about 2026-09-28 failed with
AccessDeniedException and the `FWE/Cluster` metrics stopped reporting
(ADP `.kiro/specs/2026-10-04-cms-adp-convergence-stage2/research.md` § 2).

The test checks what the policy allows, not that some statement exists: a sample task ARN must
match a resource pattern of an unconditioned Allow statement that grants `ecs:DescribeTasks` to the
counter's role. Mutation: remove `task/{prefix}-simulation/*` from the counter's statement → this
test fails.

Run:
    cd deployment && .venv/bin/python -m pytest -q stacks/tests/test_simulation_stack_agent_counter_iam.py
"""
from __future__ import annotations

import fnmatch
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
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_PREFIX = f"cms-{_STAGE}"
_COUNTER_NAME = f"{_PREFIX}-fwe-agent-counter"
_SAMPLE_TASK_ARN = (
    f"arn:aws:ecs:{_REGION}:{_ACCOUNT}:task/{_PREFIX}-simulation/0123456789abcdef0123456789abcdef"
)
_OTHER_CLUSTER_TASK_ARN = (
    f"arn:aws:ecs:{_REGION}:{_ACCOUNT}:task/{_PREFIX}-ws-fanout/0123456789abcdef0123456789abcdef"
)

_ENV_KEYS = ("DEPLOYMENT_STAGE", "SIM_IMAGE_MODE_CMS_SIM_SERVICE", "SIM_IMAGE_ALLOW_STALE",
             "DEPLOY_SIMULATION")


@pytest.fixture(scope="module")
def template() -> dict:
    try:
        from aws_cdk import App, Environment
        from stacks.simulation_stack import SimulationStack
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"aws_cdk unavailable: {exc}")

    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ["SIM_IMAGE_MODE_CMS_SIM_SERVICE"] = "asset"
    os.environ["SIM_IMAGE_ALLOW_STALE"] = "1"
    os.environ["DEPLOY_SIMULATION"] = "true"
    try:
        app = App()
        SimulationStack(app, f"{_PREFIX}-simulation",
                        env=Environment(account=_ACCOUNT, region=_REGION))
        raw = app.synth().get_stack_by_name(f"{_PREFIX}-simulation").template
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return json.loads(json.dumps(raw))


def _counter_role_logical_id(template: dict) -> str:
    for res in template["Resources"].values():
        if res["Type"] != "AWS::Lambda::Function":
            continue
        props = res.get("Properties") or {}
        if props.get("FunctionName") == _COUNTER_NAME:
            role = props["Role"]
            return role["Fn::GetAtt"][0]
    raise AssertionError(f"no Lambda named {_COUNTER_NAME} in the template")


def _counter_statements(template: dict) -> list[dict]:
    role_id = _counter_role_logical_id(template)
    out = []
    for res in template["Resources"].values():
        if res["Type"] != "AWS::IAM::Policy":
            continue
        props = res.get("Properties") or {}
        if {"Ref": role_id} not in (props.get("Roles") or []):
            continue
        out.extend(props["PolicyDocument"]["Statement"])
    assert out, "the counter's role has no inline policy statements"
    return out


def _as_list(v):
    return v if isinstance(v, list) else [v]


def _literal_resources(stmt: dict) -> list[str]:
    """Resource patterns that are plain strings (tokens such as the cluster ARN are skipped)."""
    return [r for r in _as_list(stmt.get("Resource", [])) if isinstance(r, str)]


def _allows(statements: list[dict], action: str, arn: str) -> bool:
    for s in statements:
        if s.get("Effect") != "Allow" or s.get("Condition"):
            continue
        if action not in _as_list(s.get("Action", [])):
            continue
        if any(fnmatch.fnmatchcase(arn, pat) for pat in _literal_resources(s)):
            return True
    return False


def test_counter_can_describe_tasks_in_the_simulation_cluster(template):
    stmts = _counter_statements(template)
    assert _allows(stmts, "ecs:DescribeTasks", _SAMPLE_TASK_ARN), (
        "the agent counter's role must allow ecs:DescribeTasks on "
        f"task/{_PREFIX}-simulation/* (the resource DescribeTasks is authorised against)"
    )


def test_counter_task_grant_is_limited_to_the_simulation_cluster(template):
    stmts = _counter_statements(template)
    assert not _allows(stmts, "ecs:DescribeTasks", _OTHER_CLUSTER_TASK_ARN), (
        "the counter's DescribeTasks grant must not reach tasks in other clusters"
    )
    for s in stmts:
        if "ecs:DescribeTasks" in _as_list(s.get("Action", [])):
            assert "*" not in _as_list(s.get("Resource", [])) or s.get("Condition"), (
                "an unconditioned Resource '*' would widen the counter beyond its cluster"
            )
