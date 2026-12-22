"""modules/flink/build.sh runs Maven with AWS_RETRY_MODE=standard and no AWS_MAX_ATTEMPTS (prompt 358).

Issue: issues/2026-12-15-clean-deploy-flink-build-fails-under-adaptive-retry/.
config/clean-deploy.env exports AWS_RETRY_MODE=adaptive; under it the Java SDK's
DynamoDbRetryPolicy resolves ADAPTIVE_V2 and every DynamoDbClient build in the
Flink tests throws, so a fresh clone stopped at build_flink_jar and (second
entry point) at `make phase4` inside deploy-all. Both call build.sh, so the
fix and this test sit there.

The test runs the real build.sh against a stub `mvn` that records the
environment it was started with.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_BUILD = _REPO / "modules" / "flink" / "build.sh"
_MAKEFILE = _REPO / "deployment" / "Makefile"
_HARNESS = _REPO / "deployment" / "scripts" / "run_clean_deploy_test.sh"


def _run_build(tmp_path: Path, extra_env: dict[str, str]) -> list[str]:
    flink = tmp_path / "modules" / "flink"
    (tmp_path / "modules" / "fwe-decode").mkdir(parents=True)
    flink.mkdir(parents=True)
    shutil.copy2(_BUILD, flink / "build.sh")
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    record = tmp_path / "mvn-env.txt"
    (stub_bin / "mvn").write_text(
        "#!/bin/sh\n"
        f'printf "%s|%s|%s\\n" "$*" "${{AWS_RETRY_MODE-unset}}" "${{AWS_MAX_ATTEMPTS-unset}}" >> "{record}"\n'
        'case "$*" in *package*) mkdir -p target && : > target/cms-telemetry-processor-1.0.0.jar ;; esac\n',
        encoding="utf-8",
    )
    (stub_bin / "mvn").chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("AWS_RETRY_MODE", "AWS_MAX_ATTEMPTS")}
    env.update({**extra_env, "PATH": f"{stub_bin}:{os.environ['PATH']}", "JAVA_HOME": "/nonexistent"})
    subprocess.run(["bash", "./build.sh"], cwd=flink, env=env, check=True, capture_output=True, text=True)
    return record.read_text(encoding="utf-8").splitlines()


def test_every_mvn_call_runs_with_standard_retry_and_no_max_attempts(tmp_path):
    lines = _run_build(tmp_path, {"AWS_RETRY_MODE": "adaptive", "AWS_MAX_ATTEMPTS": "10"})
    assert len(lines) >= 3, lines  # fwe-decode install, clean, package
    for line in lines:
        _args, mode, attempts = line.split("|")
        assert mode == "standard", line
        assert attempts == "unset", line


def test_standard_is_exported_even_when_the_caller_sets_nothing(tmp_path):
    """An explicit, exported `standard` overrides a profile's retry_mode = adaptive."""
    for line in _run_build(tmp_path, {}):
        _args, mode, attempts = line.split("|")
        assert mode == "standard", line
        assert attempts == "unset", line


def test_both_maven_entry_points_go_through_build_sh():
    """The harness phase and `make phase4` must keep calling build.sh (not mvn directly)."""
    harness = _HARNESS.read_text(encoding="utf-8")
    assert "cd '${REPO_ROOT}/modules/flink' && ./build.sh" in harness
    mk = _MAKEFILE.read_text(encoding="utf-8")
    phase4 = mk[mk.index("\nphase4:"):]
    phase4 = phase4[: phase4.index("\n\n")]
    assert "cd ../modules/flink && ./build.sh" in phase4, phase4
