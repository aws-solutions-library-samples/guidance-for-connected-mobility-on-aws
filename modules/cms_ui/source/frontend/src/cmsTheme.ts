// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * cmsTheme — the CMS console's page header colour.
 *
 * The dark page header band is Cloudscape's high-contrast header (App.tsx). Inside it,
 * Cloudscape paints both the AppLayout band and the ContentLayout header with the
 * `colorBackgroundLayoutMain` token of its "header" context. This console sets that token
 * to slate blue `#161d26` so it matches the existing top-navigation background.
 *
 * The top bar (TopNavigation, "top-navigation" context, `colorBackgroundContainerContent`)
 * gets the same value, so bar and band read as one unbroken surface.
 *
 * The same value for light and dark mode: the header band is dark in both.
 *
 * The Connected Services (CS) portal uses its own theme (`cs/portalTheme.ts`) with
 * charcoal `#1c1c1e` — a neutral tone, no blue cast. CMS keeps `#161d26` to preserve
 * its existing colour identity. Both portals use the same Cloudscape mechanism.
 */

import { applyTheme, type Theme } from "@cloudscape-design/components/theming";

/** Slate blue. CS uses #1c1c1e (neutral charcoal); Cloudscape's default is #0f141a. */
export const CMS_HEADER_BG = "#161d26";

export const CMS_THEME: Theme = {
  tokens: {},
  contexts: {
    // The high-contrast band (AppLayout + ContentLayout headerVariant="high-contrast")
    // is painted with this token in the "header" context.
    header: {
      tokens: {
        colorBackgroundLayoutMain: { light: CMS_HEADER_BG, dark: CMS_HEADER_BG },
      },
    },
    // The top-navigation bar sits directly above the band; the same slate blue keeps
    // them as a single surface.
    "top-navigation": {
      tokens: {
        colorBackgroundContainerContent: { light: CMS_HEADER_BG, dark: CMS_HEADER_BG },
      },
    },
  },
};

/** Apply the CMS console theme. Call once, before the first render. */
export function applyCmsTheme(): void {
  applyTheme({ theme: CMS_THEME });
}
