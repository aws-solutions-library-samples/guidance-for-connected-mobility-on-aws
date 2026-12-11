# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The table-creator bundle is staged without .pyc files, so its asset hash is the same on every synth.

Issue 2026-12-06-fwe-lake-table-creator-bundle-not-deterministic: pip compiled ``__pycache__/*.pyc`` with the
synthesizing interpreter, and those bytes differ between runs (195 files at ``main`` ``a4df7d6fd``), so every
``cdk diff cms-{stage}-fwe-lake`` showed the Lambda's code changing.

No network: ``subprocess.run`` is replaced by a fake pip that writes a boto3 package and, unless
``--no-compile`` is on its command line, a ``.pyc`` whose bytes differ per call (what real pip does).

Mutants tried (prompt 34): ``"--no-compile"`` removed from the pip call → the pyc, byte-identical and flag tests
fail; the ``bin/`` removal dropped → the console-script and two-interpreter tests fail; the RECORD rewrite dropped →
the RECORD and two-interpreter tests fail.
"""
from __future__ import annotations

import hashlib
import itertools
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import stacks.fwe_lake_tables as tables  # noqa: E402

_counter = itertools.count()


def _fake_pip(calls):
    def run(cmd, check=False, **_kw):
        calls.append(list(cmd))
        dst = Path(cmd[cmd.index("-t") + 1])
        pkg = dst / "boto3"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "__init__.py").write_text("__version__ = '1.43.105'\n")
        # pip's console script: the shebang names the interpreter running pip (cmd[0]), and the dist-info RECORD
        # carries that file's hash and size, as real pip writes them.
        scripts = dst / "bin"
        scripts.mkdir(exist_ok=True)
        script = f"#!{cmd[0]}\nimport jmespath\n".encode()
        (scripts / "jp.py").write_bytes(script)
        info = dst / "jmespath-1.1.0.dist-info"
        info.mkdir(exist_ok=True)
        (info / "RECORD").write_text(
            "jmespath/__init__.py,sha256=abc,10\n"
            f"../../bin/jp.py,sha256={hashlib.sha256(script).hexdigest()},{len(script)}\n"
            "jmespath-1.1.0.dist-info/RECORD,,\n")
        if "--no-compile" not in cmd:
            cache = pkg / "__pycache__"
            cache.mkdir(exist_ok=True)
            (cache / "__init__.cpython-313.pyc").write_bytes(f"pyc {next(_counter)}".encode())
        return None
    return run


def _digest(root: str) -> str:
    h = hashlib.sha256()
    for d, dirs, files in sorted(os.walk(root)):
        dirs.sort()
        for f in sorted(files):
            p = os.path.join(d, f)
            h.update(os.path.relpath(p, root).encode())
            h.update(Path(p).read_bytes())
    return h.hexdigest()


@pytest.fixture
def staged(monkeypatch, tmp_path):
    calls: list[list[str]] = []
    monkeypatch.setattr(tables, "_BUILD_DIR", tmp_path / "table_creator")
    monkeypatch.setattr(tables.subprocess, "run", _fake_pip(calls))
    return calls


def test_pip_runs_with_no_compile(staged):
    tables._bundle_table_creator_lambda()
    assert len(staged) == 1
    cmd = staged[0]
    assert cmd[1:4] == ["-m", "pip", "install"]
    assert "--no-compile" in cmd


def test_staged_asset_has_no_pyc(staged):
    dst = tables._bundle_table_creator_lambda()
    pycs = [p for p in Path(dst).rglob("*") if p.suffix == ".pyc" or p.name == "__pycache__"]
    assert pycs == []


def test_staged_asset_has_no_console_scripts(staged):
    """pip's bin/ scripts carry the synthesizing interpreter's path in their shebang (review p34 cycle 1 S3)."""
    dst = tables._bundle_table_creator_lambda()
    assert not (Path(dst) / "bin").exists()
    assert sys.executable.encode() not in b"".join(p.read_bytes() for p in Path(dst).rglob("*") if p.is_file())


def test_record_lists_no_removed_console_script(staged):
    dst = Path(tables._bundle_table_creator_lambda())
    record = (dst / "jmespath-1.1.0.dist-info" / "RECORD").read_text()
    assert "../../bin/" not in record
    assert "jmespath/__init__.py,sha256=abc,10" in record  # other lines kept


def test_stagings_from_two_interpreter_paths_are_byte_identical(staged, monkeypatch):
    """A worktree with its own venv, or CI, must give the same asset (review p34 cycle 2 W1: the RECORD line for
    bin/jp.py carried the shebang-rewritten script's hash, so the asset still depended on the venv path)."""
    monkeypatch.setattr(tables.sys, "executable", "/venv-a/bin/python")
    first = _digest(tables._bundle_table_creator_lambda())
    monkeypatch.setattr(tables.sys, "executable", "/some/other/venv-b/bin/python3")
    second = _digest(tables._bundle_table_creator_lambda())
    assert first == second


def test_two_stagings_are_byte_identical(staged):
    first = _digest(tables._bundle_table_creator_lambda())
    second = _digest(tables._bundle_table_creator_lambda())
    assert first == second
