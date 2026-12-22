// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// RED tests for spec 2026-11-02-fi-ground-book-return § D9b:
// Grounding history table gains a "Service booking" column for override rows with `bookings`.
//
// RED until:
//   1. GroundingHistoryEntry in vehicleDetailTypes.ts gains the optional `bookings` field.
//   2. GroundingHistorySection in ServiceRecallsTab.tsx renders the column.

import React from "react";
import { render, screen, within } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";

vi.mock("../../../../../utils/authFetch", () => ({
  authFetch: vi.fn().mockResolvedValue({
    ok: true,
    json: () => Promise.resolve({ serviceRecords: [], dataSource: "live", cacheOnlyCount: 0 }),
  }),
}));
vi.mock("../../../../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com/",
  getRuntimeConfig: () => ({ apiEndpoint: "https://api.example.com/", dmsUiOrigin: "https://dms.example.com" }),
}));

import { GroundingHistorySection } from "../ServiceRecallsTab";
import type { VehicleGrounding, GroundingHistoryEntry } from "../../vehicleDetailTypes";

function makeGrounding(history: GroundingHistoryEntry[]): VehicleGrounding {
  return { grounded: false, open: [], history };
}

/** Text of the cell in body row `row` under the column headed `header`. */
function cellText(section: HTMLElement, row: number, header: string): string {
  const headers = Array.from(section.querySelectorAll("thead th")).map((th) =>
    th.textContent?.trim(),
  );
  const col = headers.indexOf(header);
  if (col < 0) throw new Error(`no column "${header}" in ${JSON.stringify(headers)}`);
  const cells = section.querySelectorAll("tbody tr")[row].querySelectorAll("td");
  return (cells[col].textContent ?? "").trim();
}

describe("GroundingHistorySection D9b: Service booking column", () => {
  const RETURNED = "2026-11-04T23:40:00Z";
  const GROUNDED = "2026-11-04T10:00:00Z";

  it("E1: table has a 'Service booking' column", () => {
    const history: GroundingHistoryEntry[] = [
      {
        action_id: "ACT-1",
        reason: "fault",
        fault_codes: ["P0A0D"],
        grounded_at: GROUNDED,
        returned_at: RETURNED,
        returned_by_kind: "operator_override",
        override_reason: "Fault disappeared after regeneration.",
        bookings: { status: "done", cancelled: 1, kept: [] },
      },
    ];
    render(<GroundingHistorySection grounding={makeGrounding(history)} />);
    const section = screen.getByTestId("grounding-history-section");
    // RED: currently no "Service booking" column → indexOf returns -1 → cellText throws.
    const headers = Array.from(section.querySelectorAll("thead th")).map((th) =>
      th.textContent?.trim(),
    );
    expect(headers).toContain("Service booking");
  });

  it("E2: override row with 1 cancelled booking: shows '1 cancelled'", () => {
    const history: GroundingHistoryEntry[] = [
      {
        action_id: "ACT-1",
        reason: "fault",
        fault_codes: ["P0A0D"],
        grounded_at: GROUNDED,
        returned_at: RETURNED,
        returned_by_kind: "operator_override",
        override_reason: "Regenerated.",
        bookings: { status: "done", cancelled: 1, kept: [] },
      },
    ];
    render(<GroundingHistorySection grounding={makeGrounding(history)} />);
    const section = screen.getByTestId("grounding-history-section");
    // RED: column absent → throws until implementation.
    expect(cellText(section, 0, "Service booking")).toBe("1 cancelled");
  });

  it("E3: override row with 2 cancelled bookings: shows '2 cancelled'", () => {
    const history: GroundingHistoryEntry[] = [
      {
        action_id: "ACT-2",
        reason: "fault",
        fault_codes: ["P0AA6"],
        grounded_at: GROUNDED,
        returned_at: RETURNED,
        returned_by_kind: "operator_override",
        override_reason: "Gone.",
        bookings: { status: "done", cancelled: 2, kept: [] },
      },
    ];
    render(<GroundingHistorySection grounding={makeGrounding(history)} />);
    const section = screen.getByTestId("grounding-history-section");
    expect(cellText(section, 0, "Service booking")).toBe("2 cancelled");
  });

  it("E4: override row with kept booking (work_started): shows 'Kept: work started'", () => {
    const history: GroundingHistoryEntry[] = [
      {
        action_id: "ACT-3",
        reason: "fault",
        fault_codes: ["P0A0D"],
        grounded_at: GROUNDED,
        returned_at: RETURNED,
        returned_by_kind: "operator_override",
        override_reason: "Gone.",
        bookings: { status: "done", cancelled: 0, kept: [{ status: "InProgress", kept_because: "work_started" }] },
      },
    ];
    render(<GroundingHistorySection grounding={makeGrounding(history)} />);
    const section = screen.getByTestId("grounding-history-section");
    expect(cellText(section, 0, "Service booking")).toBe("Kept: work started");
  });

  it("E5: override row with failed booking check: shows 'Not checked'", () => {
    const history: GroundingHistoryEntry[] = [
      {
        action_id: "ACT-4",
        reason: "fault",
        fault_codes: ["P0A0D"],
        grounded_at: GROUNDED,
        returned_at: RETURNED,
        returned_by_kind: "operator_override",
        override_reason: "Gone.",
        bookings: { status: "failed", cancelled: 0, kept: [] },
      },
    ];
    render(<GroundingHistorySection grounding={makeGrounding(history)} />);
    const section = screen.getByTestId("grounding-history-section");
    expect(cellText(section, 0, "Service booking")).toBe("Not checked");
  });

  it("E6: override row with no bookings: 'Service booking' cell is empty (—)", () => {
    const history: GroundingHistoryEntry[] = [
      {
        action_id: "ACT-5",
        reason: "fault",
        fault_codes: ["P0A0D"],
        grounded_at: GROUNDED,
        returned_at: RETURNED,
        returned_by_kind: "operator_override",
        override_reason: "Gone.",
        // No `bookings` field.
      },
    ];
    render(<GroundingHistorySection grounding={makeGrounding(history)} />);
    const section = screen.getByTestId("grounding-history-section");
    expect(cellText(section, 0, "Service booking")).toBe("—");
  });

  it("E7: non-override row (operator return): 'Service booking' cell is empty (—)", () => {
    const history: GroundingHistoryEntry[] = [
      {
        action_id: "ACT-6",
        reason: "fault",
        fault_codes: ["P0A0D"],
        grounded_at: GROUNDED,
        returned_at: RETURNED,
        returned_by_kind: "operator",
        // No bookings, no override_reason.
      },
    ];
    render(<GroundingHistorySection grounding={makeGrounding(history)} />);
    const section = screen.getByTestId("grounding-history-section");
    expect(cellText(section, 0, "Service booking")).toBe("—");
  });

  it("E5b (architect): partial reads as cancelled; done with nothing reads 'No open booking'", () => {
    const base = {
      reason: "fault", fault_codes: ["P0A0D"], grounded_at: GROUNDED, returned_at: RETURNED,
      returned_by_kind: "operator_override", override_reason: "Gone.",
    };
    const history = [
      { ...base, action_id: "ACT-6", bookings: { status: "partial", cancelled: 1, kept: [] } },
      { ...base, action_id: "ACT-7", bookings: { status: "done", cancelled: 0, kept: [] } },
    ] as GroundingHistoryEntry[];
    render(<GroundingHistorySection grounding={makeGrounding(history)} />);
    const section = screen.getByTestId("grounding-history-section");
    expect(cellText(section, 0, "Service booking")).toBe("1 cancelled");
    expect(cellText(section, 1, "Service booking")).toBe("No open booking");
  });

  it("W3: two kept entries with distinct reasons shows count + both labels", () => {
    // Fails on current code: only first kept entry label shown → 'Kept: work started'.
    // Fix: aggregate all → 'Kept 2: work started, already closed'.
    const history: GroundingHistoryEntry[] = [
      {
        action_id: "ACT-8",
        reason: "fault", fault_codes: ["P0A0D"],
        grounded_at: GROUNDED, returned_at: RETURNED,
        returned_by_kind: "operator_override", override_reason: "Gone.",
        bookings: {
          status: "done", cancelled: 0,
          kept: [
            { status: "InProgress", kept_because: "work_started" },
            { status: "Closed", kept_because: "already_closed" },
          ],
        },
      },
    ];
    render(<GroundingHistorySection grounding={makeGrounding(history)} />);
    const section = screen.getByTestId("grounding-history-section");
    expect(cellText(section, 0, "Service booking")).toBe("Kept 2: work started, already closed");
  });

  it("S4a: null status shows '—' (not 'No open booking')", () => {
    // Fails on current code: null status falls into done branch → 'No open booking'.
    const history: GroundingHistoryEntry[] = [
      {
        action_id: "ACT-9",
        reason: "fault", fault_codes: ["P0A0D"],
        grounded_at: GROUNDED, returned_at: RETURNED,
        returned_by_kind: "operator_override", override_reason: "Gone.",
        bookings: { status: null as unknown as "done", cancelled: 0, kept: [] },
      },
    ];
    render(<GroundingHistorySection grounding={makeGrounding(history)} />);
    const section = screen.getByTestId("grounding-history-section");
    expect(cellText(section, 0, "Service booking")).toBe("—");
  });

  it("S4b: null kept_because renders '—' label, not empty string", () => {
    // Fails on current code: keptLabel = (null ?? '').replace(/_/g, ' ') = '' → 'Kept: '.
    const history: GroundingHistoryEntry[] = [
      {
        action_id: "ACT-10",
        reason: "fault", fault_codes: ["P0A0D"],
        grounded_at: GROUNDED, returned_at: RETURNED,
        returned_by_kind: "operator_override", override_reason: "Gone.",
        bookings: {
          status: "done", cancelled: 0,
          kept: [{ status: "InProgress", kept_because: null }],
        },
      },
    ];
    render(<GroundingHistorySection grounding={makeGrounding(history)} />);
    const section = screen.getByTestId("grounding-history-section");
    expect(cellText(section, 0, "Service booking")).toBe("Kept: —");
  });
});
