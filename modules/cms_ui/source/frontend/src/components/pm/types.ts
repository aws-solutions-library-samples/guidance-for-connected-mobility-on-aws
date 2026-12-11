// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Shared types and labels for PM Compliance (AVX spec 2026-10-05
 * fi-fleet-health-stage-d, D6/D17). Compliance comes from ADP's `pm_vehicle_status`
 * through the FI health cache (`GET /pm/compliance`); plans are CMS rows
 * (`/pm/plans`). The wire shapes live in `../fleet-health/fleetHealthApi.ts`, which
 * the contract test pins against the handlers.
 */

import type { PmComplianceRow, PmPlanAppliesTo, PmPlanRow } from "../fleet-health/fleetHealthApi";

export type { PmComplianceRow, PmPlanAppliesTo, PmPlanRow };

/** The task codes the plan routes accept (`pm_plans.TASK_CODES`). */
export const PM_TASK_CODES = [
  "TIRE_ROTATION", "BRAKE_INSPECTION", "SCHEDULED_MAINTENANCE",
  "HV_BATTERY_CHECK", "CABIN_FILTER", "OIL_CHANGE",
] as const;
export type PmTaskCode = (typeof PM_TASK_CODES)[number];

export const PM_TASK_LABELS: Record<string, string> = {
  TIRE_ROTATION: "Tire rotation",
  BRAKE_INSPECTION: "Brake inspection",
  SCHEDULED_MAINTENANCE: "Scheduled maintenance",
  HV_BATTERY_CHECK: "HV battery check",
  CABIN_FILTER: "Cabin filter",
  OIL_CHANGE: "Oil change",
};
export const taskLabel = (code: string): string => PM_TASK_LABELS[code] ?? code;

/** Plan basis (`pm_plans.BASES`): a calendar interval in days or a mileage interval in miles. */
export type PmBasis = "calendar" | "mileage";
export const PM_BASIS_LABELS: Record<PmBasis, string> = {
  calendar: "Calendar",
  mileage: "Mileage",
};

export const PM_POWERTRAINS = ["ev", "hybrid", "ice"] as const;
export const POWERTRAIN_LABELS: Record<string, string> = {
  ev: "Electric", hybrid: "Hybrid", ice: "Gasoline",
};

/** `pm_vehicle_status.status`. `no_history` is never overdue (spec D6). */
export type PmStatus = "overdue" | "due" | "current" | "no_history";
export const PM_STATUSES: PmStatus[] = ["overdue", "due", "current", "no_history"];
export const PM_STATUS_LABELS: Record<PmStatus, string> = {
  overdue: "Overdue",
  due: "Due",
  current: "Current",
  no_history: "No service history",
};
/** Why a vehicle reads `no_history`: said wherever the status is shown. */
export const NO_HISTORY_REASON =
  "No service record, closed repair order or recorded completion for this task yet, so its due date can't be worked out.";

/** Where the last completion came from (`pm_vehicle_status.last_done_source`). */
export const DONE_SOURCE_LABELS: Record<string, string> = {
  service_records: "Service record",
  dms_repair_order: "Repair order",
  operator: "Recorded by an operator",
};

/** "Electric, hybrid · Azimuth · 2022–2024", or "Vehicle VEH-…" for a single-vehicle plan. */
export function describeAppliesTo(a: PmPlanAppliesTo): string {
  if (a.vehicleId) return `Vehicle ${a.vehicleId}`;
  const parts: string[] = [];
  if (a.powertrains?.length) {
    const names = a.powertrains.map((p) => POWERTRAIN_LABELS[p] ?? p);
    parts.push(names[0] + (names.length > 1 ? `, ${names.slice(1).map((n) => n.toLowerCase()).join(", ")}` : ""));
  }
  if (a.models?.length) parts.push(a.models.join(", "));
  if (a.modelYearMin != null || a.modelYearMax != null) {
    if (a.modelYearMin != null && a.modelYearMax != null) parts.push(`${a.modelYearMin}–${a.modelYearMax}`);
    else if (a.modelYearMin != null) parts.push(`${a.modelYearMin} and later`);
    else parts.push(`${a.modelYearMax} and earlier`);
  }
  return parts.length ? parts.join(" · ") : "Every vehicle";
}

/**
 * The plan a "Mark done" on (vehicle, task) records against: the vehicle's own plan for
 * the task, else the fleet's first plan for the task. ADP credits a completion by its own
 * VIN and task (each completion carries the VIN), so any plan for the task will do; the
 * vehicle's own plan is preferred so the record sits where an operator would look.
 * Null when the fleet has no plan for the task.
 */
export function planForCompletion(plans: PmPlanRow[], vehicleId: string, taskCode: string): PmPlanRow | null {
  const forTask = plans.filter((p) => p.taskCode === taskCode);
  return forTask.find((p) => p.appliesTo.vehicleId === vehicleId)
    ?? [...forTask].filter((p) => !p.appliesTo.vehicleId).sort((a, b) => a.planId.localeCompare(b.planId))[0]
    ?? null;
}

/** Today's date in UTC, as the routes take it. */
export const todayUtc = (): string => new Date().toISOString().slice(0, 10);
