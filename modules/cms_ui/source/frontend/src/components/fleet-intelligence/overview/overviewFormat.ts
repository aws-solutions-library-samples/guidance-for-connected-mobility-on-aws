// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Number formatting shared by the overview's tiles and its KPI band, so a card
// and the tile below it can never format the same value differently.

import { PRIORITY_ORDER } from "./overviewTypes";
import type { ActionQueueCounts, CostData, Feature, QueueItem } from "./overviewTypes";

export const fmtUsd = (n: number) => `$${Math.round(n).toLocaleString("en-US")}`;
export const fmtUsdCompact = (n: number) =>
  n >= 999_500 ? `$${(n / 1_000_000).toFixed(2)}M` : n >= 10_000 ? `$${(n / 1000).toFixed(1)}K` : fmtUsd(n);
export const fmtCpm = (n: number) => `$${n.toFixed(3)}`;
export const fmtCount = (n: number) => n.toLocaleString("en-US");
/** Sign chosen after rounding to one decimal, so a tiny delta reads "0.0%", not "-0.0%". */
export const fmtSignedPct = (n: number) => {
  const r = Number(n.toFixed(1));
  return `${r > 0 ? "+" : r < 0 ? "-" : ""}${Math.abs(r).toFixed(1)}%`;
};

/** Cost per mile against its baseline, e.g. "+5.9% vs 90-day baseline"; null without both numbers. */
export function costDelta(d: CostData): { text: string; above: boolean } | null {
  if (d.cost_per_mile === null || d.baseline_cost_per_mile === null || !(d.baseline_cost_per_mile > 0)) return null;
  const pct = (d.cost_per_mile / d.baseline_cost_per_mile - 1) * 100;
  return { text: `${fmtSignedPct(pct)} vs ${d.baseline_label}`, above: Number(pct.toFixed(1)) > 0 };
}

/** Shown in place of a field the source doesn't provide. */
export const FIELD_UNAVAILABLE = "Unavailable";
/** Shown in place of the baseline delta when the source has no baseline field. */
export const BASELINE_UNAVAILABLE = "Baseline unavailable";
/** Shown when the cost source was read but the scope has no miles to divide by. */
export const NO_COST_DATA = "No miles recorded for this scope";

export const targetText = (pct: number) => `Target ${pct}%`;

/**
 * The Action Queue tile's figures counted from its items: the path for sample data and for a
 * main_api older than the `view` parameter, which sends every pending item. With a newer main_api
 * the tile gets the same figures from the route's summary (fiApiSources `countsFromSummary`).
 */
export function countsFromItems(items: QueueItem[]): ActionQueueCounts {
  const by_priority = Object.fromEntries(
    PRIORITY_ORDER.map((p) => [p, { count: 0, value_usd: 0 }]),
  ) as ActionQueueCounts["by_priority"];
  let savings = 0;
  let recovery = 0;
  const by_feature: Partial<Record<Feature, number>> = {};
  for (const i of items) {
    by_priority[i.priority].count += 1;
    by_priority[i.priority].value_usd += i.estimated_value_usd ?? 0;
    by_feature[i.feature] = (by_feature[i.feature] ?? 0) + 1;
    if (i.value_kind === "savings") savings += i.estimated_value_usd ?? 0;
    if (i.value_kind === "recovery") recovery += i.estimated_value_usd ?? 0;
  }
  return {
    pending: items.length,
    needs_you: items.filter((i) => i.operator_required_reason).length,
    agents: new Set(items.map((i) => i.agent)).size,
    savings_usd: savings,
    recovery_usd: recovery,
    by_priority,
    by_feature,
  };
}
