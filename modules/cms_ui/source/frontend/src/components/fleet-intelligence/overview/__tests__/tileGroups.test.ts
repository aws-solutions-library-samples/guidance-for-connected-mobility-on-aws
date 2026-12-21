// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec .kiro/specs/2026-11-02-fi-tile-groups: view=top group rows on the overview tile.
// D3/D4: readActionQueue maps a `group` row; D5: the `?group=` token matches the page group;
// D6: which group rows the tile may approve, and that approval reaches every member.

import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com/" }));

import { authFetch } from "../../../../utils/authFetch";
import { groupToken, pageGroupKey } from "../../action-queue/groupToken";
import {
  type FleetHealthGroup, type QueueItem as ApiQueueItem, type RecallBookingGroup, type TopQueueGroup,
} from "../../action-queue/actionQueueApi";
import { readActionQueue } from "../fiApiSources";
import { isTileGroupApprovable, isTopGroup, tileMemberIds, withGroup } from "../tileApprove";
import type { QueueItem } from "../overviewTypes";
import { QUEUE_AT, json, serveFi } from "./fiApiFixtures";

const mockFetch = vi.mocked(authFetch);
const ctx = (fleetId?: string) => ({ fleetId, signal: new AbortController().signal });
beforeEach(() => { mockFetch.mockReset(); });

const DISC = "Stop driving now.\nBook service before the next trip. ";

const topGroup = (over: Partial<TopQueueGroup> = {}): TopQueueGroup => ({
  groupType: "fleet_health",
  key: "P0A0D\0dealer-portland\0book_fleet_service",
  count: 3,
  vehicleCount: 3,
  memberIds: ["FH-1", "FH-2", "FH-3"],
  members: [
    { findingId: "FH-1", vin: "VIN-1" }, { findingId: "FH-2", vin: "VIN-2" }, { findingId: "FH-3", vin: "VIN-3" },
  ],
  fleetIds: ["FLEET-A"],
  actionKind: "book_fleet_service",
  dealerIds: ["dealer-portland"],
  disclosureTxt: [DISC],
  estimatedValueUsd: null,
  ...over,
});

const apiItem = (over: Record<string, unknown> = {}): ApiQueueItem => ({
  findingId: "FH-1",
  agentId: "agent-fi-fleet-health",
  findingKind: "fleet.health.service",
  feature: "fleet-health",
  severity: "p0",
  confidence: "high",
  headline: "Stop-driving fault P0A0D: book service at dealer-portland",
  detail: null,
  computedAt: QUEUE_AT,
  expiresAt: null,
  agentVersion: "1.0.0",
  vin: "VIN-1",
  fleetId: "FLEET-A",
  location: null,
  recommendedAction: {
    actionKind: "book_fleet_service", targetSystem: "dms",
    parameters: { dealer_id: "dealer-portland" }, estimatedValueUsd: null, estimatedValueBasis: null,
  },
  informational: false,
  autoApprovable: false,
  operatorRequiredReason: "Needs you",
  disclosureTxt: DISC,
  evidence: [],
  evidenceTotal: 0,
  queueStatus: "pending",
  statusReason: null,
  errorStatus: null,
  decision: null,
  ...over,
} as unknown as ApiQueueItem);

const body = (items: unknown[]) => ({
  queueState: "data",
  checkedAt: QUEUE_AT,
  asOf: QUEUE_AT,
  fleetsChecked: 1,
  items,
  summary: {
    total: items.length,
    awaitingDecision: items.length,
    informational: 0,
    byStatus: { pending: items.length },
    byFeature: { "fleet-health": { total: items.length, awaitingDecision: items.length, informational: 0 } },
    pendingEstimatedValueUsd: null,
  },
  activity: [],
  activityTotal: 0,
  neverRan: [],
  agents: [],
});

const serve = (items: unknown[]) => serveFi(mockFetch as never, { "/actions": () => json(body(items)) });

describe("D6: which group rows the tile may approve", () => {
  it("a fleet-health booking group with a dealer on every member", () => {
    expect(isTileGroupApprovable(apiItem({ group: topGroup() }))).toBe(true);
  });
  it("a grounding group", () => {
    const item = apiItem({
      recommendedAction: { actionKind: "ground_vehicle", targetSystem: "cms", parameters: {},
                           estimatedValueUsd: null, estimatedValueBasis: null },
      group: topGroup({ actionKind: "ground_vehicle", dealerIds: [null] }),
    });
    expect(isTileGroupApprovable(item)).toBe(true);
  });
  it("not when one member has no dealer", () => {
    expect(isTileGroupApprovable(apiItem({ group: topGroup({ dealerIds: ["dealer-portland", null] }) }))).toBe(false);
    expect(isTileGroupApprovable(apiItem({ group: topGroup({ dealerIds: ["dealer-portland", " "] }) }))).toBe(false);
  });
  it("not a recall or move-pair group, which need the screen's pickers", () => {
    expect(isTileGroupApprovable(apiItem({ group: topGroup({ groupType: "recall_booking" }) }))).toBe(false);
    expect(isTileGroupApprovable(apiItem({ group: topGroup({ groupType: "move_pair" }) }))).toBe(false);
  });
  it("not when the row itself is not approvable (kind outside the set)", () => {
    const item = apiItem({
      recommendedAction: { actionKind: "acknowledge_only", targetSystem: "none", parameters: {},
                           estimatedValueUsd: null, estimatedValueBasis: null },
      group: topGroup({ actionKind: "acknowledge_only" }),
    });
    expect(isTileGroupApprovable(item)).toBe(false);
  });
  it("not without a group", () => {
    expect(isTileGroupApprovable(apiItem())).toBe(false);
  });
});

describe("D5: the ?group= token matches the screen's page group", () => {
  it("fleet health: same key on both sides", () => {
    const page: FleetHealthGroup = {
      groupType: "fleet_health", key: "P0A0D\0dealer-portland\0book_fleet_service", count: 3,
      memberIds: [], members: [], disclosureTxt: [],
    };
    expect(groupToken(page.groupType, pageGroupKey(page))).toBe(groupToken("fleet_health", topGroup().key));
    expect(groupToken("fleet_health", topGroup().key)).toBe("fleet_health:P0A0D~dealer-portland~book_fleet_service");
  });
  it("recall: campaign and dealer, a null dealer as empty", () => {
    const page = (dealerId: string | null): RecallBookingGroup => ({
      groupType: "recall_booking", campaignId: "MRD-1", dealerId, vehicleCount: 2, vins: [], memberIds: [],
      members: [], disclosureTxt: [],
    });
    expect(groupToken("recall_booking", pageGroupKey(page("dealer-x")))).toBe("recall_booking:MRD-1~dealer-x");
    expect(groupToken("recall_booking", pageGroupKey(page(null)))).toBe("recall_booking:MRD-1~");
    expect(pageGroupKey(page("dealer-x"))).not.toBe(pageGroupKey(page("dealer-y")));
  });
  it("withGroup appends the encoded token", () => {
    expect(withGroup("/alerts/maintenance?tab=recommendations", "fleet_health:P0A0D~d~k"))
      .toBe("/alerts/maintenance?tab=recommendations&group=fleet_health%3AP0A0D~d~k");
    expect(withGroup("/fleet-costs/actions", "x:y")).toBe("/fleet-costs/actions?group=x%3Ay");
  });
});

describe("D3/D4: readActionQueue maps a group row", () => {
  it("a group row: group id, no VIN, the group's members, disclosures and approvability", async () => {
    serve([apiItem({ group: topGroup() })]);
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    const row = r.data.items[0];
    expect(row.id).toBe("group:fleet_health:P0A0D~dealer-portland~book_fleet_service");
    expect(row.vin).toBeNull();
    expect(row.disclosure).toBeNull();
    expect(row.tile_approvable).toBe(true);
    expect(row.group).toEqual({
      type: "fleet_health", token: "fleet_health:P0A0D~dealer-portland~book_fleet_service",
      count: 3, vehicle_count: 3, member_ids: ["FH-1", "FH-2", "FH-3"],
      member_vins: { "FH-1": "VIN-1", "FH-2": "VIN-2", "FH-3": "VIN-3" },
      fleet_ids: ["FLEET-A"], disclosures: [DISC],
    });
    expect(row.fleet_id).toBe("FLEET-A");
  });
  it("members across fleets: no single fleet, the fleet count", async () => {
    serve([apiItem({ group: topGroup({ fleetIds: ["FLEET-A", "FLEET-B"] }) })]);
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.items[0].fleet_id).toBeNull();
    expect(r.data.items[0].fleet).toBe("2 fleets");
  });
  it("a fleet-health group's faultCodes become fault_codes (issue 2026-11-07); other groups carry none", async () => {
    serve([
      apiItem({ group: topGroup({ faultCodes: ["P0A7F", "P1AB0"] }) }),
      apiItem({ findingId: "RC-1", feature: "recall", group: topGroup({
        groupType: "recall_booking", key: "MRD-2026-004\0dealer-portland", faultCodes: ["X"] }) }),
    ]);
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.items[0].group?.fault_codes).toEqual(["P0A7F", "P1AB0"]);
    expect(r.data.items[1].group).not.toHaveProperty("fault_codes");
  });
  it("the group's summed value", async () => {
    serve([apiItem({ group: topGroup({ estimatedValueUsd: 52.5 }) })]);
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.items[0].estimated_value_usd).toBe(52.5);
  });
  it("a malformed group is a single row", async () => {
    serve([apiItem({ group: { groupType: "fleet_health", memberIds: "x" } })]);
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.items[0].id).toBe("FH-1");
    expect(r.data.items[0].group).toBeNull();
    expect(isTopGroup({ groupType: "fleet_health", key: "k", memberIds: [], disclosureTxt: [] })).toBe(false);
  });
  it("a single row is unchanged", async () => {
    serve([apiItem()]);
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.items[0].id).toBe("FH-1");
    expect(r.data.items[0].vin).toBe("VIN-1");
    expect(r.data.items[0].group).toBeNull();
  });
});

describe("D6: approval reaches every member", () => {
  it("tileMemberIds: a group row's members, a single row's own id", () => {
    const g = { id: "group:t", group: { member_ids: ["A", "B", "C"] } } as unknown as QueueItem;
    const s = { id: "S1", group: null } as unknown as QueueItem;
    expect(tileMemberIds(g)).toEqual(["A", "B", "C"]);
    expect(tileMemberIds(s)).toEqual(["S1"]);
  });
});
