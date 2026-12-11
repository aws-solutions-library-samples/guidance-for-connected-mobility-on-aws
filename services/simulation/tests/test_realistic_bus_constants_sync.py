# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Sync tests: shared module constants must equal their source-of-truth counterparts.

T2.1 / spec 2026-12-07-fwe-realistic-bus-switch.

Two pins:

M26  ``MAX_TRIP_SECONDS`` in ``_shared.sim_realistic_bus`` must equal
     ``realtime_telemetry_simulator._MAX_TRIP_SECONDS``.  Catching M26 means
     changing ``MAX_TRIP_SECONDS`` to any other value must make this test fail.

M-FWE ``FWE_DATA_SOURCES`` in the shared module must equal ``_FWE_SOURCES``
      in ``simulation_lambda.py`` (read with ``ast``, never imported).
"""
from __future__ import annotations

import ast
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)                              # services/simulation
_REPO_ROOT = os.path.abspath(os.path.join(_SIM_DIR, "..", ".."))
_SERVICES_ROOT = os.path.abspath(os.path.join(_SIM_DIR, ".."))  # services/

for _p in (_SIM_DIR, _SERVICES_ROOT, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Import the simulator the way other services/simulation/tests/ files do.
import realtime_telemetry_simulator as _rts  # noqa: E402

from _shared.sim_realistic_bus import (  # noqa: E402
    FWE_DATA_SOURCES,
    MAX_TRIP_SECONDS,
)


# ---------------------------------------------------------------------------
# M26: MAX_TRIP_SECONDS == simulator's _MAX_TRIP_SECONDS
# ---------------------------------------------------------------------------
def test_max_trip_seconds_equals_simulator():
    """The shared module's MAX_TRIP_SECONDS must equal the simulator's _MAX_TRIP_SECONDS.

    If they drift the shared module's cap calculation diverges from actual trip
    duration (mutant M26).
    """
    assert MAX_TRIP_SECONDS == _rts._MAX_TRIP_SECONDS, (
        f"MAX_TRIP_SECONDS={MAX_TRIP_SECONDS} != "
        f"realtime_telemetry_simulator._MAX_TRIP_SECONDS={_rts._MAX_TRIP_SECONDS}"
    )


# ---------------------------------------------------------------------------
# FWE_DATA_SOURCES == lambda's _FWE_SOURCES (read with ast, never imported)
# ---------------------------------------------------------------------------
def _extract_fwe_sources_from_lambda() -> frozenset:
    """Parse simulation_lambda.py with ast and extract the _FWE_SOURCES set literal."""
    lambda_path = os.path.join(_SIM_DIR, "lambda", "simulation_lambda.py")
    with open(lambda_path, encoding="utf-8") as f:
        source = f.read()
    tree = ast.parse(source, filename=lambda_path)

    # Walk all assignments; find _FWE_SOURCES = {…}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "_FWE_SOURCES":
                    value = node.value
                    if isinstance(value, ast.Set):
                        elements = set()
                        for elt in value.elts:
                            if isinstance(elt, ast.Constant):
                                elements.add(elt.value)
                        return frozenset(elements)
    raise AssertionError("_FWE_SOURCES assignment not found in simulation_lambda.py")


def test_fwe_data_sources_equals_lambda_fwe_sources():
    """FWE_DATA_SOURCES must equal the Lambda's _FWE_SOURCES (read with ast)."""
    lambda_sources = _extract_fwe_sources_from_lambda()
    assert FWE_DATA_SOURCES == lambda_sources, (
        f"FWE_DATA_SOURCES={FWE_DATA_SOURCES!r} != "
        f"lambda._FWE_SOURCES={lambda_sources!r}"
    )
