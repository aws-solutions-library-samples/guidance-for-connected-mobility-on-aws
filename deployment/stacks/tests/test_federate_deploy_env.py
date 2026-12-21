"""Recipe guard: the deploy recipes hand cdk a secret id and version, never the Federate client secret.

issues/2026-12-08-federate-secret-in-ui-template/. `ui_stack.py` references the secret
(test_federate_template_reference.py); this file checks the two places that used to fetch
the secret's value and export it to `cdk`: the inline fetch in `make phase1` and
`scripts/load-federate-creds.sh` (used by every other recipe that synthesizes the UI stack).

Both run for real in a scratch copy of `deployment/` (real Makefile, real
`load-federate-creds.sh`), with fake `aws` and `cdk` on PATH. The fake secret's
`client_secret` is a canary; the fake `cdk` dumps its whole environment. No AWS call leaves the
machine. `phase1` runs with `-o build-ui` (no frontend build) and fails after `cdk` on the
post-deploy checks the sandbox lacks; only the `cdk` environment is asserted.

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_federate_deploy_env.py -v
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

_DEPLOYMENT = Path(__file__).resolve().parents[2]
_STAGE = "recipetest"
CANARY = "CANARYfederateSECRETvalue0123456789"
VERSION = "00000000-0000-4000-8000-0000000000fe"

_FAKE_AWS = r"""#!/bin/bash
echo "aws $*" >> "$FAKE_LOG_DIR/aws.log"
case "$1 $2" in
  "configure list-profiles") echo default; exit 0;;
  "configure get") echo us-west-2; exit 0;;
  "secretsmanager get-secret-value")
    case "$*" in
      *"{s:SecretString,v:VersionId}"*) ;;
      *) echo "UNEXPECTED get-secret-value query: $*" >&2; exit 98;;
    esac
    [ -e "$(dirname "$0")/aws-fail" ] && { echo "AccessDeniedException" >&2; exit 254; }
    # From a file, not an env var: cdk inherits the environment, and its dump is scanned.
    cat "$(dirname "$0")/secret-value.json"
    exit 0;;
  "sts get-caller-identity") echo 123456789012; exit 0;;
esac
echo "UNHANDLED aws $*" >&2; exit 99
"""

_FAKE_CDK = r"""#!/bin/bash
n=$(ls "$FAKE_LOG_DIR" | grep -c '^cdk-env')
echo "cdk $*" > "$FAKE_LOG_DIR/cdk-env.$n"
env >> "$FAKE_LOG_DIR/cdk-env.$n"
"""


def _write_exec(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture(scope="module")
def sandbox(tmp_path_factory) -> Path:
    if shutil.which("make") is None:
        pytest.skip("make not available")
    root = tmp_path_factory.mktemp("federate-deploy-env")
    dep = root / "deployment"
    (dep / "config").mkdir(parents=True)
    (dep / "scripts").mkdir()
    (dep / ".venv" / "bin").mkdir(parents=True)
    shutil.copy(_DEPLOYMENT / "Makefile", dep / "Makefile")
    shutil.copy(_DEPLOYMENT / "scripts" / "load-federate-creds.sh", dep / "scripts" / "load-federate-creds.sh")
    (dep / ".venv" / "bin" / "activate").write_text("# stub\n")
    (dep / "config" / f"{_STAGE}.env").write_text(
        "FEDERATE_OIDC_SECRET_ID=fake-secret\nCLIENT_EXTRA_IDPS=AmazonFederate\n"
    )
    bin_dir = root / "bin"
    bin_dir.mkdir()
    _write_exec(bin_dir / "aws", _FAKE_AWS)
    _write_exec(bin_dir / "cdk", _FAKE_CDK)
    inner = json.dumps({"client_id": "x", "client_secret": CANARY, "oidc_issuer": "https://example.invalid"})
    (bin_dir / "secret-value.json").write_text(json.dumps({"s": inner, "v": VERSION}) + "\n")
    return root


def _run_make(sandbox: Path, *make_args: str, extra_env: dict | None = None):
    logs = sandbox / "logs"
    if logs.exists():
        shutil.rmtree(logs)
    logs.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FAKE_", "FEDERATE_"))}
    env.update(extra_env or {})
    env["PATH"] = f"{sandbox / 'bin'}{os.pathsep}{env.get('PATH', '')}"
    env["FAKE_LOG_DIR"] = str(logs)
    proc = subprocess.run(
        ["make", "--no-print-directory", *make_args, f"DEPLOYMENT_STAGE={_STAGE}",
         "AWS_PROFILE=default", "AWS_REGION=us-west-2"],
        cwd=sandbox / "deployment", env=env, capture_output=True, text=True, timeout=300,
    )
    envs = []
    for f in sorted(logs.glob("cdk-env.*")):
        lines = f.read_text().splitlines()
        parsed = dict(ln.split("=", 1) for ln in lines[1:] if "=" in ln)
        parsed["__argv__"] = lines[0]
        parsed["__raw__"] = f.read_text()
        envs.append(parsed)
    assert CANARY not in proc.stdout + proc.stderr, "a recipe printed the client secret"
    return proc, envs


def _cdk_envs(sandbox: Path, *make_args: str, extra_env: dict | None = None) -> list[dict]:
    proc, envs = _run_make(sandbox, *make_args, extra_env=extra_env)
    assert envs, f"cdk never ran:\n{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}"
    return envs


def _assert_reference_only(cdk_env: dict) -> None:
    assert CANARY not in cdk_env["__raw__"], "the client secret reached cdk's environment"
    assert cdk_env.get("FEDERATE_CLIENT_SECRET", "") == ""
    assert cdk_env.get("FEDERATE_CLIENT_ID") == "x"
    assert cdk_env.get("FEDERATE_OIDC_SECRET_ID") == "fake-secret"
    assert cdk_env.get("FEDERATE_OIDC_SECRET_VERSION_ID") == VERSION


def test_phase1_passes_the_reference_inputs_not_the_secret(sandbox):
    """Also with a stale FEDERATE_CLIENT_SECRET in the operator's shell: phase1 blanks it."""
    envs = _cdk_envs(
        sandbox, "-o", "build-ui", "phase1", extra_env={"FEDERATE_CLIENT_SECRET": CANARY}
    )
    deploys = [e for e in envs if e["__argv__"].startswith(f"cdk deploy cms-{_STAGE}-storage")]
    assert len(deploys) == 1, [e["__argv__"] for e in envs]
    _assert_reference_only(deploys[0])


def test_load_federate_creds_recipe_drops_a_stale_secret(sandbox):
    """A shell still holding FEDERATE_CLIENT_SECRET from the old script must not pass it on."""
    envs = _cdk_envs(
        sandbox, "deploy-campaign-status", extra_env={"FEDERATE_CLIENT_SECRET": CANARY}
    )
    assert len(envs) == 1, [e["__argv__"] for e in envs]
    _assert_reference_only(envs[0])


# The refusal gates in front of the 2026-08-11 outage class: an unreadable or incomplete
# secret must stop the recipe before cdk runs (ui_stack.py would otherwise synthesize no IdP).
_BROKEN_SECRETS = {
    "aws-error": None,
    "no-client-secret": {"s": json.dumps({"client_id": "x", "oidc_issuer": "https://example.invalid"}), "v": VERSION},
    "no-client-id": {"s": json.dumps({"client_secret": CANARY}), "v": VERSION},
    "no-version": {"s": json.dumps({"client_id": "x", "client_secret": CANARY})},
}


@pytest.mark.parametrize("recipe", [("-o", "build-ui", "phase1"), ("deploy-campaign-status",)],
                         ids=["phase1", "load-federate-creds"])
@pytest.mark.parametrize("case", sorted(_BROKEN_SECRETS))
def test_unreadable_or_incomplete_secret_stops_before_cdk(sandbox, recipe, case):
    bin_dir = sandbox / "bin"
    good = (bin_dir / "secret-value.json").read_text()
    broken = _BROKEN_SECRETS[case]
    try:
        if broken is None:
            (bin_dir / "aws-fail").write_text("")
        else:
            (bin_dir / "secret-value.json").write_text(json.dumps(broken) + "\n")
        proc, envs = _run_make(sandbox, *recipe)
    finally:
        (bin_dir / "secret-value.json").write_text(good)
        (bin_dir / "aws-fail").unlink(missing_ok=True)
    assert proc.returncode != 0, "the recipe went on with an unusable Federate secret"
    assert envs == [], "cdk ran with an unusable Federate secret"
    assert "Refusing" in proc.stdout + proc.stderr, (proc.stdout + proc.stderr)[-1500:]


def test_script_exports_the_secret_id_and_issuer_for_cdk(sandbox):
    """A caller that set FEDERATE_OIDC_SECRET_ID as a plain shell variable still hands it to cdk."""
    script = sandbox / "deployment" / "scripts" / "load-federate-creds.sh"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FAKE_", "FEDERATE_"))}
    env.update(PATH=f"{sandbox / 'bin'}{os.pathsep}{env.get('PATH', '')}",
               FAKE_LOG_DIR=str(sandbox), AWS_REGION="us-west-2")
    proc = subprocess.run(
        ["/bin/bash", "-c", f"FEDERATE_OIDC_SECRET_ID=fake-secret; . '{script}' >/dev/null && env"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr[-1500:]
    child = dict(ln.split("=", 1) for ln in proc.stdout.splitlines() if "=" in ln)
    assert child.get("FEDERATE_OIDC_SECRET_ID") == "fake-secret"
    assert child.get("FEDERATE_ISSUER") == "https://example.invalid"
    assert CANARY not in proc.stdout
