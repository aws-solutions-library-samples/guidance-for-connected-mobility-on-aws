// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec 2026-12-07-retire-cms-fleet-model D2 (T7.12b): no model is a default. The viewer renders no "Default" badge
// or "Default for new vehicles" status, and orders cards ACTIVE first, then by display name. A row that still
// carries a stale isDefault=true from an old seed gets no special treatment.

import React from 'react';
import { render, screen, cleanup, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { authFetch } from '../../utils/authFetch';

vi.mock('../../utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://dp.example.com/',
}));

import VehicleModelsViewer, { sortModels } from './VehicleModelsViewer';

const mockAuthFetch = vi.mocked(authFetch);

// Unsorted on purpose; the stale-default row would sort first under the old default-first rule.
const MODELS = [
  { modelManifestName: 'MERIDIAN-ZEPHYR', modelManifestVersion: '1', displayName: 'Zephyr', status: 'ACTIVE', productionPhase: 'production' },
  { modelManifestName: 'MERIDIAN-DRAFTY', modelManifestVersion: '1', displayName: 'Aardvark Draft', status: 'DRAFT' },
  { modelManifestName: 'CMS-FLEET-MODEL', modelManifestVersion: '1', displayName: 'Old Fleet Model', status: 'RETIRED', isDefault: true, vehicleCount: 0 },
  { modelManifestName: 'MERIDIAN-AZIMUTH', modelManifestVersion: '1', displayName: 'Azimuth', status: 'ACTIVE', productionPhase: 'validation' },
  { modelManifestName: 'MERIDIAN-MISTRAL', modelManifestVersion: '1', displayName: 'Mistral', status: 'ACTIVE', productionPhase: 'production' },
];

function jsonResponse(body: unknown) {
  return { ok: true, status: 200, statusText: 'OK', json: async () => body } as unknown as Response;
}

async function renderViewer() {
  mockAuthFetch.mockResolvedValue(jsonResponse({ modelManifests: MODELS }));
  render(<MemoryRouter><VehicleModelsViewer /></MemoryRouter>);
  await screen.findByText('MERIDIAN-ZEPHYR');
}

/** Card header manifest names in rendered order. */
function renderedOrder(): string[] {
  const names = new Set(MODELS.map(m => m.modelManifestName));
  return Array.from(document.querySelectorAll('span'))
    .map(s => s.textContent ?? '')
    .filter(t => names.has(t));
}

function showRetired() {
  const toggle = screen.getByTestId('vehicle-models-show-retired').querySelector('input');
  expect(toggle).not.toBeNull();
  fireEvent.click(toggle!);
}

beforeEach(() => { vi.clearAllMocks(); });
afterEach(() => { cleanup(); });

describe('VehicleModelsViewer: no default model (D2)', () => {
  it('renders no "Default" badge or "Default for new vehicles" status, even for a stale isDefault row', async () => {
    await renderViewer();
    expect(screen.queryByText('Default')).not.toBeInTheDocument();
    expect(screen.queryByText(/Default for new vehicles/)).not.toBeInTheDocument();
    expect(screen.queryAllByText(/\bDefault\b/)).toHaveLength(0);
  });

  it('orders cards ACTIVE first, then by display name; isDefault does not lift a card', async () => {
    await renderViewer();
    showRetired();
    expect(renderedOrder()).toEqual([
      'MERIDIAN-AZIMUTH', // Azimuth
      'MERIDIAN-MISTRAL', // Mistral
      'MERIDIAN-ZEPHYR', // Zephyr
      'MERIDIAN-DRAFTY', // Aardvark Draft (non-ACTIVE)
      'CMS-FLEET-MODEL', // Old Fleet Model (non-ACTIVE, stale isDefault)
    ]);
  });

  it('sortModels sorts by display name, falling back to the manifest name', () => {
    const sorted = sortModels([
      { modelManifestName: 'B-NAME', status: 'ACTIVE' },
      { modelManifestName: 'Z-NAME', displayName: 'Alpha', status: 'ACTIVE' },
      { modelManifestName: 'C-NAME', status: 'ACTIVE' },
    ]);
    expect(sorted.map(m => m.modelManifestName)).toEqual(['Z-NAME', 'B-NAME', 'C-NAME']);
  });
});

describe('VehicleModelsViewer: RETIRED models hidden by default', () => {
  it('hides a RETIRED model until "Show retired models" is on, and counts only shown cards', async () => {
    await renderViewer();
    expect(screen.queryByText('CMS-FLEET-MODEL')).not.toBeInTheDocument();
    expect(screen.getByText('(4)')).toBeInTheDocument();
    expect(screen.getByText(/Show retired models \(1\)/)).toBeInTheDocument();
    showRetired();
    expect(screen.getByText('CMS-FLEET-MODEL')).toBeInTheDocument();
    expect(screen.getByText('(5)')).toBeInTheDocument();
  });

  it('labels a shown RETIRED model as retired, not "Engineering / draft"', async () => {
    await renderViewer();
    showRetired();
    expect(screen.getByText('Retired: not used by any vehicle')).toBeInTheDocument();
    expect(screen.getAllByText('Engineering / draft')).toHaveLength(1); // the DRAFT model only
  });

  it('a RETIRED model the API still counts vehicles on says only "Retired"', async () => {
    mockAuthFetch.mockResolvedValue(jsonResponse({ modelManifests: [{ ...MODELS[2], vehicleCount: 3 }, MODELS[0]] }));
    render(<MemoryRouter><VehicleModelsViewer /></MemoryRouter>);
    await screen.findByText('MERIDIAN-ZEPHYR');
    showRetired();
    expect(screen.getByText('Retired')).toBeInTheDocument();
    expect(screen.queryByText(/not used by any vehicle/)).not.toBeInTheDocument();
  });

  it('when every model is RETIRED the default view points at the toggle', async () => {
    mockAuthFetch.mockResolvedValue(jsonResponse({ modelManifests: [MODELS[2]] }));
    render(<MemoryRouter><VehicleModelsViewer /></MemoryRouter>);
    expect(await screen.findByTestId('vehicle-models-empty')).toHaveTextContent(/Show retired models/);
  });

  it('renders no toggle when no model is RETIRED', async () => {
    mockAuthFetch.mockResolvedValue(jsonResponse({ modelManifests: MODELS.filter(m => m.status !== 'RETIRED') }));
    render(<MemoryRouter><VehicleModelsViewer /></MemoryRouter>);
    await screen.findByText('MERIDIAN-ZEPHYR');
    expect(screen.queryByTestId('vehicle-models-show-retired')).not.toBeInTheDocument();
  });
});

// issues/2026-09-03-baseline-version-drift-ui-mock-backed/: an ECU's baselineVersion is declared on the model
// record (seed script or a model edit), not read from the cars or an OTA record. The card must say so rather than
// show a bare "v4.2.0" that reads as the firmware running in the fleet.
describe('VehicleModelsViewer: ECU baseline version carries its provenance', () => {
  it('labels the version as declared on the model', async () => {
    mockAuthFetch.mockResolvedValue(jsonResponse({
      modelManifests: [{
        modelManifestName: 'MERIDIAN-AZIMUTH', modelManifestVersion: '1', displayName: 'Azimuth', status: 'ACTIVE',
        ecus: [{ ecu: 'TCU', displayName: 'Telematics Control Unit', baselineVersion: '4.2.0', signalCount: 12 }],
      }],
    }));
    render(<MemoryRouter><VehicleModelsViewer /></MemoryRouter>);
    const label = await screen.findByTestId('model-ecu-baseline-version');
    expect(label.textContent).toBe('declared baseline v4.2.0');
    expect(label.getAttribute('title')).toMatch(/not read from the vehicles or an OTA record/);
    // No bare version string anywhere else on the card.
    const bare = Array.from(document.querySelectorAll('*')).filter(
      (el) => el.children.length === 0 && (el.textContent ?? '').trim() === 'v4.2.0',
    );
    expect(bare).toEqual([]);
  });
});
