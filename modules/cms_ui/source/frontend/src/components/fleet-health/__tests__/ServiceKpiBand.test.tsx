// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for ServiceKpiBand (spec fi-health-d D17).
// Acceptance criteria verified:
//  - each KPI shows Unavailable (not 0) when its source is unavailable
//  - "ok" source shows computed value

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import type { Mock } from "vitest";

vi.mock("../fleetHealthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../fleetHealthApi")>()),
  fetchFaultSummary: vi.fn(),
  fetchPmCompliance: vi.fn(),
  fetchHealthFindings: vi.fn(),
}));

vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn() }));

vi.mock("../../fleet-intelligence/action-queue/actionQueueApi", () => ({
  fetchQueue: vi.fn(),
  QueueApiError: class QueueApiError extends Error {
    constructor(readonly status: number, readonly code: string) { super(code); }
  },
}));

import { fetchFaultSummary, fetchPmCompliance, fetchHealthFindings } from "../fleetHealthApi";
import { fetchQueue } from "../../fleet-intelligence/action-queue/actionQueueApi";
import { authFetch } from "../../../utils/authFetch";
import contract from "../fleetHealthApiContract.json";
import ServiceKpiBand from "../ServiceKpiBand";

const mockFaultSummary = fetchFaultSummary as Mock;
const mockPmCompliance = fetchPmCompliance as Mock;
const mockHealthFindings = fetchHealthFindings as Mock;
const mockFetchQueue = fetchQueue as Mock;

const EMPTY_QUEUE = {
  queueState: "empty",
  checkedAt: "2026-10-10T12:00:00Z",
  asOf: null,
  fleetsChecked: 1,
  items: [],
  summary: { total: 0, awaitingDecision: 0, informational: 0, byStatus: {}, byFeature: { "fleet-health": { total: 0, awaitingDecision: 0, informational: 0 } }, pendingEstimatedValueUsd: null },
  activity: [],
  activityTotal: 0,
  agents: [],
  neverRan: [],
} as const;

beforeEach(() => {
  mockFaultSummary.mockReset();
  mockPmCompliance.mockReset();
  mockHealthFindings.mockReset();
  mockFetchQueue.mockReset();
});

function allOk() {
  mockFaultSummary.mockResolvedValue({ kind: "ok", ...contract.faultsSummaryFresh.body });
  mockPmCompliance.mockResolvedValue({ kind: "ok", ...contract.pmComplianceFresh.body });
  mockHealthFindings.mockResolvedValue({ kind: "ok", ...contract.healthFindingsFresh.body });
  mockFetchQueue.mockResolvedValue(EMPTY_QUEUE);
}

describe("ServiceKpiBand — ok data", () => {
  it("renders the band container", async () => {
    allOk();
    render(<ServiceKpiBand fleetId="flt-1" />);
    await waitFor(() => expect(screen.getByTestId("service-kpi-band")).toBeInTheDocument());
  });

  it("shows fault vehicle count from openVehiclesByBand", async () => {
    allOk();
    render(<ServiceKpiBand fleetId="flt-1" />);
    // contract has p0:1, rest 0 → total 1
    await waitFor(() => expect(screen.getByTestId("kpi-open-faults-value")).toHaveTextContent("1"));
  });

  it("shows overdue count from PM compliance", async () => {
    allOk();
    render(<ServiceKpiBand fleetId="flt-1" />);
    // contract byStatus.overdue = 1
    await waitFor(() => expect(screen.getByTestId("kpi-overdue-service-value")).toHaveTextContent("1"));
  });

  it("shows health finding count (p0 + attention)", async () => {
    allOk();
    render(<ServiceKpiBand fleetId="flt-1" />);
    // contract: p0=0, attention=1 → 1
    await waitFor(() => expect(screen.getByTestId("kpi-health-findings-value")).toHaveTextContent("1"));
  });

  it("shows awaiting decision from queue", async () => {
    allOk();
    render(<ServiceKpiBand fleetId="flt-1" />);
    await waitFor(() => expect(screen.getByTestId("kpi-awaiting-decision-value")).toHaveTextContent("0"));
  });
});

describe("ServiceKpiBand — Unavailable, never 0", () => {
  it("faults unavailable shows Unavailable not a number", async () => {
    mockFaultSummary.mockResolvedValue({ kind: "unavailable", reason: "stale", lastComputedAt: null });
    mockPmCompliance.mockResolvedValue({ kind: "ok", ...contract.pmComplianceFresh.body });
    mockHealthFindings.mockResolvedValue({ kind: "ok", ...contract.healthFindingsFresh.body });
    mockFetchQueue.mockResolvedValue(EMPTY_QUEUE);
    render(<ServiceKpiBand fleetId="flt-1" />);
    const card = await screen.findByTestId("kpi-open-faults");
    await waitFor(() => {
      expect(screen.queryByTestId("kpi-open-faults-value")).not.toBeInTheDocument();
      expect(card).toHaveTextContent("Unavailable");
    });
  });

  it("null openVehiclesByBand shows Unavailable not 0", async () => {
    const body = { ...contract.faultsSummaryFresh.body, openVehiclesByBand: null };
    mockFaultSummary.mockResolvedValue({ kind: "ok", ...body });
    mockPmCompliance.mockResolvedValue({ kind: "ok", ...contract.pmComplianceFresh.body });
    mockHealthFindings.mockResolvedValue({ kind: "ok", ...contract.healthFindingsFresh.body });
    mockFetchQueue.mockResolvedValue(EMPTY_QUEUE);
    render(<ServiceKpiBand fleetId="flt-1" />);
    await waitFor(() => {
      expect(screen.queryByTestId("kpi-open-faults-value")).not.toBeInTheDocument();
      expect(screen.getByTestId("kpi-open-faults")).toHaveTextContent("Unavailable");
    });
  });

  it("pm compliance unavailable shows Unavailable not 0", async () => {
    mockFaultSummary.mockResolvedValue({ kind: "ok", ...contract.faultsSummaryFresh.body });
    mockPmCompliance.mockResolvedValue({ kind: "unavailable", reason: "not_computed", lastComputedAt: null });
    mockHealthFindings.mockResolvedValue({ kind: "ok", ...contract.healthFindingsFresh.body });
    mockFetchQueue.mockResolvedValue(EMPTY_QUEUE);
    render(<ServiceKpiBand fleetId="flt-1" />);
    await waitFor(() => {
      expect(screen.queryByTestId("kpi-overdue-service-value")).not.toBeInTheDocument();
      expect(screen.getByTestId("kpi-overdue-service")).toHaveTextContent("Unavailable");
    });
  });

  it("health findings unavailable shows Unavailable not 0", async () => {
    mockFaultSummary.mockResolvedValue({ kind: "ok", ...contract.faultsSummaryFresh.body });
    mockPmCompliance.mockResolvedValue({ kind: "ok", ...contract.pmComplianceFresh.body });
    mockHealthFindings.mockResolvedValue({ kind: "unavailable", reason: "stale", lastComputedAt: null });
    mockFetchQueue.mockResolvedValue(EMPTY_QUEUE);
    render(<ServiceKpiBand fleetId="flt-1" />);
    await waitFor(() => {
      expect(screen.queryByTestId("kpi-health-findings-value")).not.toBeInTheDocument();
      expect(screen.getByTestId("kpi-health-findings")).toHaveTextContent("Unavailable");
    });
  });

  it("queue unavailable shows Unavailable not 0", async () => {
    allOk();
    mockFetchQueue.mockRejectedValue(new Error("network_error"));
    render(<ServiceKpiBand fleetId="flt-1" />);
    await waitFor(() => {
      expect(screen.queryByTestId("kpi-awaiting-decision-value")).not.toBeInTheDocument();
      expect(screen.getByTestId("kpi-awaiting-decision")).toHaveTextContent("Unavailable");
    });
  });
});

describe("ServiceKpiBand — words, not figures, when a figure isn't known", () => {
  it("a fleet not in the fleet history reads as unavailable on the faults and overdue cards, never 0", async () => {
    allOk();
    mockFaultSummary.mockResolvedValue({
      kind: "ok", ...contract.faultsSummaryFresh.body, fleetCovered: false,
      openVehiclesByBand: { p0: 0, attention: 0, soon: 0, routine: 0 }, groundedVehicles: 0,
    });
    mockPmCompliance.mockResolvedValue({
      kind: "ok", ...contract.pmComplianceFresh.body, fleetCovered: false,
      summary: { byStatus: {}, byTask: {} },
    });
    render(<ServiceKpiBand fleetId="flt-1" />);
    await waitFor(() => {
      expect(screen.getByTestId("kpi-open-faults")).toHaveTextContent("aren't in the fleet history yet");
      expect(screen.getByTestId("kpi-overdue-service")).toHaveTextContent("aren't in the fleet history yet");
    });
    expect(screen.queryByTestId("kpi-open-faults-value")).not.toBeInTheDocument();
    expect(screen.queryByTestId("kpi-overdue-service-value")).not.toBeInTheDocument();
  });

  it("a fleet that is covered shows its figures (fleetCovered true is not 'not in history')", async () => {
    allOk();
    mockFaultSummary.mockResolvedValue({ kind: "ok", ...contract.faultsSummaryFresh.body, fleetCovered: true, managedVehicles: 3 });
    render(<ServiceKpiBand fleetId="flt-1" />);
    await waitFor(() => expect(screen.getByTestId("kpi-open-faults-value")).toHaveTextContent("1"));
  });

  it("names grounded vehicles on the faults card", async () => {
    allOk();
    render(<ServiceKpiBand fleetId="flt-1" />);
    await waitFor(() => expect(screen.getByTestId("kpi-open-faults")).toHaveTextContent("1 grounded"));
  });

  it("a malformed band count reads as unavailable", async () => {
    allOk();
    mockFaultSummary.mockResolvedValue({
      kind: "ok", ...contract.faultsSummaryFresh.body,
      openVehiclesByBand: { p0: 1, attention: "2", soon: 0, routine: 0 },
    });
    render(<ServiceKpiBand fleetId="flt-1" />);
    await waitFor(() => expect(screen.getByTestId("kpi-open-faults-unavailable")).toBeInTheDocument());
    expect(screen.queryByTestId("kpi-open-faults-value")).not.toBeInTheDocument();
  });

  it("an agent that has not run reads as 'not run yet', never 0 awaiting", async () => {
    allOk();
    mockFetchQueue.mockResolvedValue({
      ...EMPTY_QUEUE, queueState: "agent_never_ran",
      agents: [{ agentId: "agent-fi-fleet-health", label: "Fleet health agent", state: "never_ran", lastRanAt: null, stale: false, components: [] }],
      neverRan: ["agent-fi-fleet-health"],
    });
    render(<ServiceKpiBand fleetId="flt-1" />);
    await waitFor(() => expect(screen.getByTestId("kpi-awaiting-decision")).toHaveTextContent("Fleet health agent has not run yet."));
    expect(screen.queryByTestId("kpi-awaiting-decision-value")).not.toBeInTheDocument();
  });

  it("counts the fleet-health items awaiting a decision", async () => {
    allOk();
    mockFetchQueue.mockResolvedValue({
      ...EMPTY_QUEUE, queueState: "data",
      summary: { ...EMPTY_QUEUE.summary, awaitingDecision: 9, byFeature: { "fleet-health": { total: 4, awaitingDecision: 3, informational: 0 } } },
    });
    render(<ServiceKpiBand fleetId="flt-1" />);
    await waitFor(() => expect(screen.getByTestId("kpi-awaiting-decision-value")).toHaveTextContent("3"));
  });

  it("an unavailable queue reads as unavailable", async () => {
    allOk();
    mockFetchQueue.mockResolvedValue({ ...EMPTY_QUEUE, queueState: "unavailable", reason: "queue_unreadable" });
    render(<ServiceKpiBand fleetId="flt-1" />);
    await waitFor(() => expect(screen.getByTestId("kpi-awaiting-decision")).toHaveTextContent("The queue couldn't be read."));
    expect(screen.queryByTestId("kpi-awaiting-decision-value")).not.toBeInTheDocument();
  });

  it("a stale source says it's out of date rather than showing the reason code", async () => {
    allOk();
    mockHealthFindings.mockResolvedValue({ kind: "unavailable", reason: "stale", lastComputedAt: null });
    render(<ServiceKpiBand fleetId="flt-1" />);
    await waitFor(() => expect(screen.getByTestId("kpi-health-findings")).toHaveTextContent("out of date"));
  });

  it("with All fleets (blank fleetId) the band still renders and reads every source", async () => {
    allOk();
    render(<ServiceKpiBand fleetId="" />);
    await waitFor(() => expect(screen.getByTestId("kpi-open-faults-value")).toHaveTextContent("1"));
    expect(mockFaultSummary).toHaveBeenCalledWith("");
    expect(mockPmCompliance).toHaveBeenCalledWith({ fleetId: "" });
    expect(mockHealthFindings).toHaveBeenCalledWith({ fleetId: "" });
    expect(mockFetchQueue).toHaveBeenCalledWith({ features: ["fleet-health"], view: "summary" });
  });

  it("reads the queue's counts with view=summary, never the full item list (issue 2026-11-07)", async () => {
    // view=full for fleet health outgrew the Lambda response limit and answered
    // unavailable/queue_incomplete, so the card read Unavailable beside a 647-item list.
    allOk();
    render(<ServiceKpiBand fleetId="flt-1" />);
    await waitFor(() => expect(mockFetchQueue).toHaveBeenCalled());
    expect(mockFetchQueue).toHaveBeenCalledWith({ features: ["fleet-health"], view: "summary", fleetId: "flt-1" });
    for (const [q] of mockFetchQueue.mock.calls) expect(q.view).toBe("summary");
  });
});

// ── C3: groundedVehicles absent/null/-1 → "grounded count unavailable", never "0 grounded" ──
describe("ServiceKpiBand — grounded fail-closed (C3 G7F1.11)", () => {
  function setup() {
    mockPmCompliance.mockResolvedValue({ kind: "ok", ...contract.pmComplianceFresh.body });
    mockHealthFindings.mockResolvedValue({ kind: "ok", ...contract.healthFindingsFresh.body });
    mockFetchQueue.mockResolvedValue(EMPTY_QUEUE);
  }

  it("groundedVehicles absent → 'grounded count unavailable', never '0 grounded'", async () => {
    setup();
    const { groundedVehicles: _gv, ...bodyNoGv } = contract.faultsSummaryFresh.body;
    mockFaultSummary.mockResolvedValue({ kind: "ok", ...bodyNoGv });
    render(<ServiceKpiBand fleetId="flt-1" />);
    const card = await screen.findByTestId("kpi-open-faults");
    await waitFor(() => {
      expect(card.textContent).toContain("grounded count unavailable");
      expect(card.textContent).not.toContain("0 grounded");
    });
  });

  it("groundedVehicles null → 'grounded count unavailable', never '0 grounded'", async () => {
    setup();
    mockFaultSummary.mockResolvedValue({ kind: "ok", ...contract.faultsSummaryFresh.body, groundedVehicles: null });
    render(<ServiceKpiBand fleetId="flt-1" />);
    const card = await screen.findByTestId("kpi-open-faults");
    await waitFor(() => {
      expect(card.textContent).toContain("grounded count unavailable");
      expect(card.textContent).not.toContain("0 grounded");
    });
  });

  it("groundedVehicles -1 → 'grounded count unavailable', never '0 grounded'", async () => {
    setup();
    mockFaultSummary.mockResolvedValue({ kind: "ok", ...contract.faultsSummaryFresh.body, groundedVehicles: -1 });
    render(<ServiceKpiBand fleetId="flt-1" />);
    const card = await screen.findByTestId("kpi-open-faults");
    await waitFor(() => {
      expect(card.textContent).toContain("grounded count unavailable");
      expect(card.textContent).not.toContain("0 grounded");
    });
  });
});

// ── C4: byStatus missing a key → Unavailable, not "0 service tasks overdue" ──
describe("ServiceKpiBand — PM status fail-closed (C4 G7F1.11)", () => {
  it("fetchPmCompliance error (missing pm_status_count) → overdue card shows Unavailable not '0 service tasks overdue'", async () => {
    mockFaultSummary.mockResolvedValue({ kind: "ok", ...contract.faultsSummaryFresh.body });
    mockPmCompliance.mockResolvedValue({ kind: "error", status: 200, message: "missing_required_field:pm_status_count" });
    mockHealthFindings.mockResolvedValue({ kind: "ok", ...contract.healthFindingsFresh.body });
    mockFetchQueue.mockResolvedValue(EMPTY_QUEUE);
    render(<ServiceKpiBand fleetId="flt-1" />);
    await waitFor(() => {
      expect(screen.queryByTestId("kpi-overdue-service-value")).not.toBeInTheDocument();
      expect(screen.getByTestId("kpi-overdue-service")).toHaveTextContent("Unavailable");
    });
  });
});

// ── W3: KPI formula correctness — distinct counts expose wrong formula ──────
describe("ServiceKpiBand — KPI formula correctness (W3 G7F1.11)", () => {
  // p0:1, attention:2, soon:4, routine:8 → total 15 (M6: total = b.p0 would give 1)
  // health findings p0:3, attention:5 → total 8 (M7: attention only would give 5)
  // PM overdue:7, due:2 (M8: reads byStatus.due would give 2 instead of 7)
  function setupW3() {
    mockFaultSummary.mockResolvedValue({
      kind: "ok",
      ...contract.faultsSummaryFresh.body,
      openVehiclesByBand: { p0: 1, attention: 2, soon: 4, routine: 8 },
    });
    mockPmCompliance.mockResolvedValue({
      kind: "ok",
      ...contract.pmComplianceFresh.body,
      summary: { ...contract.pmComplianceFresh.body.summary, byStatus: { overdue: 7, due: 2, current: 1, no_history: 1 } },
    });
    mockHealthFindings.mockResolvedValue({
      kind: "ok",
      ...contract.healthFindingsFresh.body,
      summary: { p0: 3, attention: 5, soon: 0, routine: 0, informational: 0 },
    });
    mockFetchQueue.mockResolvedValue(EMPTY_QUEUE);
  }

  it("fault vehicle total is sum of all bands (not only p0)", async () => {
    setupW3();
    render(<ServiceKpiBand fleetId="flt-1" />);
    const el = await screen.findByTestId("kpi-open-faults-value");
    await waitFor(() => expect(el.textContent).toBe("15"));
  });

  it("health findings total is p0 + attention (not attention only)", async () => {
    setupW3();
    render(<ServiceKpiBand fleetId="flt-1" />);
    const el = await screen.findByTestId("kpi-health-findings-value");
    await waitFor(() => expect(el.textContent).toBe("8"));
  });

  it("overdue reads byStatus.overdue (not byStatus.due)", async () => {
    setupW3();
    render(<ServiceKpiBand fleetId="flt-1" />);
    const el = await screen.findByTestId("kpi-overdue-service-value");
    await waitFor(() => expect(el.textContent).toBe("7"));
  });
});


// ── G7-D14 UI (G7F1.13): open-faults card shows 'ADP data as of <date>' ─────
describe("ServiceKpiBand — open-faults dataAsOf (G7-D14 G7F1.13)", () => {
  it("shows 'ADP data as of <date>' on the open-faults card when dataAsOf is a string", async () => {
    mockFaultSummary.mockResolvedValue({ kind: "ok", ...contract.faultsSummaryFresh.body, dataAsOf: "2026-10-09" });
    mockPmCompliance.mockResolvedValue({ kind: "ok", ...contract.pmComplianceFresh.body });
    mockHealthFindings.mockResolvedValue({ kind: "ok", ...contract.healthFindingsFresh.body });
    mockFetchQueue.mockResolvedValue(EMPTY_QUEUE);
    render(<ServiceKpiBand fleetId="flt-1" />);
    const card = await screen.findByTestId("kpi-open-faults");
    await waitFor(() => expect(card.textContent).toContain("ADP data as of 2026-10-09"));
  });

  it("shows nothing for the date on the open-faults card when dataAsOf is null", async () => {
    mockFaultSummary.mockResolvedValue({ kind: "ok", ...contract.faultsSummaryFresh.body, dataAsOf: null });
    mockPmCompliance.mockResolvedValue({ kind: "ok", ...contract.pmComplianceFresh.body });
    mockHealthFindings.mockResolvedValue({ kind: "ok", ...contract.healthFindingsFresh.body });
    mockFetchQueue.mockResolvedValue(EMPTY_QUEUE);
    render(<ServiceKpiBand fleetId="flt-1" />);
    const card = await screen.findByTestId("kpi-open-faults");
    await waitFor(() => expect(screen.getByTestId("kpi-open-faults-value")).toBeInTheDocument());
    expect(card.textContent).not.toContain("ADP data as of");
  });
});


// ── W5: real fetchPmCompliance with byStatus missing overdue → Unavailable ────
// D35 (N3 API-check-off + N5 band ?? 0) restores the cycle-1 C4 defect and passes every
// mocked test because the mocked fetchPmCompliance never exercises the API check. Driving
// the REAL fetchPmCompliance through a mocked authFetch closes that gap.
describe("ServiceKpiBand — real fetchPmCompliance, byStatus missing overdue (W5 D35)", () => {
  it(
    "real fetchPmCompliance with pmComplianceFresh body missing overdue → overdue card 'Unavailable', never a figure",
    async () => {
      // D35 (API check off + band `?? 0`): fetchPmCompliance returns kind:"ok" with missing
      // overdue, the band reads 0, and a figure appears — this test fails.
      // Unmutated: the API check rejects the body → kind:"error" → "Unavailable".
      const { fetchPmCompliance: realFn } =
        await vi.importActual<typeof import("../fleetHealthApi")>("../fleetHealthApi");
      // Other KPI sources stay mocked; only PM compliance runs the real path.
      allOk();
      mockPmCompliance.mockImplementation(realFn);
      // authFetch returns pmComplianceFresh.body with 'overdue' absent from byStatus.
      (authFetch as unknown as Mock).mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => ({
          ...contract.pmComplianceFresh.body,
          summary: {
            ...contract.pmComplianceFresh.body.summary,
            byStatus: { due: 1, current: 1, no_history: 1 }, // 'overdue' absent
          },
        }),
      } as unknown as Response);
      render(<ServiceKpiBand fleetId="flt-1" />);
      await waitFor(() => {
        expect(screen.queryByTestId("kpi-overdue-service-value")).not.toBeInTheDocument();
        expect(screen.getByTestId("kpi-overdue-service")).toHaveTextContent("Unavailable");
      });
    },
  );
});


// ── W2 (cycle 3): real fetchPmCompliance with summary=null → overdue card 'Unavailable' ────
// Drives the real fetchPmCompliance through a mocked authFetch that returns the P-A1 body
// (no rows, coverage unknown).  Without the null-summary guard in ServiceKpiBand the card
// would show "0 · service tasks overdue"; with it, it shows Unavailable.
describe("ServiceKpiBand — real fetchPmCompliance, summary null (W2 G7F3.2)", () => {
  it(
    "no-row fleet with unknown coverage: overdue card 'Unavailable', never a figure",
    async () => {
      const { fetchPmCompliance: realFn } =
        await vi.importActual<typeof import("../fleetHealthApi")>("../fleetHealthApi");
      allOk();
      mockPmCompliance.mockImplementation(realFn);
      (authFetch as unknown as Mock).mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => ({
          ...contract.pmComplianceFresh.body,
          summary: null,
          fleetCovered: null,
          managedVehicles: null,
          data: [],
          total: 0,
          dataAsOf: null,
        }),
      } as unknown as Response);
      render(<ServiceKpiBand fleetId="flt-beta" />);
      await waitFor(() => {
        expect(screen.queryByTestId("kpi-overdue-service-value")).not.toBeInTheDocument();
        expect(screen.getByTestId("kpi-overdue-service")).toHaveTextContent("Unavailable");
        expect(screen.getByTestId("kpi-overdue-service")).toHaveTextContent("isn't known yet");
      });
    },
  );
});
