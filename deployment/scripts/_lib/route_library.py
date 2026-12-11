# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Shared route library: load, validate, sample, and digest helpers.

Spec: ``.kiro/specs/2026-10-04-cms-adp-convergence-stage2/`` § D7, task 5.1.

The route library is a gzip-compressed JSON file built once by
``deployment/scripts/build_route_library.py``.  At runtime the backfill
(task 5.2) and the top-up (task 5.6) call :func:`load` once and then
:func:`sample` per trip — no Amazon Location API calls at runtime.

Library format::

    {
      "version": "1.0",
      "routes": {
        "<locationId>": {
          "fleet_id": "demo-rental-carshare",
          "metro":    "Sacramento",
          "location_id": "<locationId>",
          "routes": [
            {"points": [[lon, lat], ...],   // ≤ 50 points, [lon, lat]
             "distance_miles": 12.34},
            ...                             // ROUTES_PER_LOCATION entries
          ]
        },
        ...
      }
    }

Coordinates use Amazon Location's [longitude, latitude] order.

No AWS call is made at import time or by any function in this module.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path
from typing import Any

#: Matches the version constant in ``build_route_library.py``; changing one
#: requires changing both so old artefacts are rejected.
LIBRARY_VERSION = "1.0"


# ──────────────────────────────────────────────────────────────────────────
# Digest
# ──────────────────────────────────────────────────────────────────────────


def digest(library: dict) -> str:
    """SHA-256 of the canonical JSON representation of *library*.

    Canonical = ``json.dumps`` with ``sort_keys=True`` and compact separators
    ``(",", ":")``.  The library must contain only JSON-native types (str, int,
    float, list, dict); Decimal values are not accepted here.
    """
    canonical = json.dumps(library, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


# ──────────────────────────────────────────────────────────────────────────
# Load
# ──────────────────────────────────────────────────────────────────────────


def load(path: Any, *, expected_digest: str) -> dict:
    """Load a gzip-JSON route library from *path*.

    *expected_digest* is required; raises :class:`ValueError` if the file's
    digest does not match.
    """
    path = Path(path)
    with gzip.open(path, "rb") as fh:
        raw = fh.read()
    library: dict = json.loads(raw.decode())
    actual = digest(library)
    if actual != expected_digest:
        raise ValueError(
            f"route library digest mismatch at {path}: "
            f"expected {expected_digest!r}, got {actual!r}"
        )
    return library


# ──────────────────────────────────────────────────────────────────────────
# Validate
# ──────────────────────────────────────────────────────────────────────────


def validate(library: dict, locations: list) -> None:
    """Raise :class:`ValueError` if *library* is incomplete for *locations*.

    Two checks (both required by task 5.1 Verify 1):

    * Every individual location in *locations* must have at least one route.
    * Every metro × fleet cell represented in *locations* must have at least
      one route somewhere in the library.

    ``locations`` items must carry at least ``locationId``, ``fleetId`` and
    ``metro`` keys (the shape produced by
    ``seed_fleet_locations.build_locations``).
    """
    route_entries: dict = library.get("routes", {})

    # ── Per-location check ───────────────────────────────────────────────
    missing_locations: list[str] = []
    for loc in locations:
        loc_id = str(loc["locationId"])
        entry = route_entries.get(loc_id)
        if not entry or not entry.get("routes"):
            missing_locations.append(
                f"{loc_id!r} (fleet={loc.get('fleetId')!r}, metro={loc.get('metro')!r})"
            )
    if missing_locations:
        raise ValueError(
            "route library missing routes for locations: "
            + "; ".join(missing_locations)
        )

    # ── Metro × fleet cell check ─────────────────────────────────────────
    cells_in_locations: set[tuple[str, str]] = set()
    for loc in locations:
        cells_in_locations.add((str(loc["metro"]), str(loc["fleetId"])))

    cells_with_routes: set[tuple[str, str]] = set()
    for entry in route_entries.values():
        if entry.get("routes"):
            cells_with_routes.add((entry["metro"], entry["fleet_id"]))

    missing_cells = cells_in_locations - cells_with_routes
    if missing_cells:
        raise ValueError(
            "route library missing routes for metro × fleet cells: "
            + ", ".join(f"{m!r}/{f!r}" for m, f in sorted(missing_cells))
        )


# ──────────────────────────────────────────────────────────────────────────
# Sample
# ──────────────────────────────────────────────────────────────────────────


def sample(library: dict, location_id: str, key: str) -> dict:
    """Deterministic route pick for *location_id* using *key* as the seed.

    The pick index is ``sha256(key) mod len(routes)`` — identical to how
    the library builder picks waypoints, so the algorithm is consistent.

    Returns a dict with ``metro``, ``fleet_id``, ``location_id``, ``points``
    and ``distance_miles`` — the metadata plus geometry for one route.

    Raises :class:`KeyError` if *location_id* is not in the library.
    """
    route_entries: dict = library.get("routes", {})
    entry = route_entries.get(location_id)
    if not entry or not entry.get("routes"):
        raise KeyError(
            f"location {location_id!r} not in route library "
            f"(library has {len(route_entries)} entries)"
        )
    routes = entry["routes"]
    idx = int(hashlib.sha256(key.encode()).hexdigest(), 16) % len(routes)
    route = routes[idx]
    return {
        "metro": entry["metro"],
        "fleet_id": entry["fleet_id"],
        "location_id": entry["location_id"],
        "points": route["points"],
        "distance_miles": route["distance_miles"],
    }
