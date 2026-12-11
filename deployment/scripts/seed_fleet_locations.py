# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Seed CMS fleet-locations, assign each vehicle a locationId, and write one
seed move record per location.

Spec: 2026-10-06-fi-rebalancing-stage-e § D2. Dry run by default.
``--apply`` requires ``--account-id`` and ``--stage`` checked against STS.

Layout data lives in ``deployment/config/fleet_locations_seed.json``
(spec D2 "spec D2's layout as data, not code").

Tables written (``--apply`` only):
  cms-{stage}-storage-fleet-locations   (one item per locationId)
  cms-{stage}-storage-vehicles          (update_item: set locationId, locationAssignedAt;
                                         conditional on fleetId AND attribute_not_exists(locationId))
  cms-{stage}-storage-vehicle-moves     (one seed move record per location,
                                         decidedByKind='seed')

Plan semantics (second pass, spec D2 § A1–A7 fixes):
  - One ``_build_plan()`` function used by both dry-run and apply modes.
  - Scans the vehicles table (paginated) even in dry-run mode (read-only; the process
    guard is installed before any boto3 client in dry-run mode so writes are blocked).
  - Vehicles that already carry a ``locationId`` are kept as-is (idempotent re-run).
  - The 99 vehicles that carry ``attributes.operationalCity`` go to their OWN fleet's
    nearest location (by ``lastLatitude``/``lastLongitude``, else the city's centre from
    the config); applies to all four fleets, not just rental.
  - All remaining unassigned vehicles are sorted by ``vehicleId`` (deterministic) and
    filled into locations in config order to hit per-location targets.
  - Targets use the largest-remainder algorithm on the fleet's ACTUAL vehicle count split
    by the config shares, so counts sum exactly.
  - Seed move records carry ``vins`` (sorted), ``vehiclesApproved``,
    ``vehiclesRecommended``, ``effectiveDate`` (apply UTC date), and no fields that belong
    only to operator/rule records (``fromLocationId``, ``actionId``, ``findingId``,
    ``approverSub``, predicted figures).
  - ``vins`` holds each vehicle's own ``vin`` attribute, never its ``vehicleId``: the two
    differ for some vehicles (``VEH-…`` ids, e.g. the ``operationalCity`` ones), and ADP
    refuses a move record whose ``vins`` holds anything that is not a VIN (2026-10-10:
    9 of 77 seed records carried 101 vehicleIds).  If any vehicle that would appear in a
    seed record has no ``vin``, a ``vin`` that is not 17 ISO 3779 characters, or a ``vin``
    another such vehicle also has, the script refuses (exit 2) before writing anything,
    in dry run and ``--apply`` alike.
  - ``parkingSpaces`` = ceil(1.3 × n), L2 = ceil(n / 4), DC fast only at airports —
    all computed from the plan's actual assigned counts.
  - Dry-run prints per-fleet / per-location: target, already assigned, to assign;
    totals of locations, assignments, and seed records to write.
    After a real apply, a second dry-run shows 0 to assign.

Safety:
  - Dry run is the default.  ``readonly_guard.install_process_guard()`` is
    installed before any boto3 client is created in dry-run mode.
  - ``--apply`` requires ``--account-id``.  STS ``GetCallerIdentity`` is called
    first; if the returned account does not match ``--account-id``, the script
    exits 2 with a REFUSED message.
  - Every write is conditional so a re-run writes nothing.

Chunk size is per-fleet (data-fitness.md item 1): the rental fleet's vehicles
are updated in one batch of 3,000, delivery in 800, field in 300, city in 150.

Exit codes: 0 done; 1 write or check failed; 2 refused before writing.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError

# ---------------------------------------------------------------------------
# Load layout from config file
# ---------------------------------------------------------------------------

_CONFIG_PATH = (
    Path(__file__).resolve().parent.parent / "config" / "fleet_locations_seed.json"
)


def _load_config() -> dict:
    with open(_CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


#: ISO 3779 VIN shape: 17 characters, I/O/Q excluded.  Shape only; which WMIs
#: ADP admits is ADP's rule, not this script's.
_VIN_RE = re.compile(r"[A-HJ-NPR-Z0-9]{17}")


def _seed_vin_errors(assignments: list[dict], seed_location_ids: set[str]) -> list[str]:
    """Return one message per vehicle whose ``vin`` can't go into a seed record.

    Only vehicles that would appear in a seed record are checked (their
    ``locationId`` is one of the seed's locations).  A missing or non-string
    ``vin``, one that isn't 17 ISO 3779 characters, and a ``vin`` held by more
    than one such vehicle are each refused.
    """
    errors: list[str] = []
    holders: dict[str, list[str]] = {}
    for a in assignments:
        if a.get("locationId") not in seed_location_ids:
            continue
        vid, vin = a.get("vehicleId"), a.get("vin")
        if not isinstance(vin, str) or not _VIN_RE.fullmatch(vin):
            errors.append(f"{vid}: vin {vin!r} is missing or not a 17-character "
                          f"ISO 3779 VIN (0-9, A-Z without I/O/Q)")
            continue
        holders.setdefault(vin, []).append(vid)
    for vin, vids in sorted(holders.items()):
        if len(vids) > 1:
            errors.append(f"{vin}: held by {len(vids)} vehicles {sorted(vids)!r}")
    return errors


# ---------------------------------------------------------------------------
# Nearest-location helpers
# ---------------------------------------------------------------------------

def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km between two lat/lon points."""
    r = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (math.sin(dphi / 2) ** 2
         + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2)
    return 2 * r * math.asin(math.sqrt(a))


# City → (lat, lon) fallback when a vehicle's lastLatitude/lastLongitude is absent.
# Layout data lives in fleet_locations_seed.json under "city_coords" (spec D2, S2).
# This private helper converts the config dict entry to a (lat, lon) tuple.
def _city_coords_from_config(city: str) -> tuple[float, float] | None:
    """Return (lat, lon) for *city* from the config file, or None if not found."""
    entry = _load_config().get("city_coords", {}).get(city)
    if entry is None:
        return None
    return (float(entry["lat"]), float(entry["lon"]))


def _nearest_location(lat: float, lon: float, fleet_locs: list[dict]) -> str | None:
    """Return the locationId of the fleet location nearest to (lat, lon)."""
    best_id: str | None = None
    best_dist = float("inf")
    for loc in fleet_locs:
        d = _haversine(lat, lon,
                       float(loc["latitude"]), float(loc["longitude"]))
        if d < best_dist:
            best_dist = d
            best_id = loc["locationId"]
    return best_id


# ---------------------------------------------------------------------------
# Largest-remainder allocation
# ---------------------------------------------------------------------------

def _largest_remainder(total: int, weights: list[float]) -> list[int]:
    """Allocate ``total`` items across buckets by ``weights`` using the
    largest-remainder (Hamilton) method.  Result sums exactly to ``total``.
    """
    if total <= 0 or not weights:
        return [0] * len(weights)
    exact = [total * w for w in weights]
    floors = [int(x) for x in exact]
    remainder_to_distribute = total - sum(floors)
    remainders = sorted(
        enumerate(exact[i] - floors[i] for i in range(len(weights))),
        key=lambda x: -x[1],
    )
    for k in range(remainder_to_distribute):
        floors[remainders[k][0]] += 1
    return floors


# ---------------------------------------------------------------------------
# Per-location target computation
# ---------------------------------------------------------------------------

def _compute_all_targets(fleet_counts: dict[str, int], cfg: dict) -> dict[str, int]:
    """Return {locationId: target_vehicle_count} for all four fleets.

    Targets are computed using largest-remainder on the ACTUAL fleet vehicle count
    (from the scan) split by the config shares, so they sum exactly to the actual count.
    """
    targets: dict[str, int] = {}

    # ── Rental fleet (60 locations, 12 metros × 5 locations) ──────────────
    rental_fid = cfg["rental_fleet"]["fleetId"]
    total_rental = fleet_counts.get(rental_fid, 0)
    metros = cfg["rental_fleet"]["metros"]
    total_share = sum(m["vehicle_share"] for m in metros) or 1
    metro_weights = [m["vehicle_share"] / total_share for m in metros]
    metro_targets = _largest_remainder(total_rental, metro_weights)

    for metro_cfg, metro_n in zip(metros, metro_targets):
        locs = metro_cfg["locations"]
        shares = metro_cfg["assignment_shares"]
        hub_idx = 0
        loc_weights = []
        for loc in locs:
            lt = loc["locationType"]
            if lt == "airport":
                loc_weights.append(shares["airport"])
            elif lt == "downtown":
                loc_weights.append(shares["downtown"])
            else:  # carshare_hub — assign hub1, hub2, hub3 in config order
                hub_idx += 1
                loc_weights.append(shares.get(f"hub{hub_idx}", 0.13))
        total_w = sum(loc_weights) or 1.0
        normalized = [w / total_w for w in loc_weights]
        for loc, n in zip(locs, _largest_remainder(metro_n, normalized)):
            targets[loc["locationId"]] = n

    # ── Depot fleets (delivery, field-service, city) ───────────────────────
    for fleet_key in ("delivery_fleet", "field_fleet"):
        fleet_cfg = cfg[fleet_key]
        fid = fleet_cfg["fleetId"]
        total_f = fleet_counts.get(fid, 0)
        depots = fleet_cfg["depots"]
        total_vc = sum(d["vehicle_count"] for d in depots) or 1
        weights = [d["vehicle_count"] / total_vc for d in depots]
        for depot, n in zip(depots, _largest_remainder(total_f, weights)):
            targets[depot["locationId"]] = n

    city_cfg = cfg["city_fleet"]
    fid = city_cfg["fleetId"]
    total_c = fleet_counts.get(fid, 0)
    yards = city_cfg["yards"]
    total_yvc = sum(y["vehicle_count"] for y in yards) or 1
    weights = [y["vehicle_count"] / total_yvc for y in yards]
    for yard, n in zip(yards, _largest_remainder(total_c, weights)):
        targets[yard["locationId"]] = n

    return targets


# ---------------------------------------------------------------------------
# Build the assignment plan
# ---------------------------------------------------------------------------

def _build_plan(
    location_skeletons: list[dict],
    stage: str,
    vehicles_table,
) -> dict:
    """Scan vehicles and compute assignment plan.

    Returns:
        {
          "new_assignments": [{"vehicleId", "vin", "fleetId", "locationId", "assignedAt"}],
          "already_assigned": [{"vehicleId", "vin", "locationId"}],
          "targets":  {locationId: int},
          "counts":   {locationId: int},   # actual newly assigned count
          "fleet_vehicle_ids": {fleetId: [vehicleId]},
          "vin_errors": [str],             # non-empty → main refuses before writing
        }

    Plan is deterministic: vehicles are sorted by vehicleId before assignment.
    Vehicles that already carry a locationId are skipped (idempotent re-run).
    City vehicles (operationalCity attribute, any fleet) are pinned to their
    fleet's nearest location.
    """
    cfg = _load_config()
    now = datetime.now(timezone.utc).isoformat()

    # Index skeletons by fleet
    locs_by_fleet: dict[str, list[dict]] = {}
    for loc in location_skeletons:
        locs_by_fleet.setdefault(loc["fleetId"], []).append(loc)

    # Scan all vehicles (includes locationId, lastLatitude, lastLongitude)
    all_vehicles: list[dict] = []
    paginator_kwargs: dict = {}
    while True:
        resp = vehicles_table.scan(
            FilterExpression="attribute_exists(fleetId)",
            ProjectionExpression=(
                "vehicleId, vin, fleetId, #attr, locationId, lastLatitude, lastLongitude"
            ),
            ExpressionAttributeNames={"#attr": "attributes"},
            **paginator_kwargs,
        )
        for item in resp.get("Items", []):
            vid = item.get("vehicleId", "")
            fid = item.get("fleetId", "")
            if vid and fid:
                all_vehicles.append(item)
        if "LastEvaluatedKey" not in resp:
            break
        paginator_kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    # Sort by vehicleId for determinism (A7)
    all_vehicles.sort(key=lambda v: v.get("vehicleId", ""))

    # Count per fleet
    fleet_counts: dict[str, int] = {}
    for v in all_vehicles:
        fleet_counts[v["fleetId"]] = fleet_counts.get(v["fleetId"], 0) + 1

    # Compute per-location targets
    targets = _compute_all_targets(fleet_counts, cfg)

    # Metro-aware excess redistribution (W3, spec D2 fix brief item 2):
    # When a city vehicle pins to a rental location that is already at target (or
    # would put it above target), take the excess from the other locations in the
    # same metro first, then let it spill globally.  This is done by building a
    # metro-to-locations map for the rental fleet and adjusting targets after pins
    # are computed (two-pass: first pass pins, second pass adjusts).
    # Stored for use after the pin loop below.
    _metro_for_loc: dict[str, str] = {}
    _rental_fid_key = cfg["rental_fleet"]["fleetId"]
    for _sk in location_skeletons:
        if _sk["fleetId"] == _rental_fid_key:
            _metro_for_loc[_sk["locationId"]] = _sk.get("metro", "")

    # Separate already-assigned from unassigned (A7)
    already_assigned: list[dict] = []
    to_assign: list[dict] = []
    for v in all_vehicles:
        if v.get("locationId"):
            already_assigned.append({"vehicleId": v["vehicleId"],
                                     "vin": v.get("vin"),
                                     "locationId": v["locationId"]})
        else:
            to_assign.append(v)

    # Track current counts (from already-assigned vehicles)
    counts: dict[str, int] = {loc_id: 0 for loc_id in targets}
    for aa in already_assigned:
        loc_id = aa["locationId"]
        if loc_id in counts:
            counts[loc_id] = counts.get(loc_id, 0) + 1

    # Pin city vehicles to their fleet's nearest location (A4: all fleets)
    pinned: list[tuple[str, str, str]] = []  # (vehicleId, fleetId, locationId)
    fill_vehicles: list[dict] = []
    for v in to_assign:
        attrs = v.get("attributes") or {}
        city = attrs.get("operationalCity") if attrs else None
        fid = v["fleetId"]
        fleet_locs = locs_by_fleet.get(fid, [])

        if city and fleet_locs:
            lat = v.get("lastLatitude")
            lon = v.get("lastLongitude")
            if lat is not None and lon is not None:
                loc_id = _nearest_location(float(lat), float(lon), fleet_locs)
            else:
                coords = _city_coords_from_config(city)
                if coords:
                    loc_id = _nearest_location(coords[0], coords[1], fleet_locs)
                else:
                    loc_id = None
            if loc_id:
                pinned.append((v["vehicleId"], fid, loc_id))
                counts[loc_id] = counts.get(loc_id, 0) + 1
                continue

        fill_vehicles.append(v)

    # W1/W3: Metro-aware excess redistribution for rental fleet pins.
    # A pin that places more vehicles than the location's target "steals" fill slots
    # from that location.  Take the shortfall from other locations in the same metro
    # first (reducing their targets), then let any remainder spill globally.
    #
    # W1 resume fix (P2): count ALL rental city vehicles — both newly pinned and
    # already-assigned — so that an interrupted run followed by a re-run produces the
    # same redistribution as one uninterrupted run.
    #
    # W1 two-pinned-locations fix (P3): when reducing another location's target, use
    # its available capacity (target − already_pinned_there), not its full target.
    # Otherwise, a second pinned location in the same metro absorbs more than it has.
    _city_rental_vids: set[str] = {
        v["vehicleId"]
        for v in all_vehicles
        if v.get("fleetId") == _rental_fid_key
        and (v.get("attributes") or {}).get("operationalCity")
    }
    _pin_counts_per_loc: dict[str, int] = {}
    for (_vid, _fid, _lid) in pinned:
        if _fid == _rental_fid_key:
            _pin_counts_per_loc[_lid] = _pin_counts_per_loc.get(_lid, 0) + 1
    # W1 resume fix: also count already-assigned city rental vehicles at their current
    # location, so a resumed run (city vehicles have locationId set) still redistributes.
    for _aa in already_assigned:
        if _aa["vehicleId"] in _city_rental_vids:
            _aa_lid = _aa["locationId"]
            _pin_counts_per_loc[_aa_lid] = _pin_counts_per_loc.get(_aa_lid, 0) + 1

    for _lid, _pin_count in _pin_counts_per_loc.items():
        _target = targets.get(_lid, 0)
        _excess = max(0, _pin_count - _target)
        if _excess <= 0:
            continue
        _my_metro = _metro_for_loc.get(_lid, "")
        # Reduce targets of other rental locations in the same metro in config order.
        _others = [
            _sk["locationId"]
            for _sk in location_skeletons
            if (_sk["fleetId"] == _rental_fid_key
                and _sk["locationId"] != _lid
                and _metro_for_loc.get(_sk["locationId"]) == _my_metro)
        ]
        _remaining = _excess
        for _other_id in _others:
            # W1 P3 fix: reduce by available capacity — target minus what is already
            # pinned at this other location (≥ 0).  Without this, a location with its
            # own pins can be reduced below zero, absorbing slots it no longer has.
            _available = max(
                0,
                targets.get(_other_id, 0) - _pin_counts_per_loc.get(_other_id, 0),
            )
            _reduce_by = min(_available, _remaining)
            targets[_other_id] = targets[_other_id] - _reduce_by
            _remaining -= _reduce_by
            if _remaining <= 0:
                break
        # Any leftover _remaining is a global shortfall: fill will naturally
        # under-fill the last locations in config order.

    # Fill remaining vehicles to targets in vehicleId order (A2, A7)
    # Group by fleet, then fill locations in config order
    fleet_fills: dict[str, list[str]] = {}
    for v in fill_vehicles:
        fleet_fills.setdefault(v["fleetId"], []).append(v["vehicleId"])
    # fill_vehicles is already sorted by vehicleId from the sort above

    filled: list[tuple[str, str, str]] = []  # (vehicleId, fleetId, locationId)
    for fid, vid_list in fleet_fills.items():
        fleet_locs = locs_by_fleet.get(fid, [])
        if not fleet_locs:
            continue
        vid_iter = iter(vid_list)
        for loc in fleet_locs:
            loc_id = loc["locationId"]
            current = counts.get(loc_id, 0)
            target = targets.get(loc_id, 0)
            needed = max(0, target - current)
            for _ in range(needed):
                try:
                    vid = next(vid_iter)
                    filled.append((vid, fid, loc_id))
                    counts[loc_id] = counts.get(loc_id, 0) + 1
                except StopIteration:
                    break
        # Overflow: any remaining vehicles go to last location
        last_loc = fleet_locs[-1]["locationId"]
        for vid in vid_iter:
            filled.append((vid, fid, last_loc))
            counts[last_loc] = counts.get(last_loc, 0) + 1

    # Combine pinned + filled into new_assignments dicts
    all_new = pinned + filled
    vin_of = {v["vehicleId"]: v.get("vin") for v in all_vehicles}
    new_assignments = [
        {"vehicleId": vid, "vin": vin_of.get(vid), "fleetId": fid,
         "locationId": loc_id, "assignedAt": now}
        for vid, fid, loc_id in all_new
    ]
    seed_location_ids = {loc["locationId"] for loc in location_skeletons}

    return {
        "new_assignments": new_assignments,
        "already_assigned": already_assigned,
        "targets": targets,
        "counts": counts,
        "fleet_vehicle_ids": fleet_counts,
        "vin_errors": _seed_vin_errors(new_assignments + already_assigned,
                                       seed_location_ids),
    }


# ---------------------------------------------------------------------------
# Build locations from config + actual assignment counts
# ---------------------------------------------------------------------------

def build_locations(plan_counts: dict[str, int] | None = None) -> list[dict]:
    """Return a list of location dicts (one per locationId) across all four fleets.

    ``plan_counts`` maps locationId → actual assigned vehicle count (from the plan).
    If None, parkingSpaces / charger counts are computed from the config targets
    (backward-compatible for tests that only check location structure, not capacities).

    parkingSpaces = max(1, ceil(1.3 × n))
    chargerPortsL2 = max(1, ceil(n / 4))
    chargerPortsDcFast = max(1, ceil(n / 10)) for airports, else 0
    """
    cfg = _load_config()
    now = datetime.now(timezone.utc).isoformat()
    locations: list[dict] = []

    def _caps(loc_id: str, config_n: int, loc_type: str) -> tuple[int, int, int]:
        n = plan_counts[loc_id] if (plan_counts is not None and loc_id in plan_counts) else config_n
        parking = max(1, math.ceil(n * 1.3))
        l2 = max(1, math.ceil(n / 4))
        dc = max(1, math.ceil(n / 10)) if loc_type == "airport" else 0
        return parking, l2, dc

    # ── Rental fleet (60 locations) ─────────────────────────────────────
    fleet_id = cfg["rental_fleet"]["fleetId"]
    for metro_cfg in cfg["rental_fleet"]["metros"]:
        metro = metro_cfg["metro"]
        district = metro_cfg["district"]
        vehicle_share = metro_cfg["vehicle_share"]
        shares = metro_cfg["assignment_shares"]
        hub_idx = 0
        for loc_data in metro_cfg["locations"]:
            loc_type = loc_data["locationType"]
            if loc_type == "airport":
                config_n = round(vehicle_share * shares["airport"])
            elif loc_type == "downtown":
                config_n = round(vehicle_share * shares["downtown"])
            else:
                hub_idx += 1
                config_n = round(vehicle_share * shares.get(f"hub{hub_idx}", 0.13))
            parking, l2, dc = _caps(loc_data["locationId"], config_n, loc_type)
            locations.append({
                "fleetId":            fleet_id,
                "locationId":         loc_data["locationId"],
                "name":               loc_data["name"],
                "metro":              metro,
                "district":           district,
                "locationType":       loc_type,
                "latitude":           Decimal(str(loc_data["latitude"])),
                "longitude":          Decimal(str(loc_data["longitude"])),
                "parkingSpaces":      parking,
                "chargerPortsL2":     l2,
                "chargerPortsDcFast": dc,
                "operatingHours":     loc_data["operatingHours"],
                "timeZone":           loc_data["timeZone"],
                "createdAt":          now,
                "updatedAt":          now,
            })

    # ── Delivery fleet (8 depots) ────────────────────────────────────────
    fleet_id = cfg["delivery_fleet"]["fleetId"]
    for depot in cfg["delivery_fleet"]["depots"]:
        parking, l2, dc = _caps(depot["locationId"], depot["vehicle_count"], "depot")
        locations.append({
            "fleetId":            fleet_id,
            "locationId":         depot["locationId"],
            "name":               depot["name"],
            "metro":              depot["metro"],
            "district":           depot["district"],
            "locationType":       depot["locationType"],
            "latitude":           Decimal(str(depot["latitude"])),
            "longitude":          Decimal(str(depot["longitude"])),
            "parkingSpaces":      parking,
            "chargerPortsL2":     l2,
            "chargerPortsDcFast": dc,
            "operatingHours":     depot["operatingHours"],
            "timeZone":           depot["timeZone"],
            "createdAt":          now,
            "updatedAt":          now,
        })

    # ── Field-service fleet (6 depots) ──────────────────────────────────
    fleet_id = cfg["field_fleet"]["fleetId"]
    for depot in cfg["field_fleet"]["depots"]:
        parking, l2, dc = _caps(depot["locationId"], depot["vehicle_count"], "depot")
        locations.append({
            "fleetId":            fleet_id,
            "locationId":         depot["locationId"],
            "name":               depot["name"],
            "metro":              depot["metro"],
            "district":           depot["district"],
            "locationType":       depot["locationType"],
            "latitude":           Decimal(str(depot["latitude"])),
            "longitude":          Decimal(str(depot["longitude"])),
            "parkingSpaces":      parking,
            "chargerPortsL2":     l2,
            "chargerPortsDcFast": dc,
            "operatingHours":     depot["operatingHours"],
            "timeZone":           depot["timeZone"],
            "createdAt":          now,
            "updatedAt":          now,
        })

    # ── City fleet (3 Portland yards) ───────────────────────────────────
    fleet_id = cfg["city_fleet"]["fleetId"]
    for yard in cfg["city_fleet"]["yards"]:
        parking, l2, dc = _caps(yard["locationId"], yard["vehicle_count"], "depot")
        locations.append({
            "fleetId":            fleet_id,
            "locationId":         yard["locationId"],
            "name":               yard["name"],
            "metro":              yard["metro"],
            "district":           yard["district"],
            "locationType":       yard["locationType"],
            "latitude":           Decimal(str(yard["latitude"])),
            "longitude":          Decimal(str(yard["longitude"])),
            "parkingSpaces":      parking,
            "chargerPortsL2":     l2,
            "chargerPortsDcFast": dc,
            "operatingHours":     yard["operatingHours"],
            "timeZone":           yard["timeZone"],
            "createdAt":          now,
            "updatedAt":          now,
        })

    return locations


# ---------------------------------------------------------------------------
# Location skeletons (structure only, no capacities) — used by _build_plan
# ---------------------------------------------------------------------------

def _location_skeletons() -> list[dict]:
    """Return minimal location dicts (fleetId, locationId, latitude, longitude) for
    plan computation (nearest-location distance).  No parkingSpaces.
    """
    cfg = _load_config()
    skeletons: list[dict] = []

    for metro_cfg in cfg["rental_fleet"]["metros"]:
        for loc in metro_cfg["locations"]:
            skeletons.append({
                "fleetId":    cfg["rental_fleet"]["fleetId"],
                "locationId": loc["locationId"],
                "latitude":   loc["latitude"],
                "longitude":  loc["longitude"],
                "locationType": loc["locationType"],
                "metro":      metro_cfg["metro"],
            })
    for depot in cfg["delivery_fleet"]["depots"]:
        skeletons.append({
            "fleetId":    cfg["delivery_fleet"]["fleetId"],
            "locationId": depot["locationId"],
            "latitude":   depot["latitude"],
            "longitude":  depot["longitude"],
            "locationType": depot["locationType"],
            "metro":      depot["metro"],
        })
    for depot in cfg["field_fleet"]["depots"]:
        skeletons.append({
            "fleetId":    cfg["field_fleet"]["fleetId"],
            "locationId": depot["locationId"],
            "latitude":   depot["latitude"],
            "longitude":  depot["longitude"],
            "locationType": depot["locationType"],
            "metro":      depot["metro"],
        })
    for yard in cfg["city_fleet"]["yards"]:
        skeletons.append({
            "fleetId":    cfg["city_fleet"]["fleetId"],
            "locationId": yard["locationId"],
            "latitude":   yard["latitude"],
            "longitude":  yard["longitude"],
            "locationType": yard["locationType"],
            "metro":      yard["metro"],
        })
    return skeletons


# ---------------------------------------------------------------------------
# Dry-run print
# ---------------------------------------------------------------------------

def _print_plan(plan: dict, locations: list[dict], stage: str) -> None:
    targets = plan["targets"]
    counts = plan["counts"]
    new_assignments = plan["new_assignments"]
    already_assigned = plan["already_assigned"]

    # New-assignment count per locationId
    new_by_loc: dict[str, int] = {}
    for a in new_assignments:
        lid = a["locationId"]
        new_by_loc[lid] = new_by_loc.get(lid, 0) + 1

    # Already-assigned count per locationId
    already_by_loc: dict[str, int] = {}
    for aa in already_assigned:
        lid = aa["locationId"]
        already_by_loc[lid] = already_by_loc.get(lid, 0) + 1

    print(f"=== seed_fleet_locations DRY RUN (stage={stage}) ===")
    print(f"Locations: {len(locations)}")

    locs_by_fleet: dict[str, list[dict]] = {}
    for loc in locations:
        locs_by_fleet.setdefault(loc["fleetId"], []).append(loc)

    for fid, fleet_locs in sorted(locs_by_fleet.items()):
        print(f"\n  Fleet: {fid}")
        for loc in fleet_locs:
            lid = loc["locationId"]
            target = targets.get(lid, 0)
            already = already_by_loc.get(lid, 0)
            new = new_by_loc.get(lid, 0)
            print(f"    {lid}: target={target}  already={already}  to_assign={new}")

    total_new = len(new_assignments)
    total_already = len(already_assigned)
    print(f"\nTotal locations:   {len(locations)}")
    print(f"Already assigned:  {total_already}")
    print(f"New assignments:   {total_new}")
    print(f"Total seed locations: {len(locations)}")
    if total_new == 0:
        print("Nothing to write — all vehicles already assigned.")
    else:
        print("Run with --apply --account-id <id> --stage <stage> to write.")


# ---------------------------------------------------------------------------
# Deterministic moveId
# ---------------------------------------------------------------------------

def _seed_move_id(fleet_id: str, location_id: str) -> str:
    """Deterministic moveId for the seed record (idempotent across re-runs)."""
    import hashlib
    raw = f"seed:{fleet_id}:{location_id}"
    return "move-seed-" + hashlib.sha256(raw.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Apply writes
# ---------------------------------------------------------------------------

def _write_locations(locations: list[dict], locations_table) -> None:
    """Write fleet-locations items (conditional: key absent)."""
    for loc in locations:
        try:
            locations_table.put_item(
                Item={k: v for k, v in loc.items()},
                ConditionExpression="attribute_not_exists(locationId)",
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                pass  # already exists; idempotent
            else:
                raise


def _write_vehicle_locations(
    new_assignments: list[dict],
    vehicles_table,
    fleet_id: str,
) -> None:
    """Update each vehicle's locationId (conditional on fleetId and not yet set).

    Counts ConditionalCheckFailedException: if any fire, the vehicle was not
    in the expected fleet — prints a summary and exits 1 (S1).
    """
    condition_failures: list[str] = []
    for a in new_assignments:
        if a["fleetId"] != fleet_id:
            continue
        try:
            vehicles_table.update_item(
                Key={"vehicleId": a["vehicleId"]},
                UpdateExpression="SET locationId = :lid, locationAssignedAt = :lat",
                ConditionExpression=(
                    "fleetId = :fid AND attribute_not_exists(locationId)"
                ),
                ExpressionAttributeValues={
                    ":lid": a["locationId"],
                    ":lat": a["assignedAt"],
                    ":fid": fleet_id,
                },
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                condition_failures.append(a["vehicleId"])
            else:
                raise
    if condition_failures:
        print(
            f"WARN: {len(condition_failures)} vehicle update(s) failed the fleet condition "
            f"(fleetId mismatch or locationId already set via a concurrent write): "
            f"{condition_failures[:5]!r}{'...' if len(condition_failures) > 5 else ''}",
            file=sys.stderr,
        )
        sys.exit(1)


def _write_seed_move_records(
    locations: list[dict],
    new_assignments: list[dict],
    already_assigned: list[dict],
    moves_table,
    now: str,
    apply_date: str,
) -> None:
    """Write one seed move record per location (conditional: key absent).

    Each record carries: fleetId, moveId (deterministic), toLocationId,
    vins (sorted), vehiclesRecommended = vehiclesApproved = len(vins),
    effectiveDate (apply UTC date), decidedByKind='seed', createdAt.
    No fromLocationId, actionId, findingId, approverSub, or predicted figures.

    vins is built from BOTH new_assignments AND already_assigned so that a
    re-run after a partial run (vehicles assigned, seed records not yet written)
    still produces correct non-empty vins (W1).  Each entry is the vehicle's own
    ``vin``, never its ``vehicleId``; main() has already refused any vehicle
    without a valid one (``plan["vin_errors"]``).
    """
    # Build sorted vins list per location from new + already-assigned vehicles
    vins_by_loc: dict[str, list[str]] = {loc["locationId"]: [] for loc in locations}
    for a in new_assignments:
        lid = a["locationId"]
        if lid in vins_by_loc:
            vins_by_loc[lid].append(a["vin"])
    for a in already_assigned:
        lid = a["locationId"]
        if lid in vins_by_loc:
            vins_by_loc[lid].append(a["vin"])
    for lid in vins_by_loc:
        vins_by_loc[lid].sort()

    for loc in locations:
        vins = vins_by_loc.get(loc["locationId"], [])
        move_id = _seed_move_id(loc["fleetId"], loc["locationId"])
        item = {
            "fleetId":              loc["fleetId"],
            "moveId":               move_id,
            "toLocationId":         loc["locationId"],
            "vins":                 vins,
            "vehiclesRecommended":  len(vins),
            "vehiclesApproved":     len(vins),
            "effectiveDate":        apply_date,
            "decidedByKind":        "seed",
            "createdAt":            now,
        }
        try:
            moves_table.put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(moveId)",
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                pass  # already written; idempotent
            else:
                raise


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Seed CMS fleet-locations (spec 2026-10-06-fi-rebalancing-stage-e § D2).",
        add_help=True,
    )
    p.add_argument("--stage", required=True, choices=("staging",),
                   help="Deployment stage (required; currently only 'staging' is supported)")
    p.add_argument("--apply", action="store_true", default=False,
                   help="Write to DynamoDB (default: dry run)")
    p.add_argument("--account-id", dest="account_id", default=None,
                   help="AWS account id (required with --apply)")
    p.add_argument("--region",
                   default=os.environ.get("AWS_DEFAULT_REGION", "us-west-2"))
    return p.parse_args(argv)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> None:  # noqa: C901
    args = _parse_args(argv)
    is_dry_run = not args.apply

    # Install the process-level read-only guard BEFORE any boto3 client exists
    # in dry-run mode.  The guard allows reads but blocks writes at the botocore
    # _make_api_call level (readonly_guard.md spec).
    if is_dry_run:
        import readonly_guard
        readonly_guard.install_process_guard()

    # --apply validation: --account-id is required
    if args.apply and args.account_id is None:
        print("REFUSED: --apply requires --account-id", file=sys.stderr)
        sys.exit(2)

    # STS account check (always, even in dry run — read-only call is fine)
    sts = boto3.client("sts", region_name=args.region)
    actual_account = sts.get_caller_identity()["Account"]

    if args.apply and actual_account != args.account_id:
        print(
            f"REFUSED: --account-id={args.account_id!r} but STS reports "
            f"account={actual_account!r}. Refusing to write.",
            file=sys.stderr,
        )
        sys.exit(2)

    # DDB resource (created in both modes; in dry-run the guard blocks writes)
    region = args.region
    stage = args.stage
    ddb = boto3.resource("dynamodb", region_name=region)
    vehicles_table = ddb.Table(f"cms-{stage}-storage-vehicles")

    # Build location skeletons (for fleet/location mapping in the plan)
    skeletons = _location_skeletons()

    # Build the assignment plan (scans vehicles even in dry-run)
    plan = _build_plan(skeletons, stage, vehicles_table)

    # A seed record whose vins holds anything but VINs is refused downstream (ADP);
    # refuse here, before any write and in both modes.
    if plan["vin_errors"]:
        errs = plan["vin_errors"]
        print(
            f"REFUSED: {len(errs)} vehicle(s) can't go into a seed record's vins; "
            f"nothing was written. First {min(len(errs), 10)}:\n  "
            + "\n  ".join(errs[:10]),
            file=sys.stderr,
        )
        sys.exit(2)

    # Build full location rows with parking/charger based on actual plan counts
    locations = build_locations(plan["counts"])

    if is_dry_run:
        _print_plan(plan, locations, stage)
        return

    # ── Apply ────────────────────────────────────────────────────────────
    now = datetime.now(timezone.utc).isoformat()
    apply_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    locations_table = ddb.Table(f"cms-{stage}-storage-fleet-locations")
    moves_table = ddb.Table(f"cms-{stage}-storage-vehicle-moves")

    # Write locations
    _write_locations(locations, locations_table)

    # Assign vehicles per fleet (data-fitness item 1: per-fleet chunks)
    cfg = _load_config()
    fleet_ids = [
        cfg["rental_fleet"]["fleetId"],
        cfg["delivery_fleet"]["fleetId"],
        cfg["field_fleet"]["fleetId"],
        cfg["city_fleet"]["fleetId"],
    ]
    for fleet_id in fleet_ids:
        _write_vehicle_locations(plan["new_assignments"], vehicles_table, fleet_id)

    # Write seed move records
    _write_seed_move_records(
        locations, plan["new_assignments"], plan["already_assigned"],
        moves_table, now, apply_date
    )

    print(
        f"seed_fleet_locations applied: {len(locations)} locations, "
        f"{len(plan['new_assignments'])} vehicle assignments, "
        f"{len(locations)} seed move records."
    )


if __name__ == "__main__":
    main()
