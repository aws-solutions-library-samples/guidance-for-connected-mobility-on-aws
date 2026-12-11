// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Fastest whole-trip average a stored distance may imply before the distance
 * is treated as corrupted by a position jump. Matches the trip processor's
 * MAX_PLAUSIBLE_SEGMENT_KMH. Inputs are stored units: km and km/h.
 */
export const MAX_PLAUSIBLE_TRIP_SPEED = 250;

/**
 * Display guard for stored trip average speed.
 *
 * issues/2026-10-01-cms-ig-capture-defects/ — 7,193 staging trips store an
 * averageSpeed above their maxSpeed (one averages 202,030 km/h), because the
 * trip processor divided accrued GPS distance, including position jumps, by
 * elapsed time. The processor now averages the speed samples instead, but the
 * existing rows keep the old value. An average above the maximum is impossible,
 * so it is shown as unavailable rather than as a number.
 *
 * Returns the average if it is a finite, non-negative number no greater than
 * the max (when a max is known) and no greater than MAX_PLAUSIBLE_TRIP_SPEED,
 * else null. Both inputs are km/h, as stored; convert for display afterwards.
 */
export function plausibleAverageSpeed(
  avg: number | null | undefined,
  max: number | null | undefined
): number | null {
  if (typeof avg !== "number" || !Number.isFinite(avg) || avg < 0) return null;
  // Rows from writers with no speed signal carry maxSpeed 0 or nothing, so the
  // max check alone lets their jump-inflated averages through. No road
  // vehicle averages above the processor's segment cap.
  if (avg > MAX_PLAUSIBLE_TRIP_SPEED) return null;
  if (typeof max === "number" && Number.isFinite(max) && max > 0 && avg > max + 0.05) {
    return null;
  }
  return avg;
}

/**
 * A stored trip's display distance in km, or null when it is missing or was
 * accrued across a GPS jump. Takes the raw row: prefers `durationMs`, falls
 * back to `duration` in minutes (the shape list routes return).
 */
export function plausibleTripKm(trip: {
  totalDistance?: unknown;
  distance?: unknown;
  durationMs?: unknown;
  duration?: unknown;
}): number | null {
  const num = (v: unknown): number | null => {
    const n = typeof v === "string" && v.trim() !== "" ? Number(v) : v;
    return typeof n === "number" && Number.isFinite(n) ? n : null;
  };
  const km = num(trip.totalDistance) ?? num(trip.distance);
  const ms = num(trip.durationMs);
  const minutes = ms !== null ? ms / 60000 : num(trip.duration);
  return plausibleTripDistance(km, minutes);
}

/**
 * Display guard for stored trip max speed (km/h): a positive number no greater
 * than MAX_PLAUSIBLE_TRIP_SPEED, else null. A row from a writer with no speed
 * signal carries 0, which is not a speed.
 */
export function plausibleMaxSpeed(max: number | null | undefined): number | null {
  if (typeof max !== "number" || !Number.isFinite(max) || max <= 0) return null;
  return max > MAX_PLAUSIBLE_TRIP_SPEED ? null : max;
}

/**
 * Display guard for stored trip distance. The same staging rows include
 * distances accrued across GPS jumps (13,412 km in 4.5 minutes). Returns null
 * when distance / duration is faster than any road vehicle; otherwise the
 * distance. Unknown duration → the distance is returned unchanged.
 */
export function plausibleTripDistance(
  distance: number | null | undefined,
  durationMinutes: number | null | undefined
): number | null {
  if (typeof distance !== "number" || !Number.isFinite(distance) || distance < 0) return null;
  if (typeof durationMinutes !== "number" || !Number.isFinite(durationMinutes) || durationMinutes <= 0) {
    return distance;
  }
  return distance / (durationMinutes / 60) > MAX_PLAUSIBLE_TRIP_SPEED ? null : distance;
}
