// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * qualityFormat tests — issue 2026-11-10-cs-quality-screens-raw-keys-and-rates.
 *
 * Pins the people-facing words and number formats the Population Diagnostics
 * screens use, and checks every key the population API can send
 * (services/fleet_intelligence/maker.py) gets a label that is not the raw key.
 */

import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

import {
  cohortDimensionLabel,
  cohortValueLabel,
  confidenceLabel,
  campaignStatusLabel,
  campaignText,
  decidedByLabel,
  decisionOutcomeLabel,
  detectionMethodLabel,
  diagnosisSourceLabel,
  evidenceRefsText,
  failureModeTextLabel,
  formatCohort,
  formatPer1000,
  formatPValue,
  formatRatePer1000,
  formatRatio,
  healthKindLabel,
  issueRefusalText,
  patternName,
  ratePer1000,
  remedyTypeLabel,
  severityLabel,
  threadStepLabel,
  trendLabel,
} from "../qualityFormat";

// ── Dimension labels ─────────────────────────────────────────────────────────

describe("cohortDimensionLabel", () => {
  it.each([
    ["model", "Model"],
    ["model_year", "Model year"],
    ["assembly_plant", "Plant"],
    ["software_version", "Software version"],
    ["supplier_lot", "Supplier lot"],
    ["fleet_type", "Fleet type"],
    ["build_window_2m", "Build window (2 months)"],
    ["build_window_3m", "Build window (3 months)"],
    ["build_window_4m", "Build window (4 months)"],
    ["build_window_1m", "Build window (1 month)"],
  ])("%s → %s", (key, label) => {
    expect(cohortDimensionLabel(key)).toBe(label);
  });

  it("humanises a key it doesn't know rather than dropping it", () => {
    expect(cohortDimensionLabel("battery_chemistry")).toBe("Battery chemistry");
  });

  it("shows a dash for a missing key", () => {
    expect(cohortDimensionLabel(null)).toBe("—");
    expect(cohortDimensionLabel("")).toBe("—");
  });
});

// ── Cohort values ────────────────────────────────────────────────────────────

describe("cohortValueLabel", () => {
  it("shows a build window's month range as month names", () => {
    expect(cohortValueLabel("build_window_4m", "2024-12:2025-03")).toBe("Dec 2024 – Mar 2025");
    expect(cohortValueLabel("build_window_2m", "2026-02:2026-03")).toBe("Feb 2026 – Mar 2026");
  });

  it("keeps a build-window value it can't parse as sent", () => {
    expect(cohortValueLabel("build_window_3m", "2024-13:2025-02")).toBe("2024-13:2025-02");
    expect(cohortValueLabel("build_window_3m", "early 2024")).toBe("early 2024");
  });

  it("leaves other dimensions' values as sent", () => {
    expect(cohortValueLabel("supplier_lot", "SUP-B/DUI-L05-B")).toBe("SUP-B/DUI-L05-B");
    // A month-range-shaped value on another dimension is not reformatted.
    expect(cohortValueLabel("software_version", "2024-12:2025-03")).toBe("2024-12:2025-03");
  });

  it("shows a dash for a missing value", () => {
    expect(cohortValueLabel("model", null)).toBe("—");
  });
});

describe("formatCohort", () => {
  it("joins the readable dimension and value", () => {
    expect(formatCohort("supplier_lot", "SUP-B/DUI-L06-B")).toBe("Supplier lot: SUP-B/DUI-L06-B");
    expect(formatCohort("build_window_4m", "2024-12:2025-03")).toBe("Build window (4 months): Dec 2024 – Mar 2025");
    expect(formatCohort("assembly_plant", "RNO")).toBe("Plant: RNO");
  });

  it("shows a dash when both parts are missing", () => {
    expect(formatCohort(null, null)).toBe("—");
  });
});

// ── Rates and ratios ─────────────────────────────────────────────────────────

describe("formatRatePer1000", () => {
  it.each([
    [0.0161, "16.1"],
    [0.0018, "1.8"],
    [0.1, "100.0"],
    [0.0545, "54.5"],
    [0.0006, "0.6"],
    [0, "0.0"],
    [1.25, "1,250.0"],
  ])("%f → %s", (rate, shown) => {
    expect(formatRatePer1000(rate)).toBe(shown);
  });

  it("shows <0.1 for a positive rate that would round to zero", () => {
    expect(formatRatePer1000(0.00001)).toBe("<0.1");
  });

  it("shows a dash for a missing or non-finite rate", () => {
    expect(formatRatePer1000(null)).toBe("—");
    expect(formatRatePer1000(undefined)).toBe("—");
    expect(formatRatePer1000(Number.NaN)).toBe("—");
  });

  it("never prints the four-decimal fraction", () => {
    for (const rate of [0.0161, 0.0018, 0.1, 0.0325, 0.0006]) {
      expect(formatRatePer1000(rate)).not.toMatch(/^0\.\d{4}$/);
    }
  });
});

describe("ratePer1000 and formatPer1000", () => {
  it("scales a fraction to per 1,000", () => {
    expect(ratePer1000(0.0161)).toBeCloseTo(16.1, 10);
    expect(ratePer1000(null)).toBeNull();
  });

  it("formats an already-scaled value to one decimal", () => {
    expect(formatPer1000(16.1)).toBe("16.1");
    expect(formatPer1000(100)).toBe("100.0");
  });
});

describe("formatRatio", () => {
  it("shows one decimal with ×", () => {
    expect(formatRatio(5.0625)).toBe("5.1×");
    expect(formatRatio(9)).toBe("9.0×");
    expect(formatRatio(2.618)).toBe("2.6×");
  });

  it("shows a dash for a missing ratio", () => {
    expect(formatRatio(null)).toBe("—");
  });
});

// ── Kind, severity, trend ────────────────────────────────────────────────────

describe("healthKindLabel, severityLabel, trendLabel", () => {
  it.each([
    ["battery", "Battery"],
    ["brakes", "Brakes"],
    ["tires", "Tires"],
    ["diagnostics", "Diagnostics"],
  ])("kind %s → %s", (key, label) => {
    expect(healthKindLabel(key)).toBe(label);
  });

  it.each([
    ["p0", "Urgent"],
    ["attention", "Attention"],
    ["soon", "Soon"],
    ["routine", "Routine"],
  ])("severity %s → %s", (key, label) => {
    expect(severityLabel(key)).toBe(label);
  });

  it.each([
    ["rising", "Rising"],
    ["stable", "Stable"],
    ["falling", "Falling"],
  ])("trend %s → %s", (key, label) => {
    expect(trendLabel(key)).toBe(label);
  });
});

// ── p-values, diagnosis source, confidence, detection method (round 2) ────────

describe("formatPValue", () => {
  it.each([
    [0.0000001, "< 0.0001"],
    [0, "< 0.0001"],
    [0.00009999, "< 0.0001"],
    [0.0001, "0.0001"],
    [0.0004, "0.0004"],
    [0.03, "0.0300"],
  ])("%f → %s", (p, shown) => {
    expect(formatPValue(p)).toBe(shown);
  });

  it("never prints 0.0000", () => {
    for (const p of [0, 1e-12, 0.00004]) {
      expect(formatPValue(p)).not.toBe("0.0000");
    }
  });

  it("shows a dash for a missing p-value", () => {
    expect(formatPValue(null)).toBe("—");
    expect(formatPValue(Number.NaN)).toBe("—");
  });
});

describe("diagnosisSourceLabel, confidenceLabel, detectionMethodLabel", () => {
  it.each([
    ["model", "Agent"],
    ["rules", "Rules fallback"],
  ])("diagnosis source %s → %s", (key, label) => {
    expect(diagnosisSourceLabel(key)).toBe(label);
  });

  it.each([
    ["low", "Low"],
    ["medium", "Medium"],
    ["high", "High"],
  ])("confidence %s → %s", (key, label) => {
    expect(confidenceLabel(key)).toBe(label);
  });

  it("names the Poisson test with its correction", () => {
    expect(detectionMethodLabel("poisson_bonferroni")).toBe("Poisson test with Bonferroni correction");
  });

  it("humanises an unknown value and dashes a missing one", () => {
    expect(detectionMethodLabel("cusum_drift")).toBe("Cusum drift");
    expect(diagnosisSourceLabel(null)).toBe("—");
    expect(confidenceLabel(undefined)).toBe("—");
  });
});

// ── Failure mode text and decision (round 3) ─────────────────────────────────

// Every mechanism in ADP's staging engineering corpus (AVX fixture
// scripts/tests/fi_loop_world/fixtures/staging-2026-10-22/ddb-scan-adp-staging-engineering-corpus.json).
const CORPUS_MECHANISMS = [
  "firmware_communication_fault", "electrolyte_depletion", "insulation_degradation", "igbt_thermal_fatigue",
  "interlock_circuit_failure", "pilot_circuit_degradation", "impeller_fatigue_cracking", "resolver_signal_noise",
  "gate_driver_overvoltage", "ac_rectifier_capacitor_failure", "coolant_flow_restriction", "actuator_stiction",
  "undetermined", "shaft_seal_degradation", "antenna_hardware_failure",
];

describe("failureModeTextLabel", () => {
  it.each([
    ["firmware_communication_fault", "Firmware communication fault"],
    ["igbt_thermal_fatigue", "IGBT thermal fatigue"],
    ["ac_rectifier_capacitor_failure", "AC rectifier capacitor failure"],
    ["hv_battery_module", "HV battery module"],
    ["telematics_unit", "Telematics unit"],
    ["undetermined", "Undetermined"],
  ])("%s → %s", (key, label) => {
    expect(failureModeTextLabel(key)).toBe(label);
  });

  it("keeps text that is already words (no abbreviation guessing inside sentences)", () => {
    expect(failureModeTextLabel("Telematics Unit")).toBe("Telematics Unit");
    expect(failureModeTextLabel("seal wear can leak coolant")).toBe("Seal wear can leak coolant");
  });

  it("shows a dash when absent", () => {
    expect(failureModeTextLabel(null)).toBe("—");
    expect(failureModeTextLabel("")).toBe("—");
  });

  it("labels every mechanism in the staging corpus without underscores", () => {
    for (const key of CORPUS_MECHANISMS) {
      const shown = failureModeTextLabel(key);
      expect(shown, key).not.toMatch(/_/);
      expect(shown.charAt(0), key).toBe(shown.charAt(0).toUpperCase());
    }
  });
});

describe("decisionOutcomeLabel and decidedByLabel", () => {
  it.each([
    ["approved", "Recommendation approved"],
    ["overridden", "Recommendation overridden"],
  ])("outcome %s → %s", (key, label) => {
    expect(decisionOutcomeLabel(key)).toBe(label);
  });

  it("labels the engineer and dashes a missing value", () => {
    expect(decidedByLabel("engineer")).toBe("Engineer");
    expect(decidedByLabel(null)).toBe("—");
    expect(decisionOutcomeLabel(undefined)).toBe("—");
  });
});

describe("remedyTypeLabel, campaignStatusLabel, declined", () => {
  it.each([
    ["software_update", "Software update"],
    ["hardware_recall", "Hardware recall"],
    ["monitor", "Monitor"],
    ["ota_reflash", "OTA reflash"],
  ])("remedy %s → %s", (key, label) => {
    expect(remedyTypeLabel(key)).toBe(label);
  });

  it("labels campaign statuses and the declined decision", () => {
    expect(campaignStatusLabel("draft")).toBe("Draft");
    expect(campaignStatusLabel("issued")).toBe("Issued");
    expect(decisionOutcomeLabel("declined")).toBe("Declined");
    expect(remedyTypeLabel(null)).toBe("—");
  });
});

// ── The approval as its own step (issue 2026-11-12-cs-digital-thread-approval) ──

describe("campaignStatusLabel approved, campaignText, threadStepLabel", () => {
  it("labels an approved software campaign", () => {
    expect(campaignStatusLabel("approved")).toBe("Approved");
  });

  it.each([
    ["software_update", "approved", "Software update · Approved"],
    ["software_update", "draft", "Software update · Draft"],
    ["hardware_recall", "issued", "Hardware recall · Issued"],
    ["software_update", null, "Software update"],
    [null, "approved", "Approved"],
    [null, null, "—"],
  ])("campaign %s / %s → %s", (type, status, text) => {
    expect(campaignText(type, status)).toBe(text);
  });

  it.each([
    ["decided", "draft", "Decision recorded"],
    ["decided", null, "Decision recorded"],
    ["issued", "approved", "Campaign approved"],
    ["issued", "issued", "Campaign issued"],
    ["issued", null, "Campaign issued"],
    ["closed", null, "Closed"],
    [null, "approved", "—"],
  ])("step %s / %s → %s", (status, campaignStatus, label) => {
    expect(threadStepLabel(status, campaignStatus)).toBe(label);
  });
});

// ── Parity with the population API's vocabularies ────────────────────────────

const MAKER_PY = resolve(__dirname, "../../../../../../services/fleet_intelligence/maker.py");

/** Quoted keys in `NAME = frozenset({...})` or `NAME = (...)` in maker.py. */
function makerVocabulary(source: string, name: string): string[] {
  const m = new RegExp(`^${name} = (?:frozenset\\()?[({]([^)}]*)[)}]`, "m").exec(source);
  if (!m) throw new Error(`${name} not found in maker.py`);
  return [...m[1].matchAll(/"([a-z0-9_]+)"/g)].map((x) => x[1]);
}

describe("every key the population API sends gets a readable label", () => {
  const source = readFileSync(MAKER_PY, "utf8");

  const cases: [string, number, (k: string) => string][] = [
    ["COHORT_DIMENSIONS", 9, cohortDimensionLabel],
    ["SEVERITIES", 4, severityLabel],
    ["HEALTH_KINDS", 4, healthKindLabel],
    ["TRENDS", 3, trendLabel],
    // issue 2026-11-12-cs-digital-thread-approval: the thread's campaign and step words.
    ["THREAD_CAMPAIGN_STATUSES", 3, campaignStatusLabel],
    ["THREAD_STATUSES", 3, (k) => threadStepLabel(k, null)],
  ];

  it.each(cases)("%s", (name, minimum, label) => {
    const keys = makerVocabulary(source, name);
    // Positive control: the parse found the whole vocabulary.
    expect(keys.length).toBeGreaterThanOrEqual(minimum);
    for (const key of keys) {
      const shown = label(key);
      expect(shown, key).not.toBe(key);
      expect(shown, key).not.toMatch(/_/);
      expect(shown.charAt(0), key).toBe(shown.charAt(0).toUpperCase());
    }
  });

  it("every decision outcome and decider kind maker.py projects gets a label", () => {
    const outcomes = /row\.get\("decisionOutcome"\) in \(([^)]*)\)/.exec(source);
    expect(outcomes).not.toBeNull();
    const keys = [...(outcomes?.[1] ?? "").matchAll(/"([a-z0-9_]+)"/g)].map((x) => x[1]);
    expect(keys).toEqual(expect.arrayContaining(["approved", "overridden"]));
    for (const key of keys) {
      expect(decisionOutcomeLabel(key), key).not.toBe(key);
      expect(decisionOutcomeLabel(key), key).not.toMatch(/_/);
    }
    const kind = /"([a-z0-9_]+)" if row\.get\("decidedByKind"\) ==/.exec(source);
    expect(kind?.[1]).toBe("engineer");
    expect(decidedByLabel(kind?.[1])).toBe("Engineer");
  });

  it("every diagnosis source maker.py projects gets a label", () => {
    // maker.py: `... if root.get("diagnosis_source") in ("model", "rules") else None` (twice).
    const matches = [...source.matchAll(/"diagnosis_source"\) in \(([^)]*)\)/g)];
    expect(matches.length).toBeGreaterThanOrEqual(1);
    for (const m of matches) {
      const keys = [...m[1].matchAll(/"([a-z0-9_]+)"/g)].map((x) => x[1]);
      expect(keys.length).toBeGreaterThanOrEqual(2);
      for (const key of keys) {
        const shown = diagnosisSourceLabel(key);
        expect(shown, key).not.toBe(key);
        expect(shown.charAt(0), key).toBe(shown.charAt(0).toUpperCase());
      }
    }
  });

  it("the dimension parse includes the keys o1 filmed raw", () => {
    const keys = makerVocabulary(source, "COHORT_DIMENSIONS");
    expect(keys).toEqual(expect.arrayContaining(["supplier_lot", "build_window_4m", "assembly_plant"]));
  });
});

// ── Issue refusals (issue 2026-11-10-cs-issue-refusal-wording) ───────────────

describe("issueRefusalText", () => {
  it("words AVX's second_engineer_required 409", () => {
    expect(issueRefusalText(409, "second_engineer_required")).toBe(
      "A second engineer must issue this. You recorded the decision.",
    );
  });

  it("words AVX's decider_not_recorded 409", () => {
    expect(issueRefusalText(409, "decider_not_recorded")).toBe(
      "This draft can't be issued. Its decision doesn't record which engineer made it, so a second engineer can't be confirmed.",
    );
  });

  it("returns any other 409 message as sent", () => {
    expect(issueRefusalText(409, "The draft isn't ready to issue yet.")).toBe(
      "The draft isn't ready to issue yet.",
    );
    expect(issueRefusalText(409, "avx_refused")).toBe("avx_refused");
    expect(issueRefusalText(409, "constructor")).toBe("constructor");
  });

  it("only rewrites a 409", () => {
    expect(issueRefusalText(400, "second_engineer_required")).toBe("second_engineer_required");
    expect(issueRefusalText(0, "Network error")).toBe("Network error");
  });
});

// ── Digital Thread evidence and pattern names (issue 2026-11-12-cs-digital-thread-ids-and-keys) ──

describe("evidenceRefsText", () => {
  it("names every evidence kind an investigation can cite (video o1's thread)", () => {
    expect(
      evidenceRefsText([
        "quality.pattern",
        "quality.candidates",
        "quality.failure_mode",
        "quality.affected_vins",
        "quality.controls",
        "quality.vehicle_reads",
      ]),
    ).toBe("Fault pattern, candidate causes, failure mode, affected cars, matched cars, cars asked");
  });

  it.each([
    [["quality.controls"], "Matched cars"],
    [["quality.vehicle_reads"], "Cars asked"],
    [["quality.affected_vins", "quality.pattern"], "Affected cars, fault pattern"],
  ] as const)("%j → %s", (refs, text) => {
    expect(evidenceRefsText(refs)).toBe(text);
  });

  it("shows a kind it doesn't know as words, never the key", () => {
    const text = evidenceRefsText(["quality.pattern", "quality.dtc_freeze_frames"]);
    expect(text).toBe("Fault pattern, DTC freeze frames");
    expect(text).not.toMatch(/quality\.|_/);
  });

  it("names a repeated kind once", () => {
    expect(evidenceRefsText(["quality.pattern", "quality.pattern"])).toBe("Fault pattern");
  });

  it("reads a dash when nothing is cited", () => {
    expect(evidenceRefsText([])).toBe("—");
    expect(evidenceRefsText(null)).toBe("—");
    expect(evidenceRefsText(undefined)).toBe("—");
  });

  it("does not read a prototype member for a key such as constructor", () => {
    expect(evidenceRefsText(["constructor"])).toBe("Constructor");
  });
});

describe("patternName", () => {
  it("names o1's pattern by code family and cause", () => {
    expect(patternName("P1B0", "supplier_lot", "SUP-B/DUI-L05-B")).toBe("P1B0 · Supplier lot SUP-B/DUI-L05-B");
  });

  it("puts a build window's months in words", () => {
    expect(patternName("P0AA", "build_window_4m", "2024-12:2025-03")).toBe(
      "P0AA · Build window (4 months) Dec 2024 – Mar 2025",
    );
  });

  it("uses whichever part is present", () => {
    expect(patternName("P1B0", null, null)).toBe("P1B0");
    expect(patternName(null, "supplier_lot", "SUP-B/DUI-L05-B")).toBe("Supplier lot SUP-B/DUI-L05-B");
    expect(patternName(null, "model_year", null)).toBe("Model year");
    expect(patternName(null, null, "SUP-B/DUI-L05-B")).toBe("SUP-B/DUI-L05-B");
  });

  it("is null when the item carries neither", () => {
    expect(patternName(null, null, null)).toBeNull();
    expect(patternName("", "", "")).toBeNull();
  });
});
