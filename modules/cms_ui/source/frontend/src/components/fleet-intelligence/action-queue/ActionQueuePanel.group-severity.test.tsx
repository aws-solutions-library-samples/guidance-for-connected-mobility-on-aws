// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Issue: issues/2026-11-07-fi-booking-groups-mix-severities/report.md (PO prompt 330)
//
// The client mirror of the server's fleet-health grouping (non-paged `fleetHealthGroups` memo and
// `fleetHealthFaultCodes`): a booking's fault codes come from `parameters.needs[].need_id`
// ("fault:<code>"; AVX's need lines carry only need_id, labor_op, description, pay_type), and the
// key carries the item's severity, so a stop-driving booking never shares a card with attention
// bookings at the same dealer. Before the fix every booking keyed on no codes and the card took its
// title from the first member while showing the stop-driving directive of another.

import React from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach, type Mock } from "vitest";

vi.mock("./actionQueueApi", () => ({
  fetchQueue: vi.fn(),
  approveItem: vi.fn(),
  declineItem: vi.fn(),
  NO_REASON: "AVX did not record a reason.",
  STALLED_REASON:
    "AVX recorded this approval, but the system it was sent to never reported back.",
  QueueApiError: class QueueApiError extends Error {
    constructor(
      readonly status: number,
      readonly code: string,
      readonly body: Record<string, unknown> = {},
    ) {
      super(code);
    }
  },
}));
vi.mock("./RecallDealerPicker", () => ({
  RecallDealerPicker: ({ onConfirm }: { onConfirm: (d: string) => void }) => (
    <button data-testid="picker-confirm" onClick={() => onConfirm("DLR-TEST")}>Pick dealer</button>
  ),
}));
vi.mock("../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({ selectedFleetId: "FLEET-A" })),
}));
vi.mock("../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({
    isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
  })),
}));
vi.mock("../../tco/AutoApprovalRules", () => ({ default: () => <div data-testid="rules-stub" /> }));

import { fetchQueue } from "./actionQueueApi";
import ActionQueuePanel, { fleetHealthFaultCodes } from "./ActionQueuePanel";
import { groupFaultCodesLine } from "./labels";
import type { QueueItem, QueueResponse } from "./actionQueueApi";

const DIRECTIVE = "Stop driving safely now. Do not restart the vehicle. Contact Meridian Roadside Assistance.";
const STOP = "Stop-driving fault P0AA6: book service at dealer-portland";
const ATTN = "Attention needed: book service at dealer-portland";

/** One AVX need line as `agents/fi_fleet_health/loop.py` writes it (`need_lines`). */
const line = (needId: string) => ({
  need_id: needId, labor_op: "LAB-SUS-03", description: needId.split(":")[1], pay_type: "customer_pay",
});

function bookLive(findingId: string, severity: string, needIds: string[], headline: string,
  disclosureTxt: string | null): QueueItem {
  return {
    findingId,
    agentId: "agent-fi-fleet-health",
    findingKind: "fleet.health.service",
    feature: "fleet-health",
    severity,
    confidence: "low",
    headline,
    detail: null,
    computedAt: "2026-11-07T05:40:11Z",
    expiresAt: null,
    agentVersion: "0.1.0",
    vin: `VIN-${findingId}`,
    location: null,
    informational: false,
    autoApprovable: false,
    operatorRequiredReason: "Booking fleet service needs a fleet operator.",
    disclosureTxt,
    evidence: [],
    evidenceTotal: 0,
    queueStatus: "pending",
    statusReason: null,
    errorStatus: null,
    decision: null,
    recommendedAction: {
      actionKind: "book_fleet_service",
      targetSystem: "dms",
      parameters: {
        vehicle_vin: `VIN-${findingId}`, dealer_id: "dealer-portland", urgency: "this_week",
        needs: needIds.map(line),
      },
      estimatedValueUsd: null,
      estimatedValueBasis: null,
    },
  };
}

function makeResponse(items: QueueItem[]): QueueResponse {
  return {
    queueState: "data", checkedAt: "2026-11-07T17:00:00Z", asOf: "2026-11-07T05:41:44Z", fleetsChecked: 1,
    items,
    summary: {
      total: items.length, awaitingDecision: items.length, informational: 0, byStatus: {}, byFeature: {},
      pendingEstimatedValueUsd: null,
    },
    activity: [], activityTotal: 0, agents: [], neverRan: [],
  };
}

describe("fleetHealthFaultCodes — AVX booking need lines", () => {
  it("reads codes from need_id 'fault:<code>' and ignores pm, a2 and empty ids", () => {
    expect(fleetHealthFaultCodes({
      needs: [line("fault:P0AA6"), line("pm:TIRE_ROTATION"), line("a2:health.battery"), line("fault:P0A0D"),
        { need_id: "fault:", labor_op: "x", description: "", pay_type: "customer_pay" }],
    })).toEqual(["P0A0D", "P0AA6"]);
  });

  it("a kind/code-only line (AVX's internal need shape, never on a booking) names no code", () => {
    expect(fleetHealthFaultCodes({ needs: [{ kind: "fault", code: "P0AA6" }] })).toEqual([]);
  });
});

describe("ActionQueuePanel — non-paged booking groups never mix severities", () => {
  beforeEach(() => vi.clearAllMocks());

  it("two stop-driving and two attention bookings at one dealer make two cards; only the stop-driving one carries the directive", async () => {
    const items = [
      bookLive("B-P0-1", "p0", ["fault:P0AA6"], STOP, DIRECTIVE),
      bookLive("B-AT-1", "attention", ["a2:health.battery"], ATTN, null),
      bookLive("B-P0-2", "p0", ["fault:P0AA6", "pm:TIRE_ROTATION"], STOP, DIRECTIVE),
      bookLive("B-AT-2", "attention", ["a2:health.battery"], ATTN, null),
    ];
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse(items));
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await waitFor(() => expect(screen.getAllByTestId("fh-group-card").length).toBeGreaterThan(0));

    const cards = screen.getAllByTestId("fh-group-card");
    expect(cards.length).toBe(2);
    const stop = cards.find((c) => within(c).getByTestId("fh-group-headline").textContent?.includes("Stop-driving"));
    const attn = cards.find((c) => within(c).getByTestId("fh-group-headline").textContent?.includes("Attention needed"));
    expect(stop).toBeDefined();
    expect(attn).toBeDefined();
    expect(within(stop!).getByTestId("fh-group-disclosure")).toHaveTextContent(DIRECTIVE);
    expect(within(attn!).queryByTestId("fh-group-disclosure")).toBeNull();
    expect(attn!.textContent).not.toContain("Stop driving");
  });

  it("stop-driving bookings for different faults at one dealer make two cards (codes come from need_id)", async () => {
    const STOP_D = "Stop-driving fault P0A0D: book service at dealer-portland";
    const items = [
      bookLive("D1", "p0", ["fault:P0A0D"], STOP_D, DIRECTIVE),
      bookLive("D2", "p0", ["fault:P0A0D"], STOP_D, DIRECTIVE),
      bookLive("I1", "p0", ["fault:P0AA6"], STOP, DIRECTIVE),
      bookLive("I2", "p0", ["fault:P0AA6"], STOP, DIRECTIVE),
    ];
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse(items));
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await waitFor(() => expect(screen.getAllByTestId("fh-group-card").length).toBeGreaterThan(0));
    const heads = screen.getAllByTestId("fh-group-headline").map((h) => h.textContent ?? "");
    expect(heads.length).toBe(2);
    expect(heads.some((h) => h.includes("P0A0D"))).toBe(true);
    expect(heads.some((h) => h.includes("P0AA6"))).toBe(true);
  });

  it("same dealer and no fault codes, but attention vs soon: two cards (severity is in the key)", async () => {
    const SOON = "Service needed soon: book service at dealer-portland";
    const items = [
      bookLive("A1", "attention", ["a2:health.battery"], ATTN, null),
      bookLive("A2", "attention", ["a2:health.battery"], ATTN, null),
      bookLive("S1", "soon", ["pm:TIRE_ROTATION"], SOON, null),
      bookLive("S2", "soon", ["pm:TIRE_ROTATION"], SOON, null),
    ];
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse(items));
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await waitFor(() => expect(screen.getAllByTestId("fh-group-card").length).toBeGreaterThan(0));
    expect(screen.getAllByTestId("fh-group-card").length).toBe(2);
  });

  it("control: two attention bookings with the same need at one dealer still group", async () => {
    const items = [
      bookLive("A1", "attention", ["fault:P0A7F"], ATTN, null),
      bookLive("A2", "attention", ["fault:P0A7F", "pm:BRAKE_FLUID"], ATTN, null),
    ];
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse(items));
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await waitFor(() => expect(screen.getAllByTestId("fh-group-card").length).toBe(1));
    // The title names no code, so the card says which fault these cars share.
    expect(screen.getByTestId("fh-group-fault-codes")).toHaveTextContent("Fault codes: P0A7F");
  });

  it("a stop-driving card whose title names its code shows no extra codes line", async () => {
    const items = [
      bookLive("B1", "p0", ["fault:P0AA6"], STOP, DIRECTIVE),
      bookLive("B2", "p0", ["fault:P0AA6"], STOP, DIRECTIVE),
    ];
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse(items));
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await waitFor(() => expect(screen.getAllByTestId("fh-group-card").length).toBe(1));
    expect(screen.queryByTestId("fh-group-fault-codes")).toBeNull();
  });

  it("paged (server) group: the card shows the server's faultCodes under an attention title", async () => {
    const resp = {
      ...makeResponse([]),
      view: "page",
      itemsTotal: 0,
      nextCursor: null,
      groups: [{
        groupType: "fleet_health", key: "P0A7F\0dealer-miami\0attention\0book_fleet_service", count: 3,
        faultCodes: ["P0A7F"], memberIds: ["M1", "M2", "M3"], disclosureTxt: [],
        members: ["M1", "M2", "M3"].map((id) => ({ findingId: id, vin: `VIN-${id}`,
          headline: "Attention needed: book service at dealer-miami" })),
      }],
    } as unknown as QueueResponse;
    (fetchQueue as Mock).mockResolvedValue(resp);
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await waitFor(() => expect(screen.getAllByTestId("fh-group-card").length).toBe(1));
    expect(screen.getByTestId("fh-group-fault-codes")).toHaveTextContent("Fault codes: P0A7F");
    expect(screen.queryByTestId("fh-group-disclosure")).toBeNull();
  });
});

// Review cycle 2: several cards at one dealer side by side (the 17:17Z dealer-miami shape), so a card that
// shows another group's codes fails. Cards are told apart by their vehicle counts (4, 2, 3).
describe("ActionQueuePanel — side by side, each card names its own codes", () => {
  beforeEach(() => vi.clearAllMocks());
  const MIAMI = "Attention needed: book service at dealer-miami";

  function cardByCount(n: number): HTMLElement {
    const card = screen.getAllByTestId("fh-group-card")
      .find((c) => within(c).getByTestId("fh-group-count").textContent?.includes(`(${n} vehicle`));
    if (!card) throw new Error(`no card with ${n} vehicles`);
    return card;
  }

  function expectLines() {
    expect(screen.getAllByTestId("fh-group-card").length).toBe(3);
    expect(within(cardByCount(4)).queryByTestId("fh-group-fault-codes")).toBeNull();
    expect(within(cardByCount(2)).getByTestId("fh-group-fault-codes")).toHaveTextContent(/^Fault codes: P1AB0$/);
    expect(within(cardByCount(3)).getByTestId("fh-group-fault-codes")).toHaveTextContent(/^Fault codes: P1B16$/);
  }

  it("paged: three server groups at one dealer", async () => {
    const g = (codes: string[], ids: string[]) => ({
      groupType: "fleet_health", key: `${codes.join("|")}\0dealer-miami\0attention\0book_fleet_service`,
      count: ids.length, faultCodes: codes, memberIds: ids, disclosureTxt: [],
      members: ids.map((id) => ({ findingId: id, vin: `VIN-${id}`, headline: MIAMI })),
    });
    (fetchQueue as Mock).mockResolvedValue({
      ...makeResponse([]), view: "page", itemsTotal: 0, nextCursor: null,
      groups: [g([], ["N1", "N2", "N3", "N4"]), g(["P1AB0"], ["A1", "A2"]), g(["P1B16"], ["B1", "B2", "B3"])],
    } as unknown as QueueResponse);
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await waitFor(() => expect(screen.getAllByTestId("fh-group-card").length).toBe(3));
    expectLines();
  });

  it("view=full: the client groups the same items into three cards", async () => {
    const items = [
      ...["N1", "N2", "N3", "N4"].map((id) => bookLive(id, "attention", ["a2:health.battery"], MIAMI, null)),
      ...["A1", "A2"].map((id) => bookLive(id, "attention", ["fault:P1AB0"], MIAMI, null)),
      ...["B1", "B2", "B3"].map((id) => bookLive(id, "attention", ["fault:P1B16", "pm:TIRE_ROTATION"], MIAMI, null)),
    ].map((i) => ({ ...i, recommendedAction: { ...i.recommendedAction!,
      parameters: { ...i.recommendedAction!.parameters, dealer_id: "dealer-miami" } } }));
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse(items));
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await waitFor(() => expect(screen.getAllByTestId("fh-group-card").length).toBe(3));
    expectLines();
  });
});

describe("groupFaultCodesLine", () => {
  it("names the codes only when the title doesn't name them all", () => {
    expect(groupFaultCodesLine(["P0A7F"], ATTN)).toBe("Fault codes: P0A7F");
    expect(groupFaultCodesLine(["P0AA6"], STOP)).toBeNull();
    expect(groupFaultCodesLine(["P0A0D", "P0AA6"], STOP)).toBe("Fault codes: P0A0D, P0AA6");
    expect(groupFaultCodesLine([], ATTN)).toBeNull();
    expect(groupFaultCodesLine(undefined, ATTN)).toBeNull();
  });
});
