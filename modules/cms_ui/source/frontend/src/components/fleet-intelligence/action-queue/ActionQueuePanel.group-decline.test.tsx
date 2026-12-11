// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// A fleet-health group card labels each decided member from the item the API returned
// (its queueStatus, worded as the table's Status column words it), never from a fixed
// "Approved". CMS issues/2026-11-02-fi-group-decline-shows-approved/ (review P3h, AVX spec
// 2026-10-27-avx-findings-retention review-cms-c2-cycle3.md).
//
// The card stays on screen after a decline only while a member failed (paged mode) or after
// any run (full mode), so these tests decline with one member failing in paged mode.

import React from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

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

vi.mock("../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({ selectedFleetId: "FLEET-A", setSelectedFleetId: vi.fn() })),
}));

vi.mock("../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({
    isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
  })),
}));

vi.mock("../../tco/AutoApprovalRules", () => ({
  default: () => <div data-testid="rules-stub" />,
}));

vi.mock("../../../hooks/useDealerOptions", () => ({
  useDealerOptions: () => ({ options: [], status: "ready" as const, error: undefined }),
  dealerPlaceholder: () => "Choose a service centre…",
}));

import { approveItem, declineItem, fetchQueue, QueueApiError } from "./actionQueueApi";
import type { QueueItem, QueueResponse, QueueStatus } from "./actionQueueApi";
import ActionQueuePanel from "./ActionQueuePanel";
import { FleetHealthGroupCard } from "./FleetHealthGroupCard";

function makeItem(findingId: string, queueStatus: QueueStatus = "pending", vin = `VIN-${findingId}`): QueueItem {
  return {
    findingId,
    agentId: "agent-2-vehicle-health",
    findingKind: "fleet.health",
    feature: "fleet-health",
    severity: "critical",
    confidence: "low",
    headline: "Stop-driving fault P0A0D: book service at dealer-portland",
    detail: null,
    computedAt: "2026-11-02T05:00:00Z",
    expiresAt: null,
    agentVersion: "0.1.0",
    vin,
    location: null,
    recommendedAction: {
      actionKind: "book_fleet_service",
      targetSystem: "dms",
      parameters: { fault_code: "P0A0D", dealer_id: "dealer-portland" },
      estimatedValueUsd: null,
      estimatedValueBasis: null,
    },
    informational: false,
    autoApprovable: false,
    operatorRequiredReason: null,
    disclosureTxt: null,
    evidence: [],
    evidenceTotal: 0,
    queueStatus,
    statusReason: null,
    errorStatus: null,
    decision: null,
  };
}

function pagedWithGroup(ids: string[]): QueueResponse {
  return {
    queueState: "data",
    checkedAt: "2026-11-02T17:00:00Z",
    asOf: "2026-11-02T16:59:00Z",
    fleetsChecked: 1,
    items: [],
    summary: { total: ids.length, awaitingDecision: ids.length, informational: 0, byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: null },
    activity: [],
    activityTotal: 0,
    agents: [],
    neverRan: [],
    view: "page",
    nextCursor: null,
    itemsTotal: 0,
    groups: [{
      groupType: "fleet_health",
      key: "P0A0D\0dealer-portland\0book_fleet_service",
      count: ids.length,
      memberIds: ids,
      members: ids.map((f) => ({ findingId: f, vin: `VIN-${f}`, headline: "Stop-driving fault P0A0D: book service at dealer-portland" })),
      disclosureTxt: ["Stop driving now."],
    }],
  } as unknown as QueueResponse;
}

/** The decided-member row for one finding, with the VIN list expanded. */
async function memberRow(id: string): Promise<HTMLElement> {
  const section = createWrapper(document.body).findExpandableSection('[data-testid="fh-group-vins"]');
  if (section && !screen.queryByTestId(`fh-group-vin-${id}`)) {
    await act(async () => section.findExpandButton().click());
  }
  return screen.findByTestId(`fh-group-vin-${id}`);
}

beforeEach(() => {
  vi.clearAllMocks();
  (fetchQueue as Mock).mockReset();
  (approveItem as Mock).mockReset();
  (declineItem as Mock).mockReset();
});

afterEach(() => vi.restoreAllMocks());

describe("paged fleet-health group card: a member's label comes from the API's answer", () => {
  it("a declined member reads Declined, not Approved (one member failed, so the card stays)", async () => {
    (fetchQueue as Mock).mockResolvedValue(pagedWithGroup(["D1", "D2"]));
    (declineItem as Mock).mockImplementation(async (id: string) => {
      if (id === "D2") throw new QueueApiError(503, "avx_error");
      return { decision: {}, item: makeItem(id, "rejected") };
    });
    render(<ActionQueuePanel features={["health"]} />);
    fireEvent.click(await screen.findByTestId("fh-group-decline-btn"));
    fireEvent.click(await screen.findByTestId("fh-group-decline-confirm"));
    await waitFor(() => expect(declineItem).toHaveBeenCalledTimes(2));
    await waitFor(async () => expect(within(await memberRow("D1")).queryByText("Declined")).not.toBeNull());
    const row = await memberRow("D1");
    expect(row.textContent).not.toMatch(/Approved/);
    // Same indicator type as the table's Status column for a decline ("stopped"), not success.
    expect(row.innerHTML).not.toMatch(/status-success/);
    expect(row.innerHTML).toMatch(/status-stopped/);
  });

  it("an approved member still reads Approved (control)", async () => {
    (fetchQueue as Mock).mockResolvedValue(pagedWithGroup(["A1", "A2"]));
    (approveItem as Mock).mockImplementation(async (id: string) => {
      if (id === "A2") throw new QueueApiError(503, "avx_error");
      return { decision: {}, item: makeItem(id, "approved") };
    });
    render(<ActionQueuePanel features={["health"]} />);
    fireEvent.click(await screen.findByTestId("fh-group-approve-btn"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    await waitFor(async () => expect(within(await memberRow("A1")).queryByText("Approved")).not.toBeNull());
    expect((await memberRow("A1")).innerHTML).toMatch(/status-success/);
  });

  it("the label follows the returned status, not the button pressed (approve answered as carried out)", async () => {
    (fetchQueue as Mock).mockResolvedValue(pagedWithGroup(["E1", "E2"]));
    (approveItem as Mock).mockImplementation(async (id: string) => {
      if (id === "E2") throw new QueueApiError(503, "avx_error");
      return { decision: {}, item: makeItem(id, "executed") };
    });
    render(<ActionQueuePanel features={["health"]} />);
    fireEvent.click(await screen.findByTestId("fh-group-approve-btn"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    await waitFor(async () => expect(within(await memberRow("E1")).queryByText("Carried out")).not.toBeNull());
  });

  it("a status the screen doesn't know reads as the Status column's fallback, never Approved", async () => {
    (fetchQueue as Mock).mockResolvedValue(pagedWithGroup(["U1", "U2"]));
    (declineItem as Mock).mockImplementation(async (id: string) => {
      if (id === "U2") throw new QueueApiError(503, "avx_error");
      return { decision: {}, item: makeItem(id, "something_new" as QueueStatus) };
    });
    render(<ActionQueuePanel features={["health"]} />);
    fireEvent.click(await screen.findByTestId("fh-group-decline-btn"));
    fireEvent.click(await screen.findByTestId("fh-group-decline-confirm"));
    await waitFor(() => expect(declineItem).toHaveBeenCalledTimes(2));
    await waitFor(async () => expect(within(await memberRow("U1")).queryByText("Status not recognised")).not.toBeNull());
    expect((await memberRow("U1")).textContent).not.toMatch(/Approved/);
  });
});

describe("full-mode fleet-health group card (view=full): same rule", () => {
  const items = () => [makeItem("L1"), makeItem("L2")];

  it("declining the group labels every declined member Declined, none Approved", async () => {
    (declineItem as Mock).mockImplementation(async (id: string) => ({ decision: {}, item: makeItem(id, "rejected") }));
    render(<FleetHealthGroupCard items={items()} canWrite onUpdated={vi.fn()} />);
    fireEvent.click(screen.getByTestId("fh-group-decline-btn"));
    fireEvent.click(await screen.findByTestId("fh-group-decline-confirm"));
    await waitFor(() => expect(declineItem).toHaveBeenCalledTimes(2));
    for (const id of ["L1", "L2"]) {
      await waitFor(async () => expect(within(await memberRow(id)).queryByText("Declined")).not.toBeNull());
      const row = await memberRow(id);
      expect(row.textContent).not.toMatch(/Approved/);
      expect(row.innerHTML).not.toMatch(/status-success/);
    }
  });

  it("approving the group labels every member Approved (control)", async () => {
    (approveItem as Mock).mockImplementation(async (id: string) => ({ decision: {}, item: makeItem(id, "approved") }));
    render(<FleetHealthGroupCard items={items()} canWrite onUpdated={vi.fn()} />);
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    for (const id of ["L1", "L2"]) {
      await waitFor(async () => expect(within(await memberRow(id)).queryByText("Approved")).not.toBeNull());
    }
  });
});
