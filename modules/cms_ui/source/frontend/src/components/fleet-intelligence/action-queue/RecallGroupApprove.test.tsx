// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for RecallGroupApprove — campaign-group batch approval.
// Properties verified:
//   N ticked items → N approve calls, each with correct findingId and { dealer_id }.
//   Second of three refused → third still sent; refusal shown on item 2.
//   No vehicle_vin or recall_id in any approve body.
import React from "react";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

// ─── Module mocks ─────────────────────────────────────────────────────────────

vi.mock("./RecallDealerPicker", () => ({
  RecallDealerPicker: ({ onConfirm }: { onConfirm: (d: string) => void }) => (
    <button data-testid="picker-confirm" onClick={() => onConfirm("DLR-TEST")}>Pick dealer</button>
  ),
}));

vi.mock("./actionQueueApi", () => ({
  approveItem: vi.fn(),
  QueueApiError: class extends Error {
    constructor(readonly status: number, readonly code: string) { super(code); }
  },
}));

vi.mock("./labels", () => ({ errorSentence: () => "The dealer refused the request." }));

// Checkbox: minimal native toggle so fireEvent.click on label text triggers toggle.
vi.mock("@cloudscape-design/components", async (importOriginal) => {
  const mod = await importOriginal<typeof import("@cloudscape-design/components")>();
  return {
    ...mod,
    Checkbox: ({ onChange, children, disabled }: {
      onChange: () => void; children?: React.ReactNode; disabled?: boolean;
    }) => <span onClick={disabled ? undefined : onChange}>{children}</span>,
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

const ITEMS = ["F-1", "F-2", "F-3"].map(makeItem);

beforeEach(() => { mockApprove.mockReset(); onApproved.mockReset(); });


async function tickAndApprove(...ids: string[]) {
  for (const id of ids) fireEvent.click(screen.getByText(`Vehicle ${id}`));
  fireEvent.click(screen.getByTestId("group-approve-btn"));
  fireEvent.click(screen.getByTestId("picker-confirm"));
}

describe("RecallGroupApprove", () => {
  it("N ticked items → N approve calls each with correct findingId and dealer_id", async () => {
    mockApprove.mockResolvedValue({ item: { ...makeItem("x"), queueStatus: "approved" as const } });
    render(<RecallGroupApprove items={ITEMS} groupLabel="MRD-2026-001 — brake" onApproved={onApproved} />);
    await tickAndApprove("F-1", "F-3");
    await waitFor(() => expect(mockApprove).toHaveBeenCalledTimes(2));
    expect(mockApprove).toHaveBeenCalledWith("F-1", { dealer_id: "DLR-TEST" });
    expect(mockApprove).toHaveBeenCalledWith("F-3", { dealer_id: "DLR-TEST" });
  });

  it("second of three refused → third still sent and refusal shown on item 2", async () => {
    const { QueueApiError } = await import("./actionQueueApi");
    mockApprove
      .mockResolvedValueOnce({ item: makeItem("F-1") })
      .mockRejectedValueOnce(new QueueApiError(422, "refused"))
      .mockResolvedValueOnce({ item: makeItem("F-3") });
    render(<RecallGroupApprove items={ITEMS} groupLabel="g" onApproved={onApproved} />);
    await tickAndApprove("F-1", "F-2", "F-3");
    await waitFor(() => expect(mockApprove).toHaveBeenCalledTimes(3));
    expect(await screen.findByTestId("group-err-F-2")).toBeInTheDocument();
    expect(mockApprove).toHaveBeenCalledWith("F-3", { dealer_id: "DLR-TEST" });
    // Confirmed: third call reached despite second failing.
  });

  it("no vehicle_vin or recall_id in any approve body", async () => {
    mockApprove.mockResolvedValue({ item: makeItem("F-1") });
    render(<RecallGroupApprove items={[makeItem("F-1"), makeItem("F-2")]} groupLabel="g" onApproved={onApproved} />);
    await tickAndApprove("F-1");
    await waitFor(() => expect(mockApprove).toHaveBeenCalled());
    for (const [, body] of (mockApprove.mock.calls as [string, Record<string, unknown>][])) {
      expect(body).not.toHaveProperty("vehicle_vin");
      expect(body).not.toHaveProperty("recall_id");
    }
  });
});
