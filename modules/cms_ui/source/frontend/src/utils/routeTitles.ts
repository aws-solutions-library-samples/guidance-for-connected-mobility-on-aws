// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { matchPath } from 'react-router-dom';

/**
 * Route patterns that ARE registered as <Route> entries in App.tsx but have no
 * dedicated getPageConfig case.  They receive the shell default title, not the
 * 404 title, because the route IS matched by the router — only paths that match
 * no <Route> at all should show "Page not found".
 *
 * Uses exact react-router patterns so over-broad prefix matching (the old
 * KNOWN_UNTITLED_PATHS array) no longer silences real 404s like /devices/typo.
 */
export const UNTITLED_ROUTE_PATTERNS: readonly string[] = [
  '/devices/overview',
  '/devices/connections',
  '/devices/retain-messages',
  '/devices/rules',
  '/devices/logs',
  '/iot-status-overview',
  '/iot-client-list',
  '/iot-retain-message-list',
  '/iot-rule-list',
  '/iot-log-trace',
  '/vehicle-models',
  '/vehicles/:vehicleId/costs',
];

/**
 * Returns the page title for routes that fall through to getPageConfig's default
 * branch.  Uses `matchPath` so only exact registered patterns receive the shell
 * title — unknown paths like /devices/typo or /vehicles/no-such get
 * 'Page not found'.
 */
export function fallbackPageTitle(pathname: string): 'Connected Mobility Intelligence' | 'Page not found' {
  for (const pattern of UNTITLED_ROUTE_PATTERNS) {
    if (matchPath(pattern, pathname)) return 'Connected Mobility Intelligence';
  }
  return 'Page not found';
}
