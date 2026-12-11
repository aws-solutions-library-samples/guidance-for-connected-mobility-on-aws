// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Spec 2026-09-30-cms-vehicle-detail-ia, Task 2.4 (Phase A item A4).
//
// Enroll and Unenroll change CMS's Connected Services subscription. Only
// platform-admin, or a fleet-operator whose custom:fleetIds includes this
// vehicle's fleet, may see them. Every other persona sees the card's state and
// no mutation button.
//
// Mocks `@/auth/useAuth` rather than `useUserRole`, so the real group-to-role
// mapping in useUserRole is exercised too (same strategy as
// RemoteCommandsPanel.persona.test.tsx).

import React from 'react';
import { render, screen } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

type TestUser = { groups: string[]; fleetIds: string };
let currentUser: TestUser = { groups: [], fleetIds: '' };

vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({
    getAuthHeaders: () => ({ Authorization: 'Bearer test-token' }),
    user: {
      username: 'test@example.com',
      email: 'test@example.com',
      name: 'Test User',
      groups: currentUser.groups,
      roles: currentUser.groups,
      fleetIds: currentUser.fleetIds,
    },
  }),
}));

vi.mock('@/config/api', async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>();
  return { ...actual, isDemoMode: () => false };
});

vi.mock('@/api/connectedServices', async () => {
  const actual = await vi.importActual<typeof import('@/api/connectedServices')>(
    '@/api/connectedServices',
  );
  return {
    ...actual,
    getSubscriptionFeed: vi.fn(),
    enrollVin: vi.fn(),
    unenrollVin: vi.fn(),
  };
});

import { getSubscriptionFeed, type ConnectedServicesFeed } from '@/api/connectedServices';
import { ConnectedServicesCard, canMutateEnrollment } from '../ConnectedServicesCard';

const VIN = 'MRDN0000000000005';
const FLEET = 'fleet-meridian-001';
const OTHER_FLEET = 'fleet-other-002';

function feed(vinsInScope: string[]): ConnectedServicesFeed {
  return {
    subscription_id: 'sub-cms-telemetry',
    records: [],
    count: 0,
    vins_in_scope: vinsInScope,
    unresolved_vins: [],
    quota: { records_per_call: 100 },
  };
}

// [persona, groups, custom:fleetIds, may mutate]
const PERSONAS: Array<[string, string[], string, boolean]> = [
  ['platform-admin', ['platform-admin'], '', true],
  ['fleet-operator (own fleet)', ['fleet-operator'], `${OTHER_FLEET},${FLEET}`, true],
  ['fleet-operator (other fleet)', ['fleet-operator'], OTHER_FLEET, false],
  ['fleet-viewer', ['fleet-viewer'], FLEET, false],
  ['dispatcher', ['dispatcher'], FLEET, false],
  ['fleet-guest', ['fleet-guest'], FLEET, false],
  ['driver (no groups)', [], FLEET, false],
  // useUserRole.canWrite includes product-engineer; this gate must not.
  ['product-engineer only', ['product-engineer'], FLEET, false],
];

beforeEach(() => {
  vi.mocked(getSubscriptionFeed).mockReset();
});

describe('ConnectedServicesCard — Enroll gate by persona (A4)', () => {
  it.each(PERSONAS)('not enrolled: %s → Enroll shown = %s', async (_name, groups, fleetIds, allowed) => {
    currentUser = { groups, fleetIds };
    vi.mocked(getSubscriptionFeed).mockResolvedValue(feed([]));

    render(<ConnectedServicesCard vin={VIN} fleetId={FLEET} />);

    // The card's read-only state renders for everyone.
    expect(await screen.findByTestId('cs-not-enrolled')).toBeInTheDocument();
    if (allowed) {
      expect(screen.getByTestId('cs-enroll')).toBeInTheDocument();
    } else {
      expect(screen.queryByTestId('cs-enroll')).not.toBeInTheDocument();
    }
  });

  it.each(PERSONAS)('enrolled: %s → Unenroll shown = %s', async (_name, groups, fleetIds, allowed) => {
    currentUser = { groups, fleetIds };
    vi.mocked(getSubscriptionFeed).mockResolvedValue(feed([VIN]));

    render(<ConnectedServicesCard vin={VIN} fleetId={FLEET} />);

    expect(await screen.findByTestId('cs-enrolled')).toBeInTheDocument();
    if (allowed) {
      expect(screen.getByTestId('cs-unenroll')).toBeInTheDocument();
    } else {
      expect(screen.queryByTestId('cs-unenroll')).not.toBeInTheDocument();
    }
  });

  it('hides Enroll from an operator when the vehicle fleet is unknown', async () => {
    currentUser = { groups: ['fleet-operator'], fleetIds: FLEET };
    vi.mocked(getSubscriptionFeed).mockResolvedValue(feed([]));

    render(<ConnectedServicesCard vin={VIN} />);

    expect(await screen.findByTestId('cs-not-enrolled')).toBeInTheDocument();
    expect(screen.queryByTestId('cs-enroll')).not.toBeInTheDocument();
  });

  // 2026-09-30: onboard/unclassified pages mount the card in
  // staleEnrollmentOnly mode. Same persona gate on Unenroll; Enroll never.
  it.each(PERSONAS)(
    'staleEnrollmentOnly, enrolled: %s → Unenroll shown = %s, Enroll never',
    async (_name, groups, fleetIds, allowed) => {
      currentUser = { groups, fleetIds };
      vi.mocked(getSubscriptionFeed).mockResolvedValue(feed([VIN]));

      render(<ConnectedServicesCard vin={VIN} fleetId={FLEET} mode="staleEnrollmentOnly" />);

      expect(await screen.findByTestId('cs-stale-enrollment')).toBeInTheDocument();
      expect(screen.queryByTestId('cs-enroll')).not.toBeInTheDocument();
      if (allowed) {
        expect(screen.getByTestId('cs-unenroll')).toBeInTheDocument();
      } else {
        expect(screen.queryByTestId('cs-unenroll')).not.toBeInTheDocument();
      }
    },
  );
});

describe('canMutateEnrollment', () => {
  const base = { isAdmin: false, isOperator: false, fleetIds: [] as string[] };

  it('admin may mutate any vehicle, including one with no fleet', () => {
    expect(canMutateEnrollment({ ...base, isAdmin: true }, null)).toBe(true);
  });

  it('operator may mutate only a vehicle in one of their fleets', () => {
    const op = { ...base, isOperator: true, fleetIds: [FLEET] };
    expect(canMutateEnrollment(op, FLEET)).toBe(true);
    expect(canMutateEnrollment(op, OTHER_FLEET)).toBe(false);
    expect(canMutateEnrollment(op, null)).toBe(false);
    expect(canMutateEnrollment(op, '')).toBe(false);
  });

  it('an operator with an empty fleet list may not mutate', () => {
    expect(canMutateEnrollment({ ...base, isOperator: true }, FLEET)).toBe(false);
  });
});
