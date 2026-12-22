// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec .kiro/specs/2026-11-02-fi-tile-groups D4 + D6: the overview Action Queue tile shows a group
// row ("N vehicles", link with ?group=), and approving a selected group row reaches every member
// through the existing confirm dialog (each distinct disclosure once).

import React from "react";
import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

vi.mock("../../action-queue/actionQueueApi", async (importOriginal) => {
  const real = await importOriginal<typeof import("../../action-queue/actionQueueApi")>();
  return { ...real, approveItem: vi.fn() };
});
vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com" }));

const fleetCtx = vi.hoisted(() => ({
  selectedFleetId: "__all__",
  fleetList: { status: "loaded", fleets: [{ id: "FLEET-1", name: "Acme Fleet" }] } as unknown,
}));
vi.mock("../../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: () => ({
    selectedFleetId: fleetCtx.selectedFleetId,
    setSelectedFleetId: () => {},
    pickerLockReason: null,
    setPickerLockReason: () => {},
    fleetList: JSON.parse(JSON.stringify(fleetCtx.fleetList)),
    setFleetList: () => {},
  }),
}));
vi.mock("../../../../auth/useUserRole", () => ({
  useUserRole: () => ({ isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true }),
}));

import { approveItem, QueueApiError } from "../../action-queue/actionQueueApi";
import { FleetIntelligenceOverview } from "../FleetIntelligenceOverview";
import type { OverviewSources } from "../overviewSources";
import { NOT_CONNECTED_REASON } from "../overviewSources";
import type { ActionQueueCounts, ActionQueueData, QueueItem, TileGroup } from "../overviewTypes";
import type { TileResult } from "../tileContract";

const mockApproveItem = approveItem as Mock;
const DISC = "Stop driving now.\nBook service before the next trip. ";
const TOKEN = "fleet_health:P0A0D~dealer-portland~book_fleet_service";

function members(n: number): { ids: string[]; vins: Record<string, string> } {
  const ids = Array.from({ length: n }, (_, k) => `FH-${k + 1}`);
  return { ids, vins: Object.fromEntries(ids.map((id, k) => [id, `VIN-${k + 1}`])) };
}

function groupRow(n: number, over: Partial<QueueItem> = {}, g: Partial<TileGroup> = {}): QueueItem {
  const m = members(n);
  return {
    id: `group:${TOKEN}`, priority: "Critical", feature: "fleet-health", agent: "Fleet health agent",
    recommendation: "Stop-driving fault P0A0D: book service at dealer-portland",
    fleet: "FLEET-1", estimated_value_usd: null, value_kind: null, operator_required_reason: "Needs you",
    computed_at: "2026-11-02T06:00:00Z", confidence: "high", evidence: [], agent_version: "1.0.0",
    vin: null, fleet_id: "FLEET-1", action_kind: "book_fleet_service", disclosure: null, tile_approvable: true,
    group: {
      type: "fleet_health", token: TOKEN, count: n, vehicle_count: n, member_ids: m.ids, member_vins: m.vins,
      fleet_ids: ["FLEET-1"], disclosures: [DISC], ...g,
    },
    ...over,
  } as QueueItem;
}

function single(id: string, vin: string, disc: string | null): QueueItem {
  return {
    id, priority: "High", feature: "fleet-health", agent: "Fleet health agent",
    recommendation: `Ground ${vin}`, fleet: "FLEET-1", estimated_value_usd: null, value_kind: null,
    operator_required_reason: "Needs you", computed_at: "2026-11-02T05:00:00Z", confidence: "high",
    evidence: [], agent_version: "1.0.0", vin, fleet_id: "FLEET-1", action_kind: "ground_vehicle",
    disclosure: disc, tile_approvable: true, group: null,
  } as QueueItem;
}

function result(items: QueueItem[], pending: number): TileResult<ActionQueueData> {
  const counts: ActionQueueCounts = {
    pending, needs_you: pending, agents: 1, savings_usd: 0, recovery_usd: 0,
    by_priority: {
      Critical: { count: pending, value_usd: 0 }, High: { count: 0, value_usd: 0 },
      Medium: { count: 0, value_usd: 0 }, Low: { count: 0, value_usd: 0 },
    },
  };
  return { state: "data", as_of: "2026-11-02T10:00:00Z", data: { items, counts } };
}

async function renderTile(items: QueueItem[], pending = 50) {
  const unavail = async () => ({ state: "unavailable" as const, reason: NOT_CONNECTED_REASON });
  const sources: OverviewSources = {
    cost: unavail, lifecycle: unavail, recalls: unavail, warranty: unavail,
    utilization: () => new Promise<never>(() => {}), activity: unavail,
    actionQueue: async () => result(items, pending),
  };
  render(<MemoryRouter><FleetIntelligenceOverview sources={sources} /></MemoryRouter>);
  await screen.findByTestId("aq-pending");
}

function table() {
  return createWrapper(document.querySelector('[data-testid="fi-tile-actionQueue"]')!).findTable()!;
}

function selectRow(n: number) {
  const area = table().findRowSelectionArea(n);
  if (!area) throw new Error(`row ${n} has no selection control`);
  act(() => { area.click(); });
}

function modal(): HTMLElement {
  return document.querySelector('[data-testid="aq-approve-modal"]') as HTMLElement;
}

const approvedAnswer = (id: string) => ({ item: { findingId: id, queueStatus: "approved" }, decision: { status: "approved" } });

beforeEach(() => {
  mockApproveItem.mockReset();
  mockApproveItem.mockImplementation(async (id: string) => approvedAnswer(id));
});

describe("D4: a group row on the tile", () => {
  it("shows its vehicle count where a VIN would be, and links to the screen filtered to the group", async () => {
    await renderTile([groupRow(30), single("S-1", "VIN-S1", null)]);
    expect(screen.getByTestId(`aq-group-size-group:${TOKEN}`).textContent).toBe("30 vehicles");
    const link = Array.from(document.querySelectorAll('[data-testid="fi-tile-actionQueue"] a'))
      .find((a) => a.textContent?.includes("Stop-driving fault P0A0D")) as HTMLAnchorElement;
    expect(link.getAttribute("href")).toBe(
      `/alerts/maintenance?tab=recommendations&group=${encodeURIComponent(TOKEN)}`);
  });

  it("names the fleet count when members span fleets", async () => {
    await renderTile([groupRow(4, { fleet_id: null }, { fleet_ids: ["FLEET-1", "FLEET-2"] })]);
    expect(document.querySelector('[data-testid="fi-tile-actionQueue"]')!.textContent).toContain("2 fleets");
  });

  it("names the fault codes under the count when the recommendation doesn't (issue 2026-11-07)", async () => {
    // Attention bookings split by fault code at one dealer and their titles name no code.
    await renderTile([groupRow(3, { recommendation: "Attention needed: book service at dealer-miami", priority: "High" },
                              { fault_codes: ["P0A7F", "P1AB0"], disclosures: [] })]);
    expect(screen.getByTestId(`aq-group-size-group:${TOKEN}`).textContent).toBe("3 vehicles");
    expect(screen.getByTestId(`aq-group-codes-group:${TOKEN}`).textContent).toBe("Fault codes: P0A7F, P1AB0");
  });

  it("no codes line when the recommendation already names every code", async () => {
    await renderTile([groupRow(3, {}, { fault_codes: ["P0A0D"] })]);
    expect(screen.getByTestId(`aq-group-size-group:${TOKEN}`).textContent).toBe("3 vehicles");
    expect(screen.queryByTestId(`aq-group-codes-group:${TOKEN}`)).toBeNull();
  });

  it("no codes line for a group with no fault codes", async () => {
    await renderTile([groupRow(3, { recommendation: "Attention needed: book service at dealer-miami" },
                              { fault_codes: [], disclosures: [] })]);
    expect(screen.queryByTestId(`aq-group-codes-group:${TOKEN}`)).toBeNull();
  });

  it("rows side by side at one dealer each name their own codes (review cycle 2)", async () => {
    const rec = "Attention needed: book service at dealer-miami";
    const row = (id: string, codes: string[], n: number) =>
      groupRow(n, { id: `group:${id}`, recommendation: rec, priority: "High" }, { token: id, fault_codes: codes, disclosures: [] });
    await renderTile([row("tok-none", [], 4), row("tok-ab0", ["P1AB0"], 2), row("tok-b16", ["P1B16"], 3)]);
    expect(screen.queryByTestId("aq-group-codes-group:tok-none")).toBeNull();
    expect(screen.getByTestId("aq-group-codes-group:tok-ab0").textContent).toBe("Fault codes: P1AB0");
    expect(screen.getByTestId("aq-group-codes-group:tok-b16").textContent).toBe("Fault codes: P1B16");
  });

  it("says how many recommendations the rows stand for", async () => {
    await renderTile([groupRow(30), single("S-1", "VIN-S1", null)], 50);
    expect(screen.getByTestId("aq-top-note").textContent)
      .toContain("Showing the 31 highest-priority of 50 in 2 rows.");
  });

  it("a group the tile may not approve is greyed", async () => {
    await renderTile([groupRow(3, { tile_approvable: false }, { type: "recall_booking" })]);
    const input = table().findRowSelectionArea(1)!.getElement().querySelector("input") as HTMLInputElement;
    expect(input.disabled).toBe(true);
  });

  it("a move pair reads as recommendations and is greyed", async () => {
    await renderTile([groupRow(2, { tile_approvable: false, feature: "rebalancing" },
                              { type: "move_pair", vehicle_count: null })]);
    expect(screen.getByTestId(`aq-group-size-group:${TOKEN}`).textContent).toBe("2 recommendations");
    const input = table().findRowSelectionArea(1)!.getElement().querySelector("input") as HTMLInputElement;
    expect(input.disabled).toBe(true);
  });

  it("one row is 'row', not 'rows'", async () => {
    await renderTile([groupRow(30)], 50);
    expect(screen.getByTestId("aq-top-note").textContent).toContain("Showing the 30 highest-priority of 50 in 1 row.");
  });
});

describe("D6: approving a group row reaches every member", () => {
  it("two split rows at one dealer: the dialog and the row labels name each row's codes (issue 2026-11-07)", async () => {
    const rec = "Attention needed: book service at dealer-miami";
    const row = (id: string, codes: string[], n: number) =>
      groupRow(n, { id: `group:${id}`, recommendation: rec, priority: "High" },
               { token: id, fault_codes: codes, disclosures: [], member_ids: [`${id}-1`, `${id}-2`].slice(0, n),
                 member_vins: { [`${id}-1`]: `${id}-V1`, [`${id}-2`]: `${id}-V2` } });
    await renderTile([row("tok-ab0", ["P1AB0"], 2), row("tok-b16", ["P1B16"], 2)]);
    // The row label (also the hover title, as in FleetIntelligenceOverview.tileApprove.test.tsx) names the row's codes.
    const labels = [1, 2].map((n) => table().findRowSelectionArea(n)!.getElement().getAttribute("title") ?? "");
    expect(labels[0]).toBe(`Select 2 vehicles: ${rec}. Fault codes: P1AB0`);
    expect(labels[1]).toBe(`Select 2 vehicles: ${rec}. Fault codes: P1B16`);
    selectRow(1);
    selectRow(2);
    fireEvent.click(screen.getByTestId("aq-approve-selected"));
    expect(screen.getByTestId("aq-approve-group-codes-group:tok-ab0").textContent).toBe("Fault codes: P1AB0");
    expect(screen.getByTestId("aq-approve-group-codes-group:tok-b16").textContent).toBe("Fault codes: P1B16");
  });

  it("counts the members in the button and the dialog, and approves each one once", async () => {
    await renderTile([groupRow(6), single("S-1", "VIN-S1", DISC)]);
    selectRow(1);
    selectRow(2);
    expect(screen.getByTestId("aq-approve-selected").textContent).toBe("Approve selected (7)");
    fireEvent.click(screen.getByTestId("aq-approve-selected"));
    // The shared disclosure shows once, verbatim.
    const discs = modal().querySelectorAll('[data-testid="aq-approve-disclosure"]');
    expect(Array.from(discs).map((d) => d.textContent)).toEqual([DISC]);
    expect(screen.getByTestId(`aq-approve-group-count-group:${TOKEN}`).textContent).toBe("6 vehicles");
    const confirm = screen.getByTestId("aq-approve-confirm");
    expect(confirm.textContent).toContain("Approve 7");
    fireEvent.click(confirm);
    await waitFor(() => expect(mockApproveItem).toHaveBeenCalledTimes(7));
    const called = mockApproveItem.mock.calls.map((c) => c[0]).sort();
    expect(called).toEqual(["FH-1", "FH-2", "FH-3", "FH-4", "FH-5", "FH-6", "S-1"]);
    await waitFor(() => expect(modal().textContent).toContain("Approved 6 of 6"));
  });

  it("a failed member is named by VIN and Retry re-runs only it", async () => {
    mockApproveItem.mockImplementation(async (id: string) => {
      if (id === "FH-4") throw new QueueApiError(409, "already_decided");
      return approvedAnswer(id);
    });
    await renderTile([groupRow(6)]);
    selectRow(1);
    fireEvent.click(screen.getByTestId("aq-approve-selected"));
    // Only the group carries the disclosure here: the dialog shows the group's text, verbatim.
    expect(Array.from(modal().querySelectorAll('[data-testid="aq-approve-disclosure"]')).map((d) => d.textContent))
      .toEqual([DISC]);
    fireEvent.click(screen.getByTestId("aq-approve-confirm"));
    await waitFor(() => expect(modal().textContent).toContain("Approved 5 of 6"));
    expect(screen.getByTestId("aq-approve-member-failed-FH-4").textContent).toMatch(/^VIN-4: /);
    mockApproveItem.mockClear();
    mockApproveItem.mockImplementation(async (id: string) => approvedAnswer(id));
    fireEvent.click(screen.getByTestId("aq-approve-retry"));
    await waitFor(() => expect(modal().textContent).toContain("Approved 6 of 6"));
    expect(mockApproveItem.mock.calls.map((c) => c[0])).toEqual(["FH-4"]);
  });
});
