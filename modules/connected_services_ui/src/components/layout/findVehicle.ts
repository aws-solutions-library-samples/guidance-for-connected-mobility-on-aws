// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * findVehicle.ts — pure resolver for the Find vehicle top-bar search box.
 *
 * Spec: task 8.2 G8-D14.
 *
 * `resolveFindVehicle(text, listFn)` determines where to navigate after the
 * user presses Enter in the Find vehicle box:
 *
 *   1. Trim + upper-case the input; empty → null (no navigation).
 *   2. If text doesn't match `^[A-HJ-NPR-Z0-9]{1,17}$` (not a VIN-shaped
 *      string) → `/vehicles?vin=<encodeURIComponent(uppercased)>`.
 *   3. Call `listFn({vin: uppercased, limit: 2})`:
 *      - exactly one row → `/vehicles/<row.vin>`
 *      - zero, two, error, or not_configured → `/vehicles?vin=<encodeURIComponent(uppercased)>`
 *
 * `listFn` is injected so tests can stub it without needing a real HTTP call.
 * AppShell passes `(p) => listVehicles(p)` from vehicleRecordClient.
 */

import type { ListVehiclesParams, VehicleResult, VehicleListBody } from "../../api/vehicleRecordClient";

/** Accepts valid VIN characters (A-H, J, K, L, M, N, P, R-Z, 0-9), 1-17 chars. */
const VIN_PATTERN = /^[A-HJ-NPR-Z0-9]{1,17}$/;

/**
 * Stricter URI component encoder that also encodes RFC 3986 sub-delimiters
 * (`!`, `'`, `(`, `)`, `*`) which `encodeURIComponent` leaves unencoded.
 * Used for query parameter values that may contain arbitrary text.
 */
function strictEncode(str: string): string {
  return encodeURIComponent(str).replace(
    /[!'()*]/g,
    (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`,
  );
}

/**
 * Resolve the navigation target for the Find vehicle box.
 *
 * Returns a navigation path string, or `null` when the input is empty (no
 * navigation should occur).
 */
export async function resolveFindVehicle(
  text: string,
  listFn: (params: ListVehiclesParams) => Promise<VehicleResult<VehicleListBody>>,
): Promise<string | null> {
  const trimmed = text.trim();
  if (!trimmed) return null;

  const upper = trimmed.toUpperCase();

  // Not a VIN-shaped string → send to list with vin filter param
  if (!VIN_PATTERN.test(upper)) {
    return `/vehicles?vin=${strictEncode(upper)}`;
  }

  // Valid VIN shape: ask the API whether it's an exact match
  const result = await listFn({ vin: upper, limit: 2 });

  if (result.kind === "ok" && result.body.data.length === 1) {
    // Exactly one result: navigate to the record page.
    // vin may be null (_code → None from the server); fall through to list path.
    const vin = result.body.data[0]!.vin;
    if (vin == null) {
      return `/vehicles?vin=${strictEncode(upper)}`;
    }
    return `/vehicles/${encodeURIComponent(vin)}`;
  }

  // Zero, multiple, error, or not_configured: send to list with filter
  return `/vehicles?vin=${strictEncode(upper)}`;
}
