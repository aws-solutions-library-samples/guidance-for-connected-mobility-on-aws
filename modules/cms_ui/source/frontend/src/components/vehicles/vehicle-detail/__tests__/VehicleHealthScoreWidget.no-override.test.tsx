// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Spec 2026-09-30-cms-vehicle-detail-ia, Task 4.4 (D4): the Health Score widget
// has no connection override. Its Connection tile shows the page's one status
// source, passed as `status`, and nothing else; and the score and deductions are
// shown exactly as main_api computed them. The old override rewrote both: it
// dropped a "Vehicle disconnected" deduction and added 5 back to the score
// whenever the page said "connected".

import React from 'react';
import * as fs from 'fs';
import * as path from 'path';
import { render, screen } from '@testing-library/react';
import type { VehicleStatus } from '../vehicleStatus';

const context = {
  healthScore: 90 as number | null,
  healthScoreBreakdown: {
    deductions: [
      { reason: 'Vehicle disconnected', amount: 5 },
      { reason: 'DTC P0299 HIGH', amount: 5 },
    ],
    computedAt: new Date(Date.now() - 60_000).toISOString(),
  } as any,
  healthActiveDtcs: [] as any[],
  // What the health route itself said about connection. The widget must not show it.
  healthConnectionStatus: 'disconnected',
  healthLastSeenAt: '2020-01-01T00:00:00Z',
  healthVehicleId: 'V-1',
  healthLoading: false,
  healthError: null as string | null,
  loadVehicleHealth: vi.fn(),
};

vi.mock('@/contexts/VehicleContext', () => ({ useVehicle: () => context }));
vi.mock('@/auth/useAuth', () => ({ useAuth: () => ({ getAuthHeaders: () => ({}) }) }));

import VehicleHealthScoreWidget from '../VehicleHealthScoreWidget';

const CONNECTED_NOW: VehicleStatus = { connectionStatus: 'connected', lastSeenMs: Date.now() - 120_000, source: 'lastSeenAt', liveState: 'live' };

describe('VehicleHealthScoreWidget — no connection override', () => {
  test('the Connection tile shows the status prop, not the health route\'s own connection state', () => {
    render(<VehicleHealthScoreWidget vehicleId="V-1" status={CONNECTED_NOW} />);

    expect(screen.getByText('✓ Connected')).toBeInTheDocument();
    expect(screen.queryByText('✗ Offline')).toBeNull();
    expect(screen.getByText('Last seen 2m ago')).toBeInTheDocument();
  });

  test('an offline status prop reads Offline even when the health route said connected', () => {
    context.healthConnectionStatus = 'connected';
    try {
      render(
        <VehicleHealthScoreWidget vehicleId="V-1" status={{ connectionStatus: 'disconnected', lastSeenMs: null, source: null, liveState: 'history-only' }} />,
      );
      expect(screen.getByText('✗ Offline')).toBeInTheDocument();
      expect(screen.queryByText(/^Last seen/)).toBeNull();
    } finally {
      context.healthConnectionStatus = 'disconnected';
    }
  });

  test('a "connected" status does not rewrite the server score or its deductions', () => {
    render(<VehicleHealthScoreWidget vehicleId="V-1" status={CONNECTED_NOW} />);

    expect(screen.getByText('90')).toBeInTheDocument(); // not 95
    expect(screen.queryByText('95')).toBeNull();
    expect(screen.getByText('Vehicle disconnected')).toBeInTheDocument();
  });

  test('the widget source no longer carries the override path', () => {
    const src = fs.readFileSync(path.resolve(__dirname, '..', 'VehicleHealthScoreWidget.tsx'), 'utf8');
    const code = src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/\/\/.*$/gm, '');
    // "tagOverride" (Cloudscape HTML tag hint, e.g. tagOverride="div") is allowed;
    // the OLD health-score override used connectionStatus fields to rewrite the score.
    expect(code).not.toMatch(/(?<!tag)[Oo]verride/);
    expect(code).not.toMatch(/healthConnectionStatus|healthLastSeenAt/);
  });
});
