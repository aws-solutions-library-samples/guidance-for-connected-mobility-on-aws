#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Build the route library for the managed-fleet backfill (task 5.1).

Reads the four demo fleets' locations from CMS DynamoDB (or ``--locations-json``
for offline runs), plans ``--routes-per-location`` (default 20) loop routes per
location, and — with ``--calculate --calculator-name <name>`` — calls Amazon
Location ``CalculateRoute`` to materialise the geometry.

Default mode (no ``--calculate``): prints the call plan (cells, call count) and
exits 0 without making any AWS API call.

Artefact: ``deployment/config/route_library/route_library.json.gz`` (gitignored).
Committed alongside it after a real build: ``manifest.json`` (digest, counts per
cell, total call count).

Exit codes: 0 success / dry-run, 2 argument error, 1 runtime error.

Route geometry
--------------
Each route is a loop: location → one waypoint → location.  The waypoint's
bearing and distance from the location are drawn deterministically from
``sha256(locationId + str(i) + LIBRARY_VERSION)``, scaled so the round trip is
close to the fleet's ``miles_per_trip`` (from ``deployment/config/duty_cycle.yaml``).
A waypoint Amazon Location answers "No route found" for gets another bearing from
``sha256(… + "#" + str(attempt))`` at the same distance, so a redrawn route also
depends on which waypoints the service refuses.

The two legs' LineStrings are joined (removing the duplicated waypoint), then cut
to at most 50 points (first and last kept, uniform stride, deterministic), and
each coordinate is rounded to 5 decimal places.

Coordinates follow Amazon Location's ``[longitude, latitude]`` convention
throughout.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import os
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

import yaml

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from _lib.route_library import LIBRARY_VERSION, validate  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ROUTES_PER_LOCATION = 20  # K in the spec: 77 × 20 = 1 540 CalculateRoute calls

#: Road distance of a loop ÷ its straight-line length, typical for urban roads.
#: The waypoint radius is sized so a loop's ROAD distance is about the fleet's
#: ``miles_per_trip`` (review cycle 1 W4: covered days must carry the miles
#: generated days carry, R5). The build measures the real ratio and refuses a
#: library whose cell means miss; re-run with ``--circuity <measured>``.
ROAD_CIRCUITY = 1.3

#: Each (metro, fleet) cell's mean route distance must be within this fraction
#: of the fleet's ``miles_per_trip``, or the build fails and writes nothing.
DISTANCE_TOLERANCE = 0.15

#: Bearings tried per route (the original plus at most 11 redraws) when Amazon
#: Location answers "No route found" for a waypoint (water, or no road: the first
#: real build hit one in Boston Harbor, 2026-10-10). Exhausting them fails the
#: build and names the route.
MAX_WAYPOINT_ATTEMPTS = 12

_EARTH_RADIUS_MILES = 3_958.8
_CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
_DUTY_CYCLE_PATH = _CONFIG_DIR / "duty_cycle.yaml"
_DEFAULT_OUTPUT = _CONFIG_DIR / "route_library" / "route_library.json.gz"

# DynamoDB table PK name for the fleet-locations table
_FLEET_ID_KEYS = [
    "demo-rental-carshare",
    "demo-lastmile-delivery",
    "demo-field-service",
    "demo-city-public",
]

# ---------------------------------------------------------------------------
# Duty cycle
# ---------------------------------------------------------------------------


def _load_duty_cycle() -> dict:
    with open(_DUTY_CYCLE_PATH) as fh:
        return yaml.safe_load(fh)


def _miles_per_trip(fleet_id: str, duty_cycle: dict) -> float:
    """Mean miles per trip for *fleet_id* from the duty cycle table."""
    entry = duty_cycle.get(fleet_id, duty_cycle.get("default", {}))
    return float(entry.get("miles_per_trip", 10.0))


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------


def _as_float(v: Any) -> float:
    """Convert Decimal (from DynamoDB) or any numeric to plain float."""
    return float(v)


def _waypoint(
    lat: float,
    lon: float,
    location_id: str,
    i: int,
    radius_miles: float,
    n_routes: int = ROUTES_PER_LOCATION,
    attempt: int = 0,
) -> tuple[float, float]:
    """Deterministic waypoint at about *radius_miles* from (*lat*, *lon*).

    The bearing (0–359°) is derived from ``sha256(locationId + str(i) +
    LIBRARY_VERSION)``. The radius scale factor is stratified over a
    location's *n_routes* routes, ``0.85 + 0.30 × (i + 0.5) / n_routes``, so
    the routes vary in length (0.85–1.15) while their mean factor is exactly
    1.0: a cell's mean loop length is set by the sizing alone, with no
    sampling noise (review cycle 1 W4).

    *attempt* > 0 redraws the bearing only (seed ``… + "#" + str(attempt)``),
    for a waypoint Amazon Location cannot route to (water, no road); attempt 0
    is the original draw, unchanged.

    Returns ``(waypoint_lat, waypoint_lon)`` in decimal degrees.
    """
    seed = f"{location_id}{i}{LIBRARY_VERSION}" + (f"#{attempt}" if attempt else "")
    h = hashlib.sha256(seed.encode()).digest()
    # bytes 0-1 → bearing 0–359
    bearing_deg = ((h[0] << 8) | h[1]) % 360
    factor = 0.85 + 0.30 * ((i % max(n_routes, 1)) + 0.5) / max(n_routes, 1)
    r = radius_miles * factor

    bearing_rad = math.radians(bearing_deg)
    lat_rad = math.radians(lat)
    ang = r / _EARTH_RADIUS_MILES

    wp_lat_rad = math.asin(
        math.sin(lat_rad) * math.cos(ang)
        + math.cos(lat_rad) * math.sin(ang) * math.cos(bearing_rad)
    )
    wp_lon_rad = math.radians(lon) + math.atan2(
        math.sin(bearing_rad) * math.sin(ang) * math.cos(lat_rad),
        math.cos(ang) - math.sin(lat_rad) * math.sin(wp_lat_rad),
    )
    return math.degrees(wp_lat_rad), math.degrees(wp_lon_rad)


def cut_to_50(points: list) -> list:
    """Return a copy of *points* with at most 50 entries.

    Strategy: keep the first and last point always; select up to 48 interior
    points at uniform stride.  The selection is deterministic for any fixed
    input list.  Exported so tests can call it directly.
    """
    if len(points) <= 50:
        return list(points)
    n = len(points)
    n_interior = 48  # first + 48 interior + last = 50
    # step between selected interior indices (over range [1, n-2])
    step = (n - 2) / (n_interior + 1)
    selected: set[int] = {0, n - 1}
    for j in range(1, n_interior + 1):
        idx = round(j * step)
        idx = max(1, min(idx, n - 2))
        selected.add(idx)
    return [points[i] for i in sorted(selected)]


def _round_points(points: list) -> list:
    """Round every coordinate to 5 decimal places."""
    return [[round(p[0], 5), round(p[1], 5)] for p in points]


# ---------------------------------------------------------------------------
# Route construction from CalculateRoute response
# ---------------------------------------------------------------------------


def _build_route_from_response(response: dict) -> dict:
    """Join leg geometries from a ``CalculateRoute`` response into one route dict.

    Legs are joined by dropping the duplicated first point of each subsequent
    leg (it equals the last point of the previous leg at the waypoint).
    The joined polyline is then cut to ≤ 50 points and rounded to 5 dp.

    Returns ``{"points": [[lon, lat], ...], "distance_miles": float}``.
    """
    legs = response.get("Legs", [])
    all_points: list = []
    total_dist = 0.0
    for leg_idx, leg in enumerate(legs):
        pts = leg.get("Geometry", {}).get("LineString", [])
        total_dist += leg.get("Distance", 0.0)
        if leg_idx == 0:
            all_points.extend(pts)
        else:
            # The waypoint appears as both the last point of leg i-1 and the
            # first point of leg i; drop the duplicate.
            all_points.extend(pts[1:] if pts else [])
    pts_cut = cut_to_50(all_points)
    pts_rounded = _round_points(pts_cut)
    return {"points": pts_rounded, "distance_miles": round(total_dist, 4)}


# ---------------------------------------------------------------------------
# Library builder
# ---------------------------------------------------------------------------


#: Amazon Location's (HERE's) answers for a waypoint it cannot reach, both met by the
#: first real build (2026-10-10): Boston Harbor, then Lake Michigan. Any other error
#: propagates; an unroutable answer not listed here stops the build (add it).
_UNROUTABLE_MESSAGES = ("No route found", "Some positions in the request are unreachable")


def _is_no_route(exc: BaseException) -> bool:
    """True only for an unroutable-waypoint answer (a ``ValidationException`` in ``_UNROUTABLE_MESSAGES``)."""
    resp = getattr(exc, "response", None)
    if not isinstance(resp, dict):
        return False
    err = resp.get("Error") or {}
    msg = str(err.get("Message", ""))
    return err.get("Code") == "ValidationException" and any(m in msg for m in _UNROUTABLE_MESSAGES)


#: Largest per-location circuity accepted (today's largest measured value is 1.978).
MAX_CIRCUITY = 5.0


def _check_circuity_overrides(overrides: Optional[dict], locations: list) -> dict:
    """Validate a ``{locationId: circuity}`` map: every key a known location, every value a finite
    number in [1.0, ``MAX_CIRCUITY``]. ``None`` means no overrides; anything else not an object refuses."""
    if overrides is None:
        return {}
    if not isinstance(overrides, dict):
        raise ValueError(f"circuity overrides must be a {{locationId: circuity}} object: {type(overrides).__name__}")
    known = {str(loc["locationId"]) for loc in locations}
    unknown = sorted(set(map(str, overrides)) - known)
    if unknown:
        raise ValueError(f"circuity overrides name unknown locations: {', '.join(unknown)}")
    out: dict = {}
    for loc_id, value in overrides.items():
        # The bounds also refuse inf and NaN (every comparison with NaN is false).
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not 1.0 <= value <= MAX_CIRCUITY):
            raise ValueError(f"circuity override for {loc_id} must be a number >= 1.0 and <= "
                             f"{MAX_CIRCUITY}: {value!r}")
        out[str(loc_id)] = float(value)
    return out


def build_library(
    locations: list,
    duty_cycle: dict,
    location_client: Any = None,
    calculator_name: str = "",
    routes_per_location: int = ROUTES_PER_LOCATION,
    circuity: float = ROAD_CIRCUITY,
    stats: Optional[dict] = None,
    circuity_by_location: Optional[dict] = None,
) -> dict:
    """Build and return the route library dict for *locations*.

    When *location_client* is ``None`` (dry run) each route is a 3-point
    placeholder (departure → waypoint → departure) so the library is still
    valid and digestible without any API calls.  Pass an Amazon Location
    boto3 client (or a compatible fake) with *calculator_name* to compute
    real geometry.

    Each loop's waypoint sits about ``miles_per_trip / (2 × circuity)`` from
    the location, so the straight-line loop is ``miles_per_trip / circuity``
    and the road loop about ``miles_per_trip`` (W4).

    A waypoint Amazon Location cannot route to ("No route found") is redrawn
    with another bearing at the same distance; ``MAX_WAYPOINT_ATTEMPTS``
    bearings are tried in all; any other error propagates. If *stats* is given
    it receives ``calls`` (every ``CalculateRoute`` call, failed ones included)
    and ``redraws`` (the "No route found" answers).

    *circuity_by_location* maps a ``locationId`` to its own circuity, measured
    by an earlier build (``circuity_loc = circuity × the location's mean route
    miles ÷ miles_per_trip``), for locations whose roads run longer or shorter
    than *circuity* assumes; every other location uses *circuity*. A key naming
    no location in *locations*, or a value below 1.0, raises ``ValueError``.

    *locations* items must carry at least ``locationId``, ``fleetId``,
    ``metro``, ``latitude``, ``longitude``.  ``Decimal`` values are accepted.
    """
    if not circuity or circuity < 1.0:
        raise ValueError(f"circuity must be >= 1.0 (road / straight line): {circuity!r}")
    overrides = _check_circuity_overrides(circuity_by_location, locations)
    library: dict = {"version": LIBRARY_VERSION, "routes": {}}

    for loc in locations:
        loc_id = str(loc["locationId"])
        lat = _as_float(loc["latitude"])
        lon = _as_float(loc["longitude"])
        fleet_id = str(loc["fleetId"])
        metro = str(loc["metro"])
        mpt = _miles_per_trip(fleet_id, duty_cycle)
        # Out-and-back via one waypoint: the road loop ≈ 2 × radius × circuity ≈ mpt.
        radius_target = mpt / (2.0 * overrides.get(loc_id, circuity))

        routes: list = []
        for i in range(routes_per_location):
            wp_lat, wp_lon = _waypoint(lat, lon, loc_id, i, radius_target, routes_per_location)

            if location_client is not None:
                route = None
                for attempt in range(MAX_WAYPOINT_ATTEMPTS):
                    wp_lat, wp_lon = _waypoint(lat, lon, loc_id, i, radius_target,
                                               routes_per_location, attempt=attempt)
                    try:
                        if stats is not None:
                            stats["calls"] = stats.get("calls", 0) + 1
                        resp = location_client.calculate_route(
                            CalculatorName=calculator_name,
                            DeparturePosition=[lon, lat],
                            DestinationPosition=[lon, lat],
                            WaypointPositions=[[wp_lon, wp_lat]],
                            TravelMode="Car",
                            DistanceUnit="Miles",
                            IncludeLegGeometry=True,
                        )
                    except Exception as exc:  # noqa: BLE001 — only "No route found" is redrawn
                        if not _is_no_route(exc):
                            raise
                        if stats is not None:
                            stats["redraws"] = stats.get("redraws", 0) + 1
                        continue
                    route = _build_route_from_response(resp)
                    break
                if route is None:
                    raise RuntimeError(
                        f"no routable waypoint for {loc_id} route {i} after "
                        f"{MAX_WAYPOINT_ATTEMPTS} bearings; nothing written")
            else:
                # Dry-run: 3-point placeholder loop (no API call)
                route = {
                    "points": [
                        [round(lon, 5), round(lat, 5)],
                        [round(wp_lon, 5), round(wp_lat, 5)],
                        [round(lon, 5), round(lat, 5)],
                    ],
                    "distance_miles": round(
                        2.0
                        * math.sqrt(
                            (wp_lat - lat) ** 2 + (wp_lon - lon) ** 2
                        )
                        * 69.0,
                        4,
                    ),
                }
            routes.append(route)

        library["routes"][loc_id] = {
            "fleet_id": fleet_id,
            "metro": metro,
            "location_id": loc_id,
            "routes": routes,
        }

    return library


def cell_distances(library: dict, duty_cycle: dict) -> dict:
    """Per (metro, fleet) cell: routes, mean ``distance_miles``, ``miles_per_trip``, ratio."""
    sums: dict = {}
    for entry in library["routes"].values():
        cell = f"{entry['metro']}/{entry['fleet_id']}"
        s = sums.setdefault(cell, {"fleet_id": entry["fleet_id"], "n": 0, "total": 0.0})
        for route in entry["routes"]:
            s["n"] += 1
            s["total"] += float(route["distance_miles"])
    out: dict = {}
    for cell, s in sorted(sums.items()):
        mpt = _miles_per_trip(s["fleet_id"], duty_cycle)
        mean = s["total"] / s["n"] if s["n"] else 0.0
        out[cell] = {"routes": s["n"], "mean_distance_miles": round(mean, 3),
                     "miles_per_trip": mpt, "ratio": round(mean / mpt, 4) if mpt else None}
    return out


def suggest_circuity_overrides(library: dict, duty_cycle: dict, circuity: float,
                               overrides: Optional[dict] = None,
                               tolerance: float = DISTANCE_TOLERANCE) -> dict:
    """Per-location circuity for every location in a cell outside *tolerance*, merged over *overrides*.

    Each value is the circuity the location was built with (its override, else
    *circuity*) times its mean route miles over ``miles_per_trip``, rounded to
    3 dp: the waypoint radius is ``miles_per_trip / (2 × circuity)`` and road
    miles scale about linearly with it. Locations in cells inside the gate keep
    what they had. Printed by ``main`` when the gate refuses a build.
    """
    overrides = dict(overrides or {})
    report = cell_distances(library, duty_cycle)
    off = {c for c, r in report.items() if r["ratio"] is None or abs(r["ratio"] - 1.0) > tolerance}
    out = dict(overrides)
    for loc_id, entry in library["routes"].items():
        if f"{entry['metro']}/{entry['fleet_id']}" not in off or not entry["routes"]:
            continue
        mpt = _miles_per_trip(entry["fleet_id"], duty_cycle)
        mean = sum(float(r["distance_miles"]) for r in entry["routes"]) / len(entry["routes"])
        out[loc_id] = round(overrides.get(loc_id, circuity) * mean / mpt, 3)
    return dict(sorted(out.items()))


def check_cell_distances(library: dict, duty_cycle: dict,
                         tolerance: float = DISTANCE_TOLERANCE) -> dict:
    """Raise ``ValueError`` if any cell's mean route distance misses ``miles_per_trip``.

    Review cycle 1 W4: the backfill takes each trip's miles from its route, so a
    library whose loops are short gives covered days fewer miles than ADP's
    generated days (R5: miles step at the coverage boundary). Returns the
    per-cell report when every cell is within *tolerance*.
    """
    report = cell_distances(library, duty_cycle)
    off = {c: r for c, r in report.items()
           if r["ratio"] is None or abs(r["ratio"] - 1.0) > tolerance}
    if off:
        raise ValueError(
            "route library cells miss miles_per_trip by more than "
            f"{tolerance:.0%}: " + ", ".join(
                f"{c} mean {r['mean_distance_miles']} mi vs {r['miles_per_trip']}"
                for c, r in off.items()))
    return report


# ---------------------------------------------------------------------------
# Save helpers
# ---------------------------------------------------------------------------


def save_library(library: dict, output_path: Path, *, locations: Optional[list] = None) -> str:
    """Write *library* as gzip-compressed canonical JSON.  Returns the digest.

    If *locations* is given, :func:`validate` is called first; a library that
    is incomplete for the given locations raises :class:`ValueError` and the
    file is not written.
    """
    if locations is not None:
        validate(library, locations)
    canonical = json.dumps(library, sort_keys=True, separators=(",", ":")).encode()
    dig = hashlib.sha256(canonical).hexdigest()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(output_path, "wb") as fh:
        fh.write(canonical)
    return dig


# ---------------------------------------------------------------------------
# Location loader (live DynamoDB)
# ---------------------------------------------------------------------------


def _load_locations_from_dynamo(stage: str, region: str = "us-west-2") -> list:
    """Query ``cms-{stage}-storage-fleet-locations`` for all four demo fleets."""
    import boto3
    from boto3.dynamodb.conditions import Key

    dynamodb = boto3.resource("dynamodb", region_name=region)
    table_name = f"cms-{stage}-storage-fleet-locations"
    table = dynamodb.Table(table_name)

    locations: list = []
    for fleet_id in _FLEET_ID_KEYS:
        kwargs: dict = {
            "KeyConditionExpression": Key("fleetId").eq(fleet_id),
            "ProjectionExpression": (
                "fleetId, locationId, #nm, metro, locationType, "
                "latitude, longitude, #tz"
            ),
            # name and timeZone are DynamoDB reserved words (the first real run
            # failed on timeZone, 2026-10-10); both go through aliases.
            "ExpressionAttributeNames": {"#nm": "name", "#tz": "timeZone"},
        }
        while True:
            resp = table.query(**kwargs)
            locations.extend(resp.get("Items", []))
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                break
            kwargs["ExclusiveStartKey"] = lek
    return locations


# ---------------------------------------------------------------------------
# Plan printer
# ---------------------------------------------------------------------------


def _print_plan(locations: list, routes_per_location: int) -> None:
    cells: dict[tuple[str, str], int] = {}
    for loc in locations:
        cell = (str(loc["metro"]), str(loc["fleetId"]))
        cells[cell] = cells.get(cell, 0) + 1
    total_calls = len(locations) * routes_per_location
    print(f"Locations        : {len(locations)}")
    print(f"Metro × fleet cells: {len(cells)}")
    print(f"Routes per location: {routes_per_location}")
    print(f"Total CalculateRoute calls: {total_calls}")
    for (metro, fleet), count in sorted(cells.items()):
        print(
            f"  {metro} / {fleet}: "
            f"{count} location(s) × {routes_per_location} = "
            f"{count * routes_per_location} calls"
        )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Optional[list] = None) -> int:  # noqa: C901
    parser = argparse.ArgumentParser(
        description="Build the route library for the managed-fleet backfill (task 5.1)."
    )
    parser.add_argument(
        "--locations-json",
        metavar="PATH",
        help="JSON file of location dicts (offline / test mode).  "
        "Each item must carry fleetId, locationId, metro, latitude, longitude.",
    )
    parser.add_argument(
        "--calculate",
        action="store_true",
        help="Call Amazon Location CalculateRoute.  Requires --calculator-name.",
    )
    parser.add_argument(
        "--calculator-name",
        metavar="NAME",
        help="Amazon Location route calculator resource name.",
    )
    parser.add_argument(
        "--routes-per-location",
        type=int,
        default=ROUTES_PER_LOCATION,
        metavar="K",
        help=f"Routes to compute per location (default {ROUTES_PER_LOCATION}).",
    )
    parser.add_argument(
        "--output",
        default=str(_DEFAULT_OUTPUT),
        metavar="PATH",
        help="Output path for the gzip-JSON artefact.",
    )
    parser.add_argument(
        "--stage",
        default="staging",
        help="CMS stage name used to construct DynamoDB table names (default staging).",
    )
    parser.add_argument(
        "--region",
        default="us-west-2",
        metavar="REGION",
        help="AWS region for the fleet-locations DynamoDB table (default us-west-2).",
    )
    parser.add_argument(
        "--circuity",
        type=float,
        default=ROAD_CIRCUITY,
        metavar="RATIO",
        help=f"Road ÷ straight-line distance the waypoint radius is sized for "
             f"(default {ROAD_CIRCUITY}). If a build fails the distance check, re-run "
             f"with the measured ratio × the current value.",
    )
    parser.add_argument(
        "--circuity-overrides",
        metavar="PATH",
        help="JSON object {locationId: circuity} for locations whose roads run longer "
             "or shorter than --circuity assumes (measured by an earlier build; see "
             "config/route_library/README.md). Unknown ids or values below 1.0 refuse.",
    )
    args = parser.parse_args(argv)

    if args.calculate and not args.calculator_name:
        print("ERROR: --calculate requires --calculator-name", file=sys.stderr)
        return 2

    # Load locations
    if args.locations_json:
        with open(args.locations_json) as fh:
            locations = json.load(fh)
    else:
        locations = _load_locations_from_dynamo(args.stage, args.region)

    # Load duty cycle
    duty_cycle = _load_duty_cycle()

    # Per-location circuity, validated before any call (a stale file refuses here).
    circuity_overrides: dict = {}
    if args.circuity_overrides:
        with open(args.circuity_overrides) as fh:
            raw_overrides = json.load(fh)
        try:
            if not isinstance(raw_overrides, dict):   # a null / [] / 0 file is not "no overrides"
                raise ValueError("circuity overrides file must hold a {locationId: circuity} object: "
                                 f"{type(raw_overrides).__name__}")
            circuity_overrides = _check_circuity_overrides(raw_overrides, locations)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        print(f"Circuity overrides: {len(circuity_overrides)} location(s) from {args.circuity_overrides}")

    # Always print plan
    _print_plan(locations, args.routes_per_location)

    if not args.calculate:
        print("\n(Dry run — pass --calculate --calculator-name <name> to call Amazon Location)")
        return 0

    # Build with real client
    import boto3

    location_client = boto3.client("location", region_name=args.region)
    build_stats: dict = {"calls": 0, "redraws": 0}
    library = build_library(
        locations=locations,
        duty_cycle=duty_cycle,
        location_client=location_client,
        calculator_name=args.calculator_name,
        routes_per_location=args.routes_per_location,
        circuity=args.circuity,
        stats=build_stats,
        circuity_by_location=circuity_overrides,
    )

    # W4: every cell's mean route distance within tolerance of miles_per_trip,
    # measured on the real geometry; otherwise nothing is written.
    try:
        distances = check_cell_distances(library, duty_cycle)
    except ValueError as exc:
        print(f"ERROR: {exc}\nNothing written. Re-run with --circuity adjusted by the "
              "cells' ratio, or with --circuity-overrides for the off cells' locations.",
              file=sys.stderr)
        suggested = suggest_circuity_overrides(library, duty_cycle, args.circuity, circuity_overrides)
        print("Suggested --circuity-overrides (this build's overrides plus the off cells' locations, "
              "each location's circuity x its mean miles / miles_per_trip):", file=sys.stderr)
        print(json.dumps(suggested, indent=2, sort_keys=True), file=sys.stderr)
        return 1

    output_path = Path(args.output)
    dig = save_library(library, output_path, locations=locations)
    size = output_path.stat().st_size
    print(f"\nWritten : {output_path}  ({size:,} bytes)")
    print(f"Digest  : {dig}")

    # Manifest: built from the actual library (not the plan).
    # cells = routes actually present per metro/fleet cell.
    # calls_made = every CalculateRoute call, including those answered "No route
    # found" whose waypoint was redrawn (waypoint_redraws of them).
    # locations_sha256 / duty_cycle_sha256 fingerprint the build inputs.
    cells: dict = {}
    for entry in library["routes"].values():
        cell = f"{entry['metro']}/{entry['fleet_id']}"
        cells[cell] = cells.get(cell, 0) + len(entry["routes"])

    total_routes = sum(len(entry["routes"]) for entry in library["routes"].values())
    calls_made = build_stats["calls"]

    locations_sha256 = hashlib.sha256(
        json.dumps(
            locations,
            sort_keys=True,
            separators=(",", ":"),
            default=str,  # handles Decimal values from DynamoDB
        ).encode()
    ).hexdigest()

    duty_cycle_sha256 = hashlib.sha256(
        json.dumps(duty_cycle, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()

    manifest = {
        "version": LIBRARY_VERSION,
        "digest": dig,
        "location_count": len(locations),
        "routes_per_location": args.routes_per_location,
        "total_routes": total_routes,
        "cells": cells,
        "cell_distances": distances,
        "circuity": args.circuity,
        "circuity_overrides": dict(sorted(circuity_overrides.items())),
        "calls_made": calls_made,
        "waypoint_redraws": build_stats["redraws"],
        "locations_sha256": locations_sha256,
        "duty_cycle_sha256": duty_cycle_sha256,
        "calculator_name": args.calculator_name,
    }
    manifest_path = output_path.parent / "manifest.json"
    with open(manifest_path, "w") as fh:
        json.dump(manifest, fh, indent=2)
    print(f"Manifest: {manifest_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
