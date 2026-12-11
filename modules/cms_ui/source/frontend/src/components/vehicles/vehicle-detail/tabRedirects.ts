// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Vehicle detail tab ids and the map from old `?tab=` values to them (spec
// 2026-09-30-cms-vehicle-detail-ia D2, Task 4.2).
//
// The page went from 9 tabs to 7. Every id the page has ever served still opens
// a real tab: `dtcs` was the live Diagnostics id (the spec's D2 table missed it,
// found in Group 1), `warranty` was removed in Phase A, and `App.tsx` links to
// `?tab=trips`.

export const VEHICLE_DETAIL_TAB_IDS = [
  'overview',
  'trips-safety',
  'diagnostics',
  'service-recalls',
  // Cost tab (issues/2026-10-09-vehicle-cost-tab/): per-vehicle monthly
  // maintenance series + recorded cost actions. The standalone route
  // `/vehicles/:vehicleId/costs` remains registered in App.tsx for deep
  // links; both land in the same component.
  'cost',
  'commands',
  'details',
  'simulation',
] as const;

export type VehicleDetailTabId = (typeof VEHICLE_DETAIL_TAB_IDS)[number];

export const LEGACY_TAB_REDIRECTS: Readonly<Record<string, VehicleDetailTabId>> = {
  overview: 'overview',
  trips: 'trips-safety',
  diagnostics: 'diagnostics',
  dtcs: 'diagnostics',
  maintenance: 'service-recalls',
  recalls: 'service-recalls',
  warranty: 'service-recalls',
  cost: 'cost',
  costs: 'cost',
  commands: 'commands',
  campaigns: 'details',
  logs: 'simulation',
};

function isTabId(value: string): value is VehicleDetailTabId {
  return (VEHICLE_DETAIL_TAB_IDS as readonly string[]).includes(value);
}

/**
 * `?tab=` value → the tab to open. Current ids pass through; legacy ids map
 * through `LEGACY_TAB_REDIRECTS`; anything else, and any tab not offered for
 * this vehicle and caller (`available`), opens Overview.
 */
export function resolveTabParam(
  raw: string | null | undefined,
  available: readonly VehicleDetailTabId[] = VEHICLE_DETAIL_TAB_IDS,
): VehicleDetailTabId {
  if (!raw) return 'overview';
  const mapped: VehicleDetailTabId | undefined = isTabId(raw) ? raw : LEGACY_TAB_REDIRECTS[raw];
  return mapped && available.includes(mapped) ? mapped : 'overview';
}

/**
 * Rewrite `?tab=` in the address bar to `resolved` with `history.replaceState`,
 * keeping every other query parameter and the hash. No-op when the URL has no
 * `tab` parameter or already names `resolved`.
 */
export function rewriteTabParam(resolved: VehicleDetailTabId): void {
  const url = new URL(window.location.href);
  const current = url.searchParams.get('tab');
  if (current === null || current === resolved) return;
  url.searchParams.set('tab', resolved);
  window.history.replaceState(window.history.state, '', `${url.pathname}${url.search}${url.hash}`);
}
