// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * vehicleFormat.ts — display-word helpers for vehicle record fields.
 *
 * Spec: task 8.2 S3.1a; design G8-D16 (words).
 *
 * Rules (all from G8-D16):
 *   - null value → "No reading yet"
 *   - snapshotStatus "error" is handled by callers (they render "Couldn't load")
 *   - real 0 prints as a number (not "No reading yet") — see formatBatteryCharge
 *   - basis is never rendered; ADP and generated never appear in output
 *
 * Exported functions (exact names — tests import these by name):
 *   formatOdometer, formatBatteryCharge, formatBatteryHealth,
 *   formatBatteryAge, formatUsage, formatConnectionType
 */

// ── Numeric formatters ────────────────────────────────────────────────────────

/**
 * Odometer value in miles.
 *
 * Math.floor + en-US grouping + " mi".
 * null → "No reading yet". 0 → "0 mi" (real-0 positive control).
 */
export function formatOdometer(value: number | null): string {
  if (value === null) return "No reading yet";
  return `${Math.floor(value).toLocaleString("en-US")} mi`;
}

/**
 * Battery state of charge as a percentage.
 *
 * One decimal max + "%".
 * null → "No reading yet". 0 → "0%" — a real 0 must print as "0%", not
 * "No reading yet" (G8-D16: "A real 0 prints 0"; contract: batteryCharge.value = 0).
 */
export function formatBatteryCharge(value: number | null): string {
  if (value === null) return "No reading yet";
  // parseFloat removes trailing zero after one decimal
  return `${parseFloat(value.toFixed(1))}%`;
}

/**
 * Battery state of health as a percentage.
 *
 * One decimal max + "%".
 * null → "No reading yet". 0 → "0%".
 */
export function formatBatteryHealth(value: number | null): string {
  if (value === null) return "No reading yet";
  return `${parseFloat(value.toFixed(1))}%`;
}

/**
 * Battery age in days.
 *
 * Integer + " days".
 * null → "No reading yet". 0 → "0 days".
 */
export function formatBatteryAge(value: number | null): string {
  if (value === null) return "No reading yet";
  return `${Math.round(value)} days`;
}

// ── Identity formatters ───────────────────────────────────────────────────────

/**
 * Fleet / usage type display label.
 *
 * "rental"       → "Rental"
 * "delivery"     → "Delivery"
 * "field" | "field_service" → "Field service"
 * "public"       → "Public"
 * "city"         → "City"
 * null / unknown → "Not recorded"
 */
export function formatUsage(fleetType: string | null): string {
  switch (fleetType) {
    case "rental":       return "Rental";
    case "delivery":     return "Delivery";
    case "field":
    case "field_service": return "Field service";
    case "public":       return "Public";
    case "city":         return "City";
    default:             return "Not recorded";
  }
}

/**
 * Connection / data-delivery type display label.
 *
 * "onboard" → "Onboard device"
 * "cloud"   → "Carmaker cloud feed"
 * null      → "Not recorded"
 */
export function formatConnectionType(connectionType: string | null): string {
  switch (connectionType) {
    case "onboard": return "Onboard device";
    case "cloud":   return "Carmaker cloud feed";
    default:        return "Not recorded";
  }
}
