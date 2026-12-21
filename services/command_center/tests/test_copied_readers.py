"""The ``_shared`` copies stay byte-equal to their sources (tools/copy_readers.py)."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

import pytest

_PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO = os.path.abspath(os.path.join(_PKG, "..", ".."))
TOOL = os.path.join(_PKG, "tools", "copy_readers.py")
SHARED = os.path.join(_PKG, "_shared")

sys.path.insert(0, os.path.join(_PKG, "tools"))
import copy_readers  # noqa: E402


@pytest.mark.parametrize("rel", copy_readers.SOURCES)
def test_copy_is_byte_equal_to_source(rel):
    with open(os.path.join(_REPO, rel), "rb") as fh:
        src = fh.read()
    with open(os.path.join(SHARED, os.path.basename(rel)), "rb") as fh:
        assert fh.read() == src, rel


def test_shared_is_not_a_package():
    assert not os.path.exists(os.path.join(SHARED, "__init__.py"))


def _check(dest: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, TOOL, "--check", "--dest", dest],
                          capture_output=True, text=True, check=False)


def test_check_passes_now():
    r = _check(SHARED)
    assert r.returncode == 0, r.stderr


def test_check_fails_on_an_edited_copy(tmp_path):
    dest = tmp_path / "shared"
    shutil.copytree(SHARED, dest)
    target = dest / "maker.py"
    target.write_bytes(target.read_bytes() + b"\n# edited\n")
    r = _check(str(dest))
    assert r.returncode == 1
    assert "maker.py: differs" in r.stderr


def test_check_fails_on_a_missing_copy(tmp_path):
    dest = tmp_path / "shared"
    shutil.copytree(SHARED, dest)
    (dest / "_auth.py").unlink()
    r = _check(str(dest))
    assert r.returncode == 1
    assert "_auth.py: copy missing" in r.stderr
