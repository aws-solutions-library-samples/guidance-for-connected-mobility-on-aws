# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``make deploy-all`` deploys ``cms-{stage}-campaign-status`` before the stacks that use its table.

Issue 2026-12-06-campaign-status-stack-not-in-deploy-all: FWE parity 2c added the stack, but no phase deployed it and
no stack depends on it, so a clean deploy left the data-processing API answering 503 and campaign sync writing to a
table that didn't exist.

The recipe runs for real in a scratch copy of ``deployment/`` (real Makefile, real ``load-federate-creds.sh``) with
``aws`` and ``cdk`` stubs on PATH that only log, as ``test_fwe_lake_make_recipe.py`` does. No AWS call leaves the
machine.

Mutants tried (prompt 34): ``deploy-campaign-status`` removed from ``phase-foundation`` → the order test fails;
``"campaign-status"`` removed from ``teardown_region_force.TIERS`` → the teardown test fails;
``--exclusively`` dropped from the recipe → the recipe test fails; the stage-file preamble dropped → the recipe test
fails (the stub cdk sees no stage variable).
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

_DEPLOYMENT = Path(__file__).resolve().parents[2]
_STAGE = "recipetest"

_FAKE_AWS = r"""#!/bin/bash
echo "aws $*" >> "$FAKE_LOG_DIR/aws.log"
case "$1 $2" in
  "configure list-profiles") echo default; exit 0;;
  "configure get") echo us-west-2; exit 0;;
  "secretsmanager get-secret-value") echo '{"s": "{\"client_id\":\"x\",\"client_secret\":\"y\",\"oidc_issuer\":\"https://example.invalid\"}", "v": "00000000-0000-4000-8000-000000000001"}'; exit 0;;
  "sts get-caller-identity") echo 123456789012; exit 0;;
esac
echo "UNHANDLED aws $*" >&2; exit 99
"""

_FAKE_CDK = r"""#!/bin/bash
echo "cdk $* | STAGE_FILE_VAR=${RECIPETEST_MARKER:-} FEDERATE_CLIENT_ID=${FEDERATE_CLIENT_ID:-}" >> "$FAKE_LOG_DIR/cdk.log"
"""


def _write_exec(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture(scope="module")
def sandbox(tmp_path_factory) -> Path:
    if shutil.which("make") is None:
        pytest.skip("make not available")
    root = tmp_path_factory.mktemp("campaign-status-recipe")
    dep = root / "deployment"
    (dep / "config").mkdir(parents=True)
    (dep / "scripts").mkdir()
    (dep / ".venv" / "bin").mkdir(parents=True)
    shutil.copy(_DEPLOYMENT / "Makefile", dep / "Makefile")
    shutil.copy(_DEPLOYMENT / "scripts" / "load-federate-creds.sh", dep / "scripts" / "load-federate-creds.sh")
    (dep / ".venv" / "bin" / "activate").write_text("# stub\n")
    # deploy-fleet-intelligence-analytics runs `.venv/bin/python scripts/stage_owner.py role` under `make -n` too;
    # without this stub the deploy-all tests can't run (issue 2026-12-16-teardown-deletes-ui-with-its-importer, S1).
    py = dep / ".venv" / "bin" / "python"
    py.write_text("#!/bin/sh\necho owner\n")
    py.chmod(0o755)
    (dep / "config" / f"{_STAGE}.env").write_text("FEDERATE_OIDC_SECRET_ID=fake-secret\nRECIPETEST_MARKER=loaded\n")
    bin_dir = root / "bin"
    bin_dir.mkdir()
    _write_exec(bin_dir / "aws", _FAKE_AWS)
    _write_exec(bin_dir / "cdk", _FAKE_CDK)
    return root


def _make(sandbox: Path, *args: str) -> tuple[subprocess.CompletedProcess, str]:
    logs = sandbox / "logs"
    if logs.exists():
        shutil.rmtree(logs)
    logs.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FAKE_", "FEDERATE_", "RECIPETEST_"))}
    env["PATH"] = f"{sandbox / 'bin'}{os.pathsep}{env.get('PATH', '')}"
    env["FAKE_LOG_DIR"] = str(logs)
    proc = subprocess.run(
        ["make", "--no-print-directory", *args, f"DEPLOYMENT_STAGE={_STAGE}", "AWS_PROFILE=default",
         "AWS_REGION=us-west-2"],
        cwd=sandbox / "deployment", env=env, capture_output=True, text=True, timeout=180,
    )
    cdk_log = (logs / "cdk.log").read_text() if (logs / "cdk.log").exists() else ""
    return proc, cdk_log


def test_recipe_deploys_only_the_campaign_status_stack(sandbox):
    proc, cdk = _make(sandbox, "deploy-campaign-status")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    lines = [ln for ln in cdk.splitlines() if ln.strip()]
    assert len(lines) == 1, cdk
    assert lines[0].startswith(f"cdk deploy cms-{_STAGE}-campaign-status --exclusively ")
    assert "--require-approval never --profile default" in lines[0]
    # The stage file and Federate creds were loaded (the whole app synths; the ui-stack guards need them).
    assert "STAGE_FILE_VAR=loaded" in lines[0] and "FEDERATE_CLIENT_ID=x" in lines[0]


def _stack_order(dry_run: str) -> list[str]:
    seen: list[str] = []
    # cdk_deploy_flink_checked.sh runs `cdk deploy <args after -->` once the Flink code check passes
    # (spec 2026-12-21-flink-code-pins), so it deploys the stacks named after its `--`.
    for m in re.finditer(rf"(?:cdk deploy|cdk_deploy_flink_checked\.sh(?: --check-stack \S+)+ --) "
                         rf"((?:cms-{_STAGE}-[a-z0-9-]+ ?)+)", dry_run):
        for stack in m.group(1).split():
            if stack not in seen:
                seen.append(stack)
    return seen


def test_deploy_all_deploys_campaign_status_before_its_readers_and_writer(sandbox):
    proc, _ = _make(sandbox, "-n", "deploy-all")
    assert proc.returncode == 0, proc.stderr[-2000:]
    order = _stack_order(proc.stdout)
    cs = f"cms-{_STAGE}-campaign-status"
    assert cs in order, order
    for later in (f"cms-{_STAGE}-data-processing", f"cms-{_STAGE}-fleetwise"):
        assert later in order, order
        assert order.index(cs) < order.index(later), order


# Stacks deploy-all creates that the clean-deploy teardown doesn't delete. eval-user joined TIERS (prompt 160).
# ui-analytics stays out on purpose: it is pinned to us-east-1 (stacks/fleet_intelligence_analytics_stack.py:76-92)
# and shared by every region's deploy of the stage, while teardown_region_force deletes in one region only, so a
# TIERS entry would either miss it (any other region) or delete the stage's shared copy (review cycle 1 W2).
# A new stack missing from TIERS fails the test.
_TEARDOWN_KNOWN_MISSING: set[str] = {"ui-analytics"}


def test_teardown_tiers_cover_every_stack_deploy_all_creates(sandbox):
    import sys
    sys.path.insert(0, str(_DEPLOYMENT / "scripts"))
    import teardown_region_force

    proc, _ = _make(sandbox, "-n", "deploy-all")
    assert proc.returncode == 0, proc.stderr[-2000:]
    deployed = {s[len(f"cms-{_STAGE}-"):] for s in _stack_order(proc.stdout)}
    torn_down = {s for tier in teardown_region_force.TIERS for s in tier}
    assert "campaign-status" in deployed
    assert deployed - torn_down <= _TEARDOWN_KNOWN_MISSING, deployed - torn_down  # eval-user is staging-only


# Each stack's teardown dependencies: the stacks it imports from or was ordered after, which must still exist while
# it is deleted, so it must sit in an earlier tier than each of them.
#   eval-user → ui: Fn.import_value of cms-<stage>-ui-user-pool-id / -user-pool-client-id
#     (stacks/eval_user_stack.py:40-41) and eval_user_stack.add_dependency(ui_stack) (app.py:241).
#   data-processing → ui: Fn.import_value of cms-<stage>-ui-user-pool-arn (stacks/data_processing_stack.py:487) and
#     cms-<stage>-ui-cs-portal-client-id (:395), and data_processing_stack.add_dependency(ui_stack) (app.py)
#     (issue 2026-12-16-teardown-deletes-ui-with-its-importer).
#   ota → fleetwise, flink, telemetry-integration, ui, msk: Fn.import_value in stacks/ota_stack.py (iot endpoint,
#     Flink JAR bucket/key, telemetry bootstrap servers and VPC destination, user pool ARN/client, MSK secret) and
#     ota_stack.add_dependency(ui_stack) (app.py). Deployed by make deploy-ota, not deploy-all (spec
#     2026-12-16-teardown-safety-and-cdk-lock).
_TEARDOWN_DEPENDS_ON = {
    "eval-user": ("ui",),
    "data-processing": ("ui",),
    "ota": ("fleetwise", "flink", "telemetry-integration", "ui", "msk"),
}


def test_teardown_tiers_delete_eval_user_before_ui_and_skip_ui_analytics():
    import sys
    sys.path.insert(0, str(_DEPLOYMENT / "scripts"))
    import teardown_region_force

    tier_of = {s: i for i, tier in enumerate(teardown_region_force.TIERS) for s in tier}
    for stack, deps in _TEARDOWN_DEPENDS_ON.items():
        assert stack in tier_of, f"{stack} missing from TIERS"
        for dep in deps:
            assert dep in tier_of, f"{dep} missing from TIERS"
            assert tier_of[stack] < tier_of[dep], (stack, tier_of[stack], dep, tier_of[dep])
    # ui-analytics is us-east-1-pinned and shared across regions: a single-region teardown must not list it.
    assert "ui-analytics" not in tier_of, tier_of
