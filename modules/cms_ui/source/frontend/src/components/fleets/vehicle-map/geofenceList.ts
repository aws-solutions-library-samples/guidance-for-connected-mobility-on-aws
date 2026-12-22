// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Which URL the Fleet Map lists fences from, and who may draw one there.
 *
 * Spec 2026-12-12-geofencing D13 item 2; issues/2026-12-12-fleet-map-all-fences-read/.
 * The map used `GET /api/geofences/ALL`, which returns only fleet-wide (`ALL`) rows to admins
 * and 404 to fleet operators, so no car fence ever showed. `GET /api/geofences` returns the
 * caller's fleets' fences (every fence for an admin); `?fleetId=` narrows it to the fleet the
 * map's fleet filter has picked.
 */

/** The fleet filter's "every fleet" values (AlertsFleetFilter uses "all"; empty = none picked). */
const ALL_FLEET_VALUES = new Set(['', 'all', '__all__']);

export function geofenceListUrl(commandsApiBase: string, selectedFleet?: string | null): string {
  const base = `${commandsApiBase.replace(/\/+$/, '')}/api/geofences`;
  const fleet = (selectedFleet || '').trim();
  return ALL_FLEET_VALUES.has(fleet) ? base : `${base}?fleetId=${encodeURIComponent(fleet)}`;
}

/**
 * The map's "Set Geofence" control creates a fence on every car (`vehicleId: 'ALL'`), which the
 * API allows only for platform-admin. Until the fence editor (spec T4.2) adds a car/fleet picker,
 * the control is shown to admins only.
 */
export function canDrawFleetWideGeofence(role: { isAdmin: boolean }): boolean {
  return role.isAdmin === true;
}

/**
 * Who sees the fence editor (New fence, click a fence to edit): platform-admin and fleet operators, the roles the
 * commands API lets write fences (spec 2026-12-12-geofencing D12). A dispatcher, whose nav links this page, gets
 * false; the server would refuse the write anyway (security review p291 c1, suggestion 1).
 */
export function canEditFences(role: { isAdmin: boolean; isOperator: boolean }): boolean {
  return role.isAdmin === true || role.isOperator === true;
}
