# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""scripts/stage_owner.py check / release (spec 2026-12-15-us-east-1-stage-owner).

Mutations caught: M-S1 a lock naming another Region passes check; M-S2 an unlocked existing stack passes check
without an explicit owner; M-S3 release from a consumer Region, or against a stack locked by another Region, turns
termination protection off; M-S4 release changes anything when it refuses part-way.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_SCRIPTS.parent))

# stage_owner imports stacks._stage_owner, which imports aws_cdk; jsii starts a `node` process at import. CI's
# deployment-scripts-tests image (python:3.13-slim) has no node, and one collection error stopped the whole
# directory there (0 tests ran; v0.6.1 S11). Skip this module there; it runs wherever node is installed.
if shutil.which("node") is None:
    pytest.skip("needs node (aws_cdk/jsii is imported by stage_owner)", allow_module_level=True)

import stage_owner  # noqa: E402

_ACCOUNT = "123456789012"


class _ClientError(Exception):
    pass


class FakeCfn:
    """``stacks``: name -> owner Region, None (stack without lock) ; missing name = no stack."""

    class exceptions:  # noqa: N801 - mirrors boto3's client.exceptions
        ClientError = _ClientError

    def __init__(self, stacks: dict[str, str | None]):
        self.stacks = stacks
        self.protection_off: list[str] = []

    def describe_stack_resource(self, StackName, LogicalResourceId):  # noqa: N803
        assert LogicalResourceId == "StageOwnerRegionLock"
        if StackName not in self.stacks:
            raise _ClientError(f"An error occurred (ValidationError): Stack '{StackName}' does not exist")
        owner = self.stacks[StackName]
        if owner is None:
            raise _ClientError(f"Resource {LogicalResourceId} does not exist for stack {StackName}")
        return {"StackResourceDetail": {
            "PhysicalResourceId": f"arn:aws:iam::{_ACCOUNT}:policy/cms-stage-owner/{owner}/{StackName}-owner-lock"}}

    def update_termination_protection(self, EnableTerminationProtection, StackName):  # noqa: N803
        assert EnableTerminationProtection is False
        self.protection_off.append(StackName)


def _all(stage: str, owner: str | None) -> dict:
    return {name: owner for name in stage_owner.stage_stack_names(stage)}


def _quiet(*_a, **_k):
    return None


def test_check_passes_for_the_lock_owner():
    assert stage_owner.check(FakeCfn(_all("staging", "us-west-2")), "staging", "us-west-2", "us-west-2",
                             explicit=False, out=_quiet) == 0


def test_check_passes_for_a_declared_consumer():
    assert stage_owner.check(FakeCfn(_all("staging", "us-west-2")), "staging", "ap-northeast-1", "us-west-2",
                             explicit=True, out=_quiet) == 0


def test_check_refuses_an_undeclared_second_region():
    """A second Region that never set CMS_STAGE_OWNER_REGION believes it owns the stage."""
    assert stage_owner.check(FakeCfn(_all("staging", "us-west-2")), "staging", "ap-northeast-1", "ap-northeast-1",
                             explicit=False, out=_quiet) == 2


def test_check_refuses_one_stack_locked_elsewhere():
    stacks = _all("staging", "us-west-2")
    stacks["cms-staging-ota-detection-global"] = "eu-west-1"
    assert stage_owner.check(FakeCfn(stacks), "staging", "us-west-2", "us-west-2", explicit=True, out=_quiet) == 2


def test_check_unlocked_existing_stack_needs_an_explicit_owner():
    cfn = FakeCfn(_all("staging", None))
    assert stage_owner.check(cfn, "staging", "us-west-2", "us-west-2", explicit=False, out=_quiet) == 2
    assert stage_owner.check(cfn, "staging", "us-west-2", "us-west-2", explicit=True, out=_quiet) == 0


def test_check_fresh_stage_passes():
    assert stage_owner.check(FakeCfn({}), "acme", "eu-west-1", "eu-west-1", explicit=False, out=_quiet) == 0


def test_release_owner_turns_protection_off_on_existing_stacks():
    stacks = _all("staging", "us-west-2")
    del stacks["cms-staging-ui-waf"]
    cfn = FakeCfn(stacks)
    assert stage_owner.release(cfn, "staging", "us-west-2", "us-west-2", out=_quiet) == 0
    assert cfn.protection_off == ["cms-staging-ui-analytics", "cms-staging-ota-detection-global"]


def test_release_refuses_a_consumer_region():
    cfn = FakeCfn(_all("staging", "us-west-2"))
    assert stage_owner.release(cfn, "staging", "ap-northeast-1", "us-west-2", out=_quiet) == 2
    assert cfn.protection_off == []
    # Also when the stacks carry no lock yet: only the owner releases.
    cfn = FakeCfn(_all("staging", None))
    assert stage_owner.release(cfn, "staging", "ap-northeast-1", "us-west-2", out=_quiet) == 2
    assert cfn.protection_off == []


def test_release_refuses_before_changing_anything():
    stacks = _all("staging", "us-west-2")
    stacks["cms-staging-ota-detection-global"] = "ap-northeast-1"
    cfn = FakeCfn(stacks)
    assert stage_owner.release(cfn, "staging", "us-west-2", "us-west-2", out=_quiet) == 2
    assert cfn.protection_off == []


def test_release_needs_yes(monkeypatch):
    monkeypatch.delenv("CMS_STAGE_OWNER_REGION", raising=False)
    assert stage_owner.main(["release", "--stage", "staging", "--region", "us-west-2"]) == 2


@pytest.mark.parametrize("arn", [
    f"arn:aws:iam::{_ACCOUNT}:policy/other/us-west-2/x",
    f"arn:aws:iam::{_ACCOUNT}:policy/cms-stage-owner/not-a-region/x",
])
def test_unexpected_lock_ids_raise(arn):
    class Odd(FakeCfn):
        def describe_stack_resource(self, StackName, LogicalResourceId):  # noqa: N803
            return {"StackResourceDetail": {"PhysicalResourceId": arn}}

    with pytest.raises((RuntimeError, ValueError)):
        stage_owner.lock_owner(Odd({}), "cms-staging-ui-waf")


# --------------------------------------------------------------------------- main(): owner and explicit from env

class _Session:
    def __init__(self, cfn):
        self._cfn = cfn

    def __call__(self, **_kw):
        return self

    def client(self, service, region_name):
        assert service == "cloudformation" and region_name == "us-east-1"
        return self._cfn


def test_main_undeclared_owner_cannot_claim_unlocked_stacks(monkeypatch):
    """review c1 W2: `explicit` comes from CMS_STAGE_OWNER_REGION only."""
    monkeypatch.delenv("CMS_STAGE_OWNER_REGION", raising=False)
    rc = stage_owner.main(["check", "--stage", "staging", "--region", "ap-northeast-1"],
                          session_factory=_Session(FakeCfn(_all("staging", None))), out=_quiet)
    assert rc == 2


def test_main_declared_consumer_passes(monkeypatch):
    monkeypatch.setenv("CMS_STAGE_OWNER_REGION", "us-west-2")
    rc = stage_owner.main(["check", "--stage", "staging", "--region", "ap-northeast-1"],
                          session_factory=_Session(FakeCfn(_all("staging", "us-west-2"))), out=_quiet)
    assert rc == 0


def test_main_owner_comes_from_env_not_region(monkeypatch):
    """`owner = region` would make every deploy the owner and pass this lock check."""
    monkeypatch.setenv("CMS_STAGE_OWNER_REGION", "eu-west-1")
    rc = stage_owner.main(["check", "--stage", "staging", "--region", "us-west-2"],
                          session_factory=_Session(FakeCfn(_all("staging", "us-west-2"))), out=_quiet)
    assert rc == 2


@pytest.mark.parametrize("env,region,expected", [
    (None, "us-west-2", "owner"),
    ("us-west-2", "us-west-2", "owner"),
    ("us-west-2", "ap-northeast-1", "consumer"),
])
def test_main_role(monkeypatch, env, region, expected):
    if env is None:
        monkeypatch.delenv("CMS_STAGE_OWNER_REGION", raising=False)
    else:
        monkeypatch.setenv("CMS_STAGE_OWNER_REGION", env)
    lines: list[str] = []
    assert stage_owner.main(["role", "--stage", "staging", "--region", region], out=lines.append) == 0
    assert lines == [expected]


# --------------------------------------------------------------------------- Makefile wiring (review c1 C1)

_DEPLOYMENT = _SCRIPTS.parent
_MAKEFILE = (_DEPLOYMENT / "Makefile").read_text()


def _recipe(target: str) -> str:
    import re

    m = re.search(rf"^{re.escape(target)}:[^\n]*\n((?:\t[^\n]*\n|\n)+)", _MAKEFILE, re.M)
    assert m, target
    return m.group(0)


def test_makefile_owner_context_and_preflight():
    assert '-c stageOwnerRegion=$$sor' in _MAKEFILE
    assert _MAKEFILE.count("^CMS_STAGE_OWNER_REGION=//p") == 1
    assert _recipe("phase-foundation").startswith("phase-foundation: stage-owner-check ")


def test_makefile_analytics_deploy_skips_in_consumer_region():
    body = _recipe("deploy-fleet-intelligence-analytics")
    assert 'role=$(STAGE_OWNER_ROLE_CMD); if [ "$$role" = owner ]; then' in body
    assert 'elif [ "$$role" = consumer ]; then' in body and "exit 1; fi" in body  # anything else fails closed
    assert "_deploy-fleet-intelligence-analytics" in body
    assert "cdk deploy" not in body
    assert "cdk deploy cms-$(DEPLOYMENT_STAGE)-ui-analytics" in _recipe("_deploy-fleet-intelligence-analytics")


@pytest.mark.parametrize("target", ["diff-stage-owner-stacks", "deploy-stage-owner-stacks",
                                    "release-stage-owner-stacks"])
def test_makefile_owner_only_targets_require_owner(target):
    assert "_require-stage-owner" in _recipe(target).split("\n", 1)[0]


def test_makefile_teardown_releases_after_confirmation():
    body = _recipe("tear-down-staging")
    assert body.index("destroy-staging") < body.index("release-stage-owner-stacks") < body.index("cdk destroy")
    assert "CONFIRM_STAGE=staging" in body


def test_makefile_release_needs_confirm_stage():
    """security c1 S3: release names the stage it turns protection off for."""
    body = _recipe("release-stage-owner-stacks")
    assert 'if [ "$(CONFIRM_STAGE)" != "$(DEPLOYMENT_STAGE)" ]; then' in body
    assert body.index("CONFIRM_STAGE") < body.index("stage_owner.py release")


@pytest.mark.parametrize("owner_env,expect_rc0", [("us-west-2", False), (None, True)])
def test_makefile_require_owner_gate_runs(owner_env, expect_rc0):
    """Behavioural: `_require-stage-owner` refuses a consumer Region and passes the owner (no AWS call). Needs the
    Makefile's interpreter, `deployment/.venv/bin/python` (absent in the GitLab scripts-tests image)."""
    import os
    import subprocess

    if not (_DEPLOYMENT / ".venv" / "bin" / "python").exists():
        pytest.skip("deployment/.venv/bin/python not present")

    env = {k: v for k, v in os.environ.items() if k != "CMS_STAGE_OWNER_REGION"}
    args = ["make", "-s", "_require-stage-owner", "DEPLOYMENT_STAGE=p359nostage", "AWS_REGION=ap-northeast-1",
            "AWS_PROFILE=default"]
    if owner_env:
        args.append(f"CMS_STAGE_OWNER_REGION={owner_env}")
    proc = subprocess.run(args, cwd=_DEPLOYMENT, env=env, capture_output=True, text=True, timeout=120)
    assert (proc.returncode == 0) is expect_rc0, proc.stdout + proc.stderr
