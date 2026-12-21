// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Chat context rules: which suggestions show, which VIN and persona are sent,
// and the page context. See CVX issues/2026-09-29-web-chat-triage-401-claimless-callers/.
//
// Mutations tried 2026-09-29, each caught by the named test:
//   fleet check moved after driver check   -> "platform-admin never sees the brake chip" FAILED
//   vehiclePage gate removed from vin       -> "a stale VIN off a vehicle page is not sent" FAILED
//   fleet_manager requested on vehicle page -> "vehicle page keeps the claim persona" FAILED

import { describe, expect, it } from 'vitest';
import { buildChatContext, deriveScreenContext } from './chatContext';

const VIN = 'MRDN0000000000015';
const BRAKE = 'My brake warning light just came on and the pedal feels soft.';
const PAGE_RE = /^[a-z][a-z0-9-]{0,39}$/;

describe('deriveScreenContext', () => {
  it('maps vehicle, trip, fleet and driver detail pages', () => {
    expect(deriveScreenContext('/vehicles/management/VEH-1')).toMatchObject({ page: 'vehicle-detail', vehiclePage: true });
    expect(deriveScreenContext('/vehicles/management/VEH-1/trips/T-9')).toMatchObject({
      page: 'trip-detail', vehiclePage: true, entities: { tripId: 'T-9' },
    });
    expect(deriveScreenContext('/fleets/management/FLEET-001')).toMatchObject({
      page: 'fleet-detail', vehiclePage: false, entities: { fleetId: 'FLEET-001' },
    });
    expect(deriveScreenContext('/drivers/DRV-1')).toMatchObject({ page: 'driver-detail', vehiclePage: false });
    expect(deriveScreenContext('/')).toMatchObject({ page: 'home', label: 'Home' });
  });

  it('always yields a page slug the server accepts', () => {
    for (const p of ['/', '/fleet-intelligence/lifecycle', '/Weird Path/x', '/123abc', '/recall-warranty', '/' + 'a'.repeat(80)]) {
      expect(deriveScreenContext(p).page).toMatch(PAGE_RE);
    }
  });

  it('vehicle list and cost pages are not vehicle pages', () => {
    expect(deriveScreenContext('/vehicles/management').vehiclePage).toBe(false);
    expect(deriveScreenContext('/vehicles/VEH-1/costs').vehiclePage).toBe(false);
  });
});

describe('buildChatContext', () => {
  it('platform-admin never sees the brake chip', () => {
    for (const pathname of ['/', '/vehicles/management/VEH-1', '/fleets/management/F-1']) {
      for (const groups of [['platform-admin'], ['platform-admin', 'fleet-driver'], ['fleet-operator', 'vehicle-owner']]) {
        const ctx = buildChatContext({ pathname, vin: VIN, groups });
        expect(ctx.chips).not.toContain(BRAKE);
      }
    }
  });

  it('vehicle page: chips and VIN are about that vehicle', () => {
    const ctx = buildChatContext({ pathname: '/vehicles/management/VEH-1', vin: VIN, groups: ['platform-admin'] });
    expect(ctx.vin).toBe(VIN);
    expect(ctx.chips.every(c => c.includes(VIN))).toBe(true);
    expect(ctx.contextLine).toBe(`Platform admin · Vehicle ${VIN}`);
  });

  it('vehicle page keeps the claim persona (no fleet_manager)', () => {
    const ctx = buildChatContext({ pathname: '/vehicles/management/VEH-1', vin: VIN, groups: ['platform-admin'] });
    expect(ctx.personaId).toBeUndefined();
  });

  it('a stale VIN off a vehicle page is not sent', () => {
    const ctx = buildChatContext({ pathname: '/fleet-intelligence/lifecycle', vin: VIN, groups: ['platform-admin'] });
    expect(ctx.vin).toBeUndefined();
    expect(ctx.chips.some(c => c.includes(VIN))).toBe(false);
  });

  it('fleet users off a vehicle page get fleet chips and fleet_manager', () => {
    const ctx = buildChatContext({ pathname: '/fleets/management/F-1', vin: null, groups: ['fleet-viewer'] });
    expect(ctx.personaId).toBe('fleet_manager');
    expect(ctx.chips).toContain('Which vehicles should we replace soon?');
    // No chip may ask for the briefing/actions data whose CMS routes were removed.
    expect(ctx.chips.join(' ')).not.toMatch(/briefing|actions/i);
    expect(ctx.contextLine).toBe('Fleet viewer · Fleet detail · Fleet-wide');
    expect(ctx.screen).toEqual({ page: 'fleet-detail', label: 'Fleet detail', entities: { fleetId: 'F-1' } });
  });

  it('drivers get the symptom chips and never request fleet_manager', () => {
    const ctx = buildChatContext({ pathname: '/', vin: null, groups: ['fleet-driver'] });
    expect(ctx.chips).toContain(BRAKE);
    expect(ctx.personaId).toBeUndefined();
  });

  it('an explicit persona hint wins', () => {
    const ctx = buildChatContext({ pathname: '/vehicles/management/V', vin: VIN, groups: ['platform-admin'], personaIdOverride: 'fleet_manager' });
    expect(ctx.personaId).toBe('fleet_manager');
  });

  it('other users get a general prompt and no persona hint', () => {
    const ctx = buildChatContext({ pathname: '/', vin: null, groups: ['dealer-admin'] });
    expect(ctx.audience).toBe('general');
    expect(ctx.personaId).toBeUndefined();
    expect(ctx.chips).not.toContain(BRAKE);
  });

  it('screen context carries no vehicle fields', () => {
    const ctx = buildChatContext({ pathname: '/vehicles/management/VEH-1', vin: VIN, groups: ['platform-admin'] });
    expect(Object.keys(ctx.screen).sort()).toEqual(['label', 'page']);
  });
});
