// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Routes whose first content block is a bare tab strip rather than a container.
 * ContentLayout draws these with `disableOverlap`, Cloudscape's setting for content
 * that cannot sit on the high-contrast band. Every other screen starts with a
 * container that overlaps the band.
 *
 * Entries are path prefixes matched with `startsWith`.
 */
export const NO_OVERLAP_ROUTES: readonly string[] = [
  '/system-monitoring',
  // Not the fleet detail page (/fleets/management/<id>): it starts with its one Container
  // and overlaps the band like the other screens (user, 2026-10-28; it was listed here
  // while T8.1's first fix left it with no container).
];

/**
 * Returns `true` if `pathname` should have ContentLayout's `disableOverlap` set — i.e.
 * the page's first content block is a bare tab strip, not a container, so it cannot sit
 * on the high-contrast band.
 */
export function isNoOverlapRoute(pathname: string): boolean {
  return NO_OVERLAP_ROUTES.some((r) => pathname.startsWith(r));
}
