// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { readFileSync } from "fs";
import { join } from "path";
import { describe, expect, it } from "vitest";
import { navActiveHref } from "./navActiveHref";

describe("navActiveHref", () => {
  it("drops ?tab= so the page's own nav entry stays highlighted", () => {
    expect(navActiveHref("/warranty", "?tab=recommendations")).toBe("/warranty");
    expect(navActiveHref("/data-processing", "?tab=event-catalog")).toBe("/data-processing");
  });

  it("keeps any other query, which some nav items carry", () => {
    expect(navActiveHref("/vehicles/management", "?source=oem1")).toBe("/vehicles/management?source=oem1");
    expect(navActiveHref("/data-processing", "?tab=signal-catalog&model=M1")).toBe("/data-processing?model=M1");
  });

  it("leaves a path with no query alone", () => {
    expect(navActiveHref("/warranty", "")).toBe("/warranty");
  });

  it("is what App.tsx passes to SideNavigation", () => {
    const app = readFileSync(join(__dirname, "..", "App.tsx"), "utf8");
    expect(app).toContain("activeHref={navActiveHref(location.pathname, location.search)}");
  });
});
