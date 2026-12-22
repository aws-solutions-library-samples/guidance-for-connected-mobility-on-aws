// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Import-graph guard (spec 2026-12-11-command-center § D10 test 1).
 *
 * Walks every module reachable from CommandCenterView.tsx through relative
 * imports and fails if any of them is sample data: a `*.fixture.ts` module, a
 * file under `__fixtures__/`, or a file under a `data/` folder.
 */

import { existsSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const ENTRY = path.resolve(import.meta.dirname, "..", "CommandCenterView.tsx");
const FORBIDDEN = [/\.fixture\.ts$/, /\/__fixtures__\//, /\/data\//];

// `import ... from "./x"`, `export ... from "../x"`, `import("./x")`, `import "./x"`.
const IMPORT_RE =
  /(?:\bfrom\s*|\bimport\s*\(\s*|\bimport\s+)["'](\.{1,2}\/[^"']+)["']/g;

function resolveModule(fromFile: string, spec: string): string | null {
  const base = path.resolve(path.dirname(fromFile), spec);
  const candidates = [
    base,
    `${base}.ts`,
    `${base}.tsx`,
    path.join(base, "index.ts"),
    path.join(base, "index.tsx"),
  ];
  for (const c of candidates) {
    if (existsSync(c) && statSync(c).isFile()) return c;
  }
  return null;
}

function reachable(entry: string): { files: string[]; unresolved: string[] } {
  const seen = new Set<string>();
  const unresolved: string[] = [];
  const stack = [entry];
  while (stack.length > 0) {
    const file = stack.pop()!;
    if (seen.has(file)) continue;
    seen.add(file);
    if (!/\.(ts|tsx)$/.test(file)) continue; // json/css: leaf
    const src = readFileSync(file, "utf8");
    IMPORT_RE.lastIndex = 0;
    let m: RegExpExecArray | null;
    while ((m = IMPORT_RE.exec(src)) !== null) {
      const target = resolveModule(file, m[1]);
      if (target === null) unresolved.push(`${file} → ${m[1]}`);
      else stack.push(target);
    }
  }
  return { files: [...seen], unresolved };
}

describe("Command Center import graph carries no sample data", () => {
  const { files, unresolved } = reachable(ENTRY);

  it("anti-vacuity: the walk starts at the view and follows at least one import", () => {
    expect(files).toContain(ENTRY);
    expect(files.length).toBeGreaterThan(1);
    expect(unresolved, `unresolved relative imports:\n${unresolved.join("\n")}`).toHaveLength(0);
  });

  it("no reachable module is a fixture, under __fixtures__/ or under data/", () => {
    const offenders = files
      .map((f) => f.split(path.sep).join("/"))
      .filter((f) => FORBIDDEN.some((re) => re.test(f)));
    expect(offenders, `sample-data modules reachable from CommandCenterView:\n${offenders.join("\n")}`)
      .toHaveLength(0);
  });

  it("positive control: the matcher flags a fixture path", () => {
    expect(FORBIDDEN.some((re) => re.test("/x/screens/command-center/commandCenter.fixture.ts"))).toBe(true);
    expect(FORBIDDEN.some((re) => re.test("/x/api/__fixtures__/a.json"))).toBe(true);
    expect(FORBIDDEN.some((re) => re.test("/x/src/data/seed.ts"))).toBe(true);
  });
});
