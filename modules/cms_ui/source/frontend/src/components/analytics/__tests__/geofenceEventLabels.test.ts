// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Fleet event labels for geofence episodes (spec 2026-12-12-geofencing D8 "fleet event" texts, signed by the user
 * 2026-12-12T20:57Z; T2.5 red tests, built in T4.2).
 *
 * Expected module (does not exist yet):
 *   src/components/analytics/geofenceEventLabels.ts
 *     export type SpeedUnit = 'mph' | 'km/h';
 *     export interface GeofenceEpisodeLike {
 *       eventId?: string;            // 'critical_event.geofence_enter' | ... | 'critical_event.vehicle_moved' (see note)
 *       episodeKey?: string;         // 'EP#<event_id>@<geofenceId>#<ms>' (D4), used when eventId is absent
 *       geofenceId?: string;
 *       fenceName?: string;       // the validated fence name (D2); falls back to geofenceId
 *       form?: string;               // vehicle_moved: 'moving_ignition_off' | 'left_home'
 *       activeHours?: string | { days?: string[]; start: string; end: string } | null; // engine: '20:00-06:00'
 *       minutes?: number;            // dwell rule parameter
 *       limitKph?: number;           // speed rule parameter, stored in km/h
 *     }
 *     export function fleetEventLabel(ep: GeofenceEpisodeLike, opts?: { speedUnit?: SpeedUnit }): string;
 *
 * Note: D8's table names the rows `geofence_enter` ... while D7 names `critical_event.vehicle_moved`. The label must
 * accept an event ID with or without the `critical_event.` prefix, so these tests use both.
 *
 * Texts are literals here (tasks.md global constraint), never read from the module under test.
 * Missed arrival (`Not at {fence_name} by {time}`) is Group 7 (2b) and is not tested here.
 */

import { describe, it, expect } from 'vitest';
import { fleetEventLabel } from '../geofenceEventLabels';

describe('fleetEventLabel (D8 signed fleet texts)', () => {
  it('enter: "Entered {fence_name}"', () => {
    expect(fleetEventLabel({ eventId: 'critical_event.geofence_enter', fenceName: 'Depot North' })).toBe('Entered Depot North');
  });

  it('exit without active hours: "Left {fence_name}"', () => {
    expect(fleetEventLabel({ eventId: 'critical_event.geofence_exit', fenceName: 'Depot North' })).toBe('Left Depot North');
  });

  it('exit with active hours adds " outside {when}" (the engine writes a string, used verbatim)', () => {
    expect(
      fleetEventLabel({ eventId: 'critical_event.geofence_exit', fenceName: 'Depot North', activeHours: '20:00-06:00' }),
    ).toBe('Left Depot North outside 20:00-06:00');
  });

  it('exit with the older {start, end} active-hours object still fills {when}', () => {
    expect(
      fleetEventLabel({
        eventId: 'critical_event.geofence_exit',
        fenceName: 'Depot North',
        activeHours: { days: ['MON', 'TUE'], start: '21:00', end: '05:00' },
      }),
    ).toBe('Left Depot North outside 21:00-05:00');
  });

  it('dwell: "In {fence_name} for over {minutes} min"', () => {
    expect(fleetEventLabel({ eventId: 'critical_event.geofence_dwell', fenceName: 'Customer lot', minutes: 45 }))
      .toBe('In Customer lot for over 45 min');
  });

  it('speed in mph: "Over the {limit} limit in {fence_name}"', () => {
    expect(
      fleetEventLabel({ eventId: 'critical_event.geofence_speed', fenceName: 'School zone', limitKph: 48.28 }, { speedUnit: 'mph' }),
    ).toBe('Over the 30 mph limit in School zone');
  });

  it('speed in km/h', () => {
    expect(
      fleetEventLabel({ eventId: 'critical_event.geofence_speed', fenceName: 'School zone', limitKph: 50 }, { speedUnit: 'km/h' }),
    ).toBe('Over the 50 km/h limit in School zone');
  });

  it('vehicle moved, cloud form: "Moving with the ignition off"', () => {
    expect(fleetEventLabel({ eventId: 'critical_event.vehicle_moved', form: 'moving_ignition_off' }))
      .toBe('Moving with the ignition off');
    expect(fleetEventLabel({ eventId: 'critical_event.vehicle_moved' })).toBe('Moving with the ignition off');
  });

  it('vehicle moved, left_home form: "Left its home area with the ignition off"', () => {
    expect(fleetEventLabel({ eventId: 'critical_event.vehicle_moved', form: 'left_home' }))
      .toBe('Left its home area with the ignition off');
  });

  it('accepts the critical_event. prefix on fence events', () => {
    expect(fleetEventLabel({ eventId: 'critical_event.geofence_enter', fenceName: 'Depot North' }))
      .toBe('Entered Depot North');
  });

  it('takes the event and fence from an @ episode key when attributes are absent', () => {
    expect(fleetEventLabel({ episodeKey: 'EP#critical_event.geofence_enter@gf-0123456789ab#1765500000000' }))
      .toBe('Entered gf-0123456789ab');
  });

  it('falls back to the fence ID when the name is missing', () => {
    expect(fleetEventLabel({ eventId: 'critical_event.geofence_exit', geofenceId: 'gf-0123456789ab' })).toBe('Left gf-0123456789ab');
  });

  describe('missing slots fall back to identifiers, never to unsigned prose', () => {
    it('no fence name, ID or @ key: the short event id alone', () => {
      expect(fleetEventLabel({ eventId: 'critical_event.geofence_enter' })).toBe('geofence_enter');
      expect(fleetEventLabel({ eventId: 'critical_event.geofence_exit', activeHours: '20:00-06:00' })).toBe('geofence_exit');
    });

    it('fence name missing: the fence ID from the @ episode key', () => {
      expect(fleetEventLabel({ eventId: 'critical_event.geofence_exit', episodeKey: 'EP#critical_event.geofence_exit@gf-0123456789ab#1' }))
        .toBe('Left gf-0123456789ab');
    });

    it('dwell with no minutes: "geofence_dwell · {fence}"', () => {
      expect(fleetEventLabel({ eventId: 'critical_event.geofence_dwell', fenceName: 'Customer lot' })).toBe('geofence_dwell · Customer lot');
    });

    it('speed with no limit: "geofence_speed · {fence}"', () => {
      expect(fleetEventLabel({ eventId: 'critical_event.geofence_speed', fenceName: 'School zone' }, { speedUnit: 'mph' }))
        .toBe('geofence_speed · School zone');
    });

    it('an unknown event: "{event id} · {fence}", no "Geofence event at"', () => {
      expect(fleetEventLabel({ eventId: 'critical_event.geofence_missed_arrival', fenceName: 'Depot North' }))
        .toBe('geofence_missed_arrival · Depot North');
    });

    it('no label contains the old invented wordings', () => {
      for (const ep of [
        { eventId: 'critical_event.geofence_dwell', fenceName: 'Lot' },
        { eventId: 'critical_event.geofence_speed', fenceName: 'Lot' },
        { eventId: 'critical_event.geofence_enter' },
        { eventId: 'critical_event.geofence_other', geofenceId: 'gf-1' },
      ]) {
        const label = fleetEventLabel(ep);
        expect(label).not.toMatch(/set limit|a geofence|Geofence event at|^In /);
      }
    });
  });

  it('never returns a placeholder marker or an EVT_ code', () => {
    for (const eventId of ['critical_event.geofence_enter', 'critical_event.geofence_exit', 'critical_event.geofence_dwell', 'critical_event.geofence_speed', 'critical_event.vehicle_moved']) {
      const label = fleetEventLabel(
        { eventId, fenceName: 'Depot North', minutes: 10, limitKph: 40 },
        { speedUnit: 'km/h' },
      );
      expect(label).not.toMatch(/Q-G-PLACEHOLDER/);
      expect(label).not.toMatch(/EVT_/);
      expect(label.length).toBeGreaterThan(0);
    }
  });
});
