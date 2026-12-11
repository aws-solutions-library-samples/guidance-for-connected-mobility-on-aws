// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Safety screen severity: one scale, and a reported 0 stays 0.
 *
 * issues/2026-10-18-safety-alerts-time-range-and-severity, defect (2). Stored safety-event
 * severities are named strings or the event catalog's numbers, where higher is worse
 * (4 collision_detected/P0, 3 aeb_activation/P1, 2 speeding/P2, 1 harsh_braking/P3). The page's
 * own mapping read '1' as HIGH and '3' as LOW, and it replaced any severity the dashboard
 * reported as 0 with an estimate from its 500-event sample.
 */

import React from 'react';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const NOW = Date.now();
const EVENTS = [
  { eventId: 'e1', vehicleId: 'V1', driverId: 'D1', driverName: 'Dana', eventType: 'harsh_braking', severity: '1', timestamp: NOW - 1000 },
  { eventId: 'e2', vehicleId: 'V1', driverId: 'D1', driverName: 'Dana', eventType: 'harsh_braking', severity: '1', timestamp: NOW - 2000 },
  { eventId: 'e3', vehicleId: 'V1', driverId: 'D1', driverName: 'Dana', eventType: 'aeb_activation', severity: '3', timestamp: NOW - 3000 },
  { eventId: 'e4', vehicleId: 'V2', driverId: 'D2', driverName: 'Lee', eventType: 'speeding', severity: '2', timestamp: NOW - 4000 },
  { eventId: 'e5', vehicleId: 'V3', driverId: 'D3', driverName: 'Kim', eventType: 'collision_detected', severity: '4', timestamp: NOW - 5000 },
  { eventId: 'e6', vehicleId: 'V4', driverId: 'D4', driverName: 'Ray', eventType: 'aeb_activation', severity: '3', timestamp: NOW - 6000 },
  { eventId: 'e7', vehicleId: 'V5', driverId: 'D5', driverName: 'Sam', eventType: 'speeding', severity: '2', timestamp: NOW - 7000 },
  { eventId: 'e8', vehicleId: 'V5', driverId: 'D5', driverName: 'Sam', eventType: 'speeding', severity: '2', timestamp: NOW - 8000 },
  { eventId: 'e9', vehicleId: 'V6', driverId: 'D6', driverName: 'Ivy', eventType: 'harsh_braking', severity: '1', timestamp: NOW - 9000 },
  { eventId: 'e10', vehicleId: 'V6', driverId: 'D6', driverName: 'Ivy', eventType: 'harsh_braking', severity: '1', timestamp: NOW - 10000 },
];
// The dashboard's 30-day breakdown: medium is a real 0.
const DASHBOARD = { safetyAlerts: { total: 10, critical: 0, high: 4, medium: 0, low: 6 } };

vi.mock('../../../config/api', () => ({ getApiEndpoint: () => 'https://api.example.invalid/' }));
vi.mock('../../commons/SafetyEventsTable', () => ({ SafetyEventsTable: () => null }));
// /dashboard/metrics answers 503 when its aggregate is missing, stale or malformed.
const dashboard = { status: 200 };
vi.mock('../../../utils/authFetch', () => ({
  authFetch: vi.fn(async (url: string) => {
    if (url.includes('/dashboard/metrics') && dashboard.status !== 200) {
      return { ok: false, status: dashboard.status, json: async () => ({ reason: 'stale' }) };
    }
    const body = url.includes('/dashboard/metrics') ? DASHBOARD
      : url.includes('/safety-events') ? { events: EVENTS, count: EVENTS.length }
      : { vehicles: [] };
    return { ok: true, status: 200, json: async () => body };
  }),
}));

import SafetyAlertsPage, { normaliseSafetySeverity } from '../SafetyAlertsPage';

afterEach(() => {
  cleanup();
  dashboard.status = 200;
});

/** The number on the KPI card whose label is `label` (the card's 32px figure). */
function kpi(label: string): string | null | undefined {
  let el: HTMLElement | null = screen.getByText(label);
  while (el && !el.querySelector('span[style*="font-size: 32px"]')) el = el.parentElement;
  return el?.querySelector('span[style*="font-size: 32px"]')?.textContent;
}

describe('normaliseSafetySeverity', () => {
  it('reads numbers on the event catalog scale and keeps named values', () => {
    expect(['4', '3', '2', '1', 3].map(normaliseSafetySeverity))
      .toEqual(['CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'HIGH']);
    expect(['HIGH', 'low', 'Medium'].map(normaliseSafetySeverity)).toEqual(['HIGH', 'LOW', 'MEDIUM']);
    expect([undefined, null, ''].map(normaliseSafetySeverity)).toEqual(['MEDIUM', 'MEDIUM', 'MEDIUM']);
  });
});

describe('SafetyAlertsPage', () => {
  it('counts a driver\'s high events on the catalog scale', async () => {
    render(<SafetyAlertsPage />);
    await waitFor(() => expect(screen.queryByText('Dana')).not.toBeNull());
    // Dana: two '1' (low) and one '3' (high).
    expect(screen.queryByText(/3 events · 1 high ·/)).not.toBeNull();
  });

  it('keeps a 0 the dashboard reported instead of a sample estimate', async () => {
    render(<SafetyAlertsPage />);
    await waitFor(() => expect(screen.queryByText('Dana')).not.toBeNull());
    expect(screen.queryByText('0 med, 6 low')).not.toBeNull();
  });

  it('falls back to the sample, on the catalog scale, when the dashboard answers 503', async () => {
    dashboard.status = 503;
    render(<SafetyAlertsPage />);
    await waitFor(() => expect(screen.queryByText('Dana')).not.toBeNull());
    // Sample severities: one '4', two '3', three '2', four '1' (1 critical, 2 high, 3 medium,
    // 4 low, 10 in all). Every count differs, so a field read from the wrong severity shows.
    expect(screen.queryByText('3 med, 4 low')).not.toBeNull();
    expect(kpi('High / Critical')).toBe('3');
    expect(kpi('Safety events (30d)')).toBe('10');
    expect(screen.queryByText('Safety events (10)')).not.toBeNull();
  });
});
