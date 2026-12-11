// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// issues/2026-10-05-cms-health-route-swallows-errors: when main_api couldn't read the vehicle's
// faults it answers 502 and no score. The widget shows the score as unavailable with the reason,
// and no fault count: it used to show a clean score and "0" active DTCs.

import React from 'react';
import { render, screen } from '@testing-library/react';
import type { VehicleStatus } from '../vehicleStatus';

const context = {
  healthScore: null as number | null,
  healthScoreBreakdown: null,
  healthActiveDtcs: null,
  healthConnectionStatus: null,
  healthLastSeenAt: null,
  healthVehicleId: 'V-1',
  healthLoading: false,
  healthError: "faults couldn't be read" as string | null,
  loadVehicleHealth: vi.fn(),
};

vi.mock('@/contexts/VehicleContext', () => ({ useVehicle: () => context }));
vi.mock('@/auth/useAuth', () => ({ useAuth: () => ({ getAuthHeaders: () => ({}) }) }));

import VehicleHealthScoreWidget from '../VehicleHealthScoreWidget';

const STATUS: VehicleStatus = { connectionStatus: 'connected', lastSeenMs: Date.now() - 60_000, source: 'lastSeenAt', liveState: 'live' };

describe('VehicleHealthScoreWidget — failed fault read', () => {
  test('shows the score as unavailable with the reason, and no fault count', () => {
    const { container } = render(<VehicleHealthScoreWidget vehicleId="V-1" status={STATUS} />);
    expect(screen.getByText("Score unavailable (faults couldn't be read)")).toBeInTheDocument();
    expect(screen.queryByText('Active DTCs')).toBeNull();
    expect(screen.queryByText(/top condition/)).toBeNull();
    expect(container.textContent).not.toMatch(/\d/);
  });

  test('an error for this vehicle wins over a score still held', () => {
    context.healthScore = 92;
    context.healthActiveDtcs = [] as any;
    try {
      const { container } = render(<VehicleHealthScoreWidget vehicleId="V-1" status={STATUS} />);
      expect(screen.getByText("Score unavailable (faults couldn't be read)")).toBeInTheDocument();
      expect(screen.queryByText('92')).toBeNull();
      expect(container.textContent).not.toMatch(/\d/);
    } finally {
      context.healthScore = null;
      context.healthActiveDtcs = null;
    }
  });
});
