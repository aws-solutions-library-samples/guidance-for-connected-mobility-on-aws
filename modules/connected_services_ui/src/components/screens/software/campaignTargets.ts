// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * campaignTargets — the Software Campaigns "Targets" cell, in words (CMS PO prompt 442).
 *
 * A software campaign draft from ADP's digital-thread writer (engineering interface § 12,
 * ADP prompt 433) names every model and every model year, narrowed only by the pattern's
 * cause: a plant, a build window, a component lot or a software version. The cell shows each
 * target the row carries, in that order, and leaves out the ones it doesn't:
 *
 *   "Trailwind, Azimuth, … · all model years · component lot SUP-B/DUI-L05-B"
 *
 * ADP writes "every model year" as the range 0–9999; that range is never shown as numbers.
 * A lower bound of 0 or less, or an upper bound of 9999 or more, is an open bound.
 */

import type { SoftwareCampaignItem } from "../../../api/populationClient";

/** ADP's "every model year" range (interface § 12): 0 and 9999 are open bounds, not years. */
const OPEN_YEAR_MIN = 0;
const OPEN_YEAR_MAX = 9999;

function names(values: readonly string[] | null | undefined): string[] {
  return (values ?? []).map((v) => (typeof v === "string" ? v.trim() : "")).filter((v) => v !== "");
}

function counted(one: string, many: string, values: string[]): string | null {
  if (values.length === 0) return null;
  return `${values.length === 1 ? one : many} ${values.join(", ")}`;
}

function buildDate(iso: string): string {
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
}

function yearsText(min: number | null, max: number | null): string | null {
  if (min == null && max == null) return null;
  const lo = min != null && min > OPEN_YEAR_MIN ? min : null;
  const hi = max != null && max < OPEN_YEAR_MAX ? max : null;
  if (lo == null && hi == null) return "all model years";
  if (lo != null && hi != null) return lo === hi ? `model year ${lo}` : `model years ${lo}–${hi}`;
  if (lo != null) return `model year ${lo} and later`;
  return `model years up to ${hi}`;
}

function buildText(from: string | null | undefined, to: string | null | undefined): string | null {
  const f = typeof from === "string" && from.trim() ? from.trim() : null;
  const t = typeof to === "string" && to.trim() ? to.trim() : null;
  if (f && t) return `built ${buildDate(f)} – ${buildDate(t)}`;
  if (f) return `built from ${buildDate(f)}`;
  if (t) return `built up to ${buildDate(t)}`;
  return null;
}

/** The campaign's targets in words, joined by " · "; "—" when the row carries none. */
export function campaignTargetsText(item: SoftwareCampaignItem): string {
  const models = names(item.targetModels);
  const parts = [
    models.length > 0 ? models.join(", ") : null,
    yearsText(item.targetModelYearMin, item.targetModelYearMax),
    counted("plant", "plants", names(item.targetPlants)),
    buildText(item.targetBuildFrom, item.targetBuildTo),
    counted("component lot", "component lots", names(item.targetComponentLots)),
    counted("software version", "software versions", names(item.targetSoftwareVersions)),
  ].filter((p): p is string => p !== null);
  return parts.length > 0 ? parts.join(" · ") : "—";
}
