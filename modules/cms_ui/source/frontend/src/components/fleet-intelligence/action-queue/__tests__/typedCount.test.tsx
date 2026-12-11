// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// RED tests for spec 2026-11-02-fi-ground-book-return § D9d:
// TypedCountConfirm shared component and each surface's gate.
//
// All tests here are RED until TypedCountConfirm.tsx is created and
// wired into each surface's confirm button.

import React, { useState } from "react";
import { render, screen, fireEvent, within, waitFor } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";

// ─── Unit: TypedCountConfirm + isCountConfirmed ──────────────────────────────

// Will fail with "Cannot find module" until TypedCountConfirm.tsx exists.
import { TypedCountConfirm, isCountConfirmed } from "../TypedCountConfirm";

describe("isCountConfirmed", () => {
  it("count ≤ 10: always true (no gate)", () => {
    expect(isCountConfirmed(10, "")).toBe(true);
    expect(isCountConfirmed(10, "5")).toBe(true);
    expect(isCountConfirmed(1, "")).toBe(true);
    expect(isCountConfirmed(0, "")).toBe(true);
  });

  it("count > 10: false when empty", () => {
    expect(isCountConfirmed(11, "")).toBe(false);
  });

  it("count > 10: false when wrong number", () => {
    expect(isCountConfirmed(11, "10")).toBe(false);
    expect(isCountConfirmed(11, "12")).toBe(false);
    expect(isCountConfirmed(11, "eleven")).toBe(false);
  });

  it("count > 10: true when typed value (trimmed) matches", () => {
    expect(isCountConfirmed(11, "11")).toBe(true);
    expect(isCountConfirmed(11, "  11  ")).toBe(true);
    expect(isCountConfirmed(20, "20")).toBe(true);
  });
});

describe("TypedCountConfirm component", () => {
  it("renders nothing when count ≤ 10", () => {
    const { container } = render(
      <TypedCountConfirm count={10} typed="" onChange={vi.fn()} />,
    );
    expect(container.firstChild).toBeNull();
  });

  it("renders the input when count > 10", () => {
    render(
      <TypedCountConfirm count={11} typed="" onChange={vi.fn()} />,
    );
    expect(screen.getByTestId("typed-count-input")).toBeInTheDocument();
  });

  it("label contains the count", () => {
    render(
      <TypedCountConfirm count={15} typed="" onChange={vi.fn()} />,
    );
    expect(screen.getByText(/Type 15 to confirm/)).toBeInTheDocument();
  });

  it("calls onChange when the user types", () => {
    const onChange = vi.fn();
    render(
      <TypedCountConfirm count={11} typed="" onChange={onChange} />,
    );
    fireEvent.change(screen.getByTestId("typed-count-input"), { target: { value: "11" } });
    expect(onChange).toHaveBeenCalledWith("11");
  });

  it("input id matches FormField controlId so the label is announced by screenreaders (S1)", () => {
    // Fails on current code: input has no id attribute.
    render(<TypedCountConfirm count={11} typed="" onChange={vi.fn()} />);
    expect(screen.getByTestId("typed-count-input")).toHaveAttribute("id", "typed-count-input");
  });
});

// ─── Surface: GroundBookGroupDialog inside FleetHealthGroupCard ───────────────
// Uses the paged mode (groupDecisions + callbacks). The dialog opens on Approve.
// Expects: 11-car group → field visible, confirm button disabled.
//          10-car group → no field, confirm button enabled.
//          11-car group, wrong typed → confirm still disabled.

vi.mock("../actionQueueApi", () => ({
  approveItem: vi.fn(),
  approveGroundAndBook: vi.fn(),
  declineItem: vi.fn(),
  QueueApiError: class QueueApiError extends Error {
    constructor(readonly status: number, readonly code: string) { super(code); }
  },
}));

import type { QueueItem, PairedBooking, GroupDecision } from "../actionQueueApi";
import { FleetHealthGroupCard } from "../FleetHealthGroupCard";

function makeGndItem(id: string, willBook: boolean): QueueItem {
  const pb: PairedBooking = { findingId: `bkg-${id}`, dealerId: "DLR-1", willBook, reason: null };
  return {
    findingId: id, agentId: "agent-fi-fleet-health", findingKind: "fleet.health.service",
    feature: "fleet-health", severity: "p0", confidence: "low",
    headline: `Ground ${id}`, detail: null, computedAt: "2026-11-05T05:00:00Z",
    expiresAt: null, agentVersion: "1.0.0", vin: `VIN${id}`, location: null,
    recommendedAction: {
      actionKind: "ground_vehicle", targetSystem: "cms",
      parameters: { vehicle_vin: `VIN${id}`, fault_codes: ["P0AA6"] },
      estimatedValueUsd: null, estimatedValueBasis: null,
    },
    informational: false, autoApprovable: false, operatorRequiredReason: null,
    disclosureTxt: null, evidence: [], evidenceTotal: 0,
    queueStatus: "pending", statusReason: null, errorStatus: null, decision: null,
    pairedBooking: pb,
  };
}

function mkDecisions(ids: string[]): ReadonlyMap<string, GroupDecision> {
  return new Map(ids.map((id) => [id, { status: "done" as const, queueStatus: "approved" as const }]));
}

describe("FleetHealthGroupCard paged: typed count gate", () => {
  const noop = vi.fn();

  function renderPaged(items: QueueItem[], doneIds: string[] = []) {
    render(
      <FleetHealthGroupCard
        items={items}
        canWrite
        onUpdated={noop}
        groupDecisions={mkDecisions(doneIds)}
        bookingOutcomes={new Map()}
        onMemberRunning={noop}
        onMemberDone={noop}
        onMemberError={noop}
      />,
    );
  }

  it("11-car group: confirm button disabled until count is typed", () => {
    const items = Array.from({ length: 11 }, (_, i) => makeGndItem(`g${i}`, true));
    renderPaged(items);
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    const dialog = screen.getByRole("dialog");
    const confirmBtn = within(dialog).getByTestId("fh-group-confirm-btn");
    // RED: currently no typed-count gate → button will be enabled → this assertion fails.
    expect(confirmBtn).toBeDisabled();
  });

  it("11-car group: typing wrong count keeps confirm disabled", () => {
    const items = Array.from({ length: 11 }, (_, i) => makeGndItem(`g${i}`, true));
    renderPaged(items);
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    const dialog = screen.getByRole("dialog");
    fireEvent.change(within(dialog).getByTestId("typed-count-input"), { target: { value: "10" } });
    expect(within(dialog).getByTestId("fh-group-confirm-btn")).toBeDisabled();
  });

  it("11-car group: typing correct count enables confirm", () => {
    const items = Array.from({ length: 11 }, (_, i) => makeGndItem(`g${i}`, true));
    renderPaged(items);
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    const dialog = screen.getByRole("dialog");
    fireEvent.change(within(dialog).getByTestId("typed-count-input"), { target: { value: "11" } });
    expect(within(dialog).getByTestId("fh-group-confirm-btn")).not.toBeDisabled();
  });

  it("10-car group: no typed-count field, confirm button enabled", () => {
    const items = Array.from({ length: 10 }, (_, i) => makeGndItem(`g${i}`, true));
    renderPaged(items);
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    const dialog = screen.getByRole("dialog");
    // RED: currently no gate, so the field is absent (this assertion passes); but we also
    // check the button is enabled (also passes today).  Both must hold after implementation.
    expect(within(dialog).queryByTestId("typed-count-input")).toBeNull();
    expect(within(dialog).getByTestId("fh-group-confirm-btn")).not.toBeDisabled();
  });
});

// ─── Surface: FleetHealthGroupCard, booking-only group (architect, prompt 272) ──
// A booking group approves without the ground-and-book dialog; over 10 cars it must
// still ask for the typed count.

import { approveItem as _approveItemMock } from "../actionQueueApi";

function makeBookItem(id: string): QueueItem {
  const base = makeGndItem(id, false);
  return {
    ...base,
    headline: `Book ${id}`,
    pairedBooking: undefined,
    recommendedAction: {
      actionKind: "book_fleet_service", targetSystem: "dms",
      parameters: { vehicle_vin: `VIN${id}`, needs: [{ need_id: "fault:P0AA6" }] },
      estimatedValueUsd: null, estimatedValueBasis: null,
    },
  } as QueueItem;
}

describe("FleetHealthGroupCard paged: booking group typed count", () => {
  const noop = () => undefined;
  function renderBook(n: number) {
    const items = Array.from({ length: n }, (_, i) => makeBookItem(`b${i}`));
    render(
      <FleetHealthGroupCard
        items={items}
        canWrite
        onUpdated={noop}
        groupDecisions={mkDecisions([])}
        bookingOutcomes={new Map()}
        onMemberRunning={noop}
        onMemberDone={noop}
        onMemberError={noop}
      />,
    );
  }

  it("11 bookings: approve opens the count dialog; confirm waits for 11", () => {
    vi.mocked(_approveItemMock).mockClear();
    renderBook(11);
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByTestId("fh-group-count-sentence").textContent)
      .toBe("This books service for 11 cars, one approval each.");
    const btn = within(dialog).getByTestId("fh-group-count-confirm-btn");
    expect(btn).toBeDisabled();
    fireEvent.change(within(dialog).getByTestId("typed-count-input"), { target: { value: "10" } });
    expect(btn).toBeDisabled();
    fireEvent.change(within(dialog).getByTestId("typed-count-input"), { target: { value: " 11 " } });
    expect(btn).not.toBeDisabled();
    expect(vi.mocked(_approveItemMock)).not.toHaveBeenCalled();
  });

  it("10 bookings: approve sends at once, no dialog", () => {
    vi.mocked(_approveItemMock).mockClear();
    vi.mocked(_approveItemMock).mockResolvedValue({ item: { ...makeBookItem("b0"), queueStatus: "approved" } } as never);
    renderBook(10);
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(vi.mocked(_approveItemMock)).toHaveBeenCalled();
  });
});

// ─── V1: view=full FleetHealthGroupCard booking group over 10 must show count dialog ───
// The V1 mutant drops `|| pendingItems.length > 10` from the view=full onClick so a
// booking group of 11 approves without a dialog. This test pins the gate.

describe("FleetHealthGroupCard view=full: booking group > 10 shows count dialog (pins V1)", () => {
  it("11-item booking group: Approve button opens BookGroupCountDialog, not direct approve (V1 guard)", () => {
    // V1 mutant: `onClick={() => isGroundingGroup ? setShowGroupConfirm(true) : void runApproveLocal()}`.
    // With V1: clicking Approve on a booking group calls runApproveLocal() → approveItem fires → no dialog.
    // Fix (current code correct): `onClick={() => (isGroundingGroup || pendingItems.length > 10) ? ...`
    //   → dialog appears, approveItem not called yet.
    vi.mocked(_approveItemMock).mockClear();
    const items = Array.from({ length: 11 }, (_, i) => makeBookItem(`vf${i}`));
    render(
      <FleetHealthGroupCard
        items={items}
        canWrite
        onUpdated={() => undefined}
        // No groupDecisions — view=full path.
      />,
    );
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    // With V1 mutant: no dialog, approveItem called → next assertion fails.
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(vi.mocked(_approveItemMock)).not.toHaveBeenCalled();
  });
});

// ─── Surface: RecallServerGroupCard ──────────────────────────────────────────
// 11 pending members → "Approve all vehicles" disabled until count typed.
// 10 pending members → no field, button enabled.

vi.mock("../RecallDealerPicker", () => ({
  RecallDealerPicker: ({ onConfirm, onCancel }: { onConfirm: (d: string) => void; onCancel?: () => void }) => (
    <>
      <button data-testid="picker-confirm" onClick={() => onConfirm("DLR-TEST")}>Pick dealer</button>
      <button data-testid="picker-cancel" onClick={() => onCancel?.()}>Cancel</button>
    </>
  ),
}));

import { RecallServerGroupCard } from "../RecallGroupApprove";
import type { RecallBookingGroup } from "../actionQueueApi";

function makeRecallGroup(n: number): RecallBookingGroup {
  const members = Array.from({ length: n }, (_, i) => ({
    findingId: `rf-${i}`,
    vin: `VIN${i}` as string | null,
    headline: `Recall ${i}`,
    item: null as string | null,
  }));
  return {
    groupType: "recall_booking" as const,
    campaignId: "MRD-2026-001",
    dealerId: "DLR-EAST-01",
    vins: members.map((m) => m.vin as string),
    vehicleCount: n,
    memberIds: members.map((m) => m.findingId),
    members,
    disclosureTxt: [],
  };
}

describe("RecallServerGroupCard: typed count gate", () => {
  const noop = vi.fn();
  const emptyDecisions: ReadonlyMap<string, GroupDecision> = new Map();

  function makeRecallGroupMultiMember(vins: number, membersPerVin: number): RecallBookingGroup {
    const vinList = Array.from({ length: vins }, (_, v) => `VIN${v}`);
    const members = vinList.flatMap((vin, v) =>
      Array.from({ length: membersPerVin }, (_, m) => ({
        findingId: `rf-${v}-${m}`,
        vin: vin as string | null,
        headline: `Recall VIN${v} M${m}`,
        item: null as string | null,
      })),
    );
    return {
      groupType: "recall_booking" as const,
      campaignId: "MRD-2026-001",
      dealerId: "DLR-EAST-01",
      vins: vinList,
      vehicleCount: vins,
      memberIds: members.map((m) => m.findingId),
      members,
      disclosureTxt: [],
    };
  }

  it("11-member group: approve button disabled until count typed", () => {
    render(
      <RecallServerGroupCard
        group={makeRecallGroup(11)}
        canWrite
        dealerOptions={[]}
        groupDecisions={emptyDecisions}
        onMemberRunning={noop}
        onMemberDone={noop}
        onMemberError={noop}
      />,
    );
    // RED: currently no typed-count gate → button enabled → this fails.
    expect(screen.getByTestId("recall-group-approve-btn")).toBeDisabled();
  });

  it("review c2 W (N3): cancelling the picker clears the typed count", () => {
    render(
      <RecallServerGroupCard
        group={makeRecallGroup(11)}
        canWrite
        dealerOptions={[]}
        groupDecisions={emptyDecisions}
        onMemberRunning={noop}
        onMemberDone={noop}
        onMemberError={noop}
      />,
    );
    fireEvent.change(screen.getByTestId("typed-count-input"), { target: { value: "11" } });
    fireEvent.click(screen.getByTestId("recall-group-approve-btn"));
    fireEvent.click(screen.getByTestId("picker-cancel"));
    expect((screen.getByTestId("typed-count-input") as HTMLInputElement).value).toBe("");
    expect(screen.getByTestId("recall-group-approve-btn")).toBeDisabled();
  });

  it("review c2 W: after a run the typed count is cleared", async () => {
    render(
      <RecallServerGroupCard
        group={makeRecallGroup(12)}
        canWrite
        dealerOptions={[]}
        groupDecisions={emptyDecisions}
        onMemberRunning={noop}
        onMemberDone={noop}
        onMemberError={noop}
      />,
    );
    fireEvent.change(screen.getByTestId("typed-count-input"), { target: { value: "12" } });
    fireEvent.click(screen.getByTestId("recall-group-approve-btn"));
    fireEvent.click(screen.getByTestId("picker-confirm"));
    await waitFor(() => {
      const input = screen.queryByTestId("typed-count-input") as HTMLInputElement | null;
      expect(input === null || input.value === "").toBe(true);
      expect(screen.queryByTestId("picker-confirm")).toBeNull();
    });
  });

  it("11-member group: wrong count keeps button disabled", () => {
    render(
      <RecallServerGroupCard
        group={makeRecallGroup(11)}
        canWrite
        dealerOptions={[]}
        groupDecisions={emptyDecisions}
        onMemberRunning={noop}
        onMemberDone={noop}
        onMemberError={noop}
      />,
    );
    const input = screen.getByTestId("typed-count-input");
    fireEvent.change(input, { target: { value: "10" } });
    expect(screen.getByTestId("recall-group-approve-btn")).toBeDisabled();
  });

  it("11-member group: correct count enables button", () => {
    render(
      <RecallServerGroupCard
        group={makeRecallGroup(11)}
        canWrite
        dealerOptions={[]}
        groupDecisions={emptyDecisions}
        onMemberRunning={noop}
        onMemberDone={noop}
        onMemberError={noop}
      />,
    );
    fireEvent.change(screen.getByTestId("typed-count-input"), { target: { value: "11" } });
    expect(screen.getByTestId("recall-group-approve-btn")).not.toBeDisabled();
  });

  it("10-member group: no field, button enabled", () => {
    render(
      <RecallServerGroupCard
        group={makeRecallGroup(10)}
        canWrite
        dealerOptions={[]}
        groupDecisions={emptyDecisions}
        onMemberRunning={noop}
        onMemberDone={noop}
        onMemberError={noop}
      />,
    );
    expect(screen.queryByTestId("typed-count-input")).toBeNull();
    expect(screen.getByTestId("recall-group-approve-btn")).not.toBeDisabled();
  });

  it("W2: 6 VINs × 2 members (12 total): gate uses VIN count (6), no field, button enabled", () => {
    // Fails on current code: pendingMembers.length=12 > 10 → typed field visible, button disabled.
    // Fix: displayCount=6 ≤ 10 → no field, button enabled.
    render(
      <RecallServerGroupCard
        group={makeRecallGroupMultiMember(6, 2)}
        canWrite
        dealerOptions={[]}
        groupDecisions={emptyDecisions}
        onMemberRunning={noop}
        onMemberDone={noop}
        onMemberError={noop}
      />,
    );
    expect(screen.queryByTestId("typed-count-input")).toBeNull();
    expect(screen.getByTestId("recall-group-approve-btn")).not.toBeDisabled();
  });
});

// ─── Surface: TileApproveModal ────────────────────────────────────────────────
// 11 IDs → confirm button disabled until count typed.
// 10 IDs → no field, button enabled.

vi.mock("../../../fleet-intelligence/overview/tileApprove", () => ({
  approveForTile: vi.fn().mockResolvedValue(undefined),
  checkApproved: vi.fn((x: unknown) => x),
  runTileApprovals: vi.fn().mockResolvedValue(new Map()),
  TILE_CONCURRENCY: 4,
  tileMemberIds: (r: { id?: string }) => [r.id ?? "x"],
}));
vi.mock("../actionQueueApi", () => ({
  approveItem: vi.fn(),
  approveGroundAndBook: vi.fn(),
  declineItem: vi.fn(),
  QueueApiError: class extends Error {
    constructor(readonly status: number, readonly code: string) { super(code); }
  },
  wantsGroundAndBook: vi.fn(() => false),
}));

import { TileApproveModal } from "../../overview/TileApproveModal";
import type { QueueItem as TileQueueItem } from "../../overview/overviewTypes";

function makeTileRows(n: number): TileQueueItem[] {
  return Array.from({ length: n }, (_, i) => ({
    id: `tile-${i}`,
    priority: "High" as const,
    feature: "fleet-health" as const,
    agent: "agent-fi-fleet-health",
    recommendation: "Ground",
    fleet: "Fleet A",
    estimated_value_usd: null,
    value_kind: null,
    operator_required_reason: null,
    computed_at: "2026-11-05T05:00:00Z",
    evidence: [],
    agent_version: "1.0.0",
    fleet_id: "fleet-1" as string | null,
    vin: `VIN${i}` as string | null,
    action_kind: "ground_vehicle" as string | null,
    disclosure: null,
    paired_booking: undefined,
    group: null,
  }));
}

describe("TileApproveModal: typed count gate", () => {
  it("11-row modal: confirm button disabled until count typed", () => {
    render(
      <TileApproveModal
        visible
        rows={makeTileRows(11)}
        getFleetLabel={() => "Fleet A"}
        onCancel={vi.fn()}
        onClose={vi.fn()}
        onRunComplete={vi.fn()}
      />,
    );
    // RED: currently no typed-count gate → button enabled → this fails.
    expect(screen.getByTestId("aq-approve-confirm")).toBeDisabled();
  });

  it("11-row modal: wrong count keeps confirm disabled", () => {
    render(
      <TileApproveModal
        visible
        rows={makeTileRows(11)}
        getFleetLabel={() => "Fleet A"}
        onCancel={vi.fn()}
        onClose={vi.fn()}
        onRunComplete={vi.fn()}
      />,
    );
    fireEvent.change(screen.getByTestId("typed-count-input"), { target: { value: "10" } });
    expect(screen.getByTestId("aq-approve-confirm")).toBeDisabled();
  });

  it("11-row modal: correct count enables confirm", () => {
    render(
      <TileApproveModal
        visible
        rows={makeTileRows(11)}
        getFleetLabel={() => "Fleet A"}
        onCancel={vi.fn()}
        onClose={vi.fn()}
        onRunComplete={vi.fn()}
      />,
    );
    fireEvent.change(screen.getByTestId("typed-count-input"), { target: { value: "11" } });
    expect(screen.getByTestId("aq-approve-confirm")).not.toBeDisabled();
  });

  it("10-row modal: no field, confirm button enabled", () => {
    render(
      <TileApproveModal
        visible
        rows={makeTileRows(10)}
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
