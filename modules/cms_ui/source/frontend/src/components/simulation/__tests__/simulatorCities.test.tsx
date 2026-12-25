// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The Fleet Simulation panel offers exactly the cities the simulator accepts.
 *
 * issues/2026-09-20-cms-fleet-simulation-panel-offers-invalid-cities: the panel offered
 * Dallas and Denver, which the simulator's argparse `--city` choices reject (the ECS task
 * exits on argument parsing while the start call reports success), and hid Miami, NYC and SF.
 * The authority is the simulator source, read here; the simulator is not changed.
 */

import { readFileSync } from 'fs';
import { resolve } from 'path';
import React from 'react';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// T4.2 added useUserRole() to FleetSimulationPanel; mock it here so the
// test doesn't require a SimpleAuthProvider context. The city field is what
// this file tests — admin status is irrelevant.
vi.mock('../../../auth/useUserRole', () => ({
  useUserRole: () => ({ isAdmin: false, isOperator: false, isViewer: true, isGuest: false, canWrite: false }),
}));

import { SIMULATOR_CITIES } from '../simulatorCities';

const SIMULATOR = resolve(
  __dirname, '../../../../../../../../services/simulation/realtime_telemetry_simulator.py');

function simulatorSource(): string {
  return readFileSync(SIMULATOR, 'utf8');
}

/** The `--city` argparse choices, read from the simulator source. */
function argparseCityChoices(src: string): string[] {
  const m = src.match(/add_argument\(\s*'--city'[^\n]*?choices=\[([^\]]*)\]/);
  if (!m) throw new Error("no --city add_argument with choices in the simulator source");
  return [...m[1].matchAll(/'([^']+)'/g)].map((x) => x[1]);
}

/** The CITY_COORDINATES keys, read from the simulator source. */
function coordinateKeys(src: string): string[] {
  const m = src.match(/^CITY_COORDINATES[^=\n]*=\s*\{([\s\S]*?)^\}/m);
  if (!m) throw new Error('no CITY_COORDINATES block in the simulator source');
  return [...m[1].matchAll(/^\s*'([^']+)'\s*:/gm)].map((x) => x[1]);
}

const sorted = (xs: Iterable<string>) => [...xs].sort();

describe('simulator city list', () => {
  it('reads a real list from the simulator (positive control)', () => {
    const choices = argparseCityChoices(simulatorSource());
    expect(choices.length).toBeGreaterThanOrEqual(5);
    expect(choices).toContain('seattle');
    expect(coordinateKeys(simulatorSource())).toContain('seattle');
  });

  it('equals the simulator argparse --city choices', () => {
    const offered = SIMULATOR_CITIES.map((c) => c.value);
    expect(sorted(offered)).toEqual(sorted(argparseCityChoices(simulatorSource())));
    expect(new Set(offered).size).toBe(offered.length);
  });

  it('equals the simulator CITY_COORDINATES keys', () => {
    expect(sorted(SIMULATOR_CITIES.map((c) => c.value)))
      .toEqual(sorted(coordinateKeys(simulatorSource())));
  });
});

// ── The panel renders that list in its City field ───────────────────────────

vi.mock('@cloudscape-design/components', async () => {
  const actual = await vi.importActual<any>('@cloudscape-design/components');
  return {
    ...actual,
    FormField: ({ label, children }: any) => <div data-field={label}>{children}</div>,
    Select: ({ options, selectedOption }: any) => (
      <ul data-selected={selectedOption?.value ?? ''}>
        {(options ?? []).map((o: any) => <li key={o.value} data-value={o.value}>{o.label}</li>)}
      </ul>
    ),
  };
});
vi.mock('../../vehicles/vehicle-detail/SimLogViewer', () => ({ default: () => null }));
vi.mock('../../vehicles/vehicle-detail/FWELogViewer', () => ({ default: () => null }));
vi.mock('../../../utils/authFetch', () => ({
  authFetch: vi.fn(async () => ({ ok: false, status: 503, json: async () => ({}) })),
}));

import FleetSimulationPanel from '../FleetSimulationPanel';

describe('FleetSimulationPanel City field', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: false, status: 503, json: async () => ({}) })));
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('offers exactly the simulator cities, defaulting to one of them', async () => {
    const { container } = render(<FleetSimulationPanel />);
    await waitFor(() => expect(container.querySelector('[data-field="City"] ul')).not.toBeNull());
    const list = container.querySelector('[data-field="City"] ul')!;
    const values = [...list.querySelectorAll('li')].map((li) => li.getAttribute('data-value') ?? '');
    const choices = argparseCityChoices(simulatorSource());
    expect(sorted(values)).toEqual(sorted(choices));
    expect(choices).toContain(list.getAttribute('data-selected'));
    expect(screen.queryByText('Dallas')).toBeNull();
  });
});
