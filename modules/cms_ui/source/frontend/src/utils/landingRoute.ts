// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Which side navigation a user gets, and where `/` sends them. The same
// predicates pick the nav branch in App.tsx and the landing route here, so a
// user always lands on the first item of the nav they see.
//
// - Pure dispatcher: the narrowed monitoring nav; lands on Vehicles.
// - Pure product engineer: the engineering nav; lands on Fleets.
// - Connect agent without admin, operator or engineer access: the main nav without the
//   Fleet Intelligence sections; lands on Vehicles.
// - Everyone else: the main nav; lands on the Fleet Intelligence overview.
// Spec 2026-10-01-fi-overview-dashboard, Phase 2 follow-on P6.2.

import type { UserRole } from "../auth/useUserRole";
import { UI_ROUTES } from "./constants";

export type NavRole = Pick<UserRole, "isAdmin" | "isOperator" | "isEngineer" | "isDispatcher" | "isConnectAgent" | "canWrite">;

/** The narrowed dispatcher nav (Operations and Compliance > Safety only). */
export const usesDispatcherNav = (r: NavRole): boolean =>
  r.isDispatcher && !r.isAdmin && !r.isOperator && !r.isEngineer && !r.isConnectAgent;

/** The engineering nav (Fleets, Vehicles, Vehicle Map, Drivers, Settings). */
export const usesEngineerNav = (r: NavRole): boolean => r.isEngineer && !r.isOperator && !r.isAdmin;

/**
 * Whether the main nav shows its operator items: the Overview link, Fleets, Drivers, Service and
 * Rebalancing, the Fleet Intelligence sections (Data Products, Cost, Compliance, Assets) and Setup.
 * A connect agent without admin, operator or engineer access gets the main nav without them.
 * App.tsx uses this for every one of those gates (App.routes.test.tsx checks no inline copy is
 * left). Written out rather than via `canWrite`: canWrite stopped including product-engineer
 * (issue 2026-10-05-cms-ui-shows-refused-writes), and which nav a user sees didn't change.
 */
export const showsFleetIntelligence = (r: NavRole): boolean =>
  !r.isConnectAgent || r.isAdmin || r.isOperator || r.isEngineer;

/** Where `/` sends this user: the first item of the nav they see. */
export function landingRouteFor(r: NavRole): string {
  if (usesDispatcherNav(r)) return UI_ROUTES.VEHICLE_MANAGEMENT;
  if (usesEngineerNav(r)) return UI_ROUTES.FLEET_MANAGEMENT;
  if (!showsFleetIntelligence(r)) return UI_ROUTES.VEHICLE_MANAGEMENT;
  return UI_ROUTES.FI_OVERVIEW;
}

/** Every route `landingRouteFor` can return (App.routes.test.tsx checks each has a Route). */
export const LANDING_ROUTES: readonly string[] = [
  UI_ROUTES.FI_OVERVIEW,
  UI_ROUTES.VEHICLE_MANAGEMENT,
  UI_ROUTES.FLEET_MANAGEMENT,
];
