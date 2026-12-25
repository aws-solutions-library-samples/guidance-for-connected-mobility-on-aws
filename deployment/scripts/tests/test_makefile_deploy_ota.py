# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""`make deploy-ota` / `make diff-ota` pins (prompt 357).

Until prompt 357 nothing deployed `cms-<stage>-ota` or `cms-<stage>-ota-detection-global`; the README and the SDV
guide said to run a raw `cdk deploy` with the `-c` values copied from another target. These tests pin what makes the
target safe to run, from `make -n` output (nothing executes, no AWS call):

* both stacks in ONE `cdk deploy`, with `--exclusively`, run through `scripts/cdk_deploy_flink_checked.sh
  --check-stack cms-<stage>-ota --` (p461: the wrapper synthesizes, runs the Flink code check, then
  `cdk deploy --app <assembly> <the same arguments>`; its own tests are scripts/test_cdk_deploy_flink_checked.py), so
  the "cdk deploy line" below is the wrapper's line and its arguments are the ones after ` -- ` (a narrow deploy that reaches cms-<stage>-ui without its
  context drops the pool-level IdP: issue 2026-06-16-cms-sim-deploy-pulled-dependency-stacks and the 2026-08-11
  outage);
* the stage env file and `load-federate-creds.sh` in the SAME shell command as `cdk` (synth runs the ui-stack
  provisioning guards; a split command gives them nothing);
* `GUARD_CTX_FLAGS` expanded on the line (the guards' context, and the portal origin OtaStack uses for CORS);
* `OTA_CRITICAL_EVENTS` (default false) and `OTA_CTX_FLAGS` threaded through to `cdk`, in that order;
* the MSK placement (cluster ARN, VPC, security group, private subnets) read from the `cms-<stage>-msk` outputs and
  exported in the `cdk` shell, failing on an empty value: without it app.py builds the in-app MSK stack and OtaStack
  imports its outputs, unlike the live stack (review p357 c1 Critical);
* the three SSM parameters checked before `cdk` runs, the check is a read (`get-parameter`), and only
  `ParameterNotFound` is reported as "not found";
* `diff-ota` runs `cdk diff --method=template --no-change-set` and never `cdk deploy`.

Run:  cd deployment && .venv/bin/python -m pytest scripts/tests/test_makefile_deploy_ota.py -q
"""
from __future__ import annotations

import os
import re
import subprocess

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_DEPLOYMENT_DIR = os.path.abspath(os.path.join(_HERE, "../.."))
_STACKS = ("cms-staging-ota", "cms-staging-ota-detection-global")


def _dry_run(target: str, *extra: str) -> str:
    env = dict(os.environ)
    # Unset real credentials so `make -n` can never reach AWS.
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
              "AWS_PROFILE", "AWS_DEFAULT_PROFILE", "OTA_CTX_FLAGS"):
        env.pop(k, None)
    result = subprocess.run(
        ["make", "-n", "--no-print-directory", "-C", _DEPLOYMENT_DIR, target,
         "DEPLOYMENT_STAGE=staging", "AWS_REGION=us-west-2", "AWS_PROFILE=x", *extra],
        capture_output=True, text=True, env=env, timeout=180,
    )
    assert result.returncode == 0, (
        f"make -n {target} exited {result.returncode}:\nstdout: {result.stdout[-1500:]}\n"
        f"stderr: {result.stderr[-800:]}"
    )
    return result.stdout


def _logical_commands(rendered: str) -> list[str]:
    """Join backslash-continued lines of `make -n` output into one string per shell command."""
    out, cur = [], []
    for line in rendered.splitlines():
        cur.append(line)
        if not line.endswith("\\"):
            out.append("\n".join(cur))
            cur = []
    if cur:
        out.append("\n".join(cur))
    return out


# deploy-ota's deploy runs through the Flink code-check wrapper (p461, `75fed819b`); diff-ota runs `cdk diff` directly.
# Only cms-<stage>-ota is code-checked: cms-<stage>-ota-detection-global owns no Flink app (only alarms on them). If
# that stack gains a Flink app, the recipe needs a second --check-stack and this pin changes with it.
_WRAPPER = "bash scripts/cdk_deploy_flink_checked.sh --check-stack cms-staging-ota -- "
_ANY_DEPLOY = re.compile(r"\bcdk deploy\b|cdk_deploy_flink_checked\.sh")


def _verb_re(verb: str) -> re.Pattern:
    return _ANY_DEPLOY if verb == "deploy" else re.compile(rf"\bcdk {verb}\b")


def _cdk_command(rendered: str, verb: str) -> str:
    cmds = [c for c in _logical_commands(rendered) if _verb_re(verb).search(c)]
    assert len(cmds) == 1, f"expected exactly one logical command running `cdk {verb}`, got {len(cmds)}"
    return cmds[0]


def _cdk_line(cmd: str, verb: str) -> str:
    lines = [ln for ln in cmd.splitlines() if _verb_re(verb).search(ln)]
    assert len(lines) == 1
    if verb == "deploy":
        assert _WRAPPER in lines[0] and not re.search(r"\bcdk deploy\b", lines[0]), (
            f"deploy-ota must deploy through the Flink code-check wrapper for cms-staging-ota: {lines[0][:160]!r}")
    return lines[0]


def _verb_at(text: str, verb: str) -> int:
    m = _verb_re(verb).search(text)
    assert m, f"no `cdk {verb}` in the text"
    return m.start()


def _stacks(line: str, verb: str) -> list[str]:
    """The stack arguments: after the wrapper's ` -- ` for deploy, after `cdk diff` for diff; up to the first flag."""
    rest = line.split(_WRAPPER, 1)[1] if verb == "deploy" else line.split(f"cdk {verb}", 1)[1]
    return rest.split("--", 1)[0].split()


@pytest.fixture(scope="module")
def deploy_out() -> str:
    return _dry_run("deploy-ota")


def _role_line(cmd: str) -> str:
    lines = [ln for ln in cmd.splitlines() if "ota_role=$(" in ln]
    assert len(lines) == 1, "no stage-owner role lookup in the cdk command"
    return lines[0]


def test_deploys_the_role_stacks_exclusively_in_one_call(deploy_out: str) -> None:
    cmd = _cdk_command(deploy_out, "deploy")
    line = _cdk_line(cmd, "deploy")
    stacks = _stacks(line, "deploy")
    assert stacks == ["$ota_stacks"], f"cdk deploy names {stacks}, expected the role-derived $ota_stacks"
    role = _role_line(cmd)
    assert f'owner) ota_stacks="{" ".join(_STACKS)}";;' in role
    assert 'consumer) ota_stacks="cms-staging-ota";' in role
    assert cmd.index("ota_role=$(") < _verb_at(cmd, "deploy")
    assert " --exclusively " in f" {line} ", "deploy-ota must pass --exclusively"
    assert "--require-approval never" in line


def test_env_file_and_federate_creds_share_the_cdk_shell(deploy_out: str) -> None:
    cmd = _cdk_command(deploy_out, "deploy")
    # The first line of the cdk command must source the env file (the role lookup's own $(...) subshell also
    # sources it, so a substring check would pass on a split command).
    first = cmd.lstrip().splitlines()[0].strip()
    assert first.startswith("set -a; [ -f config/staging.env ] && . config/staging.env; set +a;"), (
        f"stage env file is not sourced at the start of the cdk deploy command: {first[:120]!r}")
    assert ". scripts/load-federate-creds.sh" in cmd, "Federate creds are not loaded in the cdk deploy command"
    assert ". .venv/bin/activate" in cmd
    assert "DEPLOYMENT_STAGE=staging" in cmd


def test_guard_ctx_flags_are_expanded_on_the_cdk_line(deploy_out: str) -> None:
    line = _cdk_line(_cdk_command(deploy_out, "deploy"), "deploy")
    # GUARD_CTX_FLAGS always carries geofencesWritePolicy, and on staging the portal origin OtaStack's CORS uses.
    assert "-c geofencesWritePolicy=" in line, "GUARD_CTX_FLAGS is missing from the cdk deploy line"
    assert "-c connectedServicesUiCallbackOrigin=" in line, (
        "connectedServicesUiCallbackOrigin missing: OtaStack would deploy with no CORS origin for the portal")


def test_ota_ctx_flags_reach_cdk() -> None:
    out = _dry_run("deploy-ota", "OTA_CTX_FLAGS=-c otaAdminSelfApproval=false")
    line = _cdk_line(_cdk_command(out, "deploy"), "deploy")
    assert "-c otaAdminSelfApproval=false" in line, "OTA_CTX_FLAGS does not reach cdk deploy"


def test_no_ota_ctx_flags_by_default(deploy_out: str) -> None:
    line = _cdk_line(_cdk_command(deploy_out, "deploy"), "deploy")
    assert "otaAdminSelfApproval" not in line
    assert "-c otaCriticalEvents=${OTA_CRITICAL_EVENTS:-false}" in line, "critical events must default to false"


def test_ota_critical_events_comes_before_ota_ctx_flags() -> None:
    line = _cdk_line(_cdk_command(_dry_run("deploy-ota", "OTA_CTX_FLAGS=-c otaCriticalEvents=true"), "deploy"), "deploy")
    assert line.index("-c otaCriticalEvents=${OTA_CRITICAL_EVENTS:-false}") < line.index("-c otaCriticalEvents=true"), (
        "OTA_CTX_FLAGS must come last so it can override (CDK -c is last-wins)")


def test_ssm_parameters_checked_read_only_before_cdk(deploy_out: str) -> None:
    ssm_at = deploy_out.find("aws ssm get-parameter")
    cdk_at = _verb_at(deploy_out, "deploy")
    assert ssm_at != -1, "deploy-ota does not check its SSM parameters"
    assert ssm_at < cdk_at, "the SSM check must run before cdk deploy"
    for pair in ("/cms/staging/ota/gate-config us-west-2",
                 "/cms/staging/ota/alarm-email us-west-2",
                 "/cms/staging/ota/alarm-email us-east-1"):
        assert pair in deploy_out, f"SSM check does not cover {pair!r}"
    pre = deploy_out[:cdk_at]
    for verb in ("put-parameter", "delete-parameter"):
        assert verb not in pre
    assert "exit 1" in pre, "a missing parameter must stop the target"


@pytest.fixture(scope="module")
def diff_out() -> str:
    return _dry_run("diff-ota")


def test_diff_ota_writes_nothing(diff_out: str) -> None:
    assert not _ANY_DEPLOY.search(diff_out), "diff-ota must never run cdk deploy (directly or through the wrapper)"
    cmd = _cdk_command(diff_out, "diff")
    line = _cdk_line(cmd, "diff")
    stacks = _stacks(line, "diff")
    assert stacks == ["$ota_stacks"]
    assert f'owner) ota_stacks="{" ".join(_STACKS)}";;' in _role_line(cmd)
    for flag in ("--exclusively", "--method=template", "--no-change-set", "-c geofencesWritePolicy="):
        assert flag in line, f"diff-ota is missing {flag}"


_MSK_KEYS = {"MSKClusterArn": "MSK_CLUSTER_ARN", "MSKVpcId": "MSK_VPC_ID",
             "MSKSecurityGroupId": "MSK_SECURITY_GROUP_ID", "MSKPrivateSubnetIds": "MSK_SUBNET_IDS"}


@pytest.mark.parametrize("target,verb", [("deploy-ota", "deploy"), ("diff-ota", "diff")])
def test_msk_placement_exported_in_the_cdk_shell(target: str, verb: str) -> None:
    cmd = _cdk_command(_dry_run(target), verb)
    loop = [ln for ln in cmd.splitlines() if "for k in MSKClusterArn:" in ln]
    assert len(loop) == 1, f"{target}: no MSK placement loop in the cdk {verb} command"
    words = loop[0].split("for k in ", 1)[1].split(";")[0].split()  # the `A:B C:D ...` list
    assert dict(w.split(":", 1) for w in words) == _MSK_KEYS, f"{target}: MSK keys {words}"
    assert "--stack-name cms-staging-msk --region us-west-2" in loop[0]
    assert 'export "${k#*:}=$v"' in loop[0], f"{target}: MSK values are not exported"
    assert '""|None)' in loop[0] and "exit 1" in loop[0], f"{target}: an empty MSK output must stop the target"
    assert "Could not read cms-staging-msk" in loop[0], f"{target}: a failed MSK read must print the CLI error"
    assert cmd.index("for k in MSKClusterArn:") < _verb_at(cmd, verb)


def _msk_loop_script() -> str:
    cmd = _cdk_command(_dry_run("diff-ota"), "diff")
    line = [ln for ln in cmd.splitlines() if "for k in MSKClusterArn:" in ln][0].strip()
    return line.rstrip("\\").rstrip().rstrip(";") + '\necho "ARN=$MSK_CLUSTER_ARN|VPC=$MSK_VPC_ID|SG=$MSK_SECURITY_GROUP_ID|SUB=$MSK_SUBNET_IDS"\n'


def _run_with_stub(tmp_path, stub_body: str):
    stub = tmp_path / "aws"
    stub.write_text("#!/bin/sh\n" + stub_body)
    stub.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    return subprocess.run(["sh", "-c", _msk_loop_script()], capture_output=True, text=True, env=env, timeout=60)


def test_msk_loop_keeps_stderr_out_of_the_values(tmp_path) -> None:
    """A CLI warning on stderr with exit 0 must not become part of an exported ARN (review p357 c3 W1)."""
    r = _run_with_stub(tmp_path, 'echo "WARNING: noisy cli" >&2\necho "value-for-$(echo "$*" | sed -E "s/.*OutputKey==\'([A-Za-z]+)\'.*/\\1/")"\n')
    assert r.returncode == 0, r.stderr
    assert "ARN=value-for-MSKClusterArn|VPC=value-for-MSKVpcId|SG=value-for-MSKSecurityGroupId|SUB=value-for-MSKPrivateSubnetIds" in r.stdout, r.stdout
    assert "WARNING" not in r.stdout


def test_msk_loop_stops_and_prints_the_cli_error(tmp_path) -> None:
    r = _run_with_stub(tmp_path, 'echo "An error occurred (ExpiredToken)" >&2\nexit 254\n')
    assert r.returncode == 1 and "ARN=" not in r.stdout
    assert "Could not read cms-staging-msk in us-west-2: An error occurred (ExpiredToken)" in r.stderr


def test_msk_loop_stops_on_an_empty_output(tmp_path) -> None:
    r = _run_with_stub(tmp_path, 'echo None\n')
    assert r.returncode == 1 and "ARN=" not in r.stdout
    assert "output MSKClusterArn not found" in r.stderr


def test_ssm_check_reports_only_parameter_not_found_as_missing(deploy_out: str) -> None:
    pre = deploy_out[:_verb_at(deploy_out, "deploy")]
    assert "*ParameterNotFound*)" in pre and "not found in" in pre
    assert "Could not read SSM parameter" in pre, "other SSM errors must be printed, not reported as missing"


@pytest.mark.parametrize("target", ["deploy-ota", "diff-ota"])
def test_effective_ota_ctx_flags_are_printed(target: str) -> None:
    """A lever left exported (e.g. otaAdminSelfApproval=false) must be visible (security review p357 c1 S1)."""
    assert 'echo "   OTA_CTX_FLAGS: (none)"' in _dry_run(target)
    out = _dry_run(target, "OTA_CTX_FLAGS=-c otaAdminSelfApproval=false")
    assert 'echo "   OTA_CTX_FLAGS: -c otaAdminSelfApproval=false"' in out


@pytest.mark.parametrize("target", ["deploy-ota", "diff-ota"])
def test_stage_owner_check_is_a_prerequisite(target: str) -> None:
    out = _dry_run(target)
    check = out.find("scripts/stage_owner.py check")
    assert check != -1 and check < out.find("ota_role=$("), f"{target} must run stage-owner-check first"


def _run_role(tmp_path, role_output: str, exit_code: int = 0):
    """Run the rendered role lookup with a stub .venv/bin/python that prints `role_output`."""
    cmd = _cdk_command(_dry_run("diff-ota"), "diff")
    snippet = _role_line(cmd).strip().rstrip("\\").rstrip().rstrip(";")
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    py = tmp_path / ".venv" / "bin" / "python"
    py.write_text(f"#!/bin/sh\necho {role_output}\nexit {exit_code}\n")
    py.chmod(0o755)
    return subprocess.run(["sh", "-c", snippet + '\necho "STACKS=$ota_stacks"\n'], cwd=tmp_path,
                          capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"}, timeout=60)


def test_owner_region_deploys_both_stacks(tmp_path) -> None:
    r = _run_role(tmp_path, "owner")
    assert r.returncode == 0 and f"STACKS={' '.join(_STACKS)}" in r.stdout, r.stdout + r.stderr


def test_consumer_region_deploys_only_the_ota_stack(tmp_path) -> None:
    r = _run_role(tmp_path, "consumer")
    assert r.returncode == 0 and "STACKS=cms-staging-ota\n" in r.stdout, r.stdout + r.stderr


def test_unknown_role_stops(tmp_path) -> None:
    r = _run_role(tmp_path, "garbage")
    assert r.returncode == 1 and "STACKS=" not in r.stdout and "expected owner or consumer" in r.stderr


@pytest.mark.parametrize("target", ["deploy-ota", "diff-ota"])
def test_stacks_and_critical_events_are_printed(target: str) -> None:
    """review p357 c6 S1: the operator sees which stacks and which critical-events default the command uses."""
    cmd = _cdk_command(_dry_run(target), target.split("-")[0])
    assert 'echo "   stacks: $ota_stacks; otaCriticalEvents=${OTA_CRITICAL_EVENTS:-false}"' in cmd
