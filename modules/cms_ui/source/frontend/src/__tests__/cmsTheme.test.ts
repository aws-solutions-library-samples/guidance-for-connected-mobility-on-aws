// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * cmsTheme.test.ts — the CMS console page header is slate blue #161d26, matching
 * the existing top-navigation background.
 *
 * Cloudscape paints the high-contrast band with `colorBackgroundLayoutMain` in its
 * "header" context and the top bar with `colorBackgroundContainerContent` in the
 * "top-navigation" context. A missing context leaves that surface on Cloudscape's
 * default (#0f141a), which would no longer match the top nav.
 *
 * The Connected Services (CS) portal uses charcoal `#1c1c1e`; this checks the CMS
 * value is distinct (slate blue, not neutral) to prevent the two portals from
 * accidentally converging on the same colour token.
 *
 * Modelled on the CS portal's portalTheme.test.ts.
 */

import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import { CMS_HEADER_BG, CMS_THEME } from "../cmsTheme";

const CS_HEADER_BACKGROUND = "#1c1c1e"; // CS portal's charcoal

/** Check hex colour has a blue cast: B channel noticeably higher than R or G. */
function hasBlueCast(hex: string): boolean {
  const r = parseInt(hex.slice(1, 3), 16);
  const g = parseInt(hex.slice(3, 5), 16);
  const b = parseInt(hex.slice(5, 7), 16);
  return b > r + 3 || b > g + 3;
}

describe("CMS console header colour", () => {
  it("is slate blue #161d26, distinct from the CS portal's charcoal", () => {
    expect(CMS_HEADER_BG.toLowerCase()).toBe("#161d26");
    expect(CMS_HEADER_BG.toLowerCase()).not.toBe(CS_HEADER_BACKGROUND);
  });

  it("has a blue cast (slate blue, not neutral grey)", () => {
    expect(
      hasBlueCast(CMS_HEADER_BG),
      `${CMS_HEADER_BG} should have a blue cast to distinguish from CS's neutral charcoal`
    ).toBe(true);
  });

  it("sets the band (header context) and the top bar (top-navigation context) to #161d26, both modes", () => {
    const header = CMS_THEME.contexts?.header?.tokens.colorBackgroundLayoutMain;
    const topNav = CMS_THEME.contexts?.["top-navigation"]?.tokens.colorBackgroundContainerContent;
    for (const value of [header, topNav]) {
      expect(value).toEqual({ light: CMS_HEADER_BG, dark: CMS_HEADER_BG });
    }
  });

  it("applyCmsTheme() is called before the first render in index.tsx", () => {
    const entry = readFileSync(
      resolve(dirname(fileURLToPath(import.meta.url)), "..", "index.tsx"),
      "utf8"
    ).replace(/^\s*\/\/.*$/gm, "");
    const applyAt = entry.indexOf("applyCmsTheme();");
    const renderAt = entry.indexOf("root.render(");
    expect(applyAt, "index.tsx must call applyCmsTheme()").toBeGreaterThan(-1);
    expect(applyAt, "applyCmsTheme() must precede root.render()").toBeLessThan(renderAt);
  });
});
