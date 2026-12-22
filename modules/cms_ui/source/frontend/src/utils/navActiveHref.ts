// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The value for SideNavigation's `activeHref`. Cloudscape highlights an item only when its href
 * equals `activeHref` exactly, and a nav item may carry a query (none
 * does since the one-map change, prompt 291), so the query is kept. `tab` is dropped: pages that select a tab with `?tab=` (Recalls &
 * Coverage, Data Processing) have no per-tab nav item, and keeping it un-highlights the page's
 * own entry.
 */
export function navActiveHref(pathname: string, search: string): string {
  const params = new URLSearchParams(search);
  params.delete("tab");
  const rest = params.toString();
  return rest ? `${pathname}?${rest}` : pathname;
}
