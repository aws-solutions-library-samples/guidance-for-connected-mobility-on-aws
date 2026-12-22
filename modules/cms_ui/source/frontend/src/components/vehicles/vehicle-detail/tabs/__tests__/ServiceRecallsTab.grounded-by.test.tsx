// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// W4 fix: render GroundingHistorySection with a simulated row and an operator row;
// assert the "Grounded by" column text of each.
//
// Mutation 4 guard: cell: () => groundedByKindLabel(null) (always "Fleet operator")
// would make the simulated row read "Fleet operator" instead of "Simulated fleet operator",
// failing test_simulated_row_grounded_by_cell.

import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";

vi.mock("../../../../../utils/authFetch", () => ({
  authFetch: vi.fn().mockResolvedValue({
    ok: true,
    json: () =>
      Promise.resolve({ serviceRecords: [], dataSource: "live", cacheOnlyCount: 0 }),
  }),
}));
vi.mock("../../../../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com/",
  getRuntimeConfig: () => ({
    apiEndpoint: "https://api.example.com/",
    dmsUiOrigin: "https://dms.example.com",
  }),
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

const RETURNED = "2026-11-04T23:40:00Z";
const GROUNDED = "2026-11-04T10:00:00Z";

describe('GroundingHistorySection "Grounded by" column', () => {
  it("simulated_fleet_operator row shows 'Simulated fleet operator'", () => {
    /**
     * Mutation 4 catch: cell: () => groundedByKindLabel(null) always returns
     * "Fleet operator", so this assertion fails.
     */
    const history: GroundingHistoryEntry[] = [
      {
        action_id: "ACT-SIM-1",
        reason: "fault",
        fault_codes: ["P0300"],
        grounded_at: GROUNDED,
        returned_at: RETURNED,
        returned_by_kind: "simulated_fleet_operator",
        grounded_by_kind: "simulated_fleet_operator",
      },
    ];
    render(<GroundingHistorySection grounding={makeGrounding(history)} />);
    const section = screen.getByTestId("grounding-history-section");
    expect(cellText(section, 0, "Grounded by")).toBe("Simulated fleet operator");
  });

  it("operator row (grounded_by_kind absent) shows 'Fleet operator'", () => {
    const history: GroundingHistoryEntry[] = [
      {
        action_id: "ACT-OP-1",
        reason: "fault",
        fault_codes: ["P0400"],
        grounded_at: GROUNDED,
        returned_at: RETURNED,
        returned_by_kind: "operator",
        // grounded_by_kind absent → groundedByKindLabel(undefined) → "Fleet operator"
      },
    ];
    render(<GroundingHistorySection grounding={makeGrounding(history)} />);
    const section = screen.getByTestId("grounding-history-section");
    expect(cellText(section, 0, "Grounded by")).toBe("Fleet operator");
  });

  it("operator row (grounded_by_kind null) shows 'Fleet operator'", () => {
    const history: GroundingHistoryEntry[] = [
      {
        action_id: "ACT-OP-2",
        reason: "fault",
        fault_codes: ["P0400"],
        grounded_at: GROUNDED,
        returned_at: RETURNED,
        returned_by_kind: "operator",
        grounded_by_kind: null,
      },
    ];
    render(<GroundingHistorySection grounding={makeGrounding(history)} />);
    const section = screen.getByTestId("grounding-history-section");
    expect(cellText(section, 0, "Grounded by")).toBe("Fleet operator");
  });

  it("two rows: simulated first, operator second — both columns correct", () => {
    /**
     * Control leg covering both rows at once: the second assertion would fail
     * if Mutation 4 were applied only to simulated rows (an impossibly targeted
     * mutation, but defence-in-depth).
     */
    const history: GroundingHistoryEntry[] = [
      {
        action_id: "ACT-SIM-2",
        reason: "fault",
        fault_codes: ["P0300"],
        grounded_at: GROUNDED,
        returned_at: RETURNED,
        returned_by_kind: "simulated_fleet_operator",
        grounded_by_kind: "simulated_fleet_operator",
      },
      {
        action_id: "ACT-OP-3",
        reason: "fault",
        fault_codes: ["P0400"],
        grounded_at: "2026-11-03T10:00:00Z",
        returned_at: "2026-11-03T23:40:00Z",
        returned_by_kind: "operator",
        grounded_by_kind: null,
      },
    ];
    render(<GroundingHistorySection grounding={makeGrounding(history)} />);
    const section = screen.getByTestId("grounding-history-section");
    expect(cellText(section, 0, "Grounded by")).toBe("Simulated fleet operator");
    expect(cellText(section, 1, "Grounded by")).toBe("Fleet operator");
  });
});
