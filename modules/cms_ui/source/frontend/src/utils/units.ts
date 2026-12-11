// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The one place CMS turns a distance or speed into text.
 *
 * Storage is metric: trips store km and km/h (as the Flink TripProcessor writes
 * them), live telemetry speed is km/h, geofence radii are km. Screens show US
 * customary units: miles and mph (user decision 2026-10-01,
 * issues/2026-10-01-cms-ig-capture-defects/).
 *
 * Each formatter is named for its INPUT unit, so a call site states what it is
 * handing over. `formatMiles` / `formatMilesPerHour` exist only for values a
 * writer already stores in miles (vehicle odometer and mileage, warranty
 * miles, cost-per-mile rollups); they do no conversion.
 *
 * `src/utils/__tests__/units-guard.test.ts` fails if any screen appends a
 * distance or speed unit to a number outside this module.
 */

/** International mile, exactly. */
export const KM_PER_MILE = 1.609344;

export const DISTANCE_UNIT = "mi";
export const SPEED_UNIT = "mph";
/** Spelled-out distance unit, for form labels ("Interval (miles)"). */
export const DISTANCE_UNIT_NAME = "miles";
/** Capitalised, for chart axis titles. */
export const DISTANCE_UNIT_TITLE = "Miles";

export function kmToMiles(km: number): number {
  return km / KM_PER_MILE;
}

export function kmhToMph(kmh: number): number {
  return kmh / KM_PER_MILE;
}

/** A rate per N km expressed per N miles (e.g. events per 100 km → per 100 mi). */
export function perKmToPerMile(ratePerKm: number): number {
  return ratePerKm * KM_PER_MILE;
}

const PLACEHOLDER = "—";

function isNum(v: unknown): v is number {
  return typeof v === "number" && Number.isFinite(v);
}

function fmt(n: number, digits: number): string {
  return n.toLocaleString(undefined, {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

/** A distance stored in km, shown in miles. Non-numbers → "—". */
export function formatDistanceKm(km: number | null | undefined, digits = 1): string {
  return isNum(km) ? `${fmt(kmToMiles(km), digits)} ${DISTANCE_UNIT}` : PLACEHOLDER;
}

/** A speed stored in km/h, shown in mph. Non-numbers → "—". */
export function formatSpeedKmh(kmh: number | null | undefined, digits = 1): string {
  return isNum(kmh) ? `${fmt(kmhToMph(kmh), digits)} ${SPEED_UNIT}` : PLACEHOLDER;
}

/** A distance already stored in miles (odometer, mileage). No conversion. */
export function formatMiles(mi: number | null | undefined, digits = 0): string {
  return isNum(mi) ? `${fmt(mi, digits)} ${DISTANCE_UNIT}` : PLACEHOLDER;
}

/**
 * Floor an odometer reading to a whole number (spec 2026-10-22 decisions ~02:40Z:
 * odometers don't round up; CMS and AVX must show the same whole miles).
 * Returns null for absent or non-numeric values — the caller decides the null label.
 */
export function floorOdometer(mi: number | null | undefined): number | null {
  const n = toNumber(mi);
  return n != null ? Math.floor(n) : null;
}

/** A speed already in mph. No conversion. */
export function formatMilesPerHour(mph: number | null | undefined, digits = 1): string {
  return isNum(mph) ? `${fmt(mph, digits)} ${SPEED_UNIT}` : PLACEHOLDER;
}

/** Energy use stored in Wh/km, shown in Wh/mi. */
export function formatWhPerKm(whPerKm: number | null | undefined, digits = 0): string {
  return isNum(whPerKm) ? `${fmt(whPerKm * KM_PER_MILE, digits)} Wh/${DISTANCE_UNIT}` : PLACEHOLDER;
}

/**
 * A value that arrives with its own unit string (DTC freeze-frame signals).
 * Metric distance and speed units are converted; anything else passes through.
 */
export function formatWithUnit(value: unknown, unit: string | null | undefined): string {
  const u = (unit ?? "").trim();
  const n = toNumber(value);
  if (n !== null) {
    const lu = u.toLowerCase();
    if (lu === "km/h" || lu === "kph" || lu === "kmh") return formatSpeedKmh(n);
    if (lu === "km") return formatDistanceKm(n);
  }
  return `${value ?? ""} ${u}`.trim();
}

/** Coerce an API value that may arrive as a numeric string. */
export function toNumber(v: unknown): number | null {
  if (isNum(v)) return v;
  if (typeof v === "string" && v.trim() !== "") {
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }
  return null;
}
