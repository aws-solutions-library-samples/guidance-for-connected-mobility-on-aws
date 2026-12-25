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
 * VSS 6.1 (3D.4 U6, spec D11): live values arrive in VSS units from the switch on
 * (speed km/h, odometer m, tire pressure kPa; deployment/config/vss/conversions-6.1.json).
 * Trip and safety-event speeds stored before the switch hold mph samples until
 * `vss_rename --rewrite-stores` (T3.3) converts them; `formatSpeedKmh` reads them as
 * km/h, so a pre-switch row shows the same (1.609x low) text it shows today and a
 * row folded from km/h samples shows the right mph. Odometers reach screens through
 * main_api, which converts the live metres and keeps them in miles, so screens use
 * `formatMiles`. Tire pressure is shown in PSI (`kpaToPsi`, TirePressureWidget).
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
/** kPa per PSI: conversions-6.1.json "196" (PSI → kPa); pinned by a test. */
export const KPA_PER_PSI = 6.894757293168361;

export const DISTANCE_UNIT = "mi";
export const SPEED_UNIT = "mph";
/** Spelled-out distance unit, for form labels ("Interval (miles)"). */
export const DISTANCE_UNIT_NAME = "miles";
/** Capitalised, for chart axis titles. */
export const DISTANCE_UNIT_TITLE = "Miles";

/** A unit a speed limit is entered or shown in (geofence speed rules, spec 2026-12-12-geofencing D3, D8). */
export type SpeedUnitName = "mph" | "km/h";
/** The app's display speed unit as a SpeedUnitName. */
export const DISPLAY_SPEED_UNIT: SpeedUnitName = SPEED_UNIT === "mph" ? "mph" : "km/h";

/** "km/h" stays km/h; anything else is mph (an episode's `speedUnit`, decision 35). */
export function asSpeedUnitName(v: unknown): SpeedUnitName {
  return v === "km/h" ? "km/h" : "mph";
}

/** A km/h value in `unit`. */
export function kphIn(kph: number, unit: SpeedUnitName): number {
  return unit === "mph" ? kph / KM_PER_MILE : kph;
}

/** A value entered in `unit`, in km/h. */
export function toKph(value: number, unit: SpeedUnitName): number {
  return unit === "mph" ? value * KM_PER_MILE : value;
}

/** A km/h limit as a whole number in `unit`: "30 mph", "50 km/h". */
export function formatWholeSpeedKph(kph: number, unit: SpeedUnitName): string {
  return `${Math.round(kphIn(kph, unit))} ${unit}`;
}

export function kmToMiles(km: number): number {
  return km / KM_PER_MILE;
}

export function kmhToMph(kmh: number): number {
  return kmh / KM_PER_MILE;
}

/** A tire pressure in kPa (VSS 6.1) as PSI, the display unit. */
export function kpaToPsi(kpa: number): number {
  return kpa / KPA_PER_PSI;
}

/** A tire pressure in PSI (pre-switch history, vehicle row, ADP snapshot) as kPa. */
export function psiToKpa(psi: number): number {
  return psi * KPA_PER_PSI;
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
