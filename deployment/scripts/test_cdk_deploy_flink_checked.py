"""cdk_deploy_flink_checked.sh and its Makefile wiring (spec 2026-12-21-flink-code-pins).

The wrapper is run from a temp copy with a fake `cdk` on PATH and a fake check (the `.venv/bin/python` it calls), so
these tests touch no AWS. Mutations recorded in decisions.md: drop the check line → a refusing check still deploys.
"""
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
MAKEFILE = HERE.parent / "Makefile"


def _exe(path: Path, body: str):
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.fixture
def rig(tmp_path):
    scripts = tmp_path / "deployment" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(HERE / "cdk_deploy_flink_checked.sh", scripts)
    (scripts / "flink_code_check.py").write_text("")  # the fake python ignores it
    venv = tmp_path / "deployment" / ".venv" / "bin"
    venv.mkdir(parents=True)
    log = tmp_path / "calls.log"
    _exe(venv / "python", f'echo "check $*" >> {log}; exit "${{FAKE_CHECK_RC:-0}}"\n')
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _exe(bindir / "cdk", f'echo "cdk $*" >> {log}\n')
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "CDK_DEFAULT_REGION": "us-west-2",
           "AWS_PROFILE": "p", "TMPDIR": str(tmp_path)}
    env.pop("AWS_REGION", None)
    return scripts / "cdk_deploy_flink_checked.sh", log, env


ARGS = ["--check-stack", "cms-s-flink", "--", "cms-s-flink", "--exclusively", "-c", "a=b",
        "--require-approval", "never", "--profile", "p"]


def _run(rig, args=ARGS, rc=0):
    script, log, env = rig
    env = {**env, "FAKE_CHECK_RC": str(rc)}
    p = subprocess.run(["bash", str(script), *args], env=env, capture_output=True, text=True)
    calls = log.read_text().splitlines() if log.exists() else []
    return p, calls


def test_passing_check_deploys_the_checked_assembly(rig):
    p, calls = _run(rig)
    assert p.returncode == 0, p.stderr
    assert [c.split()[0] for c in calls] == ["cdk", "check", "cdk"]
    synth, check, deploy = calls
    out = re.search(r"-o (\S+)", synth).group(1)
    assert "--require-approval" not in synth and "-c a=b" in synth and "cms-s-flink --exclusively" in synth
    assert f"--assembly {out} --stack cms-s-flink --region us-west-2 --profile p" in check
    assert deploy.startswith(f"cdk deploy --app {out} cms-s-flink --exclusively") and "--require-approval never" in deploy
    assert not Path(out).exists()  # temp assembly removed


def test_refusing_check_stops_before_deploy(rig):
    p, calls = _run(rig, rc=1)
    assert p.returncode == 1
    assert not any(c.startswith("cdk deploy") for c in calls)


def test_allow_change_is_passed(rig):
    script, log, env = rig
    env = {**env, "FLINK_ALLOW_CODE_CHANGE": "cms-s-flink-trip-processor"}
    subprocess.run(["bash", str(script), *ARGS], env=env, check=True, capture_output=True)
    assert "--allow-change cms-s-flink-trip-processor" in log.read_text()


@pytest.mark.parametrize("args", [["--", "x"], ["--check-stack", "s", "--"],
                                  ["--check-stack", "s", "--", "x", "--app", "y"], ["--check-stack"],
                                  ["--check-stack", "s", "--", "x", "-a", "y"], ["--check-stack", "s", "--", "x", "-a=y"],
                                  ["--check-stack", "s", "--", "--require-approval", "never"]])
def test_bad_usage(rig, args):
    p, calls = _run(rig, args)
    assert p.returncode == 2 and calls == []


@pytest.mark.parametrize("target,stack", [("phase4", "flink"), ("deploy-flink", "flink"),
                                          ("deploy-fleetwise", "fleetwise"), ("deploy-ota", "ota")])
def test_makefile_targets_deploy_through_the_check(target, stack):
    text = MAKEFILE.read_text()
    m = re.search(rf"^{re.escape(target)}:.*?(?=^\S)", text, re.S | re.M)
    assert m, target
    body = m.group(0)
    assert f"scripts/cdk_deploy_flink_checked.sh --check-stack cms-$(DEPLOYMENT_STAGE)-{stack} --" in body
    assert not re.search(r"^\s*cdk deploy ", body, re.M), f"{target} still has a bare cdk deploy"


def test_flink_cdk_sh_checks_before_deploy():
    """scripts/flink-cdk.sh (the Flink stack path that keeps the MSK imports) runs the check before `cdk deploy`."""
    text = (HERE / "flink-cdk.sh").read_text()
    deploy = re.search(r"^\s*deploy\)\s*(.*);;\s*$", text, re.M).group(1)
    assert deploy.split(";")[0].strip() == "check" and "cdk deploy --app \"$OUT\"" in deploy
    body = text[text.index("check() {"):text.index("\n}\n", text.index("check() {"))]
    assert re.search(r"^\s*\.venv/bin/python scripts/flink_code_check\.py --assembly \"\$OUT\"", body, re.M)
