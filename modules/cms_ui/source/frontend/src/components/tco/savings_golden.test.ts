// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Golden-file test for D7 saving formulas (G6-D8).
//
// savings_golden.json is a copy of AVX agents/fi_cost/tests/fixtures/savings_golden.json
// (sha256 pinned to AVX main). Both AVX and CMS must agree on:
//   1. The formula output values (estimated_value_usd).
//   2. The display string ("$X,XXX.XX per month" with the basis text).
//
// The sha256 ties the CMS copy to the AVX commit that defines the formulas.
// If AVX changes a formula, the sha256 changes, this test fails, and the CMS
// display must be re-verified before the pin is updated.
//
// This test calls the production formatter (fmtSavingDisplay from ActionQueue,
// which re-exports from ActionQueuePanel) so any change to the formatter is
// immediately caught here, not just by the ActionQueue unit tests.

import { createHash } from "crypto";
import { readFileSync } from "fs";
import { fileURLToPath } from "url";
import { dirname, join } from "path";
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import React from "react";

vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com/", isDemoMode: () => false }));
vi.mock("@/auth/useUserRole", () => ({
  useUserRole: () => ({ isAdmin: true, isOperator: false, isViewer: false, isGuest: false, isConnectAgent: false, isEngineer: false, isDispatcher: false, canWrite: true, fleetIds: [] }),
}));

import { fmtSavingDisplay } from "./ActionQueue";

// ─── sha256 pin ──────────────────────────────────────────────────────────────
// Computed from AVX main at the time task 6.4 was authored (2026-10-06).
// Update only when the AVX golden file is intentionally changed.
const GOLDEN_SHA256 =
  "3c8376e9671a807ae0c9265527f320079a4aa5cde29c1c6b8a0070cc7ce045bf";

// ─── Load golden file ─────────────────────────────────────────────────────────

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);
const GOLDEN_PATH = join(__dirname, "savings_golden.json");

interface GoldenCase {
  name: string;
  input: Record<string, unknown>;
  expected: {
    estimated_value_usd: number;
    estimated_value_basis: string;
  };
}

interface GoldenFormula {
  _formula: string;
  _basis_template: string;
  cases: GoldenCase[];
}

interface GoldenFile {
  _comment: string;
  _spec: string;
  formulas: Record<string, GoldenFormula>;
}

describe("savings_golden.json — sha256 pin and display format", () => {
  it("sha256 matches AVX main copy (task 6.4 pin)", () => {
    const content = readFileSync(GOLDEN_PATH, "utf-8");
    const hash = createHash("sha256").update(content).digest("hex");
    expect(hash).toBe(GOLDEN_SHA256);
  });

  const golden: GoldenFile = JSON.parse(readFileSync(GOLDEN_PATH, "utf-8"));

  for (const [formulaKey, formula] of Object.entries(golden.formulas)) {
    describe(`formula: ${formulaKey}`, () => {
      for (const c of formula.cases) {
        it(`case ${c.name}: production formatter renders $X,XXX.XX per month`, () => {
          // Call the production formatter (ActionQueuePanel's fmtSavingDisplay).
          const node = fmtSavingDisplay(c.expected.estimated_value_usd, c.expected.estimated_value_basis);
          const html = renderToStaticMarkup(React.createElement(React.Fragment, null, node));
          const expectedAmount = `$${c.expected.estimated_value_usd.toLocaleString("en-US", {
            minimumFractionDigits: 2,
            maximumFractionDigits: 2,
          })} per month`;
          expect(html, `amount for ${formulaKey}/${c.name}`).toContain(expectedAmount);
          expect(html, `basis for ${formulaKey}/${c.name}`).toContain(c.expected.estimated_value_basis);
        });
      }
    });
  }

  // Spot-check every case for the exact $X,XXX.XX format (no K/M shorthand,
  // always 2 decimal places).
  const allCases = Object.values(golden.formulas).flatMap((f) => f.cases);

  it.each(allCases.map((c) => [c.name, c.expected.estimated_value_usd, c.expected.estimated_value_basis] as const))(
    "case %s: display shows $X,XXX.XX with 2 dp and the basis",
    (_name, valueUsd, basis) => {
      const node = fmtSavingDisplay(valueUsd, basis);
      const html = renderToStaticMarkup(React.createElement(React.Fragment, null, node));
      // Matches $NNN.NN pattern (no K/M).
      expect(html).toMatch(/\$[\d,]+\.\d{2} per month/);
      // Basis text present.
      expect(html).toContain(basis);
    },
  );
});
