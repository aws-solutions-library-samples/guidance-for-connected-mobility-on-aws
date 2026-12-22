// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec 2026-12-07-retire-cms-fleet-model D5 (T7.12a): the event catalog's "Available in" column is derived from
// /model-manifests, not read from the event row. Every ACTIVE model, except EV models for a requires_engine rule.
// Mutant M11 (list an EV model for a requires_engine rule) fails "EV model is absent for a requires_engine rule".

import React from 'react';
import { act, render, screen, waitFor, within, cleanup } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { authFetch } from '../../utils/authFetch';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import type { ModelManifestEntry } from '../../api/vehicleModelRegistry';

vi.mock('../../utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://dp.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://main.example.com/' }),
}));

import EventCatalogViewer, { highestActivePerModel, modelsForEvent } from './EventCatalogViewer';

const mockAuthFetch = vi.mocked(authFetch);

const ENGINE_RULE = {
  event_id: 'turbo_underboost', category: 'maintenance', severity: 2, description: 'Turbo underboost',
  trigger_signal: 'TurboBoost', threshold_operator: '<', threshold_value: 5, requires_engine: true,
  // A stale stored list must be ignored (D5).
  applicableModels: ['CMS-FLEET-MODEL', 'MERIDIAN-MISTRAL'],
};
const ANY_RULE = {
  event_id: 'low_battery_voltage', category: 'maintenance', severity: 2, description: 'Low battery',
  trigger_signal: 'BatteryVoltage', threshold_operator: '<', threshold_value: 11,
  applicableModels: ['CMS-FLEET-MODEL'],
};

const MODELS: ModelManifestEntry[] = [
  { modelManifestName: 'MERIDIAN-MISTRAL', modelManifestVersion: '1', displayName: 'Mistral EV', status: 'ACTIVE', powertrain: 'EV' },
  { modelManifestName: 'MERIDIAN-AZIMUTH', modelManifestVersion: '1', displayName: 'Azimuth Hybrid', status: 'ACTIVE', powertrain: 'HYBRID' },
  { modelManifestName: 'MERIDIAN-DRAFTY', modelManifestVersion: '1', displayName: 'Drafty Draft', status: 'DRAFT', powertrain: 'ICE_GASOLINE' },
  { modelManifestName: 'MERIDIAN-OLDIE', modelManifestVersion: '1', displayName: 'Oldie Retired', status: 'RETIRED', powertrain: 'ICE_DIESEL' },
  { modelManifestName: 'CMS-FLEET-MODEL', modelManifestVersion: '1', displayName: 'CMS-FLEET-MODEL', status: 'DEPRECATED' },
];

function jsonResponse(body: unknown) {
  return { ok: true, status: 200, statusText: 'OK', json: async () => body } as unknown as Response;
}

function setup(models: unknown[], events: unknown[] = [ENGINE_RULE, ANY_RULE]) {
  mockAuthFetch.mockResolvedValue(jsonResponse({ modelManifests: models }));
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ events })));
  render(<MemoryRouter><EventCatalogViewer /></MemoryRouter>);
}

/** The "Available in" badge labels on the table row of one event. */
async function availableIn(eventId: string): Promise<string[]> {
  const code = await screen.findByText(eventId, { selector: 'code' });
  const row = code.closest('tr') as HTMLElement;
  return within(row).queryAllByRole('link').map(a => a.textContent ?? '');
}

beforeEach(() => { mockAuthFetch.mockReset(); });
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('EventCatalogViewer "Available in" (D5)', () => {
  it('EV model is absent for a requires_engine rule and present for a rule without it', async () => {
    setup(MODELS);
    await waitFor(async () => expect(await availableIn('low_battery_voltage')).toContain('Mistral EV'));
    expect(await availableIn('turbo_underboost')).toEqual(['Azimuth Hybrid']);
    expect(await availableIn('low_battery_voltage')).toEqual(['Mistral EV', 'Azimuth Hybrid']);
  });

  it('a model added to the API response appears without other changes', async () => {
    setup([...MODELS, { modelManifestName: 'MERIDIAN-NEWCOMER', modelManifestVersion: '1', displayName: 'Newcomer', status: 'ACTIVE', powertrain: 'ICE_GASOLINE' }]);
    await waitFor(async () => expect(await availableIn('turbo_underboost')).toContain('Newcomer'));
    expect(await availableIn('low_battery_voltage')).toContain('Newcomer');
  });

  it('DRAFT and RETIRED models are absent from cells and the model filter', async () => {
    setup(MODELS);
    await waitFor(async () => expect(await availableIn('low_battery_voltage')).toContain('Azimuth Hybrid'));
    const all = [...(await availableIn('turbo_underboost')), ...(await availableIn('low_battery_voltage'))];
    expect(all).not.toContain('Drafty Draft');
    expect(all).not.toContain('Oldie Retired');
    expect(screen.queryByText('Drafty Draft')).toBeNull();
    expect(screen.queryByText('Oldie Retired')).toBeNull();
  });

  it('no label shows CMS-FLEET-MODEL, even when the stored row and the API name it', async () => {
    setup(MODELS);
    await waitFor(async () => expect(await availableIn('low_battery_voltage')).toContain('Azimuth Hybrid'));
    expect(screen.queryByText(/CMS-FLEET-MODEL/)).toBeNull();
  });
});

describe('modelsForEvent', () => {
  it('drops EV only for requires_engine rules, and non-ACTIVE always', () => {
    const names = (e: { requires_engine?: boolean }) => modelsForEvent(e, MODELS).map(m => m.modelManifestName);
    expect(names({ requires_engine: true })).toEqual(['MERIDIAN-AZIMUTH']);
    expect(names({})).toEqual(['MERIDIAN-MISTRAL', 'MERIDIAN-AZIMUTH']);
  });
});

// F9.4 (review W2): /model-manifests returns every version row, and under D6 a model can have several ACTIVE versions.
// Only the highest ACTIVE version per name counts (backend select_active_models: integer compare, lexical fallback).
// Mutation log: setModels with the ACTIVE rows unreduced (no highestActivePerModel) fails the first test below
// (badges ['Gale Hybrid', 'Azimuth Hybrid', 'Gale EV']); a lexical-only version compare fails both.
describe('several ACTIVE versions of one model (F9.4)', () => {
  // "9" sorts above "10" lexically, so this also checks the integer compare.
  const GALE_V9: ModelManifestEntry = { modelManifestName: 'MERIDIAN-GALE', modelManifestVersion: '9', displayName: 'Gale Hybrid', status: 'ACTIVE', powertrain: 'HYBRID' };
  const GALE_V10: ModelManifestEntry = { modelManifestName: 'MERIDIAN-GALE', modelManifestVersion: '10', displayName: 'Gale EV', status: 'ACTIVE', powertrain: 'EV' };
  const ROWS: ModelManifestEntry[] = [GALE_V9, MODELS[1], GALE_V10];

  it('one badge and one filter option per model; the higher version\'s powertrain decides the EV exclusion', async () => {
    setup(ROWS);
    await waitFor(async () => expect(await availableIn('low_battery_voltage')).toContain('Gale EV'));
    expect(await availableIn('low_battery_voltage')).toEqual(['Gale EV', 'Azimuth Hybrid']);
    expect(await availableIn('turbo_underboost')).toEqual(['Azimuth Hybrid']);

    const select = createWrapper(document.body).findSelect()!;
    act(() => { select.openDropdown(); });
    const labels = select.findDropdown().findOptions().map(o => o.getElement().textContent ?? '');
    expect(labels).toEqual(['All models', 'Gale EV', 'Azimuth Hybrid']);
  });

  it('highestActivePerModel keeps the highest ACTIVE row per name', () => {
    const out = highestActivePerModel([...ROWS, { ...GALE_V10, modelManifestVersion: '11', status: 'DRAFT' }]);
    expect(out.map(m => `${m.modelManifestName}@${m.modelManifestVersion}`)).toEqual(['MERIDIAN-GALE@10', 'MERIDIAN-AZIMUTH@1']);
  });
});

describe('EventCatalogViewer "Available in" layout (issue 2026-12-18-event-catalog-tall-rows)', () => {
  it('keeps every model badge of a row on one line, inside one non-wrapping cell', async () => {
    setup(MODELS);
    await waitFor(async () => expect(await availableIn('low_battery_voltage')).toEqual(['Mistral EV', 'Azimuth Hybrid']));
    const code = await screen.findByText('low_battery_voltage', { selector: 'code' });
    const cell = within(code.closest('tr') as HTMLElement).getByTestId('event-available-in');
    expect(cell.style.whiteSpace).toBe('nowrap');
    // Every link sits directly in the nowrap cell: no wrapping flex container between them.
    for (const a of within(cell).getAllByRole('link')) {
      expect(a.parentElement).toBe(cell);
    }
  });

  it('a badge still filters the catalog to its model', async () => {
    setup(MODELS);
    await waitFor(async () => expect(await availableIn('turbo_underboost')).toEqual(['Azimuth Hybrid']));
    const code = await screen.findByText('turbo_underboost', { selector: 'code' });
    const link = within(code.closest('tr') as HTMLElement).getByRole('link', { name: 'Azimuth Hybrid' });
    act(() => { link.click(); });
    await waitFor(() => expect(screen.getByText(/Filtered to events available in vehicle model Azimuth Hybrid/)).toBeTruthy());
  });
});
