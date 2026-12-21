// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// FaultsTab (AVX spec 2026-10-05 fi-fleet-health-stage-d, D4/D17):
//  - rows and fields from the route contract
//  - `fleetCovered: false` (and only false) says the fleet isn't in the fleet history yet
//  - unavailable and failed reads show words, never an empty "no faults" table
//  - filters go to the route; paging follows the route's token
//  - approving selected rows sends one approve per vehicle's booking item, each its own
//    request, after showing each item's stop-driving directive; failures are per item
//  - a role that can't decide sees no selection and no approve control

import React from "react";
import { act, render, screen, waitFor, fireEvent } from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { MemoryRouter } from "react-router-dom";
import { describe, it, expect, vi, beforeEach } from "vitest";
import type { Mock } from "vitest";

vi.mock("../fleetHealthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../fleetHealthApi")>()),
  fetchFaults: vi.fn(),
}));

vi.mock("../../fleet-intelligence/action-queue/actionQueueApi", () => ({
  fetchQueue: vi.fn(),
  approveItem: vi.fn(),
  QueueApiError: class QueueApiError extends Error {
    constructor(readonly status: number, readonly code: string) { super(code); }
  },
}));

vi.mock("../../fleet-intelligence/action-queue/labels", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../fleet-intelligence/action-queue/labels")>()),
  canDecideQueue: vi.fn(() => true),
}));

vi.mock("../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({ isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true })),
}));

import { fetchFaults } from "../fleetHealthApi";
import { fetchQueue, approveItem, QueueApiError } from "../../fleet-intelligence/action-queue/actionQueueApi";
import { canDecideQueue } from "../../fleet-intelligence/action-queue/labels";
import contract from "../fleetHealthApiContract.json";
import FaultsTab, { BOOKING_KIND } from "../FaultsTab";

const mockFetchFaults = fetchFaults as Mock;
const mockFetchQueue = fetchQueue as Mock;
const mockApproveItem = approveItem as Mock;
const mockCanDecide = canDecideQueue as Mock;

const FRESH_BODY = contract.faultsFresh.body;
const ROW = FRESH_BODY.data[0];

function okFaults(override: Record<string, unknown> = {}) {
  mockFetchFaults.mockResolvedValue({ kind: "ok", ...FRESH_BODY, ...override });
}

function item(findingId: string, vin: string, extra: Record<string, unknown> = {}) {
  return {
    findingId, vin, queueStatus: "pending", feature: "fleet-health", informational: false,
    headline: `Book service for ${vin}`, agentId: "agent-fi-fleet-health", findingKind: "fleet.health.service",
    severity: "soon", confidence: null, computedAt: null, expiresAt: null, agentVersion: null, location: null,
    recommendedAction: { actionKind: BOOKING_KIND, targetSystem: "dms", parameters: {}, estimatedValueUsd: null, estimatedValueBasis: null },
    autoApprovable: false, operatorRequiredReason: null, disclosureTxt: null, evidence: [], evidenceTotal: 0,
    decision: null, statusReason: null, errorStatus: null, ...extra,
  };
}

function queueWith(items: unknown[]) {
  mockFetchQueue.mockResolvedValue({
    queueState: items.length ? "data" : "empty", checkedAt: "", asOf: null, fleetsChecked: 1, items,
    summary: { total: items.length, awaitingDecision: items.length, informational: 0, byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: null },
    activity: [], activityTotal: 0, agents: [], neverRan: [],
  });
}

function renderTab(props: Partial<React.ComponentProps<typeof FaultsTab>> = {}) {
  return render(
    <MemoryRouter>
      <FaultsTab fleetId="flt-mrd-fhc-001" {...props} />
    </MemoryRouter>,
  );
}

const TWO_ROWS = {
  data: [
    { ...ROW, vin: "VIN-A", vehicleId: "VEH-A" },
    { ...ROW, vin: "VIN-A", vehicleId: "VEH-A", code: "P0100" },
    { ...ROW, vin: "VIN-B", vehicleId: "VEH-B", code: "P0200" },
  ],
  total: 3,
};

beforeEach(() => {
  mockFetchFaults.mockReset();
  mockFetchQueue.mockReset();
  mockApproveItem.mockReset();
  mockCanDecide.mockReturnValue(true);
  queueWith([]);
});

describe("FaultsTab — rows from the contract", () => {
  it("renders VIN (linked to the vehicle page), code, severity, system and occurrences", async () => {
    okFaults();
    renderTab();
    const vin = await screen.findByText(ROW.vin);
    expect(vin.closest("a")?.getAttribute("href")).toBe(`/vehicles/management/${ROW.vehicleId}`);
    expect(screen.getByText(ROW.code)).toBeInTheDocument();
    expect(screen.getByText("P0")).toBeInTheDocument();
    expect(screen.getByText(ROW.system.replace(/_/g, " "))).toBeInTheDocument();
    expect(screen.getByText(String(ROW.occurrences))).toBeInTheDocument();
  });

  it("asks the route for the selected fleet, paged", async () => {
    okFaults();
    renderTab();
    await screen.findByText(ROW.vin);
    expect(mockFetchFaults).toHaveBeenCalledWith({ fleetId: "flt-mrd-fhc-001", limit: 25 });
  });
});

describe("FaultsTab — fleet history coverage", () => {
  it("fleetCovered false says the fleet isn't in the fleet history yet", async () => {
    okFaults({ fleetCovered: false, managedVehicles: 0, data: [], total: 0 });
    renderTab();
    expect(await screen.findByTestId("faults-not-in-history")).toHaveTextContent("aren't in the fleet history yet");
    expect(screen.queryByText(/No faults match/i)).not.toBeInTheDocument();
  });

  it("fleetCovered true shows the rows and no coverage message", async () => {
    okFaults({ fleetCovered: true, managedVehicles: 12 });
    renderTab();
    await screen.findByText(ROW.vin);
    expect(screen.queryByTestId("faults-not-in-history")).not.toBeInTheDocument();
  });

  it("fleetCovered null (coverage unknown) shows the rows and no coverage message", async () => {
    okFaults({ fleetCovered: null });
    renderTab();
    await screen.findByText(ROW.vin);
    expect(screen.queryByTestId("faults-not-in-history")).not.toBeInTheDocument();
  });
});

describe("FaultsTab — unavailable is never an empty table", () => {
  it("a stale cache says the data is out of date", async () => {
    mockFetchFaults.mockResolvedValue({ kind: "unavailable", reason: "stale", lastComputedAt: null });
    renderTab();
    expect(await screen.findByTestId("faults-unavailable")).toHaveTextContent("out of date");
    expect(screen.queryByText(/No faults match/i)).not.toBeInTheDocument();
  });

  it("a failed read says so", async () => {
    mockFetchFaults.mockResolvedValue({ kind: "error", status: 503, message: "service_unavailable" });
    renderTab();
    expect(await screen.findByText("Faults couldn't be loaded.")).toBeInTheDocument();
    expect(screen.queryByText(/No faults match/i)).not.toBeInTheDocument();
  });
});

describe("FaultsTab — filters and paging go to the route", () => {
  it("the status filter is a route parameter, not a filter over one page", async () => {
    okFaults();
    renderTab();
    await screen.findByText(ROW.vin);
    // The second Select on the page is the status filter (the first is severity).
    const status = createWrapper(document.body).findAllSelects()[1];
    await act(async () => status.openDropdown());
    await act(async () => status.selectOptionByValue("cleared"));
    await waitFor(() => expect(mockFetchFaults).toHaveBeenLastCalledWith(
      { fleetId: "flt-mrd-fhc-001", status: "cleared", limit: 25 },
    ));
  });

  it("the next page sends the route's token", async () => {
    okFaults({ nextPageToken: "tok-2", total: 30 });
    renderTab();
    await screen.findByText(ROW.vin);
    await act(async () => createWrapper(document.body).findPagination()!.findNextPageButton().click());
    await waitFor(() => expect(mockFetchFaults).toHaveBeenLastCalledWith(
      { fleetId: "flt-mrd-fhc-001", pageToken: "tok-2", limit: 25 },
    ));
  });
});

describe("FaultsTab — approving bookings", () => {
  async function selectAll() {
    await screen.findAllByText("VIN-A");
    const boxes = screen.getAllByRole("checkbox");
    // boxes[0] is select-all; then one per row
    fireEvent.click(boxes[1]);
    fireEvent.click(boxes[2]);
    fireEvent.click(boxes[3]);
  }

  it("sends one approve per vehicle's booking item, each its own request, after confirming", async () => {
    okFaults(TWO_ROWS);
    queueWith([item("FID-A", "VIN-A"), item("FID-B", "VIN-B")]);
    mockApproveItem.mockResolvedValue({ decision: {}, item: {} });
    renderTab();
    await waitFor(() => expect(screen.getAllByText("Booking awaiting a decision").length).toBe(3));
    await selectAll();
    fireEvent.click(screen.getByTestId("faults-approve-btn"));
    expect(mockApproveItem).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByTestId("faults-approve-confirm"));
    await waitFor(() => expect(mockApproveItem).toHaveBeenCalledTimes(2));
    expect(mockApproveItem).toHaveBeenCalledWith("FID-A");
    expect(mockApproveItem).toHaveBeenCalledWith("FID-B");
  });

  it("reads only pending booking items: a grounding item for the same vehicle is never approved here", async () => {
    okFaults(TWO_ROWS);
    queueWith([
      item("FID-GROUND-A", "VIN-A", { recommendedAction: { actionKind: "ground_vehicle", targetSystem: "cms", parameters: {}, estimatedValueUsd: null, estimatedValueBasis: null } }),
      item("FID-B", "VIN-B"),
    ]);
    mockApproveItem.mockResolvedValue({ decision: {}, item: {} });
    renderTab();
    await waitFor(() => expect(screen.getAllByText("Booking awaiting a decision").length).toBe(1));
    await selectAll();
    fireEvent.click(screen.getByTestId("faults-approve-btn"));
    expect(await screen.findByTestId("faults-no-item")).toHaveTextContent("VIN-A");
    fireEvent.click(screen.getByTestId("faults-approve-confirm"));
    await waitFor(() => expect(mockApproveItem).toHaveBeenCalledTimes(1));
    expect(mockApproveItem).toHaveBeenCalledWith("FID-B");
  });

  it("shows each item's stop-driving directive verbatim before approving", async () => {
    // Double space is intentional: toHaveTextContent normalises whitespace so a prefix or
    // suffix ("… Proceed with caution.") or collapsed space would all pass that matcher.
    // The exact textContent check catches both (W2 G7F1.12).
    const directive = "Stop driving now.  Have the vehicle towed.";
    okFaults(TWO_ROWS);
    queueWith([item("FID-A", "VIN-A", { disclosureTxt: directive })]);
    renderTab();
    await waitFor(() => expect(screen.getAllByText("Booking awaiting a decision").length).toBe(2));
    await selectAll();
    fireEvent.click(screen.getByTestId("faults-approve-btn"));
    expect((await screen.findByTestId("faults-directive-FID-A")).textContent).toBe(directive);
  });

  it("a null-dealer booking is left out of bulk approve, its VIN shown as needing a rooftop (W4 G7-D17 G7F1.12)", async () => {
    // VIN-A's item has dealer_id: null (no rooftop assigned yet); VIN-B has dealer_id set.
    // Bulk approve must exclude VIN-A and list it as needing a rooftop on Recommendations.
    okFaults(TWO_ROWS);
    queueWith([
      item("FID-A", "VIN-A", {
        recommendedAction: {
          actionKind: BOOKING_KIND, targetSystem: "dms",
          parameters: { dealer_id: null },
          estimatedValueUsd: null, estimatedValueBasis: null,
        },
      }),
      item("FID-B", "VIN-B"),
    ]);
    mockApproveItem.mockResolvedValue({ decision: {}, item: {} });
    renderTab();
    await waitFor(() => expect(screen.getAllByText("Booking awaiting a decision").length).toBe(3));
    await selectAll();
    fireEvent.click(screen.getByTestId("faults-approve-btn"));
    const needsRooftop = await screen.findByTestId("faults-needs-rooftop");
    expect(needsRooftop.textContent).toContain("VIN-A");
    fireEvent.click(screen.getByTestId("faults-approve-confirm"));
    await waitFor(() => expect(mockApproveItem).toHaveBeenCalledTimes(1));
    expect(mockApproveItem).toHaveBeenCalledWith("FID-B");
    expect(mockApproveItem).not.toHaveBeenCalledWith("FID-A");
  });

  it("reports each item's result: one refused, one approved", async () => {
    okFaults(TWO_ROWS);
    queueWith([item("FID-A", "VIN-A"), item("FID-B", "VIN-B")]);
    mockApproveItem.mockImplementation(async (id: string) => {
      if (id === "FID-A") throw new QueueApiError(403, "fleet_not_in_scope");
      return { decision: {}, item: {} };
    });
    renderTab();
    await waitFor(() => expect(screen.getAllByText("Booking awaiting a decision").length).toBe(3));
    await selectAll();
    fireEvent.click(screen.getByTestId("faults-approve-btn"));
    fireEvent.click(await screen.findByTestId("faults-approve-confirm"));
    const results = await screen.findByTestId("faults-approve-results");
    expect(results).toHaveTextContent("VIN-A: Your account can't act on this fleet.");
    expect(results).toHaveTextContent("VIN-B: Approved.");
  });

  it("an unreadable queue says the items can't be approved here", async () => {
    okFaults(TWO_ROWS);
    mockFetchQueue.mockRejectedValue(new QueueApiError(502, "avx_unreachable"));
    renderTab();
    expect(await screen.findByTestId("faults-items-error")).toBeInTheDocument();
  });

  it("a role that can't decide sees no selection and no approve control", async () => {
    mockCanDecide.mockReturnValue(false);
    okFaults();
    renderTab();
    await screen.findByText(ROW.vin);
    expect(screen.queryByTestId("faults-approve-btn")).not.toBeInTheDocument();
    expect(screen.queryAllByRole("checkbox")).toHaveLength(0);
  });

  it("the booking-item link opens the Recommendations tab", async () => {
    const open = vi.fn();
    okFaults({ data: [{ ...ROW, vin: "VIN-A", vehicleId: "VEH-A" }], total: 1 });
    queueWith([item("FID-A", "VIN-A")]);
    renderTab({ onOpenRecommendations: open });
    fireEvent.click(await screen.findByText("Booking awaiting a decision"));
    expect(open).toHaveBeenCalledTimes(1);
  });
});


// ── G7-D14 UI (G7F1.13): FaultsTab shows 'ADP data as of <date>' when present ──
describe("FaultsTab — ADP data as of (G7-D14 G7F1.13)", () => {
  it("shows 'ADP data as of <date>' when dataAsOf is a string", async () => {
    okFaults({ data: [ROW], total: 1, dataAsOf: "2026-10-09" });
    renderTab();
    const el = await screen.findByTestId("faults-data-as-of");
    expect(el.textContent).toBe("ADP data as of 2026-10-09");
  });

  it("shows nothing for the date when dataAsOf is null", async () => {
    okFaults({ data: [ROW], total: 1, dataAsOf: null });
    renderTab();
    await screen.findByText(ROW.vin);
    expect(screen.queryByTestId("faults-data-as-of")).not.toBeInTheDocument();
  });

  it("shows nothing for the date when dataAsOf is absent", async () => {
    // FRESH_BODY already carries dataAsOf; pass undefined to override it absent.
    okFaults({ data: [ROW], total: 1, dataAsOf: undefined });
    renderTab();
    await screen.findByText(ROW.vin);
    expect(screen.queryByTestId("faults-data-as-of")).not.toBeInTheDocument();
  });
});


// ── G7F2.3 W2: faults-needs-rooftop visible outside modal for all-null-dealer ──
describe("FaultsTab — needs-rooftop line visible outside modal (W2 G7F2.3)", () => {
  it("when every selected booking has no rooftop, faults-needs-rooftop is visible and button is disabled (W2 G7F2.3)", async () => {
    // Only VIN-A selected; its booking has dealer_id null → toApprove.length === 0.
    // The approve button must be disabled.
    // The needs-rooftop line must NOT be a descendant of the modal dialog —
    // Cloudscape keeps closed-modal content in the DOM, so findByTestId alone can't
    // distinguish "visible on page" from "mounted inside a hidden modal". We check
    // that no ancestor of the element carries role="dialog".
    okFaults({ data: [{ ...ROW, vin: "VIN-A", vehicleId: "VEH-A" }], total: 1 });
    queueWith([
      item("FID-A", "VIN-A", {
        recommendedAction: {
          actionKind: BOOKING_KIND, targetSystem: "dms",
          parameters: { dealer_id: null },
          estimatedValueUsd: null, estimatedValueBasis: null,
        },
      }),
    ]);
    renderTab();
    // Wait for data to load
    await waitFor(() => expect(screen.getAllByText("Booking awaiting a decision").length).toBe(1));
    // Select the one row
    const boxes = screen.getAllByRole("checkbox");
    fireEvent.click(boxes[1]);
    // Approve button disabled (toApprove is empty)
    const btn = await screen.findByTestId("faults-approve-btn");
    expect(btn).toBeDisabled();
    // faults-needs-rooftop must be in the page, listing VIN-A
    const line = await screen.findByTestId("faults-needs-rooftop");
    expect(line.textContent).toContain("VIN-A");
    // Crucially: it must NOT be inside a dialog (i.e. not only inside the modal)
    let el: Element | null = line;
    let hasDialogAncestor = false;
    while (el) {
      if (el.getAttribute("role") === "dialog") { hasDialogAncestor = true; break; }
      el = el.parentElement;
    }
    expect(hasDialogAncestor).toBe(false);
  });
});
