// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Episode key parsing (spec 2026-12-12-geofencing D4).
 *
 * Keys are `EP#<event_id>[@<geofenceId>]#<openedAtCarMs>` and open markers `OPEN#<event_id>[@<geofenceId>]`.
 * Event IDs may contain dots; geofence IDs are `[A-Za-z0-9-]` only, so `@` and `#` never occur in either.
 * Readers prefer the `eventId` / `geofenceId` attributes and fall back to the parsed key.
 */

export interface ParsedEpisodeKey {
  eventId: string;
  geofenceId: string | null;
  openedAtCarMs: number | null;
}

function splitSubject(subject: string): { eventId: string; geofenceId: string | null } {
  const at = subject.indexOf('@');
  if (at < 0) return { eventId: subject, geofenceId: null };
  const geofenceId = subject.slice(at + 1);
  return { eventId: subject.slice(0, at), geofenceId: geofenceId || null };
}

/** Parse an episode or open-marker key. An unparseable key gives `{ eventId: key, geofenceId: null, openedAtCarMs: null }`. */
export function parseEpisodeKey(key: string): ParsedEpisodeKey {
  const raw = typeof key === 'string' ? key : '';
  const parts = raw.split('#');
  if (parts[0] === 'EP' && parts.length === 3 && parts[1]) {
    const ms = Number(parts[2]);
    return { ...splitSubject(parts[1]), openedAtCarMs: parts[2] !== '' && Number.isFinite(ms) ? ms : null };
  }
  if (parts[0] === 'OPEN' && parts.length === 2 && parts[1]) {
    return { ...splitSubject(parts[1]), openedAtCarMs: null };
  }
  return { eventId: raw, geofenceId: null, openedAtCarMs: null };
}

/** The episode's event ID: `eventId` attribute, then stage 1 `event_id`, then the parsed key. */
export function episodeEventId(ep: { eventId?: string; event_id?: string; episodeKey?: string }): string {
  if (ep.eventId) return ep.eventId;
  if (ep.event_id) return ep.event_id;
  return ep.episodeKey ? parseEpisodeKey(ep.episodeKey).eventId : '';
}

/** The episode's fence: `geofenceId` attribute, then the parsed key; null for non-fence episodes. */
export function episodeGeofenceId(ep: { geofenceId?: string; episodeKey?: string }): string | null {
  if (ep.geofenceId) return ep.geofenceId;
  return ep.episodeKey ? parseEpisodeKey(ep.episodeKey).geofenceId : null;
}
