"""cdk_lock_acquire counts only cdk processes in this checkout (issue 2026-12-15-clean-deploy-cdk-lock-refuses-other-checkouts).

Spec: .kiro/specs/2026-12-16-teardown-safety-and-cdk-lock/spec.md (part B). Starts stub processes named
"cdk deploy ..." (exec -a) in temp directories; no cdk, no AWS.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1]
_LIB = _SCRIPTS / "cdk_lock_lib.sh"
_HARNESS = _SCRIPTS / "run_clean_deploy_test.sh"


@pytest.fixture
def stub(tmp_path):
    procs = []

    def start(cwd: Path) -> int:
        cwd.mkdir(parents=True, exist_ok=True)
        p = subprocess.Popen(["bash", "-c", 'exec -a "cdk deploy p371-stub" sleep 120'], cwd=cwd)
        procs.append(p)
        for _ in range(50):  # wait until pgrep sees the renamed argv
            out = subprocess.run(["pgrep", "-f", "cdk deploy p371-stub"], capture_output=True, text=True).stdout
            if str(p.pid) in out.split():
                break
            time.sleep(0.1)
        return p.pid

    yield start
    for p in procs:
        p.kill()
        p.wait()


def _in_checkout(root: Path, override: str = "") -> list[str]:
    script = f'. "{_LIB}"\n{override}\ncdk_pids_in_checkout "$1"'
    out = subprocess.run(["bash", "-c", script, "bash", str(root)], capture_output=True, text=True, check=True).stdout
    # Only our stubs: other windows' real cdk processes are never under a pytest tmp_path.
    return [line for line in out.splitlines() if line]


def test_cdk_in_another_checkout_does_not_count(tmp_path, stub):
    root = tmp_path / "checkout"
    (root / "deployment").mkdir(parents=True)
    stub(tmp_path / "other-checkout" / "deployment")
    stub(tmp_path / "checkout2" / "deployment")  # shares the prefix "checkout": path boundary
    assert _in_checkout(root) == []


def test_cdk_in_this_checkout_counts_with_its_cwd(tmp_path, stub):
    root = tmp_path / "checkout"
    pid = stub(root / "deployment")
    lines = _in_checkout(root)
    assert len(lines) == 1 and lines[0].split()[0] == str(pid)
    assert lines[0].split()[1] == str((root / "deployment").resolve())


def test_checkout_given_through_a_symlink_still_matches(tmp_path, stub):
    root = tmp_path / "checkout"
    pid = stub(root / "deployment")
    link = tmp_path / "link-to-checkout"
    link.symlink_to(root)
    assert [line.split()[0] for line in _in_checkout(link)] == [str(pid)]


def test_unreadable_cwd_counts_fail_closed(tmp_path, stub):
    root = tmp_path / "checkout"
    root.mkdir()
    pid = stub(tmp_path / "elsewhere")
    assert f"{pid} ?" in _in_checkout(root, override="cdk_pid_cwd() { :; }")


def test_excluded_pid_is_skipped(tmp_path, stub):
    root = tmp_path / "checkout"
    pid = stub(root / "deployment")
    script = f'. "{_LIB}"\ncdk_pids_in_checkout "$1" "$2"'
    out = subprocess.run(["bash", "-c", script, "bash", str(root), str(pid)], capture_output=True, text=True).stdout
    assert out.strip() == ""


# ---------------------------------------------------------------- harness wiring (static)
_TEXT = _HARNESS.read_text()


def test_harness_uses_the_checkout_filter_not_a_global_pgrep():
    assert 'cdk_pids_in_checkout "${REPO_ROOT}" "$$"' in _TEXT
    assert not re.search(r"^\s*OTHER_CDK_PIDS=\$\(pgrep", _TEXT, re.M)


def _bash(script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", f'. "{_LIB}"\n{script}', "bash", *args], capture_output=True, text=True)


def test_lock_acquire_is_exclusive_and_recovers_a_dead_holder(tmp_path):
    lock = tmp_path / "l.lock"
    assert _bash('harness_lock_acquire "$1" "pid=$$"', str(lock)).returncode == 0
    # held by a live process (this test's python): refused, file untouched
    lock.write_text(f"pid={os.getpid()}\n")
    assert _bash('harness_lock_acquire "$1" "pid=$$"', str(lock)).returncode == 1
    assert lock.read_text() == f"pid={os.getpid()}\n"
    # dead holder: recovered
    dead = subprocess.Popen(["true"]); dead.wait()
    lock.write_text(f"pid={dead.pid}\n")
    r = _bash('harness_lock_acquire "$1" "pid=mine"', str(lock))
    assert r.returncode == 0 and lock.read_text() == "pid=mine\n"


def test_lock_create_is_noclobber(tmp_path):
    # Another run's lock that appears between the stale check and the create must not be overwritten: with rm
    # stubbed out, the existing file survives only if the create itself is O_EXCL (noclobber).
    lock = tmp_path / "l.lock"
    dead = subprocess.Popen(["true"]); dead.wait()
    lock.write_text(f"pid={dead.pid}\n")
    r = _bash('rm() { :; }; harness_lock_acquire "$1" "pid=mine"', str(lock))
    assert r.returncode == 1 and lock.read_text() == f"pid={dead.pid}\n"


def test_stage_lock_path_is_shared_across_checkouts(tmp_path):
    env = {**os.environ, "CMS_CLEAN_DEPLOY_LOCK_DIR": str(tmp_path / "locks")}
    out = subprocess.run(["bash", "-c", f'. "{_LIB}"; harness_stage_lock_path ap-northeast-1 test'],
                         capture_output=True, text=True, env=env, cwd="/").stdout.strip()
    assert out == f"{tmp_path}/locks/ap-northeast-1--test.lock" and (tmp_path / "locks").is_dir()


def _function(name: str) -> str:
    m = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", _TEXT, re.S | re.M)
    assert m, name
    return m.group(0)


@pytest.mark.parametrize("started,teardown", [("0", False), ("1", True)])
def test_trap_tears_down_only_after_deploy_started_and_holds_the_stage_lock_throughout(tmp_path, started, teardown):
    calls = tmp_path / "calls"
    stage_lock = tmp_path / "stage.lock"
    stage_lock.write_text("pid=1\n")
    script = f"""
log() {{ :; }}; err() {{ :; }}; record_phase() {{ :; }}; emit_report() {{ :; }}
restore_cdk_context() {{ :; }}; restore_stage_env() {{ :; }}
python3() {{ if [ -f "$STAGE_LOCK_FILE" ]; then h=held; else h=released; fi; echo "$1 $h" >> "{calls}"; }}
PHASE_NAMES=(); PHASE_VERDICTS=(); RUN_DIR="{tmp_path}"; SCRIPT_DIR=/s; AWS_REGION=ap-northeast-1
DEPLOYMENT_STAGE=test; DEPLOY_STARTED={started}; LOCK_FILE=""; STAGE_LOCK_FILE="{stage_lock}"
{_function("release_cdk_lock")}
{_function("release_stage_lock")}
{_function("teardown_and_audit")}
(exit 3); teardown_and_audit
"""
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert r.returncode == 3, r.stderr
    ran = calls.read_text().splitlines()
    assert ("/s/teardown_region_force.py held" in ran) is teardown
    assert "/s/audit_region_orphans.py held" in ran
    assert not stage_lock.exists()  # released at the very end


def test_release_functions_remove_only_locks_this_run_holds(tmp_path):
    mine, stage, theirs = tmp_path / "mine.lock", tmp_path / "stage.lock", tmp_path / "theirs.lock"
    for f in (mine, stage, theirs):
        f.write_text("x")
    fns = f'log() {{ :; }}\n{_function("release_cdk_lock")}\n{_function("release_stage_lock")}\n'
    subprocess.run(["bash", "-c", fns + f'LOCK_FILE="{mine}"; STAGE_LOCK_FILE="{stage}"\nrelease_cdk_lock'], check=True)
    assert not mine.exists() and stage.exists()  # the checkout lock goes first; the stage lock stays
    subprocess.run(["bash", "-c", fns + f'LOCK_FILE=""; STAGE_LOCK_FILE="{stage}"\nrelease_stage_lock'], check=True)
    assert not stage.exists()
    subprocess.run(["bash", "-c", fns + 'LOCK_FILE=""; STAGE_LOCK_FILE=""\nrelease_cdk_lock; release_stage_lock'], check=True)
    assert theirs.exists()


def test_lock_failures_never_release_another_runs_lock():
    """Each refusal clears exactly the variable of the lock it did not get (review c2 W2: exact, not substring)."""
    phase = _TEXT[_TEXT.index('log "▶ Phase: cdk_lock_acquire"'):_TEXT.index('log "  ✓ cdk_lock_acquire PASS')]
    blocks = re.split(r'record_phase "cdk_lock_acquire" "FAIL"', phase)[:-1]
    assert len(blocks) == 4
    tails = [b.rsplit("FAIL —", 1)[1] for b in blocks]
    checkout = re.compile(r'^\s+LOCK_FILE=""', re.M)
    stage = re.compile(r'^\s+STAGE_LOCK_FILE=""', re.M)
    # 1: cdk in this checkout, 2: checkout lock held -> clear LOCK_FILE only
    for t in tails[:2]:
        assert checkout.search(t) and not stage.search(t), t
    # 3: lock dir unusable, 4: stage lock held -> clear STAGE_LOCK_FILE only (LOCK_FILE is ours and is released)
    for t in tails[2:]:
        assert stage.search(t) and not checkout.search(t), t


def test_deploy_started_is_set_after_the_strict_preflight_just_before_deploy_all():
    assert _TEXT.count("DEPLOY_STARTED=1") == 1
    i = _TEXT.index("DEPLOY_STARTED=1")
    assert _TEXT[i:].split("\n", 2)[1].startswith('run_phase "deploy_all"')
    assert _TEXT.index('run_phase "preflight_account"') < i
    assert _TEXT.index('run_phase "bootstrap_region"') < i


def test_stage_lock_dir_under_a_file_fails(tmp_path):
    """Unusable lock dir that root can't get past either (the CI image runs as root): its parent is a file."""
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    env = {**os.environ, "CMS_CLEAN_DEPLOY_LOCK_DIR": str(blocker / "sub")}
    r = subprocess.run(["bash", "-c", f'. "{_LIB}"; harness_stage_lock_path r s'], capture_output=True, text=True, env=env)
    assert r.returncode == 1 and r.stdout == ""


def test_stage_lock_dir_unusable_fails(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions; test_stage_lock_dir_under_a_file_fails covers root")
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        env = {**os.environ, "CMS_CLEAN_DEPLOY_LOCK_DIR": str(ro / "sub")}
        r = subprocess.run(["bash", "-c", f'. "{_LIB}"; harness_stage_lock_path r s'], capture_output=True, text=True, env=env)
        assert r.returncode == 1 and r.stdout == ""
    finally:
        ro.chmod(0o700)


def test_empty_lock_file_is_reread_before_counting_as_stale(tmp_path):
    lock = tmp_path / "l.lock"
    lock.write_text("")
    # the "other run" writes its pid during our 1 s re-read window
    writer = subprocess.Popen(["bash", "-c", f'sleep 0.3; printf "pid=%s\n" {os.getpid()} > "{lock}"'])
    r = _bash('harness_lock_acquire "$1" "pid=mine"', str(lock))
    writer.wait()
    assert r.returncode == 1 and lock.read_text() == f"pid={os.getpid()}\n"


def test_trap_variables_name_a_lock_only_after_this_run_created_it():
    """security c1 S2: until harness_lock_acquire succeeds, LOCK_FILE / STAGE_LOCK_FILE stay empty."""
    phase = _TEXT[_TEXT.index('log "▶ Phase: cdk_lock_acquire"'):_TEXT.index('log "  ✓ cdk_lock_acquire PASS')]
    for var, path in (("LOCK_FILE", "CHECKOUT_LOCK_PATH"), ("STAGE_LOCK_FILE", "STAGE_LOCK_PATH")):
        sets = [m.start() for m in re.finditer(rf'^{var}="\$\{{{path}\}}"$', phase, re.M)]
        assert len(sets) == 1, (var, sets)
        acquire = phase.index(f'harness_lock_acquire "${{{path}}}"')
        assert acquire < sets[0]
        assert not re.search(rf'^{var}="[^"]', phase[:sets[0]], re.M), var  # never set to a path before


@pytest.mark.parametrize("stage,region,ok", [
    ("test", "ap-northeast-1", True), ("staging", "us-west-2", True),
    ("prod", "us-west-2", False), ("a/../../x", "us-west-2", False), ("Test", "us-west-2", False),
    ("test", "us-west-2'; echo x", False), ("test", "", False),
])
def test_harness_refuses_bad_stage_or_region_at_entry(stage, region, ok):
    m = re.search(r"^# Both values become name prefixes.*?\nfi\nif .*?\nfi\n", _TEXT, re.S | re.M)
    assert m
    script = f"DEPLOYMENT_STAGE='{stage}'\nAWS_REGION=\"$1\"\n{m.group(0)}echo PASSED"
    r = subprocess.run(["bash", "-c", script, "bash", region], capture_output=True, text=True)
    assert (r.returncode == 0 and "PASSED" in r.stdout) is ok, (r.returncode, r.stderr)


def test_harness_takes_the_region_stage_lock():
    phase = _TEXT[_TEXT.index('log "▶ Phase: cdk_lock_acquire"'):_TEXT.index('log "  ✓ cdk_lock_acquire PASS')]
    assert 'harness_lock_acquire "${CHECKOUT_LOCK_PATH}"' in phase
    assert 'if ! STAGE_LOCK_PATH="$(harness_stage_lock_path "${AWS_REGION}" "${DEPLOYMENT_STAGE}")"; then' in phase
    assert 'harness_lock_acquire "${STAGE_LOCK_PATH}"' in phase
