// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
/**
 * The Geofence Events page (/geofence-events) has a nav link (prompt 376). Before it, the page was
 * reachable only by typing the URL. The link sits right after "Safety" in each nav branch that has a
 * Compliance section (dispatcher and the main branch); the engineer branch has neither.
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

const SOURCE = readFileSync(resolve(__dirname, './App.tsx'), 'utf8').replace(/(^|\s)\/\/.*$/gm, '$1');
const SAFETY = /\{ type: 'link' as const, text: 'Safety', href: UI_ROUTES\.ALERTS_SAFETY \},/g;
const LINK = "{ type: 'link' as const, text: 'Geofence Events', href: UI_ROUTES.GEOFENCE_EVENTS },";

function safetyFollowedByGeofenceEvents(src: string): boolean[] {
  return [...src.matchAll(SAFETY)].map((m) => src.slice(m.index! + m[0].length).trimStart().startsWith(LINK));
}

describe('Geofence Events nav link', () => {
  it('follows Safety in every Compliance section', () => {
    const hits = safetyFollowedByGeofenceEvents(SOURCE);
    expect(hits.length).toBe(2);
    expect(hits).toEqual([true, true]);
  });

  it('the route it points at exists', () => {
    expect(SOURCE).toMatch(/path=\{UI_ROUTES\.GEOFENCE_EVENTS\}/);
  });

  it('mutation gate: removing one link fails', () => {
    const mutated = SOURCE.replace(LINK, '');
    expect(safetyFollowedByGeofenceEvents(mutated)).toContain(false);
  });
});
