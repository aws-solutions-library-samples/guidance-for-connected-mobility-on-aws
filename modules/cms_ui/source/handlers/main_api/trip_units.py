# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Trip distance for API fields named in miles.

issues/2026-10-01-cms-ig-capture-defects/

Trips store `totalDistance` in km (the Flink TripProcessor writes km; the
Meridian seed was converted to km). Three dashboard aggregates sum it into
fields named `miles` / `totalMiles` / `utilizationMilesPerVehicle`, and used
to put km in them unconverted. This converts at that boundary.

A trip whose distance implies more than MAX_PLAUSIBLE_TRIP_KMH over its
duration was accrued across a GPS position jump (e.g. 13,412 km in 4.5
minutes) and contributes nothing to a total. Same threshold as the trip
processor's MAX_PLAUSIBLE_SEGMENT_KMH and the UI's utils/tripSpeed.ts.
"""
from __future__ import annotations

from typing import Any, Mapping

KM_PER_MILE = 1.609344
MAX_PLAUSIBLE_TRIP_KMH = 250.0


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def plausible_trip_km(item: Mapping[str, Any]) -> float:
    """The trip's stored km, or 0.0 if absent, negative or jump-inflated."""
    km = _num(item.get("totalDistance", item.get("distance")))
    if km is None or km <= 0:
        return 0.0
    dur_ms = _num(item.get("durationMs"))
    if dur_ms is not None and dur_ms > 0:
        if km / (dur_ms / 3_600_000.0) > MAX_PLAUSIBLE_TRIP_KMH:
            return 0.0
    return km


def trip_miles(item: Mapping[str, Any]) -> float:
    """`plausible_trip_km` in miles."""
    return plausible_trip_km(item) / KM_PER_MILE
