// No non-test source file in the CMS UI names the vendor brands the public mirror must not carry,
// in mock data or in comments (backlog "Brand names in UI mocks", prompt 160). The JSX-text guard
// (no-real-brands-in-jsx-text.test.ts) checks only what a user reads; this one reads the whole file,
// so a mock invoice format or a comment naming a real company also fails. The fictional names used
// instead are Halcyon (was Ford Pro) and Larkspur (was Tesla); see issue 2026-12-08-carmaker-names-in-ui-copy.
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const SRC = path.resolve(__dirname, "..");

// The companies the backlog row named. Case-insensitive except GM, which only counts as a word in
// capitals (so "gm" inside identifiers or units doesn't match).
const BRANDS_I = /\b(ford|tesla|rivian|autonomic)\b/i;
const BRANDS_CS = /\bGM\b/;

function sourceFiles(dir: string): string[] {
  const out: string[] = [];
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) {
      if (e.name !== "__tests__" && e.name !== "node_modules") out.push(...sourceFiles(p));
    } else if (/\.(ts|tsx)$/.test(e.name) && !/\.test\.(ts|tsx)$/.test(e.name)) {
      out.push(p);
    }
  }
  return out;
}

export function brandHits(text: string): string[] {
  return text
    .split("\n")
    .map((line, i) => ({ line, n: i + 1 }))
    .filter(({ line }) => BRANDS_I.test(line) || BRANDS_CS.test(line))
    .map(({ line, n }) => `${n}: ${line.trim()}`);
}

describe("no vendor brand names in UI source (mock data, comments)", () => {
  it("finds the brands it is meant to catch", () => {
    expect(brandHits("// auto-seed (Meridian/OEM1/Tesla) on load")).toHaveLength(1);
    expect(brandHits("  { name: 'Ford Pro Fleet Telemetry' },")).toHaveLength(1);
    expect(brandHits("const x = 'Rivian'; // GM too")).toHaveLength(1);
    expect(brandHits("const afford = stanford; const gmt = 1;")).toHaveLength(0);
  });

  it("no non-test .ts/.tsx file under src/ names one", () => {
    const files = sourceFiles(SRC);
    expect(files.length).toBeGreaterThan(100);
    const offenders = files.flatMap((f) =>
      brandHits(fs.readFileSync(f, "utf8")).map((h) => `${path.relative(SRC, f)}:${h}`),
    );
    expect(offenders).toEqual([]);
  });
});
