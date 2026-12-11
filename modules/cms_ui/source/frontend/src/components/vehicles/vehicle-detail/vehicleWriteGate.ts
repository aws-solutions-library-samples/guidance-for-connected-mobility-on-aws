// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Who may be offered a write on the vehicle detail page: platform-admin on any
 * vehicle, or a fleet-operator whose `custom:fleetIds` includes this vehicle's
 * fleet. Every other persona (fleet-viewer, fleet-guest, dispatcher,
 * product-engineer alone, drivers) is offered no write.
 *
 * First written for the Connected Services card's Enroll / Unenroll (spec
 * `2026-09-30-cms-vehicle-detail-ia`, Phase A item A4) and moved here unchanged
 * when Phase B made it the page's one write gate (D4): the action bar, Schedule
 * service, campaigns, Simulation and the card all use it. The card re-exports it
 * under its old import path.
 *
 * A hidden button is not the security boundary: `main_api` denies read-only
 * principals and out-of-scope VINs on writes independently. This gate stops the
 * page from offering an action the caller is not meant to take.
 *
 * The backend does not match this gate for every group. `main_api` treats only
 * fleet-viewer and fleet-guest as read-only, so dispatcher, product-engineer and
 * connect-agent are denied there today only because the staging accounts in
 * those groups also hold fleet-viewer. Recorded as a follow-on in spec
 * 2026-09-30-cms-vehicle-detail-ia decisions.md.
 */
export function canMutateEnrollment(
  role: { isAdmin: boolean; isOperator: boolean; fleetIds: string[] },
  fleetId: string | null | undefined,
): boolean {
  if (role.isAdmin) return true;
  return role.isOperator && fleetId != null && fleetId !== '' && role.fleetIds.includes(fleetId);
}
