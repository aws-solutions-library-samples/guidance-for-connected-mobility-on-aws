// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// CommandsTab polling tests (spec 2026-09-30-cms-vehicle-detail-ia, Task 6.2).
//
// Verifies that:
//   1. onRefreshTelemetry is called on mount and then every 5s while the tab
//      is mounted.
//   2. Unmounting the tab stops further calls.
//   3. When document.visibilityState is 'hidden', the interval ticks but
//      onRefreshTelemetry is NOT called (pause).
//   4. When the page becomes visible again, onRefreshTelemetry is called
//      immediately (resume) and resumes on subsequent ticks.
//   5. OverviewTab does NOT accept or call onRefreshTelemetry — the polling
//      is exclusive to CommandsTab.
//
// Both the OEM1 and non-OEM1 code paths go through the same polling effect
// in CommandsTab, so one representative test covers each.

import React from 'react';
import { act, cleanup, render } from '@testing-library/react';
import { readFileSync } from 'fs';
import { join } from 'path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import CommandsTab, { TELEMETRY_POLL_MS } from '../CommandsTab';

// ── Stubs ─────────────────────────────────────────────────────────────────

// Stub the command panels so the poll tests own only the CommandsTab
// scheduling logic and are not subject to the panels' own API calls.
vi.mock(
  '@/components/vehicles/vehicle-detail/RemoteCommandsPanel',
  () => ({ default: () => <div data-testid="stub-remote-commands-panel" /> }),
);
vi.mock(
  '@/components/vehicles/vehicle-detail/OEM1RemoteCommandsPanel',
  () => ({ default: () => <div data-testid="stub-oem1-commands-panel" /> }),
);
vi.mock(
  '@/components/vehicles/vehicle-detail/VehicleStatePanel',
  () => ({ default: () => <div data-testid="stub-vehicle-state-panel" /> }),
);

// ── Fixtures ───────────────────────────────────────────────────────────────

const BASE_VEHICLE = {
  vehicleId: 'TEST-VIN-001',
  vin: 'TEST-VIN-001',
  make: 'Meridian',
  model: 'Trailwind',
  year: 2023,
  connectionStatus: 'connected' as const,
  classification: 'onboard' as const,
  fleetId: 'fleet-meridian-001',
} as import('../../vehicleDetailTypes').VehicleMetadata;

function makeProps(overrides?: Partial<{ isOEM1: boolean; canWrite: boolean }>) {
  const refresh = vi.fn(() => Promise.resolve());
  return {
    vehicleId: BASE_VEHICLE.vehicleId as string,
    vehicle: BASE_VEHICLE,
    isOEM1: false,
    canWrite: true,
    latestTelemetry: null,
    onRefreshTelemetry: refresh,
    // capabilities with remoteCommands.enabled=true so the poll runs for the
    // non-OEM1, canWrite=true path. Tests that explicitly override to a
    // disabled-commands state do so via their own capabilities fixture.
    capabilities: {
      fleetKind: 'field' as const,
      liveState: 'live' as const,
      canWrite: true,
      showsLiveValues: true,
      liveActionsReason: null,
      showMoveHistory: false,
      remoteCommands: { enabled: true, reason: null },
      liveDiagnostics: { enabled: true, reason: null },
      scheduleService: { enabled: true, reason: null },
      moveFleet: { enabled: true, reason: null },
      unenroll: { enabled: false, reason: 'not oem1' },
      // Start/Stop agent is the page header's, not this tab's; it doesn't read these two.
      offersAgent: false,
      agent: { action: 'start' as const, enabled: false, reason: 'not offered' },
    },
    ...overrides,
  };
}

// ── Tests ──────────────────────────────────────────────────────────────────

describe('CommandsTab — Vehicle State polling', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    Object.defineProperty(document, 'visibilityState', {
      value: 'visible',
      writable: true,
      configurable: true,
    });
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    // Restore visibility to 'visible' so other tests start clean.
    Object.defineProperty(document, 'visibilityState', {
      value: 'visible',
      writable: true,
      configurable: true,
    });
  });

  // ── Non-OEM1 path ────────────────────────────────────────────────────────

  it('calls onRefreshTelemetry immediately on mount (non-OEM1)', async () => {
    const props = makeProps({ isOEM1: false });
    render(<CommandsTab {...props} />);

    // The immediate tick() is async; flush the microtask queue.
    await act(() => Promise.resolve());
    expect(props.onRefreshTelemetry).toHaveBeenCalledTimes(1);
  });

  it('calls onRefreshTelemetry every TELEMETRY_POLL_MS while mounted', async () => {
    const props = makeProps({ isOEM1: false });
    render(<CommandsTab {...props} />);

    await act(() => Promise.resolve()); // immediate tick
    expect(props.onRefreshTelemetry).toHaveBeenCalledTimes(1);

    await act(() => { vi.advanceTimersByTime(TELEMETRY_POLL_MS); });
    expect(props.onRefreshTelemetry).toHaveBeenCalledTimes(2);

    await act(() => { vi.advanceTimersByTime(TELEMETRY_POLL_MS); });
    expect(props.onRefreshTelemetry).toHaveBeenCalledTimes(3);
  });

  it('stops calling onRefreshTelemetry after unmount', async () => {
    const props = makeProps({ isOEM1: false });
    const { unmount } = render(<CommandsTab {...props} />);

    await act(() => Promise.resolve());
    const countAtUnmount = props.onRefreshTelemetry.mock.calls.length;

    unmount();

    await act(() => { vi.advanceTimersByTime(TELEMETRY_POLL_MS * 3); });
    // No new calls after unmount — interval was cleared.
    expect(props.onRefreshTelemetry).toHaveBeenCalledTimes(countAtUnmount);
    // S2: the interval and the visibilitychange listener are both removed on unmount.
    expect(vi.getTimerCount()).toBe(0);
  });

  it('does not call onRefreshTelemetry when document is hidden', async () => {
    const props = makeProps({ isOEM1: false });
    render(<CommandsTab {...props} />);

    await act(() => Promise.resolve()); // mount tick
    const countAfterMount = props.onRefreshTelemetry.mock.calls.length;

    // Hide the page.
    Object.defineProperty(document, 'visibilityState', {
      value: 'hidden',
      writable: true,
      configurable: true,
    });
    act(() => { document.dispatchEvent(new Event('visibilitychange')); });

    // Advance well past two intervals — tick() fires but short-circuits.
    await act(() => { vi.advanceTimersByTime(TELEMETRY_POLL_MS * 2 + 500); });
    expect(props.onRefreshTelemetry).toHaveBeenCalledTimes(countAfterMount);
  });

  it('resumes immediately when document becomes visible again', async () => {
    const props = makeProps({ isOEM1: false });
    render(<CommandsTab {...props} />);

    await act(() => Promise.resolve()); // mount tick

    // Hide.
    Object.defineProperty(document, 'visibilityState', {
      value: 'hidden',
      writable: true,
      configurable: true,
    });
    act(() => { document.dispatchEvent(new Event('visibilitychange')); });
    await act(() => { vi.advanceTimersByTime(TELEMETRY_POLL_MS); });
    const countWhileHidden = props.onRefreshTelemetry.mock.calls.length;

    // Reveal — the visibilitychange handler fires one immediate tick.
    Object.defineProperty(document, 'visibilityState', {
      value: 'visible',
      writable: true,
      configurable: true,
    });
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
      await Promise.resolve();
    });
    expect(props.onRefreshTelemetry).toHaveBeenCalledTimes(countWhileHidden + 1);

    // S3: the poll resumes on subsequent ticks after visibility is restored.
    await act(() => { vi.advanceTimersByTime(TELEMETRY_POLL_MS); });
    expect(props.onRefreshTelemetry).toHaveBeenCalledTimes(countWhileHidden + 2);
  });

  // ── OEM1 path ────────────────────────────────────────────────────────────

  // Review Cycle 10b W1: OEM1 vehicles get no poll. The VehicleStatePanel is
  // not shown for OEM1 because none of its fields are populated by the OEM1
  // ingestion path. The poll was removed from the OEM1 path in that same fix.
  it('does NOT call onRefreshTelemetry for OEM1 vehicles (no poll, no VehicleStatePanel)', async () => {
    const props = makeProps({ isOEM1: true });
    render(<CommandsTab {...props} />);

    await act(() => Promise.resolve()); // let any immediate microtasks drain
    await act(() => { vi.advanceTimersByTime(TELEMETRY_POLL_MS * 3); });
    expect(props.onRefreshTelemetry).toHaveBeenCalledTimes(0);
  });

  it('does not poll when canWrite is false (read-only persona)', async () => {
    const props = makeProps({ canWrite: false });
    render(<CommandsTab {...props} />);

    await act(() => Promise.resolve());
    await act(() => { vi.advanceTimersByTime(TELEMETRY_POLL_MS * 3); });
    expect(props.onRefreshTelemetry).toHaveBeenCalledTimes(0);
  });

  // ── Source guard: OverviewTab has no polling ──────────────────────────────

  it('OverviewTab.tsx does not contain onRefreshTelemetry (no polling on other tabs)', () => {
    const overviewSrc = readFileSync(
      join(
        __dirname,
        '../OverviewTab.tsx',
      ),
      'utf-8',
    );
    expect(overviewSrc).not.toContain('onRefreshTelemetry');
    expect(overviewSrc).not.toContain('setInterval');
    expect(overviewSrc).not.toContain('visibilitychange');
  });
});
