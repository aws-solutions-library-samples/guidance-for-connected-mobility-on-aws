// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec 2026-10-30-fi-queue-tile-approve, Fix Group 1 F1.1 (issue 2026-10-30-fi-tile-approve-200-not-approved):
// an approve answered 200 is approved only when its item says so. AVX answers 200 with the stored Action
// also when a guardrail blocked it or the target refused or failed it.

import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../action-queue/actionQueueApi", async (importOriginal) => {
  const real = await importOriginal<typeof import("../../action-queue/actionQueueApi")>();
  return { ...real, approveItem: vi.fn() };
});

import { approveItem, NO_REASON, type QueueStatus } from "../../action-queue/actionQueueApi";
import {
  APPROVED_STATUSES,
  approveForTile,
  checkApproved,
  NotApprovedError,
  runTileApprovals,
} from "../tileApprove";

const mockApprove = vi.mocked(approveItem);

/** Every QueueStatus value (actionQueueApi.ts); the classifier must decide each one. */
const ALL_STATUSES: QueueStatus[] = [
  "pending", "expired", "rejected", "blocked", "refused", "failed", "executed",
  "stalled", "approved", "overridden", "auto_approved", "cancelled", "unknown",
];
const GOES_THROUGH = new Set(["approved", "overridden", "auto_approved", "executed", "stalled"]);

const answer = (queueStatus: string, statusReason: string | null = null) =>
  ({ item: { findingId: "F1", queueStatus, statusReason }, decision: { status: "x" } }) as never;

beforeEach(() => mockApprove.mockReset());

describe("checkApproved", () => {
  it("the approved set is exactly the statuses where the approval went through", () => {
    expect(new Set(APPROVED_STATUSES)).toEqual(GOES_THROUGH);
  });

  for (const status of ALL_STATUSES) {
    it(`${status}: ${GOES_THROUGH.has(status) ? "approved" : "not approved"}`, () => {
      if (GOES_THROUGH.has(status)) {
        expect(checkApproved(answer(status))).toEqual(answer(status));
      } else {
        expect(() => checkApproved(answer(status, `Reason for ${status}.`))).toThrow(NotApprovedError);
        expect(() => checkApproved(answer(status, `Reason for ${status}.`))).toThrow(`Reason for ${status}.`);
      }
    });
  }

  it("a blocked answer without a reason says AVX recorded none", () => {
    expect(() => checkApproved(answer("blocked", null))).toThrow(NO_REASON);
    expect(() => checkApproved(answer("blocked", "  "))).toThrow(NO_REASON);
  });

  it("an answer with no item or no status is not approved", () => {
    expect(() => checkApproved({} as never)).toThrow(NotApprovedError);
    expect(() => checkApproved({ item: {} } as never)).toThrow(NotApprovedError);
  });
});

describe("approveForTile through the runner", () => {
  it("a blocked 200 is a failed row with the answer's reason; an approved 200 is approved", async () => {
    mockApprove.mockImplementation(async (id: string) =>
      id === "F-BLOCK" ? answer("blocked", "Grounding a vehicle needs a fleet operator.") : answer("approved"));
    const out = await runTileApprovals(["F-OK", "F-BLOCK"], approveForTile);
    expect(out.get("F-OK")).toEqual({ status: "approved" });
    expect(out.get("F-BLOCK")).toEqual({
      status: "failed", message: "Blocked: Grounding a vehicle needs a fleet operator.", answered: true,
    });
    expect(mockApprove.mock.calls).toEqual([["F-OK"], ["F-BLOCK"]]);
  });

  it("refused and failed answers are failed rows too", async () => {
    mockApprove.mockImplementation(async (id: string) => answer(id === "F-R" ? "refused" : "failed", `${id} said no.`));
    const out = await runTileApprovals(["F-R", "F-F"], approveForTile);
    expect(out.get("F-R")).toEqual({ status: "failed", message: "Refused: F-R said no.", answered: true });
    expect(out.get("F-F")).toEqual({ status: "failed", message: "Failed: F-F said no.", answered: true });
  });

  // "A request that failed outright is not answered" is pinned at the tile (a rejected approveItem under
  // vitest 4.0.6 reports its rejection as the test's error when the test ends right after it; see
  // decisions.md ~22:30Z): FleetIntelligenceOverview.tileApprove.test.tsx "a run where every row failed
  // does not re-read the tile".
  it("each not-approved status carries the screens' word before the reason", () => {
    const words: Record<string, string> = {
      pending: "Waiting for a decision", blocked: "Blocked", refused: "Refused", failed: "Failed",
      expired: "Expired", rejected: "Declined", cancelled: "Cancelled", unknown: "Status not recognised",
    };
    for (const [status, word] of Object.entries(words)) {
      expect(() => checkApproved(answer(status, "Why."))).toThrow(`${word}: Why.`);
    }
    expect(() => checkApproved(answer("something-new", "Why."))).toThrow("Status not recognised: Why.");
  });
});
