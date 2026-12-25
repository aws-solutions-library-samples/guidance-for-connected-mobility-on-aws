// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * `dataSource` in screenRegistry.ts matches what each screen actually reads.
 *
 * The field used to be hand-kept metadata that no guard read, and four Data Model
 * screens stayed `fixture` long after they moved to dataModelClient. The sign-in
 * notice now quotes it (issues/2026-12-23-cs-portal-sign-in-copy/), so it has to be
 * true: a screen is `fixture` iff its view file (found by its unique settleMarker)
 * imports a local `*.fixture` module.
 */

import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { SCREEN_REGISTRY } from "../screenRegistry";

const SCREENS = join(__dirname, "..", "components", "screens");

function viewFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) return name === "__tests__" ? [] : viewFiles(p);
    return p.endsWith(".tsx") ? [p] : [];
  });
}

const FILES = viewFiles(SCREENS).map((p) => ({ p, src: readFileSync(p, "utf8") }));
const IMPORTS_FIXTURE = /from\s+["'][^"']*\.fixture["']/;

describe("screen registry dataSource", () => {
  for (const entry of SCREEN_REGISTRY) {
    it(`${entry.id} is "${entry.dataSource}"`, () => {
      const owners = FILES.filter((f) => f.src.includes(entry.settleMarker));
      expect(owners.length, `settleMarker ${entry.settleMarker} found in a view file`).toBeGreaterThan(0);
      const readsFixture = owners.some((f) => IMPORTS_FIXTURE.test(f.src));
      expect(readsFixture ? "fixture" : "live").toBe(entry.dataSource);
    });
  }
});
