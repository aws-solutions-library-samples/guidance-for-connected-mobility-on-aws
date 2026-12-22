// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * How the Fleet Map draws saved fences (prompt 291 look rows M2-M5, `.kiro/specs/2026-12-12-geofencing/design/`).
 * A fence is a neutral boundary, so it draws in Cloudscape blue, not the red used for alerts and offline cars.
 * Its marker is a small SVG badge (not an emoji, which renders differently per OS) with the fence name under it
 * once zoomed in. Badges that share a centre fan out so each one can be clicked.
 */
import React from 'react';

export const FENCE_COLOR = '#0972d3';
export const FENCE_FILL_OPACITY = 0.08;
/** Saved fences: solid line. The editor's draft is dashed so the two never look alike. */
export const FENCE_LINE_WIDTH = 2;
export const DRAFT_FILL_OPACITY = 0.15;
export const DRAFT_DASH: [number, number] = [2, 2];
/** Zoom from which a badge shows its fence's name. */
export const FENCE_LABEL_MIN_ZOOM = 10;
/** Horizontal gap between badges that share a centre, in pixels. */
export const FAN_STEP_PX = 22;

export interface Anchor { lat: number; lng: number }

/** Key two anchors share when they draw at the same spot (about 1 m apart or closer). */
export function anchorKey(a: Anchor): string {
  return `${a.lat.toFixed(5)},${a.lng.toFixed(5)}`;
}

/**
 * Pixel offsets for each anchor: anchors with the same key spread left to right around the shared centre, in
 * input order; a lone anchor stays at [0, 0].
 */
export function fanOffsets(anchors: (Anchor | null)[]): [number, number][] {
  const groups = new Map<string, number[]>();
  anchors.forEach((a, i) => {
    if (!a) return;
    const k = anchorKey(a);
    groups.set(k, [...(groups.get(k) ?? []), i]);
  });
  const out: [number, number][] = anchors.map(() => [0, 0]);
  for (const idx of groups.values()) {
    const n = idx.length;
    idx.forEach((i, pos) => {
      out[i] = [Math.round((pos - (n - 1) / 2) * FAN_STEP_PX), 0];
    });
  }
  return out;
}

/** Names of every fence drawn at the same spot as `anchors[i]`, for the badge tooltip. */
export function sharedNames(anchors: (Anchor | null)[], names: string[], i: number): string[] {
  const a = anchors[i];
  if (!a) return [names[i]];
  const k = anchorKey(a);
  return anchors.map((b, j) => (b && anchorKey(b) === k ? names[j] : null)).filter((n): n is string => n !== null);
}

/**
 * The name label for each badge: fences that share a centre get one label, on the first of the group, reading
 * "<first name> +N", so labels never stack on top of each other; the rest get null (review cycle 1, W5).
 */
export function groupLabels(anchors: (Anchor | null)[], names: string[]): (string | null)[] {
  const seen = new Set<string>();
  return anchors.map((a, i) => {
    if (!a) return null;
    const k = anchorKey(a);
    if (seen.has(k)) return null;
    seen.add(k);
    const n = sharedNames(anchors, names, i).length;
    return n > 1 ? `${names[i]} +${n - 1}` : names[i];
  });
}

/** The fence badge: a white disc with a blue outline and a map-pin glyph, and an optional name label. */
export function FenceBadge({ label }: { label: string | null }) {
  return (
    <div data-testid="fence-badge" style={{ position: 'relative', width: 22, height: 22 }}>
      <svg width="22" height="22" viewBox="0 0 22 22" aria-hidden="true">
        <circle cx="11" cy="11" r="9.5" fill="#ffffff" stroke={FENCE_COLOR} strokeWidth="2" />
        <path d="M11 5.5a3.6 3.6 0 0 0-3.6 3.6c0 2.7 3.6 6.4 3.6 6.4s3.6-3.7 3.6-6.4A3.6 3.6 0 0 0 11 5.5z"
          fill={FENCE_COLOR} />
        <circle cx="11" cy="9.1" r="1.3" fill="#ffffff" />
      </svg>
      {/* Absolutely placed so the badge, not badge plus label, is what the marker centres on the fence. */}
      {label !== null && (
        <span style={{
          position: 'absolute', top: 24, left: '50%', transform: 'translateX(-50%)', padding: '0 4px', fontSize: 11, lineHeight: '16px', whiteSpace: 'nowrap', color: '#000716',
          background: 'rgba(255,255,255,0.85)', borderRadius: 4,
        }}>{label}</span>
      )}
    </div>
  );
}
