// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Resolve the display label for a driver field.
 *
 * A `driverName` that is non-empty and does not start with "DRV-" or
 * "DRIVER-" is a real person name; use it. Otherwise fall back to
 * `driverId`. If neither is present, return null (caller renders "—").
 *
 * Shared by TripsTable and SafetyEventsTable so the two rules cannot drift.
 * Spec 2026-10-22-vehicle-data-consistency, decisions.md 2026-10-26 ~19:55Z.
 */
export function resolveDriverLabel(
  e: { driverId?: string | null; driverName?: string | null },
): string | null {
  const name = e.driverName?.trim();
  const nameIsReal =
    !!name && !name.startsWith('DRV-') && !name.startsWith('DRIVER-');
  const label = nameIsReal ? name : e.driverId;
  return label || null;
}
