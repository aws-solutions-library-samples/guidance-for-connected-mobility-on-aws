// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Associate Vehicles on Fleet Details (issue 2026-10-03-associate-vehicles-writes-nothing).
//
// A vehicle is in one fleet, so adding a vehicle to this fleet is the same request as the vehicle
// page's Move to fleet: PUT /api/v1/vehicles/{vehicleId} with {"entry": {"fleetId": <this fleet>}}.
// main_api checks that the caller may act on the vehicle's current fleet and on this one, sets the
// vehicle's fleetId and moves its fleet-enrollment row. There is no bulk route:
// POST /api/v1/fleets/associate-vehicles, which this page used to call, was answered by a 200 stub
// that wrote nothing, so the page reported success for every request.

import { authFetch } from "../../../utils/authFetch";
import { getRuntimeConfig } from "../../../config/api";

export interface AssociateCandidate {
  vehicleId: string;
  vin?: string;
  make?: string;
  model?: string;
  status?: string;
  /** The vehicle's current fleet; empty when it has none. */
  fleetId?: string | null;
}

export type CandidatesState =
  | {
      kind: "loaded";
      /** Vehicles the caller can see that aren't in this fleet. */
      vehicles: AssociateCandidate[];
      /** How many vehicles the list request returned, and how many the server says exist. */
      loaded: number;
      total: number;
    }
  | { kind: "error"; message: string };

export interface AddResult {
  added: string[];
  failed: { vehicleId: string; reason: string }[];
}

/** The most the vehicles route returns in one request (main_api caps `limit` at 1000). */
export const CANDIDATE_LIMIT = 1000;
const CONCURRENT_REQUESTS = 4;

/** Reloads the page after vehicles were added (an object so tests can spy on it; jsdom's location can't be stubbed). */
export const pageReload = { run: () => window.location.reload() };

function apiBase(): string {
  const endpoint = getRuntimeConfig().apiEndpoint || "";
  return endpoint.endsWith("/") ? endpoint : `${endpoint}/`;
}

/** Vehicles the caller can see that aren't already in `fleetId`. A failed load is an error, never an empty list. */
export async function loadAssociateCandidates(fleetId: string): Promise<CandidatesState> {
  let res: Response;
  try {
    res = await authFetch(`${apiBase()}api/v1/vehicles?limit=${CANDIDATE_LIMIT}`);
  } catch {
    return { kind: "error", message: "Vehicles couldn't be loaded: the API couldn't be reached." };
  }
  if (!res.ok) {
    return { kind: "error", message: `Vehicles couldn't be loaded (HTTP ${res.status}).` };
  }
  let body: any;
  try {
    body = await res.json();
  } catch {
    return { kind: "error", message: "Vehicles couldn't be loaded: the response wasn't readable." };
  }
  if (!body || !Array.isArray(body.vehicles)) {
    return { kind: "error", message: "Vehicles couldn't be loaded: the response had no vehicle list." };
  }
  const all: any[] = body.vehicles;
  // The route sends the count as `total`; its empty answer for a caller with no fleets sends
  // `totalCount` instead (handlers/main_api/index.py, GET /api/v1/vehicles).
  const count = typeof body.total === "number" ? body.total : body.totalCount;
  const total = typeof count === "number" && count >= all.length ? count : all.length;
  const vehicles: AssociateCandidate[] = all
    .filter((v) => v && typeof v.vehicleId === "string" && v.vehicleId && v.fleetId !== fleetId)
    .map((v) => ({
      vehicleId: v.vehicleId,
      vin: v.vin,
      make: v.make,
      model: v.model,
      status: v.status,
      fleetId: v.fleetId || null,
    }));
  return { kind: "loaded", vehicles, loaded: all.length, total };
}

async function reasonFrom(res: Response): Promise<string> {
  try {
    const body = await res.json();
    if (typeof body?.error === "string" && body.error) return body.error;
    if (typeof body?.message === "string" && body.message) return body.message;
  } catch {
    // not JSON: fall back to the status
  }
  return `Request failed (HTTP ${res.status})`;
}

/**
 * Adds each vehicle to `fleetId`, one update request per vehicle, a few at a time. Each vehicle is
 * reported as added only on a 2xx answer; anything else is reported with the server's reason.
 * Results keep the order of `vehicleIds`; repeated ids are sent once.
 */
export async function addVehiclesToFleet(fleetId: string, vehicleIds: string[]): Promise<AddResult> {
  const ids = Array.from(new Set(vehicleIds.filter(Boolean)));
  const outcome: ({ ok: true } | { ok: false; reason: string })[] = new Array(ids.length);
  let next = 0;
  const worker = async () => {
    while (next < ids.length) {
      const i = next++;
      try {
        const res = await authFetch(`${apiBase()}api/v1/vehicles/${encodeURIComponent(ids[i])}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ entry: { fleetId } }),
        });
        outcome[i] = res.ok ? { ok: true } : { ok: false, reason: await reasonFrom(res) };
      } catch {
        outcome[i] = { ok: false, reason: "The API couldn't be reached." };
      }
    }
  };
  await Promise.all(Array.from({ length: Math.min(CONCURRENT_REQUESTS, ids.length) }, worker));
  const result: AddResult = { added: [], failed: [] };
  ids.forEach((id, i) => {
    const o = outcome[i];
    if (o.ok) result.added.push(id);
    else result.failed.push({ vehicleId: id, reason: o.reason });
  });
  return result;
}


/**
 * Removes each vehicle from `fleetId` in one batch request to
 * POST /api/v1/fleets/{fleetId}/vehicles/disassociate (issue
 * 2026-10-03-associate-vehicles-writes-nothing). The server reports per-vehicle
 * success / failure; this maps that response to the same {added, failed} shape
 * the Add flow uses so the UI can render both outcomes with one Alert.
 *
 * A vehicle is reported as added (meaning: removed from this fleet) only on a
 * per-vehicle `status: "ok"`. Anything else — a per-vehicle error from the
 * batch, a non-2xx status, a dropped connection, a non-JSON body — is reported
 * with the server's reason. Order of `vehicleIds` is preserved; repeated ids
 * are sent once (the server also de-dupes, this just avoids the round trip).
 */
export async function removeVehiclesFromFleet(fleetId: string, vehicleIds: string[]): Promise<AddResult> {
  const ids = Array.from(new Set(vehicleIds.filter(Boolean)));
  const empty: AddResult = { added: [], failed: [] };
  if (!ids.length) return empty;
  let res: Response;
  try {
    res = await authFetch(
      `${apiBase()}api/v1/fleets/${encodeURIComponent(fleetId)}/vehicles/disassociate`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ vehicleIds: ids }),
      },
    );
  } catch {
    return { added: [], failed: ids.map((id) => ({ vehicleId: id, reason: "The API couldn't be reached." })) };
  }
  if (!res.ok) {
    const reason = await reasonFrom(res);
    // Role-gate failure or server error: no vehicle was changed. Attribute the
    // same reason to every requested vehicle so the UI shows what wasn't done.
    return { added: [], failed: ids.map((id) => ({ vehicleId: id, reason })) };
  }
  let body: any;
  try {
    body = await res.json();
  } catch {
    return { added: [], failed: ids.map((id) => ({ vehicleId: id, reason: "The response wasn't readable." })) };
  }
  const results = Array.isArray(body?.results) ? body.results : [];
  // A server that returned 200 with no `results` is a protocol error; treat as
  // "nothing was removed" so we don't falsely report success.
  if (!results.length) {
    return { added: [], failed: ids.map((id) => ({ vehicleId: id, reason: "The server didn't report per-vehicle results." })) };
  }
  const byId = new Map<string, { status?: string; error?: string }>();
  for (const r of results) {
    if (r && typeof r.vehicleId === "string") byId.set(r.vehicleId, r);
  }
  const out: AddResult = { added: [], failed: [] };
  for (const id of ids) {
    const r = byId.get(id);
    if (r && r.status === "ok") out.added.push(id);
    else out.failed.push({ vehicleId: id, reason: r?.error || "Not reported by the server." });
  }
  return out;
}
