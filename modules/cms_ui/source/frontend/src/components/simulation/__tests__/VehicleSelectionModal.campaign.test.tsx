// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * VehicleSelectionModal — campaign VIN set + broadcast handling.
 *
 * Regression guard for issues/2026-09-23-sim-api-campaigns-omits-fleet-scope:
 *   D2 — _broadcast sentinel was added to campaignVins Set where it can never
 *        match a vehicle's vin, inflating the "(N with active campaigns)" count
 *        and making broadcast campaigns dead for the picker filter.
 *   D1 — fleet: campaigns are expanded to per-VIN keys by the producer; this
 *        test verifies the consumer treats target='fleet' keys identically to
 *        target='vehicle' keys (both go into the vins Set).
 *
 * Approach: stub global.fetch so the campaigns endpoint returns controlled data,
 * render the modal, wait for state updates, then assert on the rendered output.
 */

import React from 'react';
import { render, screen, waitFor, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

// ── Cloudscape mocks ─────────────────────────────────────────────────────────
vi.mock('@cloudscape-design/components', async () => {
  const actual = await vi.importActual<any>('@cloudscape-design/components');
  return {
    ...actual,
    Modal: ({ children, visible }: any) =>
      visible ? <div data-testid="modal">{children}</div> : null,
    Box: ({ children }: any) => <span>{children}</span>,
    Badge: ({ children, color }: any) => (
      <span data-badge-color={color}>{children}</span>
    ),
    Button: ({ children, onClick }: any) => (
      <button onClick={onClick}>{children}</button>
    ),
    Header: ({ children, counter, actions }: any) => (
      <div data-testid="table-header">
        <span data-testid="header-counter">{counter}</span>
        <span data-testid="header-actions">{actions}</span>
        {children}
      </div>
    ),
    SpaceBetween: ({ children }: any) => <div>{children}</div>,
    // Table: render the header prop AND the row data so both are visible
    Table: ({ items, columnDefinitions, loading, header }: any) => (
      <div>
        {header}
        <table data-testid="vehicle-table">
          <tbody>
            {(items || []).map((item: any, i: number) => (
              <tr key={i} data-testid="vehicle-row">
                {(columnDefinitions || []).map((col: any, j: number) => (
                  <td key={j} data-col={col.id}>{col.cell(item)}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    ),
    Pagination: () => null,
    TextFilter: () => null,
    Select: () => null,
    FormField: ({ children }: any) => <div>{children}</div>,
    StatusIndicator: ({ children }: any) => <span>{children}</span>,
  };
});

// ── Test vehicles ─────────────────────────────────────────────────────────────
const VEHICLE_BASE = { name: '', has_certificate: true, certificate_ready: true };
const VEHICLE_A = {
  ...VEHICLE_BASE,
  vehicleId: 'VEH-A', vin: 'VIN-A', make: 'Meridian', model: 'Model A', year: 2022, status: 'ACTIVE',
};
const VEHICLE_B = {
  ...VEHICLE_BASE,
  vehicleId: 'VEH-B', vin: 'VIN-B', make: 'Meridian', model: 'Model B', year: 2023, status: 'ACTIVE',
};
const VEHICLE_C = {
  ...VEHICLE_BASE,
  vehicleId: 'VEH-C', vin: 'VIN-C', make: 'Meridian', model: 'Model C', year: 2021, status: 'ACTIVE',
};

function makeFetch(campaigns: Record<string, any>) {
  return vi.fn().mockImplementation((url: string) => {
    if (String(url).includes('/api/simulation/campaigns')) {
      return Promise.resolve({
        ok: true,
        json: async () => ({ campaigns }),
      } as Response);
    }
    if (String(url).includes('/api/v1/vehicles')) {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          vehicles: [VEHICLE_A, VEHICLE_B, VEHICLE_C],
          totalCount: 3,
        }),
      } as Response);
    }
    if (String(url).includes('/api/v1/fleets')) {
      return Promise.resolve({
        ok: true,
        json: async () => ({ fleets: [] }),
      } as Response);
    }
    return Promise.resolve({ ok: true, json: async () => ({}) } as Response);
  });
}

async function renderModal(campaigns: Record<string, any>) {
  global.fetch = makeFetch(campaigns);
  const VehicleSelectionModal = (
    await import('../VehicleSelectionModal')
  ).default;
  render(
    <VehicleSelectionModal
      visible={true}
      onDismiss={vi.fn()}
      onConfirm={vi.fn()}
      currentSelection={[]}
      onSearch={vi.fn()}
      availableVehicles={[VEHICLE_A, VEHICLE_B, VEHICLE_C]}
      simulationMode="fwe"
    />,
  );
  await waitFor(
    () => expect(screen.getByTestId('modal')).toBeInTheDocument(),
    { timeout: 3000 },
  );
  // Wait for all fetches to settle
  await act(async () => { await new Promise(r => setTimeout(r, 100)); });
}

// ── Tests ─────────────────────────────────────────────────────────────────────

describe('VehicleSelectionModal — campaign VIN set / broadcast (D2)', () => {
  let originalFetch: typeof global.fetch;
  beforeEach(() => { originalFetch = global.fetch; });
  afterEach(() => {
    global.fetch = originalFetch;
    vi.clearAllMocks();
    vi.resetModules();
  });

  it(
    'D2-M1: broadcastCovered=true shows all vehicles (broadcast makes none vanish)',
    async () => {
      /**
       * Scenario: _broadcast (hasSignals=true) + no per-vehicle campaigns.
       *
       * With the fix: broadcastCovered=true → displayedVehicles = all 3 vehicles.
       *
       * With the bug (_broadcast added to vins Set):
       *   campaignVins = Set(['_broadcast'])
       *   filter: v.vin === '_broadcast' → never matches → 0 vehicles shown.
       *
       * Mutation M-B1: restore old code (vins.add(vin) for _broadcast unconditionally)
       * → all 3 vehicles disappear from the picker → 0 rows.
       */
      await renderModal({
        '_broadcast': { hasSignals: true, target: 'broadcast' },
      });
      await waitFor(
        () => {
          const rows = screen.queryAllByTestId('vehicle-row');
          // All 3 vehicles must appear — broadcast covers everything
          expect(rows.length).toBe(3);
        },
        { timeout: 3000 },
      );
    },
    12000,
  );

  it(
    'D2-M2: _broadcast excluded from campaignVins.size count',
    async () => {
      /**
       * _broadcast + VIN-A campaign → broadcastCovered=true.
       * Count label shows "all", not "2" (which would include _broadcast).
       *
       * Mutation M-B2: add _broadcast to vins Set → size=2 (inflated by 1).
       *
       * With the fix: count shows "all" (broadcast path) — the header-actions
       * span contains the Showing/campaign text.
       */
      await renderModal({
        'VIN-A': { hasSignals: true, target: 'vehicle' },
        '_broadcast': { hasSignals: true, target: 'broadcast' },
      });
      await waitFor(
        () => {
          const actionsEl = screen.getByTestId('header-actions');
          const text = actionsEl?.textContent || '';
          // With broadcast active, count label must show "all", not a number
          // that would be inflated by _broadcast being in the set.
          expect(text).toContain('all with active campaigns');
          expect(text).not.toContain('2 with active campaigns');
        },
        { timeout: 3000 },
      );
    },
    12000,
  );

  it(
    'D2-M3: vehicle covered by fleet: campaign shows Active badge',
    async () => {
      /**
       * fleet: campaigns are expanded to per-VIN keys by the producer.
       * The consumer treats target='fleet' exactly like target='vehicle'.
       *
       * Mutation M-F2: skip entries with target='fleet' in the forEach →
       * VIN-B is not in vins Set → vehicle disappears / badge shows None.
       */
      await renderModal({
        'VIN-B': { hasSignals: true, target: 'fleet' },
      });
      await waitFor(
        () => {
          const badges = document.querySelectorAll('[data-badge-color="green"]');
          const greenTexts = Array.from(badges).map(b => b.textContent);
          // VIN-B (Model B) row should have a green Active badge
          expect(greenTexts).toContain('Active');
        },
        { timeout: 3000 },
      );
    },
    12000,
  );

  it(
    'D2-M4: non-signal broadcast does NOT show all vehicles',
    async () => {
      /**
       * _broadcast with hasSignals=false must NOT set broadcastCovered=true.
       * Only VIN-A (vehicle: campaign) is in the picker; VIN-B/C are filtered.
       *
       * Mutation M-B3: change ``if (info.hasSignals) hasBroadcast = true``
       * to ``hasBroadcast = true`` unconditionally → broadcastCovered=true →
       * all 3 vehicles displayed instead of 1.
       */
      await renderModal({
        '_broadcast': { hasSignals: false, target: 'broadcast' },
        'VIN-A': { hasSignals: true, target: 'vehicle' },
      });
      await waitFor(
        () => {
          const rows = screen.queryAllByTestId('vehicle-row');
          // Only VIN-A shown (no-signal broadcast does not ungate everyone)
          expect(rows.length).toBe(1);
        },
        { timeout: 3000 },
      );
    },
    12000,
  );
});
