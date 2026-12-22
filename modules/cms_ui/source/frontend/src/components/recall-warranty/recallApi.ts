// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { getApiEndpoint } from "../../config/api";
import { authFetch } from "../../utils/authFetch";

// Paths below carry their full "/fleet-intelligence/..." prefix so a link guard
// (src/vehicleDetailLinks.test.ts) can tell an API path from a page link.
const FI_BASE = "/api/v1";

export type Unavailable = { available: false; reason: string };

async function fiGet(path: string, fleetId?: string): Promise<unknown> {
  const base = getApiEndpoint().replace(/\/$/, "");
  const qs = fleetId != null ? `?fleetId=${encodeURIComponent(fleetId)}` : "";
  let resp: Response;
  try {
    resp = await authFetch(`${base}${FI_BASE}${path}${qs}`);
  } catch {
    return { available: false, reason: "network_error" } satisfies Unavailable;
  }
  if (!resp.ok) {
    let b: Record<string, unknown> = {};
    try { b = await resp.json() as Record<string, unknown>; } catch { /* */ }
    const out: Record<string, unknown> = { available: false, reason: b?.reason as string ?? "unavailable" };
    if (b?.grounding !== undefined) out.grounding = b.grounding;
    return out;
  }
  let body: unknown;
  try { body = await resp.json(); } catch {
    return { available: false, reason: "malformed_response" } satisfies Unavailable;
  }
  const b = body as Record<string, unknown>;
  if (b?.available === false) {
    const out: Record<string, unknown> = { available: false, reason: (b.reason as string | undefined) ?? "unavailable" };
    if (b.grounding !== undefined) out.grounding = b.grounding;
    return out;
  }
  return body;
}

export interface RecallCampaign {
  campaign_id: string; recall_class: string; component: string;
  do_not_drive: boolean; park_outside: boolean | null; safety_text: string;
  remedy_available_from: string | null; received_date: string; catalog_version: string;
  confirmed: number; population: number; remedied: number;
  completion_pct: number; grounded: number; awaiting_decision?: number | null;
}
export interface RecallsBody {
  available: true; computed_at?: string; managed_as_of?: string;
  fleet_id?: string; campaigns: RecallCampaign[];
}
// Claim and candidate rows are what services/fleet_intelligence/recall_source.py
// _parse_claim / _parse_candidate produce from DMS's lake tables, plus vehicle_id from the
// refresh's _fill_vehicle_ids (null when the VIN isn't in the vehicles table).
// recallApiContract.json is generated through those parsers, test_recall_contract.py pins the
// contract's key sets and value types to theirs, and RecallsPage.contract.test.tsx renders this
// tab from the contract. The type pin below checks these interfaces against the contract; keep
// every field the renderer reads present in the parser, and nullable where the parser allows null.
export interface WarrantyClaim {
  claim_id: string; ro_id?: string; line_no?: number | null; vin: string; vehicle_id?: string | null;
  dealer_id?: string | null; labor_op?: string | null; fault_code?: string | null; status: string;
  verdict: string | null; verdict_reason: string | null;
  claimed_amount_usd: number | null; paid_amount_usd: number | null; paid_at?: string | null;
  terms_version?: string | null;
}
// A DMS repair line its terms rules found claimable and nobody has claimed yet. DMS
// carries no amount for a candidate (spec D15: amounts are shown for claims).
export interface WarrantyCandidate {
  ro_id: string; line_no: number | null; vin: string; vehicle_id?: string | null;
  dealer_id: string | null; labor_op: string | null; fault_code: string | null;
  coverage_group: string | null; in_service_date: string | null; odometer_km: number | null;
  repair_date: string | null; verdict: string; verdict_reason: string;
  matched_rule_id: string | null; claimed: boolean | null;
}
// Type-level pin, no runtime code: the generated contract's rows must be assignable to the two
// interfaces above. Adding a required field the writer never sends (the 2026-10-14 crash's
// estimated_amount_usd) turns `false` here, and because that edit touches this file the typecheck
// ratchet fails on it. A change only on the writer side (a parser drops a field, the contract is
// regenerated, no .ts file touched) is outside the ratchet's scope: plain `tsc` still reports it
// here, but tsc isn't a gate (hundreds of pre-existing errors), so run
// `node scripts/typecheck-ratchet.mjs --check --all` after regenerating the contract.
type _ContractWarrantyBody =
  (typeof import("./recallApiContract.json"))["warrantyClaims"]["flt-contract"]["body"];
type _MustBeTrue<T extends true> = T;
export type _WarrantyContractPin = [
  _MustBeTrue<_ContractWarrantyBody["candidates"][number] extends WarrantyCandidate ? true : false>,
  _MustBeTrue<_ContractWarrantyBody["claims"][number] extends WarrantyClaim ? true : false>,
];
export interface WarrantyClaimsBody {
  available: true; computed_at?: string; claims: WarrantyClaim[]; candidates: WarrantyCandidate[];
}

export const fetchRecalls        = (fleetId?: string) => fiGet("/fleet-intelligence/recalls", fleetId)                                             as Promise<RecallsBody        | Unavailable>;
export const fetchRecallVehicles = (id: string, fleetId?: string) => fiGet(`/fleet-intelligence/recalls/${encodeURIComponent(id)}/vehicles`, fleetId) as Promise<unknown>;
export const fetchVehicleRecalls = (vin: string)     => fiGet(`/fleet-intelligence/vehicles/${encodeURIComponent(vin)}/recalls`)                   as Promise<unknown>;
export const fetchVehicleCoverage= (vin: string)     => fiGet(`/fleet-intelligence/vehicles/${encodeURIComponent(vin)}/coverage`)                  as Promise<unknown>;
export const fetchWarrantySummary= (fleetId?: string) => fiGet("/fleet-intelligence/warranty/summary", fleetId)                                    as Promise<unknown>;
export const fetchWarrantyClaims = (fleetId?: string) => fiGet("/fleet-intelligence/warranty/claims", fleetId)                                     as Promise<WarrantyClaimsBody | Unavailable>;
