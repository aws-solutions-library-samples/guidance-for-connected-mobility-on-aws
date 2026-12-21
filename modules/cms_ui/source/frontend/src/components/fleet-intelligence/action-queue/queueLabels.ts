// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Shared labels for cost-finding `cause` codes and action kinds. The codes
// originate from AVX's cost agent and the FI contract; both the Vehicle Cost
// tab and the fleet-wide Action Queue render these verbatim unless they're
// translated — issues/2026-10-09-fi-cost-queue-defects/ reported the raw codes
// (`charging_rate`, `low_utilisation`) leaking into the Action Queue because
// the lookup only existed in VehicleCostTab.tsx.
//
// If an unknown code appears, callers fall back to the raw code rather than
// hiding the item: unknown data is still legitimate information for the
// operator; a silent map-miss shouldn't hide a row.

/** Readable label for a `cause` code emitted by the cost agent. */
export const CAUSE_LABEL: Record<string, string> = {
  charging_rate: "Charging rate",
  charging_mix: "Charging mix",
  repeat_repair: "Repeat repair",
  low_utilisation: "Low utilisation",
  efficiency: "Efficiency",
  unclear: "Unclear",
};

/** Readable label for a recommended `action` on a cost finding. */
export const ACTION_LABEL: Record<string, string> = {
  shift_to_depot_off_peak: "Shift to depot off-peak",
  schedule_inspection: "Schedule inspection",
  reassign_or_remarket: "Reassign or remarket",
  driver_coaching: "Driver coaching",
};

export function causeLabel(code: unknown): string {
  if (typeof code !== "string" || !code) return "—";
  return CAUSE_LABEL[code] ?? code;
}

export function actionLabel(code: unknown): string {
  if (typeof code !== "string" || !code) return "—";
  return ACTION_LABEL[code] ?? code;
}
