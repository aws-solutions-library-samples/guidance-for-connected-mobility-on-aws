"""Synth-time dependency layer for the OTA Lambdas (OTA API, critical-event forwarder). SDV OTA v1a Group 5.

``services/ota`` imports ``google.protobuf`` (``ota_pb2.py`` is gencode 6.33.4) and lazily ``kafka`` and
``aws_msk_iam_sasl_signer`` (``control_publisher.py``, the forwarder). ``_stage_lambda_asset`` ships source only, so
without this layer both functions fail at import or at their first MSK publish.

- Installs exactly the pins in ``services/ota/requirements.txt`` (a superset of the forwarder's) with ``--no-deps``:
  the signer's own dependencies are boto3/botocore (in the Lambda runtime) and click (CLI only), and resolving them
  would pull a floating boto3 into the layer.
- Wheels for the Lambda runtime, not this Mac: ``--platform manylinux2014_x86_64 --python-version 3.12
  --implementation cp --only-binary=:all:`` (pip on a 3.13/3.14 host would otherwise pick cp313/cp314 builds).
  ``--no-compile``: .pyc bytes come from the synthesizing interpreter and would change the asset hash per host.
- No ``.pyc`` (a cached layer holding any is rebuilt). ABI gate: every compiled file must be ``abi3`` or ``cpython-312``, Linux x86-64; installed versions must equal
  the pins. Either failure raises (synth fails); a partial layer is never returned.
- Cached by a hash of the requirements file and the platform flags.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

_THIS = Path(__file__).resolve()
_REPO_ROOT = _THIS.parent.parent.parent
REQUIREMENTS = _REPO_ROOT / "services" / "ota" / "requirements.txt"
BUILD_DIR = _THIS.parent / ".build" / "ota_lambdas" / "deps_layer"

LAMBDA_PYTHON_VERSION = "3.12"
LAMBDA_PLATFORM = "manylinux2014_x86_64"
_MARKER = ".bundle-hash"
_PIN = re.compile(r"^([A-Za-z0-9_.\-]+)==([A-Za-z0-9_.\-+]+)$")
# A compiled file is accepted only with one of these suffixes (CPython 3.12 or the stable ABI, Linux x86-64).
_ALLOWED_SO = (".abi3.so", ".cpython-312-x86_64-linux-gnu.so")


def pins(requirements: Path = REQUIREMENTS) -> dict[str, str]:
    """``{normalized name: version}`` from an exact-pinned requirements file; any other line form raises."""
    out: dict[str, str] = {}
    for raw in requirements.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        m = _PIN.match(line)
        if not m:
            raise ValueError(f"{requirements}: not an exact pin: {raw!r}")
        out[_normalize(m.group(1))] = m.group(2)
    if not out:
        raise ValueError(f"{requirements}: no pins")
    return out


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _content_hash(requirements: Path) -> str:
    h = hashlib.sha256()
    h.update(requirements.read_bytes())
    h.update(f"{LAMBDA_PYTHON_VERSION}:{LAMBDA_PLATFORM}:no-deps:no-compile".encode())
    return h.hexdigest()


def check_layer(site: Path, expected: dict[str, str]) -> None:
    """Raise unless ``site`` holds exactly the expected distributions at their pins and only runtime-ABI
    compiled files. Separate from the build so tests can run it against a tampered copy."""
    found: dict[str, str] = {}
    for d in site.glob("*.dist-info"):
        meta = (d / "METADATA").read_text(errors="replace")
        name = re.search(r"^Name: (.+)$", meta, re.M)
        ver = re.search(r"^Version: (.+)$", meta, re.M)
        if not name or not ver:
            raise RuntimeError(f"OTA deps layer: unreadable METADATA in {d.name}")
        found[_normalize(name.group(1).strip())] = ver.group(1).strip()
    pyc = [str(p.relative_to(site)) for p in site.rglob("*.pyc")]
    if pyc:
        raise RuntimeError(f"OTA deps layer: host-compiled bytecode in the layer: {pyc[:3]}")
    if found != expected:
        raise RuntimeError(f"OTA deps layer: installed {sorted(found.items())} != pins {sorted(expected.items())}")
    bad = [str(p.relative_to(site)) for p in site.rglob("*")
           if p.is_file() and (p.suffix in (".so", ".dylib", ".pyd") or ".so." in p.name)
           and not p.name.endswith(_ALLOWED_SO)]
    if bad:
        raise RuntimeError(f"OTA deps layer: compiled files not built for CPython 3.12 Linux x86-64: {bad}")
    # The suffix alone does not prove the platform (a macOS protobuf wheel also ships _message.abi3.so).
    not_elf = [str(p.relative_to(site)) for p in site.rglob("*.so") if p.is_file() and not _is_elf_x86_64(p)]
    if not_elf:
        raise RuntimeError(f"OTA deps layer: compiled files are not Linux x86-64 ELF: {not_elf}")


def _is_elf_x86_64(path: Path) -> bool:
    with open(path, "rb") as f:
        head = f.read(20)
    # ELF magic, 64-bit class, little-endian, e_machine EM_X86_64 (62).
    return len(head) == 20 and head[:4] == b"\x7fELF" and head[4] == 2 and head[5] == 1 and head[18:20] == b"\x3e\x00"


def bundle_ota_deps_layer() -> str:
    """Build (or reuse) the layer directory; returns its path (contains ``python/``) for ``Code.from_asset``."""
    expected = pins()
    want = _content_hash(REQUIREMENTS)
    site = BUILD_DIR / "python"
    marker = BUILD_DIR / _MARKER
    if site.is_dir() and marker.is_file() and marker.read_text().strip() == want:
        try:
            check_layer(site, expected)
            return str(BUILD_DIR)
        except RuntimeError:
            pass  # e.g. something imported from the cached dir and wrote __pycache__: rebuild from scratch

    if BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR)
    site.mkdir(parents=True)
    try:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check",
             "--no-deps", "--no-compile",
             "--platform", LAMBDA_PLATFORM, "--python-version", LAMBDA_PYTHON_VERSION,
             "--implementation", "cp", "--only-binary=:all:",
             "-r", str(REQUIREMENTS), "-t", str(site)],
            check=True, env={**os.environ, "PIP_NO_INPUT": "1"},
        )
        # Console scripts (kafka's) are not importable and are built for the host interpreter's path.
        shutil.rmtree(site / "bin", ignore_errors=True)
        check_layer(site, expected)
    except BaseException:
        shutil.rmtree(BUILD_DIR, ignore_errors=True)
        raise
    marker.write_text(want)
    return str(BUILD_DIR)
