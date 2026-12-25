// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// No static JSX copy in the CMS UI names a real carmaker (issue 2026-12-08-carmaker-names-in-ui-copy).
//
// The repo's brand test (deployment/scripts/tests/test_no_brand_literals_in_runtime_code.py) matches
// quoted literals only, and the rendered-text tests (fleet-details-brand-copy, dataProducts.brand-copy,
// OTAManagement.brand-copy, ...) see only the screens and steps they can render. This test parses every
// non-test .tsx file under src/ and checks the text a user can read without any data: JSX text nodes and
// string-literal JSX attributes (label="...", description="..."). It caught the Data Products wizard's
// "only Meridian, Ford, and Tesla do", which sits on a wizard step the rendered test can't reach.

import fs from "node:fs";
import path from "node:path";
import ts from "typescript";
import { describe, expect, it } from "vitest";

const SRC = path.resolve(__dirname, "..");

// Real carmakers and the OEM1 vendor; whole words, any case. (The repo's customer canaries are covered by
// the publish scanner, which this file must not trip.)
const REAL_BRANDS =
  /\b(ford|tesla|autonomic|toyota|honda|chevrolet|rivian|bmw|mercedes|volkswagen|hyundai|kia|nissan|stellantis|gm|cadillac|lincoln|lucid|polestar|volvo|jeep)\b/i;

function tsxFiles(dir: string): string[] {
  const out: string[] = [];
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) {
      if (e.name !== "__tests__" && e.name !== "node_modules") out.push(...tsxFiles(p));
    } else if (e.name.endsWith(".tsx") && !e.name.endsWith(".test.tsx")) {
      out.push(p);
    }
  }
  return out;
}

/** JSX text and string-literal JSX attribute values in `source` that name a real brand. */
export function brandHitsInJsx(fileName: string, source: string): string[] {
  const sf = ts.createSourceFile(fileName, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const hits: string[] = [];
  const line = (n: ts.Node) => sf.getLineAndCharacterOfPosition(n.getStart()).line + 1;
  const visit = (n: ts.Node): void => {
    if (ts.isJsxText(n) && REAL_BRANDS.test(n.getText())) {
      hits.push(`${fileName}:${line(n)}: ${n.getText().trim().slice(0, 120)}`);
    } else if (ts.isJsxAttribute(n) && n.initializer && ts.isStringLiteral(n.initializer) && REAL_BRANDS.test(n.initializer.text)) {
      hits.push(`${fileName}:${line(n)}: ${n.getText().slice(0, 120)}`);
    }
    ts.forEachChild(n, visit);
  };
  visit(sf);
  return hits;
}

describe("static JSX copy", () => {
  it("the scan catches brand text and attributes (positive control)", () => {
    const sample = `const A = () => (<Box>catalog in this demo (only Meridian, Ford, and Tesla do)</Box>);
const B = () => <Header description="Telemetry from GM vehicles" />;
const C = () => <Box>{"Ford"}</Box>;`;
    const hits = brandHitsInJsx("sample.tsx", sample);
    expect(hits).toHaveLength(2); // text node + attribute; the {"Ford"} expression is the quoted-literal test's job
    expect(hits[0]).toContain("sample.tsx:1");
    expect(hits[1]).toContain("sample.tsx:2");
  });

  it("no .tsx file under src/ names a real carmaker in JSX text or string attributes", () => {
    const files = tsxFiles(SRC);
    expect(files.length).toBeGreaterThan(200); // the walk found the app, not an empty dir
    const hits = files.flatMap((f) => brandHitsInJsx(path.relative(SRC, f), fs.readFileSync(f, "utf8")));
    expect(hits).toEqual([]);
  });
});
