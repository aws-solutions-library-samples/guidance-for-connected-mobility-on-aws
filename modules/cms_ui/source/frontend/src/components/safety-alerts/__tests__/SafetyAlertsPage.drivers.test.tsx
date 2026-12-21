// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Safety alerts: the risky-driver list names real drivers.
 *
 * issues/2026-10-19-safety-alerts-unknown-top-driver. Events with no driverId (rental
 * bookings, FleetWise vehicle-only telemetry) were grouped under one "Unknown" row, which
 * became the top risky driver and linked to `/drivers/—` ("Failed to fetch driver").
 */

import { describe, expect, it } from 'vitest';
import { buildDriverStats } from '../SafetyAlertsPage';

const ev = (driverId: string | undefined, severity: string, driverName?: string) =>
  ({ driverId, driverName, severity, eventType: 'harsh_braking', vehicleId: 'V1' });

describe('buildDriverStats', () => {
  it('ranks only events that name a driver and counts the rest', () => {
    const { driverStats, unattributedDriverEvents } = buildDriverStats([
      ev(undefined, 'HIGH'), ev(undefined, 'HIGH'), ev(undefined, 'HIGH'), ev('', 'HIGH'),
      ev('DRV-0004', 'HIGH', 'Aaron Johnson'), ev('DRV-0004', 'LOW', 'Aaron Johnson'),
      ev('DRV-MRDN-0015', 'MEDIUM'),
    ]);
    expect(unattributedDriverEvents).toBe(4);
    expect(driverStats.map((d) => d.driverId)).toEqual(['DRV-0004', 'DRV-MRDN-0015']);
    expect(driverStats.every((d) => d.driverId && d.driverId !== '—')).toBe(true);
    expect(driverStats[0]).toMatchObject({ driverName: 'Aaron Johnson', total: 2, high: 1, low: 1 });
  });

  it('shows the API name, falling back to the ID', () => {
    const { driverStats } = buildDriverStats([ev('DRV-X', 'LOW'), ev('DRV-Y', 'LOW', 'Pat Lee')]);
    const byId = Object.fromEntries(driverStats.map((d) => [d.driverId, d.driverName]));
    expect(byId).toEqual({ 'DRV-X': 'DRV-X', 'DRV-Y': 'Pat Lee' });
  });

  it('an all-driverless sample has no top driver', () => {
    const { driverStats, unattributedDriverEvents } = buildDriverStats([ev(undefined, 'HIGH')]);
    expect(driverStats).toEqual([]);
    expect(unattributedDriverEvents).toBe(1);
  });
});
