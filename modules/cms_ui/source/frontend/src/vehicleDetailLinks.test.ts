// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// The vehicle page is /vehicles/management/:vehicleId. Neither /vehicles/:vehicleId nor
// /fleets/vehicles/:vehicleId is a route (App.tsx has no such path, so both render the not-found
// page; /vehicles/MRDN0000000000015 was checked live 2026-10-03). Eight vehicle links on Recalls &
// Coverage, Service, Safety, the fleet map popup and the (unmounted) maintenance alerts table
// pointed there (issue 2026-10-03-warranty-dead-claim-controls). /vehicles/:vehicleId/costs is a
// real route, and API paths (/api/v1/vehicles/${id}) are not links.
//
// The check reads string and template literals from the TypeScript parser, so comments can never
// hide code or be mistaken for it (review cycle 2: a regex comment strip hid 142 real lines).

import { readdirSync, readFileSync, statSync } from "fs";
import { join } from "path";
import ts from "typescript";
import { describe, expect, it } from "vitest";

const SRC = __dirname;

function sources(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) return name === "node_modules" || name === "__tests__" ? [] : sources(p);
    return /\.(ts|tsx|js|jsx)$/.test(name) && !/\.test\.(ts|tsx|js|jsx)$/.test(name) ? [p] : [];
  });
}

/** A UI path to /vehicles/<interpolated id> (not /costs), or to /fleets/vehicles/<id>. `${}` marks
 *  an interpolation; the lookbehind keeps API paths such as /api/v1/vehicles/${id} out. */
const TEMPLATE_BAD = [/(?<![\w-])\/vehicles\/\$\{\}(?!\/costs)/, /\/fleets\/vehicles\/\$\{\}/];
/** A literal that ends in one of those prefixes and is concatenated with something. */
const PREFIX_BAD = /(^|[^\w-])\/(fleets\/)?vehicles\/$/;

/** A template literal that is the FIRST argument of a direct `fiGet(...)` call is a Fleet
 *  Intelligence API path (`fiGet` prefixes /api/v1/fleet-intelligence), not a link. The exemption
 *  is per node: anything else on the same line, another callee, or another argument is still
 *  checked (fleet-health's `fiGet(`/vehicles/${vin}/faults`)` was the false positive, 2026-10-14). */
function isFiGetPath(n: ts.Node): boolean {
  const p = n.parent;
  return ts.isCallExpression(p) && ts.isIdentifier(p.expression) && p.expression.text === "fiGet"
    && p.arguments[0] === n;
}

/** Line numbers (1-based) of every bad vehicle link the source builds. */
function badLinks(text: string, fileName = "x.tsx"): number[] {
  const kind = /\.(tsx|jsx)$/.test(fileName) ? ts.ScriptKind.TSX : ts.ScriptKind.TS;
  const sf = ts.createSourceFile(fileName, text, ts.ScriptTarget.Latest, true, kind);
  const hits: number[] = [];
  const at = (n: ts.Node) => sf.getLineAndCharacterOfPosition(n.getStart(sf)).line + 1;
  const visit = (n: ts.Node): void => {
    if (ts.isTemplateExpression(n) && !isFiGetPath(n)) {
      const flat = n.head.text + n.templateSpans.map((s) => "${}" + s.literal.text).join("");
      if (TEMPLATE_BAD.some((re) => re.test(flat))) hits.push(at(n));
    }
    if (ts.isBinaryExpression(n) && n.operatorToken.kind === ts.SyntaxKind.PlusToken) {
      // In `origin + "/vehicles/" + id` the left side is itself `origin + "/vehicles/"`: look at
      // the operand right before this `+`.
      let left = n.left;
      while (ts.isBinaryExpression(left) && left.operatorToken.kind === ts.SyntaxKind.PlusToken) left = left.right;
      while (ts.isParenthesizedExpression(left)) left = left.expression;
      const lit = ts.isStringLiteral(left) || ts.isNoSubstitutionTemplateLiteral(left) ? left.text
        : ts.isTemplateExpression(left) ? left.templateSpans.at(-1)?.literal.text ?? left.head.text : null;
      if (lit !== null && PREFIX_BAD.test(lit)) hits.push(at(n));
    }
    ts.forEachChild(n, visit);
  };
  visit(sf);
  return hits;
}

describe("links to a vehicle use its real route", () => {
  it("no source builds /vehicles/<id> or /fleets/vehicles/<id> (the not-found page)", () => {
    const files = sources(SRC);
    expect(files.filter((f) => f.endsWith(".jsx")).length).toBeGreaterThan(0); // positive control: .jsx is scanned
    expect(files.length).toBeGreaterThan(100); // positive control: the walk found the app
    const bad = files.flatMap((f) => badLinks(readFileSync(f, "utf8"), f).map((line) => `${f.slice(SRC.length + 1)}:${line}`));
    expect(bad).toEqual([]);
  });

  it("catches the old link shapes and passes real routes and API paths", () => {
    for (const s of [
      "const a = <Link href={`/vehicles/${item.vehicleId}`}>x</Link>;",
      "navigate(`/vehicles/${id}`);",
      "window.location.href = `${window.location.origin}/vehicles/${id}`;",
      "const u = '/vehicles/' + id;",
      "const u = `/vehicles/` + id;",
      "window.location.href = `/fleets/vehicles/${v.vehicleId}`;",
      "const u = '/fleets/vehicles/' + id;",
      'const u = origin + "/vehicles/" + id;',
      'const u = base + "/fleets/vehicles/" + id;',
    ]) {
      expect(badLinks(s).length, s).toBeGreaterThan(0);
    }
    for (const s of [
      "const a = <Link href={`/vehicles/management/${item.vehicleId}`}>x</Link>;",
      'const r = <Route path="/vehicles/:vehicleId/costs" />;',
      "const u = `/vehicles/${id}/costs`;",
      "authFetch(`${apiEndpoint}/api/v1/vehicles/${vehicleId}`);",
      "const u = `${base}api/v1/vehicles/${id}/telemetry`;",
      "const u = '/api/v1/vehicles/' + id;",
      'const u = origin + "/api/v1/vehicles/" + id;',
      'const u = "/vehicles/management/" + id;',
      "navigate(UI_ROUTES.FLEET_VEHICLES_MAP);",
      "const raw = await fiGet(`/vehicles/${encodeURIComponent(vin)}/faults`, { fleetId });",
    ]) {
      expect(badLinks(s), s).toEqual([]);
    }
  });

  it("exempts only the API path passed to fiGet: a page link on the same line is still flagged", () => {
    // Same line as an fiGet call: the navigate is a real page link and must still be caught.
    expect(badLinks("fiGet(`/vehicles/${encodeURIComponent(vin)}/faults`, { fleetId }); navigate(`/vehicles/${vin}`);"))
      .toEqual([1]);
    // Another callee is not exempt.
    expect(badLinks("otherGet(`/vehicles/${encodeURIComponent(vin)}/faults`);")).toEqual([1]);
    // Only fiGet's first argument is exempt.
    expect(badLinks("fiGet(base, `/vehicles/${id}`);")).toEqual([1]);
    // A page link built inside an fiGet argument is not the argument itself.
    expect(badLinks("fiGet(`/x`, { next: `/vehicles/${id}` });")).toEqual([1]);
  });

  it("ignores comments and still sees code next to or after them", () => {
    expect(badLinks("// href={`/vehicles/${id}`}\nconst x = 1;")).toEqual([]);
    expect(badLinks("/* href={`/vehicles/${id}`} */ const x = 1;")).toEqual([]);
    expect(badLinks("/* old */ const u = `/vehicles/${id}`;")).toEqual([1]);
    // A `//` comment containing `/*` must not hide the code below it (review cycle 2 Warning).
    expect(badLinks("// a /* b\nconst u = `/vehicles/${id}`;\n/* c */")).toEqual([2]);
    // A string holding `/*` must not start a comment either.
    expect(badLinks('const t = "image/*";\nconst u = `/vehicles/${id}`;')).toEqual([2]);
  });
});
