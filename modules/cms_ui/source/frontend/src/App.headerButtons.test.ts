// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Every page-header button in App.tsx does something (issue
// 2026-10-03-dead-page-header-buttons). PageHeader renders onClick={button.onClick}, so a button
// listed without onClick renders and does nothing; 19 such buttons were removed on 2026-10-03
// (Refresh on nine pages, Export Logs, Save Vehicle, Full Screen, Save Changes, Reset to Defaults,
// Create Alert, All Fleets, and the unreachable trip header's View Route, Export Data and Back to
// Vehicle). This reads the value of every `buttons` key in App.tsx (getPageConfig and
// ReactivePageHeader alike, whatever the value's shape) and checks each button in it has an onClick.

import { readFileSync } from "fs";
import { resolve } from "path";
import { describe, expect, it } from "vitest";

// Strip comments only where `//` starts the line or follows whitespace, so a URL ('https://...') or a
// regex literal (/\/trips\//) doesn't hide the code after it.
const SOURCE = readFileSync(resolve(__dirname, "./App.tsx"), "utf8").replace(/(^|\s)\/\/.*$/gm, "$1");

/** Index just past the string literal ('...', "..." or `...`) that starts at `i`. */
function skipString(src: string, i: number): number {
  const q = src[i];
  for (let j = i + 1; j < src.length; j++) {
    if (src[j] === "\\") j++;
    else if (src[j] === q) return j + 1;
  }
  throw new Error(`unterminated string at ${i}`);
}

const isQuote = (c: string) => c === "'" || c === '"' || c === "`";

/** The object literals in a value, at any nesting; brackets inside strings don't count. */
function objects(value: string): string[] {
  const out: string[] = [];
  for (let i = 0; i < value.length; i++) {
    if (isQuote(value[i])) {
      i = skipString(value, i) - 1;
      continue;
    }
    if (value[i] !== "{") continue;
    let depth = 0;
    for (let j = i; j < value.length; j++) {
      if (isQuote(value[j])) {
        j = skipString(value, j) - 1;
        continue;
      }
      if (value[j] === "{") depth++;
      else if (value[j] === "}" && --depth === 0) {
        out.push(value.slice(i, j + 1));
        i = j;
        break;
      }
    }
  }
  return out;
}

/**
 * The value of each `buttons` key: from after `buttons:` (or `buttons={`) to the comma or closing
 * bracket that ends it at depth 0, skipping strings, so a label with a bracket in it can't cut the
 * value short. Throws if a value runs to the end of the file.
 */
function buttonValues(src: string): { at: number; value: string }[] {
  const out: { at: number; value: string }[] = [];
  for (const m of src.matchAll(/\bbuttons(:|=\{)/g)) {
    const start = m.index! + m[0].length;
    let depth = 0;
    let i = start;
    for (; i < src.length; i++) {
      const c = src[i];
      if (isQuote(c)) {
        i = skipString(src, i) - 1;
        continue;
      }
      if ("([{".includes(c)) depth++;
      else if (")]}".includes(c)) {
        if (depth === 0) break;
        depth--;
      } else if (c === "," && depth === 0 && m[1] === ":") break;
    }
    if (i >= src.length) throw new Error(`buttons value at ${m.index} never ends`);
    out.push({ at: m.index!, value: src.slice(start, i).trim() });
  }
  return out;
}

/** What's left of a value once its strings and object literals are taken out: the code around the buttons. */
function around(value: string): string {
  let rest = value;
  for (const o of objects(value)) rest = rest.replace(o, " ");
  let out = "";
  for (let i = 0; i < rest.length; i++) {
    if (isQuote(rest[i])) {
      i = skipString(rest, i) - 1;
      out += " ";
    } else out += rest[i];
  }
  return out;
}

const VALUES = buttonValues(SOURCE);
// The one key that only passes a list on: PageHeader's call site in App.tsx.
const PASSTHROUGH = VALUES.filter((v) => v.value === "config.buttons");
const LISTS = VALUES.filter((v) => v.value !== "config.buttons");
// Every object in a buttons value is a button, whether or not it spells out `text:` (a spread
// `{ ...REFRESH }` or a shorthand `{ text }` is still a button that needs a handler).
const BUTTONS = LISTS.flatMap((v) => objects(v.value));
const label = (o: string) => (/text:\s*(?:'([^']*)'|([^,\n]+))/.exec(o)?.slice(1).find(Boolean) ?? o).trim();
// The only names a buttons value may use outside its button objects: the role and view flags its
// ternaries and spreads test. Anything else (a variable holding a list, a spread of one) is code
// this scan can't see into.
const ALLOWED_NAMES = new Set(["isAdmin", "canWrite"]);

describe("App.tsx page-header buttons", () => {
  it("reads every buttons key, and finds the buttons known to have handlers (the scan isn't empty)", () => {
    // Stage 1 (2026-10-26): buttons are no longer passed via `buttons={config.buttons}` to PageHeader.
    // They are iterated directly in the ContentLayout header IIFE as `config.buttons.map(...)`.
    // PASSTHROUGH (buttons={config.buttons}) is 0; all button lists live in getPageConfig's cases.
    expect(PASSTHROUGH).toHaveLength(0);
    expect(LISTS.length).toBeGreaterThan(20);
    // Every `buttons` in the file is a key this scan read (the passthrough says it twice): no
    // shorthand `{ buttons }` or `const buttons = [...]` it would miss.
    const read = new Set(VALUES.map((v) => v.at));
    const unread = [...SOURCE.matchAll(/\bbuttons\b/g)]
      .filter((m) => !read.has(m.index!) && SOURCE.slice(m.index! - "config.".length, m.index!) !== "config.")
      .map((m) => `App.tsx:${SOURCE.slice(0, m.index!).split("\n").length}`);
    expect(unread, "a `buttons` this scan didn't read (a string or comment saying buttons counts too)").toEqual([]);
    // Every value is written out in place, using only the allowed flags around its buttons.
    for (const v of LISTS) {
      const names = around(v.value).match(/[A-Za-z_$][\w$]*/g) ?? [];
      expect(names.filter((n) => !ALLOWED_NAMES.has(n)), `buttons at ${v.at}: ${v.value.slice(0, 80)}`).toEqual([]);
      expect(v.value, `buttons at ${v.at}`).toMatch(/\[/);
    }
    const labels = BUTTONS.map(label);
    for (const known of ["Map View", "Vehicle list", "Manage Fleets", "Create Fleet", "Create Vehicle", "Cancel"]) {
      expect(labels, known).toContain(known);
    }
  });

  it("has no button without an onClick", () => {
    // A handler is an arrow function that does something: not undefined, null, void 0, a
    // conditional (`cond ? fn : undefined`) or an empty `() => {}`.
    const handler = /\bonClick\s*:\s*(?:async\s*)?\(\s*\)\s*=>\s*(?!\{\s*\}|undefined\b|null\b|void\b)\S/;
    const dead = BUTTONS.filter((o) => !handler.test(o)).map(label);
    expect(dead).toEqual([]);
  });

  it("vehicle/trip/driver detail pages are handled via VehicleAwareContentHeader (Stage 2: ReactivePageHeader removed)", () => {
    // Stage 2: ReactivePageHeader is removed; VehicleAwareContentHeader handles
    // vehicle/driver detail pages, getting vehicleVin/driverName from VehicleContext.
    expect(SOURCE).not.toContain("return <ReactivePageHeader />");
    expect(SOURCE).not.toMatch(/Trip Summary - /);
    // VehicleAwareContentHeader is used in the ContentLayout header
    expect(SOURCE).toContain("VehicleAwareContentHeader");
    // The vehicle path check in the route context comes before the getPageConfig call
    const vehicleCheck = SOURCE.indexOf("location.pathname.startsWith('/vehicles/management/')");
    const configCall = SOURCE.indexOf("getPageConfig(location.pathname)");
    expect(vehicleCheck).toBeGreaterThan(-1);
    expect(configCall).toBeGreaterThan(vehicleCheck);
  });
});
