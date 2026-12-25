# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""synth_lock.py: one CDK synth at a time per checkout.

issues/2026-09-16-concurrent-cdk-synth-collides-on-shared-build-dir/: two synths in one checkout write the
same deployment/stacks/.build/<name> directories, and the loser died with a FileExistsError that invited
deleting the directory under the other run.
"""

from __future__ import annotations

import ast
import io
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

_DEPLOYMENT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_DEPLOYMENT))

import synth_lock  # noqa: E402


def _hold(lock: Path, seconds: float) -> subprocess.Popen:
    """A separate process that takes the lock and keeps it for *seconds*; returns once it holds it."""
    code = textwrap.dedent(f"""
        import sys, time
        from pathlib import Path
        sys.path.insert(0, {str(_DEPLOYMENT)!r})
        import synth_lock
        synth_lock.acquire(Path({str(lock)!r}), timeout=0)
        print("held", flush=True)
        time.sleep({seconds})
    """)
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "held"
    return proc


@pytest.fixture(autouse=True)
def _fresh_module_state(monkeypatch):
    monkeypatch.setattr(synth_lock, "_held", None)
    monkeypatch.delenv(synth_lock.TIMEOUT_ENV, raising=False)


def test_second_synth_waits_then_refuses_with_a_do_not_delete_message(tmp_path: Path) -> None:
    lock = tmp_path / ".cdk-synth.lock"
    holder = _hold(lock, 30)
    try:
        out = io.StringIO()
        started = time.monotonic()
        with pytest.raises(SystemExit) as exc:
            synth_lock.acquire(lock, timeout=2, out=out)
        assert time.monotonic() - started >= 2, "it must wait out the timeout, not fail at once"
        assert f"pid {holder.pid}" in out.getvalue(), "the wait message names the holder"
        assert "Do NOT delete deployment/stacks/.build/" in str(exc.value)
        assert f"pid {holder.pid}" in str(exc.value)
    finally:
        holder.kill()
        holder.wait()


def test_waiter_proceeds_when_the_holder_finishes(tmp_path: Path) -> None:
    lock = tmp_path / ".cdk-synth.lock"
    holder = _hold(lock, 1.5)
    try:
        out = io.StringIO()
        fh = synth_lock.acquire(lock, timeout=30, out=out)
        assert "Another CDK synth" in out.getvalue()
        fh.seek(0)
        assert fh.read().startswith(f"pid {os.getpid()} ")
    finally:
        holder.kill()
        holder.wait()


def test_a_killed_holder_leaves_no_stale_lock(tmp_path: Path) -> None:
    lock = tmp_path / ".cdk-synth.lock"
    holder = _hold(lock, 60)
    holder.kill()
    holder.wait()
    out = io.StringIO()
    synth_lock.acquire(lock, timeout=0, out=out)
    assert out.getvalue() == "", "no wait: the kernel dropped the dead process's lock"


def test_acquire_is_idempotent_in_one_process(tmp_path: Path) -> None:
    lock = tmp_path / ".cdk-synth.lock"
    first = synth_lock.acquire(lock, timeout=0)
    assert synth_lock.acquire(lock, timeout=0) is first


@pytest.mark.parametrize("value", ["soon", "-5"])
def test_bad_timeout_setting_fails_loudly(tmp_path: Path, monkeypatch, value: str) -> None:
    monkeypatch.setenv(synth_lock.TIMEOUT_ENV, value)
    with pytest.raises(SystemExit, match=synth_lock.TIMEOUT_ENV):
        synth_lock.acquire(tmp_path / ".cdk-synth.lock")


def test_app_py_takes_the_lock_before_importing_any_stack() -> None:
    """The stack modules stage assets when they build; app.py must hold the lock before the first of them loads."""
    tree = ast.parse((_DEPLOYMENT / "app.py").read_text(encoding="utf-8"))
    acquire_line = None
    first_stack_import = None
    for node in tree.body:
        if (acquire_line is None and isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                and ast.unparse(node.value.func) == "synth_lock.acquire"):
            acquire_line = node.lineno
        names = []
        if isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module]
        elif isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        if first_stack_import is None and any(n == "stacks" or n.startswith(("stacks.", "aspects")) for n in names):
            first_stack_import = node.lineno
    assert acquire_line is not None, "app.py no longer calls synth_lock.acquire() at module level"
    assert first_stack_import is not None
    assert acquire_line < first_stack_import, (
        f"synth_lock.acquire() (line {acquire_line}) must come before the first stacks/aspects import "
        f"(line {first_stack_import})"
    )


def test_lock_file_is_gitignored() -> None:
    result = subprocess.run(["git", "check-ignore", "-q", str(synth_lock.LOCK_PATH)], cwd=_DEPLOYMENT)
    assert result.returncode == 0, "deployment/.cdk-synth.lock must be gitignored"
