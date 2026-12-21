// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Fleet event labels for geofence episodes (spec 2026-12-12-geofencing D8, texts signed by the user 2026-12-12).
 * Slots are filled only from episode fields: fence name (else fence ID), minutes, limit (in the reader's unit),
 * active hours (`20:00-06:00`). Missed arrival (2b) is not labelled here.
 */

import { parseEpisodeKey } from '@/api/episodeKey';
import { DISPLAY_SPEED_UNIT, formatWholeSpeedKph, type SpeedUnitName } from '@/utils/units';

export type SpeedUnit = SpeedUnitName;

/** Active hours as the engine writes them (`"20:00-06:00"`, D8 `{when}`), or the older `{start, end}` object. */
export type ActiveHoursLike = string | { days?: string[]; start: string; end: string };

export interface GeofenceEpisodeLike {
  eventId?: string;
  episodeKey?: string;
  geofenceId?: string;
  fenceName?: string;
  form?: string;
  activeHours?: ActiveHoursLike | null;
  minutes?: number;
  limitKph?: number;
}

function shortEventId(eventId: string): string {
  return eventId.startsWith('critical_event.') ? eventId.slice('critical_event.'.length) : eventId;
}

/** `{when}`: the engine's string verbatim, else `start-end` from the object form, else null. */
function whenText(hours: ActiveHoursLike | null | undefined): string | null {
  if (typeof hours === 'string') return hours.trim() ? hours : null;
  if (hours && typeof hours.start === 'string' && typeof hours.end === 'string') return `${hours.start}-${hours.end}`;
  return null;
}

/** Identifiers only, no invented prose: `geofence_dwell · Depot`, or the event id alone. */
function identifierLabel(eventId: string, fence: string | null): string {
  return [eventId, fence].filter(Boolean).join(' · ') || '—';
}

/**
 * The signed D8 fleet text for a geofence or vehicle-moved episode. When a slot the signed text needs is missing,
 * the label falls back to identifiers (short event id, fence name or ID), never to unsigned wording.
 */
export function fleetEventLabel(ep: GeofenceEpisodeLike, opts?: { speedUnit?: SpeedUnit }): string {
  const parsed = ep.episodeKey ? parseEpisodeKey(ep.episodeKey) : null;
  const eventId = shortEventId(ep.eventId || parsed?.eventId || '');
  if (eventId === 'vehicle_moved') {
    return ep.form === 'left_home' ? 'Left its home area with the ignition off' : 'Moving with the ignition off';
  }
  const fence = ep.fenceName || ep.geofenceId || parsed?.geofenceId || null;
  if (!fence) return identifierLabel(eventId, null);
  switch (eventId) {
    case 'geofence_enter':
      return `Entered ${fence}`;
    case 'geofence_exit': {
      const when = whenText(ep.activeHours);
      return when ? `Left ${fence} outside ${when}` : `Left ${fence}`;
    }
    case 'geofence_dwell':
      return typeof ep.minutes === 'number' && Number.isFinite(ep.minutes)
        ? `In ${fence} for over ${ep.minutes} min`
        : identifierLabel(eventId, fence);
    case 'geofence_speed':
      return typeof ep.limitKph === 'number' && Number.isFinite(ep.limitKph)
        ? `Over the ${formatWholeSpeedKph(ep.limitKph, opts?.speedUnit ?? DISPLAY_SPEED_UNIT)} limit in ${fence}`
        : identifierLabel(eventId, fence);
    default:
      return identifierLabel(eventId, fence);
  }
}
