// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The fence editor's API contract (spec 2026-12-12-geofencing D2, D3, D12; review g4 ui W5): the speed limit is
 * entered in the reader's unit and sent in km/h, the request body carries only the shape's fields, and a PUT
 * carries the row's `version` (409 = someone else changed it, 403 = not yours).
 *
 * Mutations (review g4 ui M1, M2): `rulesFromForms` sends the limit unconverted -> "30 mph is sent as 48.28 km/h"
 * fails; `saveFence` PUTs without `version` -> "PUT carries the stored version" fails.
 */

import { afterEach, describe, expect, it, vi } from 'vitest';
import { fenceRequestBody, formsFromRules, rulesFromForms, saveFence, type RuleForm, type StoredFence } from '../vehicle-map/FenceEditor';
import type { FenceDraft, FenceRuleType } from '../vehicle-map/fenceValidation';

const BASE = 'https://cmd.example.invalid/prod/';

function forms(overrides: Partial<Record<FenceRuleType, Partial<RuleForm>>>): Record<FenceRuleType, RuleForm> {
  const blank: RuleForm = { enabled: false, minutes: '30', limit: '25', hoursOn: false, days: ['MON'], start: '08:00', end: '18:00' };
  const out = {} as Record<FenceRuleType, RuleForm>;
  for (const t of ['enter', 'exit', 'dwell', 'speed', 'arrival'] as FenceRuleType[]) out[t] = { ...blank, ...overrides[t] };
  return out;
}

const circle: FenceDraft = {
  name: '  Depot North  ',
  scope: 'fleet',
  fleetId: 'demo-field-service',
  shape: 'circle',
  centerLat: 47.6,
  centerLng: -122.3,
  radiusKm: 1.5,
  polygon: [[47.6, -122.3], [47.61, -122.3], [47.61, -122.31]],
  timezone: 'America/Los_Angeles',
  rules: [{ type: 'enter' }],
};

describe('rulesFromForms', () => {
  it('30 mph is sent as 48.28 km/h', () => {
    const rules = rulesFromForms(forms({ speed: { enabled: true, limit: '30' } }), 'mph');
    expect(rules).toEqual([{ type: 'speed', limit_kph: 48.28 }]);
  });

  it('a km/h limit is sent as entered', () => {
    expect(rulesFromForms(forms({ speed: { enabled: true, limit: '50' } }), 'km/h')).toEqual([{ type: 'speed', limit_kph: 50 }]);
  });

  it('only enabled rules; dwell minutes as a number; active hours when on', () => {
    const rules = rulesFromForms(
      forms({ dwell: { enabled: true, minutes: '45' }, exit: { enabled: true, hoursOn: true, days: ['MON', 'TUE'], start: '20:00', end: '06:00' } }),
      'mph',
    );
    expect(rules).toEqual([
      { type: 'exit', active_hours: { days: ['MON', 'TUE'], start: '20:00', end: '06:00' } },
      { type: 'dwell', minutes: 45 },
    ]);
  });
});

describe('fenceRequestBody', () => {
  it('circle: trimmed name, center and radius, no polygon, no version on create', () => {
    expect(fenceRequestBody(circle)).toEqual({
      name: 'Depot North',
      scope: 'fleet',
      fleetId: 'demo-field-service',
      shape: 'circle',
      centerLat: 47.6,
      centerLng: -122.3,
      radiusKm: 1.5,
      timezone: 'America/Los_Angeles',
      rules: [{ type: 'enter' }],
    });
  });

  it('polygon on one car: polygon only, no circle fields, no fleetId', () => {
    const body = fenceRequestBody({ ...circle, shape: 'polygon', scope: 'vehicle', vehicleId: 'VEH-1' });
    expect(body.polygon).toEqual(circle.polygon);
    expect(body.vehicleId).toBe('VEH-1');
    for (const k of ['centerLat', 'centerLng', 'radiusKm', 'fleetId']) expect(body).not.toHaveProperty(k);
  });

  it('carries the version when given', () => {
    expect(fenceRequestBody(circle, 3).version).toBe(3);
  });
});

describe('saveFence', () => {
  const fetchMock = vi.fn();
  afterEach(() => {
    vi.unstubAllGlobals();
    fetchMock.mockReset();
  });
  const respond = (status: number, body: unknown = {}) =>
    fetchMock.mockResolvedValue({ ok: status >= 200 && status < 300, status, json: () => Promise.resolve(body) });
  const existing: StoredFence = { geofenceId: 'gf-0123 456', version: '4' };

  it('create: POST to /api/geofences without a version', async () => {
    vi.stubGlobal('fetch', fetchMock);
    respond(201);
    expect(await saveFence(BASE, circle)).toBeNull();
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('https://cmd.example.invalid/prod/api/geofences');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body)).not.toHaveProperty('version');
  });

  it('PUT carries the stored version, to the encoded fence URL', async () => {
    vi.stubGlobal('fetch', fetchMock);
    respond(200);
    expect(await saveFence(BASE, circle, existing)).toBeNull();
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('https://cmd.example.invalid/prod/api/geofences/gf-0123%20456');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body).version).toBe(4);
  });

  it('409: someone else changed it', async () => {
    vi.stubGlobal('fetch', fetchMock);
    respond(409);
    expect(await saveFence(BASE, circle, existing)).toBe('Someone else changed this fence. Close the editor and open it again.');
  });

  it("403: can't edit this fleet or vehicle", async () => {
    vi.stubGlobal('fetch', fetchMock);
    respond(403);
    expect(await saveFence(BASE, circle, existing)).toBe("You can't edit fences for this fleet or vehicle.");
  });

  it('another error shows the API message', async () => {
    vi.stubGlobal('fetch', fetchMock);
    respond(400, { error: 'name is required' });
    expect(await saveFence(BASE, circle)).toBe('Not saved: name is required');
  });
});


describe('arrival rule shape (review arrival-offer c1 S3)', () => {
  it('rulesFromForms sends the window at the rule top level, never under active_hours', () => {
    const rules = rulesFromForms(forms({ arrival: { enabled: true, days: ['MON', 'TUE'], start: '07:30', end: '09:00' } }), 'mph');
    expect(rules).toEqual([{ type: 'arrival', days: ['MON', 'TUE'], start: '07:30', end: '09:00' }]);
  });

  it('formsFromRules reads a stored arrival rule back into the form', () => {
    const f = formsFromRules([{ type: 'arrival', days: ['WED'], start: '22:00', end: '02:00' }], 'mph');
    expect(f.arrival).toMatchObject({ enabled: true, days: ['WED'], start: '22:00', end: '02:00', hoursOn: false });
    expect(rulesFromForms(f, 'mph')).toEqual([{ type: 'arrival', days: ['WED'], start: '22:00', end: '02:00' }]);
  });
});
