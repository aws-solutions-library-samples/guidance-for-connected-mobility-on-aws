import { useMemo } from 'react';
import { useAuth } from './useAuth';
import { isDemoMode } from '../config/api';

export interface UserRole {
  isAdmin: boolean;
  isOperator: boolean;
  isViewer: boolean;
  /** Scoped read-only external user (self-registered). Distinct from isViewer:
   *  fleet-viewer is an UNSCOPED global-read role in main_api, fleet-guest reads
   *  only the fleets in its custom:fleetIds. Never grants write. */
  isGuest: boolean;
  /** Member of the `connect-agent` Cognito group — sees the Amazon Connect
   *  CCP widget for receiving escalated driver chats. Independent of admin
   *  status: a user can be a Connect agent without being platform-admin,
   *  and vice versa. */
  isConnectAgent: boolean;
  /** Member of the `product-engineer` Cognito group — sees the Engineering
   *  persona section (Insights, Investigation Workspace, test/prod fleets,
   *  Digital Thread destination). Independent of admin status. */
  isEngineer: boolean;
  /** Member of the `dispatcher` Cognito group — a read-only fleet-monitoring
   *  persona. When present ALONE (not combined with admin/operator/engineer/
   *  connect-agent), the SideNavigation renders the narrowed 6-item scope:
   *  Vehicles, Vehicle Map, Fleets, Drivers, Service, Safety. Does NOT grant
   *  write authority — `canWrite` remains false unless the user is ALSO in
   *  a write-eligible group. Added 2026-07-17 for the prod demo persona
   *  (prod dispatcher demo persona) — see spec
   *  .kiro/specs/2026-07-17-cms-dispatcher-persona-nav-scope/. */
  isDispatcher: boolean;
  canWrite: boolean;
  fleetIds: string[];
}

export const useUserRole = (): UserRole => {
  const { user } = useAuth();

  return useMemo(() => {
    // Demo mode: synthesize a multi-persona user so all UI surfaces are
    // accessible to the demoer without Cognito setup. Includes engineer
    // (for the Meridian Product Digital Thread demo) and operator
    // (for the standard fleet ops demo).
    if (isDemoMode()) {
      return {
        isAdmin: false,
        isOperator: true,
        isViewer: false,
        isConnectAgent: true,
        isEngineer: true,
        isGuest: false,
        // Demo mode already grants operator + engineer + connect-agent
        // access, which produces the FULL nav. Setting isDispatcher: false
        // avoids the dispatcher-only branch triggering (its guard already
        // requires !isOperator etc., so this is belt-and-suspenders but
        // makes intent explicit).
        isDispatcher: false,
        canWrite: true,
        fleetIds: ['be6-prod-cohort-001', 'be07-test-fleet-001'],
      };
    }

    const groups = user?.groups || [];
    const isAdmin = groups.includes('platform-admin');
    const isOperator = groups.includes('fleet-operator');
    const isViewer = groups.includes('fleet-viewer') && !isOperator;
    const isGuest =
      groups.includes('fleet-guest') &&
      !isAdmin &&
      !isOperator &&
      !groups.includes('fleet-viewer');
    const isConnectAgent = groups.includes('connect-agent') || groups.includes('agent');
    const isEngineer = groups.includes('product-engineer');
    const isDispatcher = groups.includes('dispatcher');

    // Extract fleetIds from token custom attribute
    // cognito custom attributes come through as 'custom:fleetIds'
    const rawFleetIds = (user as any)?.fleetIds || '';
    const fleetIds = rawFleetIds ? rawFleetIds.split(',').map((s: string) => s.trim()).filter(Boolean) : [];

    return {
      isAdmin,
      isOperator,
      isViewer,
      isGuest,
      isConnectAgent,
      isEngineer,
      isDispatcher,
      // canWrite intentionally does NOT include isDispatcher — dispatcher
      // is a read-only monitoring persona. Adding it here would restore
      // the "Add Driver" / "Create Vehicle" / "Manage Fleets" buttons on
      // the pages the dispatcher can see, which contradicts the persona's
      // intent.
      // Same rule as main_api (issue 2026-10-05-read-only-role-gap): only
      // platform-admin and fleet-operator write, and fleet-viewer keeps an admin
      // read-only. product-engineer used to be included, so engineers saw write
      // controls the API refuses with 403 (issue
      // 2026-10-05-cms-ui-shows-refused-writes). Equal to `canDecideQueue`;
      // useUserRole.canWrite.test.ts pins the two together.
      canWrite: (isAdmin || isOperator) && !isViewer && !isGuest,
      fleetIds,
    };
  }, [user]);
};
