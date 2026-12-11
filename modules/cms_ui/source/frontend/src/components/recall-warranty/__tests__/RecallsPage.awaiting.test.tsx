// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// W1: WarrantyPage computes per-campaign awaiting_decision from the action queue
// and passes it to RecallsTab, which renders it when non-null.

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";

vi.mock("../../../utils/authFetch", () => ({
  authFetch: vi.fn(async (url: string) => {
    const u = String(url);
    if (u.includes("/actions")) {
      return { ok: true, json: async () => queueWithTwo() };
    }
    if (u.includes("/recalls")) {
      return { ok: true, json: async () => recallsBody };
    }
    if (u.includes("/warranty/claims")) {
      return { ok: true, json: async () => ({ available: false }) };
    }
    return { ok: false };
  }),
}));
vi.mock("../../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.invalid",
}));
vi.mock("../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: () => ({ selectedFleetId: "flt-test" }),
}));
vi.mock("../../fleet-picker/useFleetSelection", () => ({
  ALL_FLEETS_ID: "__all__",
}));

import CONTRACT from "../recallApiContract.json";

// Use the real contract body so shape changes are caught here too (G6-23).
const recallsBody = CONTRACT.recalls["flt-contract"].body;
const CONTRACT_CAMPAIGN_ID = "MRD-2026-004";

function makeRecallItem(campaign_id = CONTRACT_CAMPAIGN_ID) {
  return {
    findingId: `FIND-${campaign_id}-${Math.random()}`,
    feature: "recall", queueStatus: "pending", informational: false,
    evidence: [{ kind: "recall.item", value: { campaign_id, item: "ITEM-001", attempt: 1 } }],
    computedAt: "2026-10-10T10:00:00+00:00",
    recommendedAction: { actionKind: "book_recall_service" },
  };
}

function queueWithTwo() {
  return {
    queueState: "data", asOf: "2026-10-10T10:00:00+00:00", fleetsChecked: 1,
    items: [makeRecallItem(), makeRecallItem()],
    summary: {
      total: 2, awaitingDecision: 2, informational: 0,
      byStatus: { pending: 2 },
      byFeature: { recall: { total: 2, awaitingDecision: 2, informational: 0 } },
    },
    activity: [], activityTotal: 0, neverRan: [], agents: [],
  };
}

const queueUnavailable = () => ({
  queueState: "unavailable", asOf: null, fleetsChecked: 0, items: [],
  summary: { total: 0, awaitingDecision: 0, informational: 0, byStatus: {}, byFeature: {} },
  activity: [], activityTotal: 0, neverRan: [], agents: [],
});

import WarrantyPage from "../WarrantyPage";

describe("W1: RecallsTab awaiting_decision column from the action queue", () => {
  it("shows '2' in the awaiting decision column when 2 pending recall items share that campaign", async () => {
    render(<MemoryRouter><WarrantyPage /></MemoryRouter>);
    await waitFor(() => expect(screen.queryByRole("progressbar")).toBeNull(), { timeout: 3000 });
    expect(await screen.findByText("Awaiting decision")).toBeInTheDocument();
    expect(await screen.findByText("2")).toBeInTheDocument();
  });

  it("shows 'Unavailable' in the column (not hides it) when the queue request fails", async () => {
    const { authFetch: mock } = await import("../../../utils/authFetch");
    (mock as ReturnType<typeof vi.fn>).mockImplementation(async (url: string) => {
      const u = String(url);
      if (u.includes("/actions")) return { ok: false };
      if (u.includes("/recalls")) return { ok: true, json: async () => recallsBody };
      return { ok: false };
    });
    render(<MemoryRouter><WarrantyPage /></MemoryRouter>);
    await waitFor(() => expect(screen.queryByRole("progressbar")).toBeNull(), { timeout: 3000 });
    expect(screen.getByText("Awaiting decision")).toBeInTheDocument();
    expect(screen.getByText("Unavailable")).toBeInTheDocument();
  });

  it("shows 'Unavailable' when queue answers 200 queueState:unavailable (not hidden, not 0)", async () => {
    const { authFetch: mock } = await import("../../../utils/authFetch");
    (mock as ReturnType<typeof vi.fn>).mockImplementation(async (url: string) => {
      const u = String(url);
      if (u.includes("/actions")) return { ok: true, json: async () => queueUnavailable() };
      if (u.includes("/recalls")) return { ok: true, json: async () => recallsBody };
      return { ok: false };
    });
    render(<MemoryRouter><WarrantyPage /></MemoryRouter>);
    await waitFor(() => expect(screen.queryByRole("progressbar")).toBeNull(), { timeout: 3000 });
    expect(screen.getByText("Awaiting decision")).toBeInTheDocument();
    expect(screen.getByText("Unavailable")).toBeInTheDocument();
  });
});
