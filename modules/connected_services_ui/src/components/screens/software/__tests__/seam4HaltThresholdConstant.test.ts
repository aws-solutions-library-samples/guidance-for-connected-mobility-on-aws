// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * seam4HaltThresholdConstant.test.ts — T5.5 Seam 4 guard
 *
 * Spec: .kiro/specs/2026-09-04-cms-connected-services-portal-v2/tasks.md T5.5
 *
 * ## What this guard asserts
 *
 * Seam 4: the halt threshold is a named exported constant (ROLLOUT_HALT_THRESHOLD_PCT)
 * and every place the screen states it renders it from the constant, never from a
 * hardcoded literal, so that changing the constant without updating the render
 * (or vice versa) fails the build.
 *
 * Since 2026-11-04 the threshold is written in percentage points through the same
 * helper as every delta on the screen (formatFaultRateDeltaPp): the view defines
 * `const HALT_THRESHOLD_TEXT = formatFaultRateDeltaPp(ROLLOUT_HALT_THRESHOLD_PCT / 100);`
 * and the threshold row, the halt alert and the halt guidance each render
 * `{HALT_THRESHOLD_TEXT}`. Before that the screen printed "5%" beside "+6.0 pp"
 * (issue 2026-11-04-cs-rollout-halt-threshold-units). The rendered text itself is
 * checked in RolloutMonitorView.test.tsx.
 *
 * The enforcement is source-level (static analysis of the render file), not DOM-based:
 * the regression class it catches is a hardcoded duplicate, which a DOM render can't
 * tell apart from the constant while the two hold the same number.
 *
 * ## Anti-vacuity
 *
 * The companion asserts the file exists and is non-empty, and that each element
 * it inspects is found. A guard that passes on a missing file or element is a
 * false green.
 */

import { describe, it, expect } from "vitest";
import fs from "node:fs";
import path from "node:path";

// ---------------------------------------------------------------------------
// Import the actual constant to test against
// ---------------------------------------------------------------------------

import { ROLLOUT_HALT_THRESHOLD_PCT } from "../RolloutMonitorView";

// ---------------------------------------------------------------------------
// File path
// ---------------------------------------------------------------------------

const ROLLOUT_MONITOR_FILE = path.resolve(
  __dirname,
  "..",
  "RolloutMonitorView.tsx",
);

// ---------------------------------------------------------------------------
// Anti-vacuity
// ---------------------------------------------------------------------------

describe("Seam 4 anti-vacuity — RolloutMonitorView.tsx must exist", () => {
  it("RolloutMonitorView.tsx exists and is non-empty", () => {
    expect(
      fs.existsSync(ROLLOUT_MONITOR_FILE),
      `Expected RolloutMonitorView.tsx to exist at ${ROLLOUT_MONITOR_FILE}`,
    ).toBe(true);

    const content = fs.readFileSync(ROLLOUT_MONITOR_FILE, "utf8");
    expect(content.length, "Expected RolloutMonitorView.tsx to be non-empty").toBeGreaterThan(100);
  });
});

// ---------------------------------------------------------------------------
// Seam 4 guard
// ---------------------------------------------------------------------------

/**
 * The JSX of the element carrying `data-testid="<testId>"`, from the attribute up to
 * its closing tag. Fails the test if either is missing.
 */
function elementSource(source: string, testId: string, closeTag: string): string {
  const start = source.indexOf(`data-testid="${testId}"`);
  expect(start, `Expected [data-testid="${testId}"] in RolloutMonitorView.tsx`).toBeGreaterThanOrEqual(0);
  const end = source.indexOf(closeTag, start);
  expect(end, `Expected ${closeTag} after [data-testid="${testId}"]`).toBeGreaterThan(start);
  return source.slice(start, end);
}

/** Every element that states the threshold, with the tag that closes it. */
const THRESHOLD_ELEMENTS: Array<[string, string]> = [
  ["cs-rollout-halt-threshold-value", "</Box>"],
  ["cs-rollout-halt-alert", "</Alert>"],
  ["cs-rollout-halt-guidance", "</Box>"],
];

describe("Seam 4 — ROLLOUT_HALT_THRESHOLD_PCT rendered from the constant", () => {
  it("ROLLOUT_HALT_THRESHOLD_PCT is a positive finite number", () => {
    expect(typeof ROLLOUT_HALT_THRESHOLD_PCT).toBe("number");
    expect(Number.isFinite(ROLLOUT_HALT_THRESHOLD_PCT)).toBe(true);
    expect(ROLLOUT_HALT_THRESHOLD_PCT).toBeGreaterThan(0);
  });

  it("the threshold text is the constant written through formatFaultRateDeltaPp", () => {
    const source = fs.readFileSync(ROLLOUT_MONITOR_FILE, "utf8");
    // If someone writes `const HALT_THRESHOLD_TEXT = "+5.0 pp";` this fails.
    expect(
      /const HALT_THRESHOLD_TEXT = formatFaultRateDeltaPp\(ROLLOUT_HALT_THRESHOLD_PCT \/ 100\);/.test(source),
      "Expected `const HALT_THRESHOLD_TEXT = formatFaultRateDeltaPp(ROLLOUT_HALT_THRESHOLD_PCT / 100);`.\n" +
        "Seam 4 requires the threshold to be rendered from the constant — a hardcoded literal " +
        "would drift from the constant if either is changed without the other.",
    ).toBe(true);
  });

  it.each(THRESHOLD_ELEMENTS)(
    "[data-testid=%s] renders {HALT_THRESHOLD_TEXT} and no number of its own",
    (testId, closeTag) => {
      const source = fs.readFileSync(ROLLOUT_MONITOR_FILE, "utf8");
      const jsx = elementSource(source, testId, closeTag);
      expect(jsx, `Expected {HALT_THRESHOLD_TEXT} inside [data-testid="${testId}"]`).toContain(
        "{HALT_THRESHOLD_TEXT}",
      );
      // A hardcoded "5%", "+5.0 pp" or the old `{String(ROLLOUT_HALT_THRESHOLD_PCT)}%` fails here.
      expect(jsx, `No number followed by % or pp inside [data-testid="${testId}"]`).not.toMatch(
        /\d\s*(%|pp)/,
      );
      expect(jsx).not.toContain("String(ROLLOUT_HALT_THRESHOLD_PCT)");
      expect(jsx).not.toMatch(/\}\s*%/);
    },
  );

  it("ROLLOUT_HALT_THRESHOLD_PCT value matches what a consumer would expect in render", () => {
    // Regression guard: if the constant is changed to a non-positive or non-integer
    // value the render (which calls .toFixed(1)) would produce unexpected output.
    expect(Number.isInteger(ROLLOUT_HALT_THRESHOLD_PCT)).toBe(true);
    expect(ROLLOUT_HALT_THRESHOLD_PCT).toBeLessThanOrEqual(100);
    // The typical range for a halt threshold is 1–20%
    expect(ROLLOUT_HALT_THRESHOLD_PCT).toBeGreaterThanOrEqual(1);
    expect(ROLLOUT_HALT_THRESHOLD_PCT).toBeLessThanOrEqual(20);
  });
});
