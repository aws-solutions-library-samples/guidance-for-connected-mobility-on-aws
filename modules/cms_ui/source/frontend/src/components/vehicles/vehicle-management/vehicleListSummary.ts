// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Fleet-wide KPI counts returned by GET /api/v1/vehicles as `summary`.
 *
 * Computed server-side over every vehicle matching the request's filters,
 * before pagination (main_api/vehicle_list_summary.py). The Vehicles page used
 * to count "Connected" over the 25 loaded rows and show "Needs Service" as
 * total minus connected. issues/2026-10-01-cms-ig-capture-defects/
 */
export interface VehicleListSummary {
  connected: number | null;
  /** Vehicles with open service items or alerts. null = unavailable. */
  needsService: number | null;
  /** Count of vehicles whose service status is unknown (no maintenance data). */
  needsServiceUnknown: number | null;
  /** Fleet-wide rounded mean odometer (miles). null = unavailable. */
  avgMileage: number | null;
  /**
   * Number of vehicles whose odometer contributed to avgMileage.
   * 0 = read succeeded but no cars had an odometer; null = read failed.
   */
  avgMileageCount: number | null;
  /** ISO date string (YYYY-MM-DD) for the snapshot used to compute avgMileage. */
  avgMileageAsOf: string | null;
}

function count(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : null;
}

function dateStr(v: unknown): string | null {
  return typeof v === "string" && v.length > 0 ? v : null;
}

/**
 * Parse the API's `summary`. Absent or malformed → null fields, which the page
 * shows as unavailable ("—") rather than as 0. An older backend that predates
 * the field therefore degrades to "—", not to a wrong number.
 */
export function parseVehicleListSummary(raw: unknown): VehicleListSummary | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  return {
    connected: count(r.connected),
    needsService: count(r.needsService),
    needsServiceUnknown: count(r.needsServiceUnknown),
    avgMileage: count(r.avgMileage),
    avgMileageCount: count(r.avgMileageCount),
    avgMileageAsOf: dateStr(r.avgMileageAsOf),
  };
}
