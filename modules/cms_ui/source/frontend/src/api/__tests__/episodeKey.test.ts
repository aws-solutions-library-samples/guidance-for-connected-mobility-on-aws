// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Episode key parsing with per-fence subjects (spec 2026-12-12-geofencing D4; T2.5 red tests, built in T4.2).
 *
 * Fence rules key episodes as `EP#<event_id>@<geofenceId>#<openedAtCarMs>` and markers as
 * `OPEN#<event_id>@<geofenceId>`. Non-fence keys stay `EP#<event_id>#<ms>` byte-for-byte. Readers prefer the new
 * `eventId` / `geofenceId` attributes and strip `@...` when parsing a key. Event IDs contain dots
 * (`critical_event.tire_fast_leak`); geofence IDs are `[A-Za-z0-9-]` only (D2), so `@` and `#` never occur in them.
 *
 * Expected module (does not exist yet):
 *   src/api/episodeKey.ts
 *     export interface ParsedEpisodeKey { eventId: string; geofenceId: string | null; openedAtCarMs: number | null }
 *     export function parseEpisodeKey(key: string): ParsedEpisodeKey;
 *       // accepts 'EP#...#<ms>' and 'OPEN#...' (no ms); an unparseable key gives { eventId: key, null, null }
 *     export function episodeEventId(ep: { eventId?: string; event_id?: string; episodeKey?: string }): string;
 *       // eventId attribute, then event_id, then parsed key
 *     export function episodeGeofenceId(ep: { geofenceId?: string; episodeKey?: string }): string | null;
 *       // geofenceId attribute, then parsed key
 */

import { describe, it, expect } from 'vitest';
import { parseEpisodeKey, episodeEventId, episodeGeofenceId } from '../episodeKey';

describe('parseEpisodeKey', () => {
  it('old-style key: event and car time, no fence', () => {
    expect(parseEpisodeKey('EP#critical_event.tire_fast_leak#1765500000000')).toEqual({
      eventId: 'critical_event.tire_fast_leak',
      geofenceId: null,
      openedAtCarMs: 1765500000000,
    });
  });

  it('fence key: strips @<geofenceId> from the event', () => {
    expect(parseEpisodeKey('EP#critical_event.geofence_enter@gf-0123456789ab#1765500000000')).toEqual({
      eventId: 'critical_event.geofence_enter',
      geofenceId: 'gf-0123456789ab',
      openedAtCarMs: 1765500000000,
    });
  });

  it('fence key with a dotted event ID', () => {
    expect(parseEpisodeKey('EP#critical_event.geofence_speed@gf-aaaabbbbcccc#42')).toEqual({
      eventId: 'critical_event.geofence_speed',
      geofenceId: 'gf-aaaabbbbcccc',
      openedAtCarMs: 42,
    });
  });

  it('open marker keys, with and without a fence', () => {
    expect(parseEpisodeKey('OPEN#critical_event.geofence_exit@gf-0123456789ab')).toEqual({
      eventId: 'critical_event.geofence_exit',
      geofenceId: 'gf-0123456789ab',
      openedAtCarMs: null,
    });
    expect(parseEpisodeKey('OPEN#critical_event.tire_overheat')).toEqual({
      eventId: 'critical_event.tire_overheat',
      geofenceId: null,
      openedAtCarMs: null,
    });
  });

  it('does not throw on an unparseable key', () => {
    expect(() => parseEpisodeKey('')).not.toThrow();
    expect(() => parseEpisodeKey('garbage')).not.toThrow();
  });
});

describe('episodeEventId / episodeGeofenceId', () => {
  it('prefer the eventId and geofenceId attributes over the key', () => {
    const ep = { eventId: 'critical_event.geofence_dwell', geofenceId: 'gf-ddddeeeeffff', episodeKey: 'EP#something_else@gf-zzz#1' };
    expect(episodeEventId(ep)).toBe('critical_event.geofence_dwell');
    expect(episodeGeofenceId(ep)).toBe('gf-ddddeeeeffff');
  });

  it('fall back to the parsed key, never returning the @ suffix', () => {
    const ep = { episodeKey: 'EP#critical_event.geofence_enter@gf-0123456789ab#1765500000000' };
    expect(episodeEventId(ep)).toBe('critical_event.geofence_enter');
    expect(episodeGeofenceId(ep)).toBe('gf-0123456789ab');
  });

  it('keep reading the stage 1 event_id field', () => {
    expect(episodeEventId({ event_id: 'critical_event.tire_fast_leak', episodeKey: 'EP#x#1' }))
      .toBe('critical_event.tire_fast_leak');
  });

  it('a non-fence episode has no fence', () => {
    expect(episodeGeofenceId({ episodeKey: 'EP#critical_event.tire_fast_leak#1' })).toBeNull();
  });
});
