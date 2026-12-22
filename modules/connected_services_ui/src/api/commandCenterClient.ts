// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * REST client for the Command Center route (spec 2026-12-11-command-center § D1, § D6).
 *
 *   GET <connectedServicesApiEndpoint>/api/v1/command-center
 *   → 200 {generation_id, snapshot_at, tiles: [tile × 10]}   (the route sorts tiles by state)
 *   → 403 for a caller without a Command Center role
 *
 * Auth: sessionStorage idToken (STORAGE_KEY_ID_TOKEN), Bearer scheme, the same as
 * populationClient.ts. The small helpers are copied rather than imported because
 * populationClient keeps them private.
 *
 * Returns `{ok: true, data}` or `{ok: false, status, reason}`. A 2xx body that is not
 * the § D1 shape (not ten tiles, an unknown tile id or state, a non-numeric headline
 * value; supporting values may be a number, a string or null) is `{ok: false}` so the screen renders its placeholders rather than guessing.
 */

import { getRuntimeConfig } from "../env";
import { STORAGE_KEY_ID_TOKEN } from "../auth";

// ── Shapes (§ D1) ─────────────────────────────────────────────────────────────

export const TILE_IDS = [
  "safety", "ota", "connectivity", "data_collection", "quality",
  "recall", "warranty", "service", "build", "order",
] as const;

export type TileId = (typeof TILE_IDS)[number];

export const TILE_STATES = [
  "ok", "attention", "action", "not_connected", "unavailable", "not_in_role",
] as const;

export type TileState = (typeof TILE_STATES)[number];

export interface TileFigure {
  readonly label: string;
  /** A count, a label (Quality's "Top code family" is a string such as "P04"), or null. */
  readonly value: number | string | null;
  readonly unit: string;
}

export interface CommandCenterTile {
  readonly id: string;
  readonly label: string;
  readonly state: TileState;
  readonly stale: boolean;
  readonly headline: { readonly value: number | null; readonly unit: string; readonly text: string };
  readonly supporting: readonly TileFigure[];
  readonly computed_at: string | null;
  readonly snapshot_at: string | null;
  readonly expected_refresh_s: number;
  readonly source: { readonly kind: string; readonly ref: string; readonly owner: string };
  readonly rule: { readonly id: string; readonly attention: string; readonly action: string; readonly hover: string };
  readonly link: { readonly path: string; readonly app: string } | null;
  readonly integration_point: string | null;
  readonly managed_in: string | null;
}

export interface CommandCenterResponse {
  readonly generation_id: string | null;
  readonly snapshot_at: string | null;
  readonly tiles: readonly CommandCenterTile[];
}

export type CommandCenterResult =
  | { readonly ok: true; readonly data: CommandCenterResponse }
  | { readonly ok: false; readonly status: number; readonly reason: string };

// ── Helpers (copied from populationClient.ts) ─────────────────────────────────

function getUrl(): string | null {
  const cfg = getRuntimeConfig();
  const raw = (cfg.connectedServicesApiEndpoint ?? "").trim();
  if (!raw) return null;
  const ep = raw.endsWith("/") ? raw.slice(0, -1) : raw;
  return `${ep}/api/v1/command-center`;
}

function currentToken(): string | null {
  try {
    return sessionStorage.getItem(STORAGE_KEY_ID_TOKEN);
  } catch {
    return null;
  }
}

function headers(): Record<string, string> {
  const h: Record<string, string> = { Accept: "application/json" };
  const token = currentToken();
  if (token) h.Authorization = `Bearer ${token}`;
  return h;
}

/** Fetch once and read the body once as text, then try JSON.parse. */
async function fetchOnce(
  url: string,
  init: RequestInit,
  fetchImpl: typeof fetch,
): Promise<
  | { networkError: true }
  | { networkError: false; resp: Response; raw: Record<string, unknown> | null }
> {
  let resp: Response;
  let text: string;
  try {
    resp = await fetchImpl(url, init);
    text = await resp.text();
  } catch {
    return { networkError: true };
  }
  let raw: Record<string, unknown> | null;
  try {
    const parsed: unknown = JSON.parse(text);
    raw =
      parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)
        ? (parsed as Record<string, unknown>)
        : null;
  } catch {
    raw = null;
  }
  return { networkError: false, resp, raw };
}

// ── Validation ────────────────────────────────────────────────────────────────

const isObj = (v: unknown): v is Record<string, unknown> =>
  v !== null && typeof v === "object" && !Array.isArray(v);
const isStr = (v: unknown): v is string => typeof v === "string";
const isStrOrNull = (v: unknown): boolean => v === null || v === undefined || typeof v === "string";
const isNumOrNull = (v: unknown): boolean =>
  v === null || (typeof v === "number" && Number.isFinite(v));
const isNumStrOrNull = (v: unknown): boolean => isNumOrNull(v) || typeof v === "string";

function validTile(t: unknown): t is CommandCenterTile {
  if (!isObj(t)) return false;
  if (!isStr(t.id) || !(TILE_IDS as readonly string[]).includes(t.id)) return false;
  if (!isStr(t.label)) return false;
  if (!isStr(t.state) || !(TILE_STATES as readonly string[]).includes(t.state)) return false;
  if (typeof t.stale !== "boolean") return false;
  const h = t.headline;
  if (!isObj(h) || !isNumOrNull(h.value) || !isStr(h.text)) return false;
  if (!Array.isArray(t.supporting) || t.supporting.length > 3) return false;
  for (const s of t.supporting) {
    if (!isObj(s) || !isStr(s.label) || !isNumStrOrNull(s.value)) return false;
  }
  if (!isStrOrNull(t.computed_at)) return false;
  if (!isObj(t.rule) || !isStrOrNull(t.rule.hover)) return false;
  if (t.link !== null && t.link !== undefined && (!isObj(t.link) || !isStrOrNull(t.link.path))) return false;
  if (!isStrOrNull(t.integration_point) || !isStrOrNull(t.managed_in)) return false;
  return true;
}

function validBody(raw: Record<string, unknown>): raw is Record<string, unknown> & CommandCenterResponse {
  const tiles = raw.tiles;
  if (!Array.isArray(tiles) || tiles.length !== TILE_IDS.length) return false;
  if (!tiles.every(validTile)) return false;
  return new Set(tiles.map((t) => (t as CommandCenterTile).id)).size === TILE_IDS.length;
}

// ── Public API ────────────────────────────────────────────────────────────────

export async function fetchCommandCenter(fetchImpl: typeof fetch = fetch): Promise<CommandCenterResult> {
  const url = getUrl();
  if (!url) return { ok: false, status: 0, reason: "not_configured" };
  const r = await fetchOnce(url, { headers: headers(), credentials: "omit" }, fetchImpl);
  if (r.networkError) return { ok: false, status: 0, reason: "network" };
  if (!r.resp.ok) {
    const reason = r.raw !== null && isStr(r.raw.error) ? r.raw.error : `HTTP ${r.resp.status}`;
    return { ok: false, status: r.resp.status, reason };
  }
  if (r.raw === null || !validBody(r.raw)) {
    return { ok: false, status: r.resp.status, reason: "malformed" };
  }
  return {
    ok: true,
    data: {
      generation_id: isStr(r.raw.generation_id) ? r.raw.generation_id : null,
      snapshot_at: isStr(r.raw.snapshot_at) ? r.raw.snapshot_at : null,
      tiles: r.raw.tiles,
    },
  };
}
