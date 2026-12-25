// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// V3 gate test: TileApproveModal uses `allIds = rows.flatMap(r => tileMemberIds(r))` for
// the typed-count gate (spec D9d). For a group row, `tileMemberIds` returns every member_id,
// not just the row's own id. The existing typedCount.test.tsx mocks tileMemberIds to
// `[r.id ?? "x"]`, so a group row always counts as 1 — V3 survived those suites.
//
// This test uses the REAL tileMemberIds so that a group row with 11 member_ids counts as 11
// and the typed gate fires. The V3 mutant (`disabled={running || !isCountConfirmed(rows.length, typed)}`)
// would use `rows.length=1 ≤ 10` → no gate → this test fails.

import React from "react";
import { render, screen, fireEvent } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";

// Mock only the network/AWS calls; do NOT mock tileApprove (we need the real tileMemberIds).
vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com" }));

vi.mock("../../action-queue/actionQueueApi", () => ({
  approveItem: vi.fn(),
  approveGroundAndBook: vi.fn().mockResolvedValue({ item: {} }),
  QueueApiError: class extends Error {
    constructor(readonly status: number, readonly code: string) { super(code); }
  },
}));

// runTileApprovals: never actually runs — tests only verify the gate (button enabled/disabled),
// not the approval calls.
vi.mock("../tileApprove", async (importOriginal) => {
  const real = await importOriginal<typeof import("../tileApprove")>();
  return {
    ...real,
    // Preserve the real tileMemberIds — that is what this test pins.
    runTileApprovals: vi.fn().mockResolvedValue(new Map()),
    approveForTile: vi.fn().mockResolvedValue({}),
  };
});

import { TileApproveModal } from "../TileApproveModal";
import type { QueueItem } from "../overviewTypes";
import type { TileGroup } from "../overviewTypes";

function makeGroupRow(memberCount: number): QueueItem {
  const memberIds = Array.from({ length: memberCount }, (_, i) => `fh-member-${i}`);
  const group: TileGroup = {
    type: "fleet_health",
    token: "P0A0D\\0dealer-west\\0book_fleet_service",
    count: memberCount,
    vehicle_count: memberCount,
    member_ids: memberIds,
    member_vins: Object.fromEntries(memberIds.map((id, i) => [id, `VIN${i}`])),
    fleet_ids: ["FLEET-A"],
    disclosures: [],
  };
  return {
    id: "group:P0A0D",
    priority: "High",
    feature: "fleet-health",
    agent: "agent-fi-fleet-health",
    recommendation: "Book service",
    fleet: "Fleet A",
    estimated_value_usd: null,
    value_kind: null,
    operator_required_reason: null,
    computed_at: "2026-11-05T05:00:00Z",
    evidence: [],
    agent_version: "1.0.0",
    fleet_id: "FLEET-A",
    vin: null,
    action_kind: "book_fleet_service",
    disclosure: null,
    paired_booking: undefined,
    group,
  };
}

describe("TileApproveModal V3: group row member count gates the typed field (real tileMemberIds)", () => {
  it("single group row with 11 member_ids: typed field required (V3 guard)", () => {
    // V3 mutant uses rows.length (=1) instead of allIds.length (=11).
    // With V3: 1 ≤ 10 → no field → button enabled → this test fails.
    // Fix (current code correct): allIds = tileMemberIds(groupRow) = 11 → gate fires.
    render(
      <TileApproveModal
        visible
        rows={[makeGroupRow(11)]}
        getFleetLabel={() => "Fleet A"}
        onCancel={vi.fn()}
        onClose={vi.fn()}
        onRunComplete={vi.fn()}
      />,
    );
    // Button disabled (11 > 10, no typed value).
    expect(screen.getByTestId("aq-approve-confirm")).toBeDisabled();
    expect(screen.getByTestId("typed-count-input")).toBeInTheDocument();
    // Typing "11" enables it.
    fireEvent.change(screen.getByTestId("typed-count-input"), { target: { value: "11" } });
    expect(screen.getByTestId("aq-approve-confirm")).not.toBeDisabled();
  });

  it("single group row with 10 member_ids: no typed field, button enabled (below gate)", () => {
    render(
      <TileApproveModal
        visible
        rows={[makeGroupRow(10)]}
        getFleetLabel={() => "Fleet A"}
        onCancel={vi.fn()}
        onClose={vi.fn()}
        onRunComplete={vi.fn()}
      />,
    );
    expect(screen.queryByTestId("typed-count-input")).toBeNull();
    expect(screen.getByTestId("aq-approve-confirm")).not.toBeDisabled();
  });
});
