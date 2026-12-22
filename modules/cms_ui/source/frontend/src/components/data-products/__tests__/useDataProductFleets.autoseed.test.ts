// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Guards the autoSeedAssignments product-id routing in useDataProductFleets.
//
// Mutant A2: change the OEM1/halcyon branch in autoSeedAssignments to assign
// prd_larkspur_fleet instead of prd_halcyon_fleet. The 'OEM1 fleet routing'
// test catches it: getAssignedProductIdsForFleet will contain prd_larkspur_fleet
// (which triggers the .not.toContain assertion) instead of prd_halcyon_fleet.

import { describe, it, expect, vi, afterEach } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';

// ─── Vitest-hoisted mocks (applied before any module resolves) ───────────
vi.mock('@/utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../../config/api', () => ({
  getRuntimeConfig: () => ({ apiEndpoint: 'https://api.example.com' }),
}));

import { authFetch } from '@/utils/authFetch';
const mockedFetch = vi.mocked(authFetch);

// ─── Module-scope state isolation ────────────────────────────────────────
// autoSeedAssignments and fleetAssignments live at module scope in
// useDataProductFleets.ts and mockData.ts respectively. We use
// vi.resetModules() + dynamic import in each test so each test gets a fresh
// module instance with didAutoSeedAssignments = false.

afterEach(() => {
  vi.clearAllMocks();
});

// ─── Hook-based routing tests ────────────────────────────────────────────

describe('autoSeedAssignments OEM1 → prd_halcyon_fleet (via hook)', () => {
  it('OEM1-named fleet is assigned prd_halcyon_fleet, not prd_larkspur_fleet', async () => {
    vi.resetModules();
    // Re-apply mocks after reset so dynamic imports get mocked versions.
    vi.doMock('@/utils/authFetch', () => ({ authFetch: mockedFetch }));
    vi.doMock('../../../config/api', () => ({
      getRuntimeConfig: () => ({ apiEndpoint: 'https://api.example.com' }),
    }));

    const oem1Id = 'flt-oem1-seed-test';
    mockedFetch.mockResolvedValueOnce(
      new Response(
        JSON.stringify({ fleets: [{ id: oem1Id, fleetId: oem1Id, name: 'OEM1 North' }] }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    // Fresh module imports — didAutoSeedAssignments starts false.
    const { useDataProductFleets } = await import('../useDataProductFleets');
    const { getAssignedProductIdsForFleet } = await import('../mockData');

    const { result } = renderHook(() => useDataProductFleets());
    await waitFor(() => expect(result.current.loading).toBe(false), { timeout: 3000 });

    // autoSeedAssignments ran with the OEM1 fleet. The haystack includes 'oem1'
    // so it must have called assignDataProductToFleet(oem1Id, 'prd_halcyon_fleet').
    // Mutant A2 would instead call assignDataProductToFleet(oem1Id, 'prd_larkspur_fleet'),
    // which makes the second assertion (.not.toContain) fail.
    const assigned = getAssignedProductIdsForFleet(oem1Id);
    expect(assigned).toContain('prd_halcyon_fleet');
    expect(assigned).not.toContain('prd_larkspur_fleet');
  });
});

describe('autoSeedAssignments Larkspur → prd_larkspur_fleet (via hook)', () => {
  it('synthetic Larkspur fleet is assigned prd_larkspur_fleet on API error', async () => {
    vi.resetModules();
    vi.doMock('@/utils/authFetch', () => ({ authFetch: mockedFetch }));
    vi.doMock('../../../config/api', () => ({
      getRuntimeConfig: () => ({ apiEndpoint: 'https://api.example.com' }),
    }));

    // On error, the hook falls back to [SYNTHETIC_LARKSPUR_FLEET].
    mockedFetch.mockRejectedValueOnce(new Error('network error'));

    const { useDataProductFleets } = await import('../useDataProductFleets');
    const { getAssignedProductIdsForFleet } = await import('../mockData');

    const { result } = renderHook(() => useDataProductFleets());
    await waitFor(() => expect(result.current.loading).toBe(false), { timeout: 3000 });

    const assigned = getAssignedProductIdsForFleet('virt_larkspur_fleet');
    expect(assigned).toContain('prd_larkspur_fleet');
    expect(assigned).not.toContain('prd_halcyon_fleet');
  });
});

// ─── Structural guard: exported constant names ──────────────────────────
describe('SYNTHETIC_LARKSPUR_FLEET export', () => {
  it('has the correct renamed id and name', async () => {
    vi.resetModules();
    vi.doMock('@/utils/authFetch', () => ({ authFetch: mockedFetch }));
    vi.doMock('../../../config/api', () => ({
      getRuntimeConfig: () => ({ apiEndpoint: 'https://api.example.com' }),
    }));

    const { SYNTHETIC_LARKSPUR_FLEET } = await import('../useDataProductFleets');
    expect(SYNTHETIC_LARKSPUR_FLEET.id).toBe('virt_larkspur_fleet');
    expect(SYNTHETIC_LARKSPUR_FLEET.name).toBe('Larkspur Fleet');
    expect(SYNTHETIC_LARKSPUR_FLEET).not.toHaveProperty('id', 'virt_tesla_fleet');
  });
});
