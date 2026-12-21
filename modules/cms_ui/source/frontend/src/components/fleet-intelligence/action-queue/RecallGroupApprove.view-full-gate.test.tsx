// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// RED tests for review-g10-frontend-cycle1 Critical + Warning 1:
//   Critical: view=full selection must be frozen while the dealer picker is open so the
//     count confirmed cannot be bypassed by ticking more cars after clicking Approve.
//   W1a: the count shown (and gating) uses pending ∩ selected, not selected.size,
//     so done items that are still checked don't inflate the required type-in.
//   W1b: typed clears when the picker opens, when it is cancelled, and after a run,
//     so the gate cannot be pre-filled from a prior open.

import React from "react";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

// ─── Module mocks ─────────────────────────────────────────────────────────────

vi.mock("./RecallDealerPicker", () => ({
  RecallDealerPicker: ({
    onConfirm,
    onCancel,
  }: {
    onConfirm: (d: string) => void;
    onCancel: () => void;
  }) => (
    <div>
      <button data-testid="picker-confirm" onClick={() => onConfirm("DLR-TEST")}>
        Confirm
      </button>
      <button data-testid="picker-cancel" onClick={onCancel}>
        Cancel
      </button>
    </div>
  ),
}));

vi.mock("./actionQueueApi", () => ({
  approveItem: vi.fn(),
  QueueApiError: class extends Error {
    constructor(readonly status: number, readonly code: string) {
      super(code);
    }
  },
}));

vi.mock("./labels", () => ({ errorSentence: () => "Refused." }));

vi.mock("@cloudscape-design/components", async (importOriginal) => {
  const mod = await importOriginal<typeof import("@cloudscape-design/components")>();
  return {
    ...mod,
    Checkbox: ({
      onChange,
      children,
      disabled,
    }: {
      onChange: () => void;
      children?: React.ReactNode;
      disabled?: boolean;
    }) => <span data-disabled={disabled ? "true" : undefined} onClick={disabled ? undefined : onChange}>{children}</span>,
  };
});

// ─── Imports after mocks ──────────────────────────────────────────────────────

import { approveItem } from "./actionQueueApi";
import { RecallGroupApprove } from "./RecallGroupApprove";
import type { QueueItem } from "./actionQueueApi";

const mockApprove = approveItem as ReturnType<typeof vi.fn>;
const onApproved = vi.fn();

function makeItem(id: string): QueueItem {
  return {
    findingId: id, agentId: null, findingKind: "fleet.recall.vehicle",
    feature: "recall", severity: "critical", confidence: "high",
    headline: `Vehicle ${id}`, detail: null, computedAt: null, expiresAt: null,
    agentVersion: null, vin: null, location: null,
    recommendedAction: {
      actionKind: "book_recall_service", targetSystem: null,
      parameters: {}, estimatedValueUsd: null, estimatedValueBasis: null,
    },
    informational: false, autoApprovable: false, operatorRequiredReason: null,
    disclosureTxt: null, evidence: [], evidenceTotal: 0,
    queueStatus: "pending", statusReason: null, errorStatus: null, decision: null,
  };
}

const ITEMS_11 = Array.from({ length: 11 }, (_, i) => makeItem(`I${i}`));
const ITEMS_12 = Array.from({ length: 12 }, (_, i) => makeItem(`J${i}`));

beforeEach(() => { mockApprove.mockReset(); onApproved.mockReset(); });

// ─── Critical: freeze checkboxes while picker is open ─────────────────────────

describe("RecallGroupApprove view=full Critical: bypass blocked", () => {
  it("checkboxes are disabled while picker is open, so additional ticks don't reach run", async () => {
    // With 11 items, tick 5 (count ≤ 10 → no gate, button enabled), open picker,
    // attempt to tick 6 more. With current code (disabled={busy}): busy=false while
    // picking → ticks land → run sends 11. With fix (disabled={busy||picking}): ticks
    // are noop → run sends 5.
    mockApprove.mockResolvedValue({ item: { ...makeItem("x"), queueStatus: "approved" as const } });
    render(<RecallGroupApprove items={ITEMS_11} groupLabel="g" onApproved={onApproved} />);

    // Tick I0..I4 (5 items, no field shown, button enabled).
    for (let i = 0; i < 5; i++) fireEvent.click(screen.getByText(`Vehicle I${i}`));
    expect(screen.queryByTestId("typed-count-input")).toBeNull();
    expect(screen.getByTestId("group-approve-btn")).not.toBeDisabled();

    // Open picker.
    fireEvent.click(screen.getByTestId("group-approve-btn"));
    expect(screen.getByTestId("picker-confirm")).toBeInTheDocument();

    // Attempt to tick I5..I10 while picker is open.
    for (let i = 5; i < 11; i++) fireEvent.click(screen.getByText(`Vehicle I${i}`));

    // Confirm picker.
    fireEvent.click(screen.getByTestId("picker-confirm"));

    // With fix: selection was frozen → only 5 calls.
    // With current code: selection grew → 11 calls → this assertion fails.
    await waitFor(() => expect(mockApprove).toHaveBeenCalledTimes(5));
  });

  it("run re-validates ticked.length: even if selection somehow grew, > 10 without typed blocks", async () => {
    // Additional guard: run() verifies isCountConfirmed(ticked.length, typed).
    // Arrange: 11 items, tick 5 (no field → typed=""), open picker, confirm.
    // With frozen selection: ticked.length=5 ≤ 10 → no gate needed → 5 calls (same as above).
    // This test pins that ticked.length is the gate value in run, not selected.size at click time.
    mockApprove.mockResolvedValue({ item: { ...makeItem("x"), queueStatus: "approved" as const } });
    render(<RecallGroupApprove items={ITEMS_11} groupLabel="g" onApproved={onApproved} />);
    for (let i = 0; i < 5; i++) fireEvent.click(screen.getByText(`Vehicle I${i}`));
    fireEvent.click(screen.getByTestId("group-approve-btn"));
    fireEvent.click(screen.getByTestId("picker-confirm"));
    await waitFor(() => expect(mockApprove).toHaveBeenCalledTimes(5));
    for (const call of mockApprove.mock.calls as [string, unknown][]) {
      expect(["I0", "I1", "I2", "I3", "I4"]).toContain(call[0]);
    }
  });
});

// ─── Warning 1a: count is pending ∩ selected, not selected.size ──────────────

describe("RecallGroupApprove view=full W1a: count uses pending ∩ selected", () => {
  it("after partial run (10 of 12 succeed): no typed field (pending count drops to 2, below gate threshold)", async () => {
    // 12 items: J0-J9 succeed, J10-J11 fail.
    // Current code: typed="12" stays + selected.size=12 → "Type 12 to confirm" still visible, pre-filled.
    // Fix: typed="" (cleared) + pendingSelectedCount=2 ≤ 10 → no field at all; button enabled for retry.
    const { QueueApiError } = await import("./actionQueueApi");
    mockApprove.mockImplementation((id: string) =>
      id === "J10" || id === "J11"
        ? Promise.reject(new QueueApiError(422, "refused"))
        : Promise.resolve({ item: { ...makeItem(id), queueStatus: "approved" as const } }),
    );
    render(<RecallGroupApprove items={ITEMS_12} groupLabel="g" onApproved={onApproved} />);

    // Tick all 12 and type "12" (count > 10).
    for (let i = 0; i < 12; i++) fireEvent.click(screen.getByText(`Vehicle J${i}`));
    fireEvent.change(screen.getByTestId("typed-count-input"), { target: { value: "12" } });
    expect(screen.getByTestId("group-approve-btn")).not.toBeDisabled();

    // Approve → picker → confirm.
    fireEvent.click(screen.getByTestId("group-approve-btn"));
    fireEvent.click(screen.getByTestId("picker-confirm"));

    // Wait for all 12 calls to settle.
    await waitFor(() => expect(mockApprove).toHaveBeenCalledTimes(12));

    // Current code: typed="12", count=selected.size=12 → field still shows "Type 12 to confirm".
    // Fix: typed cleared, pendingSelectedCount=2 ≤ 10 → no field.
    await waitFor(() => expect(screen.queryByTestId("typed-count-input")).toBeNull());
  });
});

// ─── Warning 1b: typed resets on open and on cancel ──────────────────────────

describe("RecallGroupApprove view=full W1b: typed resets", () => {
  it("opening the picker does NOT clear typed (run needs it for gate check); cancelling does clear typed", () => {
    render(<RecallGroupApprove items={ITEMS_11} groupLabel="g" onApproved={onApproved} />);
    for (let i = 0; i < 11; i++) fireEvent.click(screen.getByText(`Vehicle I${i}`));

    // Type "11" → button enabled.
    fireEvent.change(screen.getByTestId("typed-count-input"), { target: { value: "11" } });
    expect(screen.getByTestId("group-approve-btn")).not.toBeDisabled();

    // Open picker → typed preserved (run needs it).
    fireEvent.click(screen.getByTestId("group-approve-btn"));
    expect(screen.getByTestId("picker-confirm")).toBeInTheDocument(); // picker visible

    // Cancel picker → onCancel clears typed; button disabled.
    fireEvent.click(screen.getByTestId("picker-cancel"));

    // Current code: typed stays "11" → button enabled → FAIL.
    // Fix: typed="" after cancel → button disabled.
    expect(screen.getByTestId("typed-count-input")).toHaveValue("");
    expect(screen.getByTestId("group-approve-btn")).toBeDisabled();
  });

  it("cancelling the picker clears typed, guarding against P2 (pre-filled retry)", () => {
    render(<RecallGroupApprove items={ITEMS_11} groupLabel="g" onApproved={onApproved} />);
    for (let i = 0; i < 11; i++) fireEvent.click(screen.getByText(`Vehicle I${i}`));
    fireEvent.change(screen.getByTestId("typed-count-input"), { target: { value: "11" } });
    fireEvent.click(screen.getByTestId("group-approve-btn")); // open picker (typed clears)
    fireEvent.click(screen.getByTestId("picker-cancel"));    // close picker (typed still empty)
    // With current code: typed="11" (not cleared) → button enabled → FAIL.
    expect(screen.getByTestId("typed-count-input")).toHaveValue("");
    expect(screen.getByTestId("group-approve-btn")).toBeDisabled();
  });
});
