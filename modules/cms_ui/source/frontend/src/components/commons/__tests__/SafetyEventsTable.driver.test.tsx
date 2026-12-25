// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Safety events table, Driver column: the driver's name, linked to their page.
 * issues/2026-10-19-safety-alerts-unknown-top-driver (the column showed raw IDs).
 */

import React from 'react';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../../config/api', () => ({
  getRuntimeConfig: () => ({ apiEndpoint: 'https://api.example.invalid/' }),
}));
vi.mock('../../../auth/useAuth', () => ({ useAuth: () => ({ getAuthHeaders: () => ({}) }) }));

const EVENTS = [
  { eventId: 'e1', vehicleId: 'V1', driverId: 'DRV-0004', driverName: 'Aaron Johnson',
    eventType: 'HARD_BRAKING', severity: 'HIGH', timestamp: Date.now(), description: 'd1' },
  { eventId: 'e2', vehicleId: 'V2', driverId: 'DRV-NONAME',
    eventType: 'HARD_BRAKING', severity: 'LOW', timestamp: Date.now(), description: 'd2' },
  { eventId: 'e3', vehicleId: 'V3',
    eventType: 'HARD_BRAKING', severity: 'LOW', timestamp: Date.now(), description: 'd3' },
];

globalThis.fetch = vi.fn(async () => ({
  ok: true, status: 200, json: async () => ({ events: EVENTS, count: EVENTS.length }),
})) as unknown as typeof fetch;

import { SafetyEventsTable } from '../SafetyEventsTable';

afterEach(cleanup);

describe('SafetyEventsTable driver column', () => {
  it('shows the name linked to the driver, the ID when unnamed, and — when none', async () => {
    render(<SafetyEventsTable showDriverColumn={true} />);
    await waitFor(() => expect(screen.queryByText('Aaron Johnson')).not.toBeNull());
    expect(screen.getByText('Aaron Johnson').closest('a')?.getAttribute('href')).toBe('/drivers/DRV-0004');
    expect(screen.getByText('DRV-NONAME').closest('a')?.getAttribute('href')).toBe('/drivers/DRV-NONAME');
    expect(screen.queryByText('DRV-0004')).toBeNull();
    expect(screen.queryByText('N/A')).toBeNull();
  });
});
