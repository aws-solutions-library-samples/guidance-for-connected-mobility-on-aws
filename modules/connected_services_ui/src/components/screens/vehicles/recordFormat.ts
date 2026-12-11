// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * recordFormat.ts — display helpers for VehicleRecordView that are NOT in vehicleFormat.ts.
 *
 * Spec: task 8.2 S3.1b; design G8-D16.
 * Constraint: vehicleFormat.ts is owned by S3.1a — extras go here.
 */

import type { VehicleSourceLine } from "../../../api/vehicleRecordClient";

/**
 * Format a snapshot `asOf` date for display in UTC (en-US).
 * Mirrors the pattern in CMS vehicleDetailTypes.ts::formatSnapshotDate.
 */
export function formatSnapshotDate(isoDate: string): string {
  const d = new Date(isoDate.includes("T") ? isoDate : `${isoDate}T00:00:00Z`);
  return d.toLocaleDateString("en-US", { timeZone: "UTC" });
}

/**
 * First line of the source-line display (shown in Data collection tab and Overview).
 * Returns null for `none` and `unknown` — callers render special messages instead.
 */
export function formatSourceLineMain(sl: VehicleSourceLine): string | null {
  switch (sl.kind) {
    case "onboard_live":
      return "Onboard device, live";
    case "onboard_last": {
      const date = sl.lastReceivedAt ? formatSnapshotDate(sl.lastReceivedAt) : "unknown date";
      return `Onboard device, last received ${date}`;
    }
    case "feed":
      if (sl.lastReceivedAt) {
        return `Carmaker cloud feed, last received ${formatSnapshotDate(sl.lastReceivedAt)}`;
      }
      return "Carmaker cloud feed, nothing received yet";
    default:
      return null;
  }
}

/**
 * Second line of the source-line display (device attribution).
 * Non-null for onboard_live and onboard_last (spec § D5, Q1).
 */
export function formatSourceLineSub(sl: VehicleSourceLine): string | null {
  if (sl.kind !== "onboard_live" && sl.kind !== "onboard_last") return null;
  switch (sl.device) {
    case "fleetwise":
      return "FleetWise Edge agent";
    case "simulator":
      return "Live simulator";
    default:
      return null;
  }
}

/** Shared summary text for unknown source (used by Overview and Data collection tab). */
export const SOURCE_UNKNOWN_SUMMARY = "Couldn't check where this vehicle's data comes from";

/** Format a data-collection campaign target label. */
export function formatCampaignTarget(target: "vehicle" | "fleet" | "all"): string {
  switch (target) {
    case "vehicle": return "This vehicle";
    case "fleet":   return "Its fleet";
    case "all":     return "All vehicles";
  }
}
