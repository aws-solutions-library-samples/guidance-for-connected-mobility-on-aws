// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * noRealCarmakerVins.test.ts (p426)
 *
 * p409's SDV guide shots showed Connectivity fixture VINs with real carmakers' WMIs
 * (Honda 1HGCM, BMW WBA, Honda India MAKA), and the p426 review found more in tests and
 * comments (Ford, Chevrolet, Honda, Toyota). Every VIN-shaped token in src (.ts, .tsx and the
 * .json contract fixtures) must start with an allowed synthetic stem. Matched values are
 * counted, never printed.
 */

import { describe, expect, it } from "vitest";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";

const SRC = join(__dirname, "..");
/** Meridian stems and the synthetic test stems in use (full stems, so real WMIs can't hide). */
const ALLOWED = [
  "MRDN", "MRDAZ", "MRDTEST", "ZZZTEST", "AAATEST", "BBBTEST", "EXPTEST", "REVTEST",
  "UNRESVTEST", "ZPADTEST",
];
/** 16- or 17-character tokens in the VIN alphabet (no I, O, Q) with a letter and a digit. */
const VIN_TOKEN = /\b[A-HJ-NPR-Z0-9]{16,17}\b/g;

function sourceFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) return name === "node_modules" ? [] : sourceFiles(p);
    return /\.(ts|tsx|json)$/.test(name) ? [p] : [];
  });
}

export function disallowedVinCount(text: string): number {
  return (text.match(VIN_TOKEN) ?? []).filter(
    (t) => /[A-Z]/.test(t) && /[0-9]/.test(t) && !ALLOWED.some((a) => t.startsWith(a)),
  ).length;
}

describe("no real-carmaker VINs in src", () => {
  it("detects a real WMI (positive control)", () => {
    // Built at run time so this file does not hold the real-WMI value it tests for.
    expect(disallowedVinCount(`vin: "${"WB" + "A3A5C51CF256985"}"`)).toBe(1);
    expect(disallowedVinCount('vin: "MRDN0000080000002"')).toBe(0);
  });

  it("scans files", () => {
    expect(sourceFiles(SRC).length).toBeGreaterThan(100);
    // JSON contract fixtures stay in scope (review c3).
    expect(sourceFiles(SRC).some((p) => p.endsWith("grants-contract.json"))).toBe(true);
  });

  it.each(sourceFiles(SRC).map((p) => [p.slice(SRC.length + 1), p]))(
    "%s has only synthetic VINs",
    (_name, path) => {
      expect(disallowedVinCount(readFileSync(path, "utf-8"))).toBe(0);
    },
  );
});
