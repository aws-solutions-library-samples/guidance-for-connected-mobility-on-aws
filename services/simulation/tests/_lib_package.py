# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Two top-level packages named ``_lib`` share this test process.

``deployment/scripts/_lib`` (event gate holds, decoder rows, ...) and
``services/connectors/oem1/_lib`` (fleet membership, which ``simulation_lambda`` imports)
are both imported as ``_lib``. Whichever test module imports first fills
``sys.modules['_lib']``, and the other's ``from _lib.<x> import ...`` then fails at
collection with ``ModuleNotFoundError`` (``pytest services/simulation/tests/`` on the
mirror's Lint workflow; issue 2026-12-13-meridian-fixture-parity-red-after-vss-mqtt-units).

``use_lib_package(root)`` adds ``root/_lib`` to the cached ``_lib`` package's ``__path__``
(importing ``_lib`` from *root* first if nothing has), so submodules of both directories
resolve. ``conftest.py`` merges both before any test module is collected, so the order
tests run in doesn't matter (review p272 c1 W2). Evicting the other package instead breaks the
tests that already imported it and import its submodules later. The one file both
directories carry, ``campaign_coverage.py``, is byte-identical by design
(``services/connectors/oem1/_lib/tests/test_campaign_coverage_parity.py``), so which
copy loads does not matter.
"""
from __future__ import annotations

import os
import sys


#: The one module both directories carry; byte-identical by design (parity test).
_SHARED_OK = {"__init__", "campaign_coverage"}


def _module_names(lib_dir: str) -> set[str]:
    """Importable submodules: ``*.py`` files and directories with an ``__init__.py``."""
    out = set()
    for n in os.listdir(lib_dir):
        full = os.path.join(lib_dir, n)
        if n.endswith(".py"):
            out.add(n[:-3])
        elif os.path.isfile(os.path.join(full, "__init__.py")) and not n.startswith((".", "__pycache__")):
            out.add(n)
    return out


def use_lib_package(root: str) -> None:
    """Make ``root/_lib``'s submodules importable as ``_lib.<x>``, whatever ``_lib`` is cached.

    With nothing cached, imports ``_lib`` from *root* so later callers merge into it. Raises if
    a directory already merged and *root*'s ``_lib`` share a submodule name other than
    ``campaign_coverage`` (review p272 c1 S2), rather than resolving it silently to one copy.
    """
    root = os.path.normpath(root)
    want = os.path.join(root, "_lib")
    cached = sys.modules.get("_lib")
    if cached is None:
        # Import _lib from root only; leave sys.path as it was, so conftest doesn't put
        # every module in root ahead of the simulator's own (each test adds what it needs).
        import importlib.util  # noqa: PLC0415

        spec = importlib.util.spec_from_file_location(
            "_lib", os.path.join(want, "__init__.py"), submodule_search_locations=[want]
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"no _lib package at {want}")
        cached = importlib.util.module_from_spec(spec)
        sys.modules["_lib"] = cached
        spec.loader.exec_module(cached)
    path = getattr(cached, "__path__", None)
    if path is None:
        raise RuntimeError(f"sys.modules['_lib'] is not a package: {cached!r}")
    have = [os.path.normpath(p) for p in path]
    if want in have:
        return
    clash = set()
    for d in have:
        shared = _module_names(d) & _module_names(want)
        clash |= shared - _SHARED_OK
        # The exempt module must really be one file in two places: the simulation tests load the
        # first copy, the simulation Lambda bundle ships the OEM1 one (review p272 c2 S2).
        for name in shared & (_SHARED_OK - {"__init__"}):
            with open(os.path.join(d, name + ".py"), "rb") as a, open(os.path.join(want, name + ".py"), "rb") as b:
                if a.read() != b.read():
                    raise RuntimeError(f"_lib/{name}.py differs between {d} and {want}")
    if clash:
        raise RuntimeError(f"_lib directories {have} and {want} both define {sorted(clash)}")
    path.append(want)
