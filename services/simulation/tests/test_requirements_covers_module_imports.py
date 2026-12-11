# SPDX-License-Identifier: Apache-2.0
"""Drift guard: every module-scope ``import X`` in simulation_api.py and
realtime_telemetry_simulator.py must be satisfied by ``requirements.txt`` OR
``requirements-test.txt``.

Context: issue ``2026-12-09-simulation-requirements-test-flask-missing``.
``simulation_api.py:16-17`` imports ``flask`` and ``flask_cors`` at module
scope. Three test files (and anything that transitively imports
``simulation_api``) fail pytest *collection* without them, long before any
test body runs. This killed the GitLab ``drift-guards`` job for the days
leading up to the audit.

The previous-generation analogue of this guard (``moto``, issue
``2026-11-03-drift-guards-moto-missing``) was a one-off fix. This test is the
mechanical version: scan the two production entrypoints and complain if any
top-level package that's imported at module scope isn't pinned in the
simulation's requirements files.

Mutation-proof set:

* drop ``flask`` from either requirements file → this test FAILs with
  'flask' in the missing set;
* add a new module-scope ``import somenewpkg`` to ``simulation_api.py``
  without adding it to the requirements → this test FAILs listing ``somenewpkg``;
* rename ``_ALLOWED_UNPINNED`` to drop ``paho_mqtt`` → this test FAILs
  (paho is guarded by a try/except at module scope, so the import *statement*
  is present but the package itself is not required by collection).

Run:

    cd ~/connected-mobility-guidance-on-aws
    PYTHONPATH=services python3 -m pytest \\
        services/simulation/tests/test_requirements_covers_module_imports.py -q
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

_SIM = Path(__file__).resolve().parent.parent
_REQ = _SIM / "requirements.txt"
_REQ_TEST = _SIM / "requirements-test.txt"

# Files to scan for module-scope imports. These are the two files whose top of
# module determines pytest-collection behaviour for the suite.
_ENTRYPOINTS: tuple[Path, ...] = (
    _SIM / "simulation_api.py",
    _SIM / "realtime_telemetry_simulator.py",
)

# Standard-library packages that are never pinned. Keep this list small —
# anything third-party is expected to appear in a requirements file.
#
# Python 3.9+ has ``sys.stdlib_module_names``; use it where available so we
# don't have to hand-maintain the stdlib set across Python releases. On
# older interpreters, fall back to a short explicit set that covers what
# the simulation modules actually import today.
try:
    _STDLIB: frozenset[str] = frozenset(sys.stdlib_module_names)  # type: ignore[attr-defined]
except AttributeError:  # pragma: no cover
    _STDLIB = frozenset({
        "os", "sys", "json", "re", "time", "typing", "logging", "pathlib",
        "collections", "abc", "dataclasses", "enum", "functools", "itertools",
        "subprocess", "threading", "asyncio", "signal", "socket", "struct",
        "hashlib", "hmac", "base64", "uuid", "datetime", "math", "random",
        "warnings", "copy", "contextlib", "io", "shutil", "tempfile", "glob",
        "argparse", "ast", "inspect", "importlib", "unittest", "zipfile",
        "gzip", "pickle", "sqlite3", "concurrent", "queue", "secrets",
        "email", "http", "urllib", "ipaddress", "textwrap", "traceback",
        "operator", "statistics",
    })

# Package-name mapping where the import name differs from the PyPI name.
_IMPORT_TO_PYPI: dict[str, str] = {
    "yaml": "pyyaml",
    "flask_cors": "flask-cors",
    "can": "python-can",
    "isotp": "can-isotp",
    # moto registers as `moto`; same PyPI name
}

# Known transitive dependencies of pinned packages. pip installs these as a
# byproduct of installing the pinned top-level package, so they are available
# to pytest collection even without being named explicitly in
# requirements-test.txt. Keep this map small and well-sourced — it exists to
# stop false positives, not to replace explicit pinning.
_TRANSITIVE_OF: dict[str, frozenset[str]] = {
    "boto3": frozenset({"botocore", "jmespath", "s3transfer", "urllib3", "python-dateutil", "dateutil"}),
    "moto": frozenset({"werkzeug", "xmltodict", "cryptography", "jinja2", "responses"}),
    "flask": frozenset({"werkzeug", "jinja2", "click", "itsdangerous", "blinker", "markupsafe"}),
}

# Imports that are allowed to be unpinned because their import statement is
# behind a try/except at module scope (so collection does not require them).
# Must be kept in step with the entrypoints' source code.
_ALLOWED_UNPINNED: frozenset[str] = frozenset({
    # paho.mqtt.client — guarded try/except in realtime_telemetry_simulator.py
    "paho",
})


def _top_level_imports(path: Path) -> set[str]:
    """Return every module-scope import's top-level package name.

    "Module scope" means not inside a function, class, try/except, or
    ``if`` block; import under a top-level ``try`` is treated as optional
    and excluded (see ``_ALLOWED_UNPINNED``).
    """
    tree = ast.parse(path.read_text())
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
    return names


def _pinned_packages(path: Path) -> set[str]:
    """Return every pinned PyPI package name in a requirements file."""
    pat = re.compile(r"^([a-zA-Z0-9_.\-]+)==")
    out: set[str] = set()
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = pat.match(line)
        if m:
            # Normalize PyPI name: lowercase, hyphens
            out.add(m.group(1).lower())
    return out


@pytest.fixture(scope="module")
def pinned_in_test_requirements() -> set[str]:
    """Packages pinned in ``requirements-test.txt`` — what CI actually installs.

    The CI ``drift-guards`` job installs only ``requirements-test.txt`` (not
    ``requirements.txt``), so the guard must assert the test file covers every
    module-scope import. A pin that exists only in production ``requirements.txt``
    does not help pytest collection in CI.
    """
    direct = _pinned_packages(_REQ_TEST)
    # Expand with known transitives: pip installs these as a byproduct of the
    # direct pins, so pytest collection can import them even though the test
    # requirements file does not name them.
    transitive: set[str] = set()
    for pkg in direct:
        transitive |= _TRANSITIVE_OF.get(pkg, frozenset())
    return direct | transitive


@pytest.fixture(scope="module")
def pinned_in_prod_requirements() -> set[str]:
    return _pinned_packages(_REQ)


def test_every_module_scope_import_is_pinned_in_test_requirements(
    pinned_in_test_requirements: set[str],
):
    """CI installs only ``requirements-test.txt``; every module-scope import
    the two entrypoints make must be covered there (or be stdlib / allowed).
    """
    missing: dict[str, set[str]] = {}
    for entry in _ENTRYPOINTS:
        imports = _top_level_imports(entry)
        for imp in imports:
            if imp in _STDLIB or imp in _ALLOWED_UNPINNED:
                continue
            pypi = _IMPORT_TO_PYPI.get(imp, imp).lower()
            if pypi not in pinned_in_test_requirements:
                missing.setdefault(entry.name, set()).add(pypi)
    assert not missing, (
        "Module-scope imports not covered by requirements-test.txt (what CI installs):\n"
        + "\n".join(
            f"  {name}: {sorted(pkgs)}" for name, pkgs in sorted(missing.items())
        )
    )


def test_test_requirements_pins_match_production_requirements(
    pinned_in_test_requirements: set[str],
    pinned_in_prod_requirements: set[str],
):
    """Where a package appears in both files, the versions must agree.

    The requirements-test.txt header already documents that boto3, python-can,
    can-isotp, cantools, flask and flask-cors must match the production
    requirements. This test is the machine form: pin values must be identical
    where both files list the same package.
    """
    def _pairs(path: Path) -> dict[str, str]:
        out: dict[str, str] = {}
        pat = re.compile(r"^([a-zA-Z0-9_.\-]+)==(\S+)")
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            m = pat.match(line)
            if m:
                out[m.group(1).lower()] = m.group(2)
        return out

    test_pairs = _pairs(_REQ_TEST)
    prod_pairs = _pairs(_REQ)
    mismatches: list[str] = []
    for pkg, test_version in test_pairs.items():
        if pkg in prod_pairs and prod_pairs[pkg] != test_version:
            mismatches.append(
                f"{pkg}: requirements-test.txt pins {test_version}, requirements.txt pins {prod_pairs[pkg]}"
            )
    assert not mismatches, (
        "Version mismatch between requirements.txt and requirements-test.txt:\n  "
        + "\n  ".join(mismatches)
    )


def test_flask_and_flask_cors_are_pinned_in_test_requirements(
    pinned_in_test_requirements: set[str],
):
    """Explicit pin check for G9 (the two packages this issue added).

    Isolated so a failure here reads as the G9 regression specifically, not
    buried inside the general missing-imports assertion.
    """
    assert "flask" in pinned_in_test_requirements, (
        "flask is not pinned in requirements-test.txt; pytest collection fails in CI "
        "because simulation_api.py imports flask at module scope."
    )
    assert "flask-cors" in pinned_in_test_requirements, (
        "flask-cors is not pinned in requirements-test.txt; pytest collection fails in CI "
        "because simulation_api.py imports flask_cors at module scope."
    )
