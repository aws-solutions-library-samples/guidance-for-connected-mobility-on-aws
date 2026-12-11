/**
 * canWrite follows main_api's write rule (issue 2026-10-05-cms-ui-shows-refused-writes).
 *
 * main_api writes only for platform-admin and fleet-operator, and fleet-viewer (without
 * fleet-operator) or fleet-guest keeps a caller read-only even alongside admin
 * (`is_read_only` in modules/cms_ui/source/handlers/main_api/index.py, issue
 * 2026-10-05-read-only-role-gap). canWrite used to include product-engineer, so engineers
 * saw write buttons the API answered with 403. Checked over every combination of the
 * groups that matter, against the server rule written out here and against
 * `canDecideQueue`, the Action Queue's copy of the same rule.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook } from '@testing-library/react';

const mockUseAuth = vi.fn();
vi.mock('./useAuth', () => ({ useAuth: () => mockUseAuth() }));
vi.mock('../config/api', () => ({ isDemoMode: () => false }));

import { useUserRole } from './useUserRole';
import { canDecideQueue } from '../components/fleet-intelligence/action-queue/labels';
import { showsFleetIntelligence } from '../utils/landingRoute';

const GROUPS = [
  'platform-admin', 'fleet-operator', 'fleet-viewer', 'fleet-guest',
  'product-engineer', 'dispatcher', 'connect-agent',
] as const;

/** main_api: is_read_only = is_viewer or is_guest or no write group. */
function serverWrites(groups: string[]): boolean {
  const g = new Set(groups);
  const isAdmin = g.has('platform-admin');
  const isViewer = g.has('fleet-viewer') && !g.has('fleet-operator');
  const isGuest = g.has('fleet-guest') && !isAdmin && !g.has('fleet-operator') && !g.has('fleet-viewer');
  const hasWriteGroup = isAdmin || g.has('fleet-operator');
  return !(isViewer || isGuest || !hasWriteGroup);
}

function roleFor(groups: string[]) {
  mockUseAuth.mockReturnValue({ user: { groups } });
  return renderHook(() => useUserRole()).result.current;
}

describe('canWrite matches the API', () => {
  beforeEach(() => mockUseAuth.mockReset());

  it('for every combination of groups', () => {
    for (let bits = 0; bits < 1 << GROUPS.length; bits++) {
      const groups = GROUPS.filter((_, i) => bits & (1 << i));
      const role = roleFor([...groups]);
      expect(role.canWrite, groups.join(',')).toBe(serverWrites([...groups]));
      expect(role.canWrite, groups.join(',')).toBe(canDecideQueue(role));
    }
  });

  it('a product engineer is read-only', () => {
    expect(roleFor(['product-engineer']).canWrite).toBe(false);
  });

  it('an admin who is also a fleet viewer is read-only', () => {
    expect(roleFor(['platform-admin', 'fleet-viewer']).canWrite).toBe(false);
  });

  it('admin and operator write', () => {
    expect(roleFor(['platform-admin']).canWrite).toBe(true);
    expect(roleFor(['fleet-operator']).canWrite).toBe(true);
    expect(roleFor(['fleet-operator', 'fleet-viewer']).canWrite).toBe(true);
  });

  it("doesn't change who sees the Fleet Intelligence nav", () => {
    // Before this change the nav rule was `!connectAgent || admin || canWrite`, with
    // canWrite = admin || operator || engineer.
    for (let bits = 0; bits < 1 << GROUPS.length; bits++) {
      const groups = GROUPS.filter((_, i) => bits & (1 << i));
      const role = roleFor([...groups]);
      const before = !role.isConnectAgent || role.isAdmin || role.isOperator || role.isEngineer;
      expect(showsFleetIntelligence(role), groups.join(',')).toBe(before);
    }
  });
});
