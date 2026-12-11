// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * qualityFormat — display labels and number formats for the Population Diagnostics
 * screens (Quality Signals, Fault Patterns, pattern detail, Diagnosis Workbench,
 * Digital Thread). Issue 2026-11-10-cs-quality-screens-raw-keys-and-rates.
 *
 * The population API sends internal keys (`supplier_lot`, `build_window_4m`, `p0`)
 * and rates as fractions of a cohort's vehicles (ADP `fault_population_rates.sql`:
 * vehicles_with_raise / vehicles_in_service). Screens show people-facing labels and
 * rates per 1,000 vehicles; sorting and filtering keep working on the raw fields.
 *
 * Vocabularies mirror `services/fleet_intelligence/maker.py` (COHORT_DIMENSIONS,
 * SEVERITIES, HEALTH_KINDS, TRENDS). An unknown key is shown humanised
 * (`new_dim` → "New dim"), never dropped.
 */

const DIMENSION_LABELS: Readonly<Record<string, string>> = {
  model: "Model",
  model_year: "Model year",
  assembly_plant: "Plant",
  software_version: "Software version",
  supplier_lot: "Supplier lot",
  fleet_type: "Fleet type",
};

const BUILD_WINDOW_RE = /^build_window_(\d{1,2})m$/;
const BUILD_MONTH_RANGE_RE = /^(\d{4})-(\d{2}):(\d{4})-(\d{2})$/;
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"] as const;

const KIND_LABELS: Readonly<Record<string, string>> = {
  battery: "Battery",
  brakes: "Brakes",
  tires: "Tires",
  diagnostics: "Diagnostics",
};

// Same words as the CMS console's findings (VehicleFindings.tsx SEVERITY).
const SEVERITY_LABELS: Readonly<Record<string, string>> = {
  p0: "Urgent",
  attention: "Attention",
  soon: "Soon",
  routine: "Routine",
};

const TREND_LABELS: Readonly<Record<string, string>> = {
  rising: "Rising",
  stable: "Stable",
  falling: "Falling",
  declining: "Declining",
};

// Abbreviations a key spells in lower case (`igbt_thermal_fatigue`, `hv_battery_module`,
// `ac_rectifier_capacitor_failure`): shown in capitals.
const ACRONYMS: ReadonlySet<string> = new Set([
  "ac", "dc", "hv", "lv", "igbt", "ecu", "bms", "can", "obd", "ota", "tcu", "dtc", "vin",
  "gps", "lte", "usb", "pcb", "abs", "tpms", "id",
]);
const KEY_RE = /^[a-z0-9]+(?:_[a-z0-9]+)*$/;

/**
 * `some_key` → "Some key" (abbreviations in capitals): the fallback for a key this
 * file doesn't know yet. Text that isn't a key (it has spaces or capitals) is kept,
 * with its first letter capitalised.
 */
function humanise(key: string): string {
  if (KEY_RE.test(key)) {
    const words = key.split("_").map((w) => (ACRONYMS.has(w) ? w.toUpperCase() : w));
    const text = words.join(" ");
    return text.charAt(0).toUpperCase() + text.slice(1);
  }
  const spaced = key.replace(/_/g, " ").trim();
  if (!spaced) return key;
  return spaced.charAt(0).toUpperCase() + spaced.slice(1);
}

/** Readable name for a cohort dimension key; "—" when absent. */
export function cohortDimensionLabel(key: string | null | undefined): string {
  if (!key) return "—";
  const known = DIMENSION_LABELS[key];
  if (known) return known;
  const bw = BUILD_WINDOW_RE.exec(key);
  if (bw) {
    const months = Number(bw[1]);
    return `Build window (${String(months)} ${months === 1 ? "month" : "months"})`;
  }
  return humanise(key);
}

/**
 * Readable cohort value. Build windows arrive as "YYYY-MM:YYYY-MM" (first and last
 * build month) and are shown as "Dec 2024 – Mar 2025"; any other value is shown as sent.
 */
export function cohortValueLabel(dimension: string | null | undefined, value: string | null | undefined): string {
  if (value == null || value === "") return "—";
  if (dimension && BUILD_WINDOW_RE.test(dimension)) {
    const m = BUILD_MONTH_RANGE_RE.exec(value);
    if (m) {
      const startMonth = MONTHS[Number(m[2]) - 1];
      const endMonth = MONTHS[Number(m[4]) - 1];
      if (startMonth && endMonth) return `${startMonth} ${m[1]} – ${endMonth} ${m[3]}`;
    }
  }
  return value;
}

/** "Supplier lot: SUP-B/DUI-L05-B"; "—" when both parts are absent. */
export function formatCohort(dimension: string | null | undefined, value: string | null | undefined): string {
  if (!dimension && !value) return "—";
  return `${cohortDimensionLabel(dimension)}: ${cohortValueLabel(dimension, value)}`;
}

/** A per-1,000 number to one decimal ("16.1", "100.0"); "<0.1" for a positive value that would round to 0.0. */
export function formatPer1000(per1000: number | null | undefined): string {
  if (per1000 == null || !Number.isFinite(per1000)) return "—";
  if (per1000 > 0 && per1000 < 0.05) return "<0.1";
  return per1000.toLocaleString("en-US", { minimumFractionDigits: 1, maximumFractionDigits: 1 });
}

/** A rate (fraction of a cohort's vehicles) as a rate per 1,000 vehicles: 0.0161 → "16.1". */
export function ratePer1000(rate: number | null | undefined): number | null {
  if (rate == null || !Number.isFinite(rate)) return null;
  return rate * 1000;
}

/** A rate (fraction of a cohort's vehicles) shown per 1,000 vehicles: 0.0161 → "16.1". */
export function formatRatePer1000(rate: number | null | undefined): string {
  return formatPer1000(ratePer1000(rate));
}

/** A ratio to one decimal with "×": 5.0625 → "5.1×". */
export function formatRatio(ratio: number | null | undefined): string {
  if (ratio == null || !Number.isFinite(ratio)) return "—";
  return `${ratio.toFixed(1)}×`;
}

/** Health rollup kind: `brakes` → "Brakes". */
export function healthKindLabel(kind: string | null | undefined): string {
  if (!kind) return "—";
  return KIND_LABELS[kind] ?? humanise(kind);
}

/** Finding severity: `p0` → "Urgent", `attention` → "Attention". */
export function severityLabel(severity: string | null | undefined): string {
  if (!severity) return "—";
  return SEVERITY_LABELS[severity] ?? humanise(severity);
}

/** Pattern trend: `falling` → "Falling". */
export function trendLabel(trend: string | null | undefined): string {
  if (!trend) return "—";
  return TREND_LABELS[trend] ?? humanise(trend);
}

// maker.py projects diagnosis_source only when it is "model" or "rules": the
// investigation agent's reasoning, or the deterministic fallback when it didn't run.
const DIAGNOSIS_SOURCE_LABELS: Readonly<Record<string, string>> = {
  model: "Agent",
  rules: "Rules fallback",
};

// AVX finding schema (agents/tier2/schemas/finding.schema.json): low / medium / high.
const CONFIDENCE_LABELS: Readonly<Record<string, string>> = {
  low: "Low",
  medium: "Medium",
  high: "High",
};

// ADP fault_patterns job / digital thread writer: the one detection method today.
const DETECTION_METHOD_LABELS: Readonly<Record<string, string>> = {
  poisson_bonferroni: "Poisson test with Bonferroni correction",
};

/** Who produced a diagnosis: `model` → "Agent", `rules` → "Rules fallback". */
export function diagnosisSourceLabel(source: string | null | undefined): string {
  if (!source) return "—";
  return DIAGNOSIS_SOURCE_LABELS[source] ?? humanise(source);
}

/** Finding confidence: `low` → "Low". */
export function confidenceLabel(confidence: string | null | undefined): string {
  if (!confidence) return "—";
  return CONFIDENCE_LABELS[confidence] ?? humanise(confidence);
}

/** Pattern detection method: `poisson_bonferroni` → "Poisson test with Bonferroni correction". */
export function detectionMethodLabel(method: string | null | undefined): string {
  if (!method) return "—";
  return DETECTION_METHOD_LABELS[method] ?? humanise(method);
}

/** A p-value to four decimals; "< 0.0001" below that, so a tiny p-value never reads "0.0000". */
export function formatPValue(p: number | null | undefined): string {
  if (p == null || !Number.isFinite(p)) return "—";
  if (p < 0.0001) return "< 0.0001";
  return p.toFixed(4);
}

// ── Failure mode and decision (round 3) ──────────────────────────────────────

/**
 * A failure mode's component or mechanism. ADP's corpus stores mechanisms as keys
 * (`firmware_communication_fault`, `igbt_thermal_fatigue`) → "Firmware communication
 * fault", "IGBT thermal fatigue"; a name that is already words is shown as sent.
 */
export function failureModeTextLabel(text: string | null | undefined): string {
  if (!text) return "—";
  return humanise(text);
}

// maker.py projects decisionOutcome only when it is "approved" (the engineer took the
// agent's recommended option) or "overridden" (picked another), and decidedByKind only
// as "engineer".
const DECISION_OUTCOME_LABELS: Readonly<Record<string, string>> = {
  approved: "Recommendation approved",
  overridden: "Recommendation overridden",
  // The decision route's response also says "declined" (maker.py handle_decision).
  declined: "Declined",
};

const DECIDED_BY_LABELS: Readonly<Record<string, string>> = {
  engineer: "Engineer",
};

/** Thread decision: `approved` → "Recommendation approved", `overridden` → "Recommendation overridden". */
export function decisionOutcomeLabel(outcome: string | null | undefined): string {
  if (!outcome) return "—";
  return DECISION_OUTCOME_LABELS[outcome] ?? humanise(outcome);
}

/** Who decided: `engineer` → "Engineer". */
export function decidedByLabel(kind: string | null | undefined): string {
  if (!kind) return "—";
  return DECIDED_BY_LABELS[kind] ?? humanise(kind);
}

// ── Remedy and campaign words (round 3, beyond the two sections asked) ──────

const REMEDY_TYPE_LABELS: Readonly<Record<string, string>> = {
  software_update: "Software update",
  hardware_recall: "Hardware recall",
  monitor: "Monitor",
};

const CAMPAIGN_STATUS_LABELS: Readonly<Record<string, string>> = {
  draft: "Draft",
  issued: "Issued",
  // ADP marks an issued software campaign approved (a recall reads "issued").
  approved: "Approved",
};

/** Remedy or campaign type: `hardware_recall` → "Hardware recall". */
export function remedyTypeLabel(type: string | null | undefined): string {
  if (!type) return "—";
  return REMEDY_TYPE_LABELS[type] ?? humanise(type);
}

/** Campaign status: `draft` → "Draft". */
export function campaignStatusLabel(status: string | null | undefined): string {
  if (!status) return "—";
  return CAMPAIGN_STATUS_LABELS[status] ?? humanise(status);
}

/**
 * A campaign in words, "Software update · Approved": the same words as the Digital Thread list's
 * Campaign cell (DigitalThreadView.tsx keeps its own copy of this join; the History table uses this).
 */
export function campaignText(type: string | null | undefined, status: string | null | undefined): string {
  if (!type && !status) return "—";
  return [type ? remedyTypeLabel(type) : null, status ? campaignStatusLabel(status) : null]
    .filter(Boolean)
    .join(" · ");
}

/**
 * A thread version's step (issue 2026-11-12-cs-digital-thread-approval): `decided` →
 * "Decision recorded"; `issued` → "Campaign approved" for a software campaign ADP marked
 * approved, else "Campaign issued".
 */
export function threadStepLabel(status: string | null | undefined, campaignStatus: string | null | undefined): string {
  if (status === "decided") return "Decision recorded";
  if (status === "issued") return campaignStatus === "approved" ? "Campaign approved" : "Campaign issued";
  if (!status) return "—";
  return humanise(status);
}

// ── Digital Thread links and evidence (issue 2026-11-12-cs-digital-thread-ids-and-keys) ──

// The evidence kinds an investigation may cite (AVX `agents/fi_quality/llm.py` EVIDENCE_KINDS;
// the rules fallback cites only `quality.vehicle_reads`). A Map, so a key such as
// `constructor` can't read a prototype member.
const EVIDENCE_REF_NAMES: ReadonlyMap<string, string> = new Map([
  ["quality.pattern", "fault pattern"],
  ["quality.candidates", "candidate causes"],
  ["quality.failure_mode", "failure mode"],
  ["quality.affected_vins", "affected cars"],
  ["quality.controls", "matched cars"],
  ["quality.vehicle_reads", "cars asked"],
]);

/** An evidence kind this file doesn't know yet, in words: `quality.new_kind` → "new kind". */
function evidenceKindWords(ref: string): string {
  const last = ref.slice(ref.lastIndexOf(".") + 1);
  return last
    .split("_")
    .filter((w) => w !== "")
    .map((w) => (ACRONYMS.has(w.toLowerCase()) ? w.toUpperCase() : w.toLowerCase()))
    .join(" ");
}

/**
 * Evidence references as names, in the order cited and without repeats:
 * `["quality.pattern", "quality.controls"]` → "Fault pattern, matched cars"; "—" when none.
 * A kind not listed above is shown as words, never as the key.
 */
export function evidenceRefsText(refs: readonly string[] | null | undefined): string {
  const names: string[] = [];
  for (const ref of refs ?? []) {
    const name = EVIDENCE_REF_NAMES.get(ref) ?? evidenceKindWords(ref);
    if (name !== "" && !names.includes(name)) names.push(name);
  }
  if (names.length === 0) return "—";
  const text = names.join(", ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/**
 * A fault pattern named by its code family and cause: "P1B0 · Supplier lot SUP-B/DUI-L05-B".
 * Either part alone when only one is present; null when the item carries neither.
 */
export function patternName(
  codeFamily: string | null | undefined,
  dimension: string | null | undefined,
  value: string | null | undefined,
): string | null {
  const parts: string[] = [];
  if (codeFamily) parts.push(codeFamily);
  if (dimension && value) parts.push(`${cohortDimensionLabel(dimension)} ${cohortValueLabel(dimension, value)}`);
  else if (dimension) parts.push(cohortDimensionLabel(dimension));
  else if (value) parts.push(value);
  return parts.length > 0 ? parts.join(" · ") : null;
}

// ── Issue refusals (two-person rule) ─────────────────────────────────────────

// AVX's approve route (`lambdas/api-avx-findings/handler.py` `_second_engineer_refusal`)
// refuses an `issue_recall` or `issue_software_campaign` with 409 and one of these codes;
// CMS `services/fleet_intelligence/maker.py` `_avx_refusal` passes the code through as the
// body's `error`, which `populationClient` returns as `message`. A Map, not an object
// literal, so a code such as `constructor` can't read a prototype member.
const ISSUE_REFUSAL_TEXT: ReadonlyMap<string, string> = new Map([
  ["second_engineer_required", "A second engineer must issue this. You recorded the decision."],
  [
    "decider_not_recorded",
    "This draft can't be issued. Its decision doesn't record which engineer made it, so a second engineer can't be confirmed.",
  ],
]);

/**
 * Words for a refused Issue: a 409 with a two-person-rule code → a sentence; any other
 * status or message is returned as sent (the maker's own sentences are already words).
 */
export function issueRefusalText(status: number, message: string): string {
  if (status !== 409) return message;
  return ISSUE_REFUSAL_TEXT.get(message) ?? message;
}
