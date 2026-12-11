// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * F2.2 — Behavioural dedup test for ServiceDashboard (T4.2 fix extension).
 *
 * Spec: .kiro/specs/2026-10-26-fi-screens-fix-batch
 * Review finding: review-g234-cycle1.md Warning #3 — the T4.2 dedup is keyed
 * only on alertId. Two ALERT rows for the same underlying event can carry
 * DIFFERENT alertIds (e.g. two telemetry processor runs writing separate IDs
 * for the same fault), so the existing dedup does not collapse them.
 *
 * This test is BEHAVIOURAL: it renders ServiceDashboard with a fixture that
 * contains TWO ALERT rows for the SAME vehicleId + SAME alertType, with
 * DIFFERENT alertIds and DIFFERENT createdDates. After the F2.2 fix it asserts:
 *   1. The Alerts tab counter shows "(1)", not "(2)".
 *   2. The table header pager "1-1 of 1" shows one row, not two.
 *   3. The surviving row is the NEWER one (higher createdDate).
 *
 * Mutation (documented in decisions.md § "F2.2 mutation caught"):
 *   Adding alertId to the dedup key (key = vehicleId+alertType+alertId) means
 *   two rows with different alertIds never match. The test FAILS: both rows
 *   survive dedup, tab shows "(2)", pager shows "1-2 of 2".
 */

import React from "react";
import { render, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, it, expect, vi, beforeEach } from "vitest";

// ── Module mocks (must precede any import of the mocked module) ──────────────

vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com",
  isDemoMode: () => false,
}));
vi.mock("../../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({
    selectedFleetId: "__all__",
    setSelectedFleetId: vi.fn(),
  })),
  FleetFilterProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock("../../../fleet-picker/useFleetSelection", () => ({
  ALL_FLEETS_ID: "__all__",
}));
vi.mock("../../../../hooks/useDealerOptions", () => ({
  useDealerOptions: vi.fn(() => ({ options: [], status: "loading", error: undefined })),
  dealerPlaceholder: vi.fn(() => "Choose a service center…"),
}));
// Stub heavy child components that are rendered inside other tabs — they have
// their own fetch/context needs which are irrelevant to the dedup assertion.
vi.mock("../../../fleet-health/ServiceKpiBand", () => ({
  default: () => <div data-testid="kpi-band-stub" />,
}));
vi.mock("../../../fleet-health/FaultsTab", () => ({
  default: () => <div data-testid="faults-stub" />,
}));
vi.mock("../../../fleet-health/HealthFindingsTab", () => ({
  default: () => <div data-testid="health-stub" />,
}));
vi.mock("../../../fleet-intelligence/action-queue/ActionQueuePanel", () => ({
  default: () => <div data-testid="queue-stub" />,
}));

// ── Post-mock imports ────────────────────────────────────────────────────────

import { authFetch } from "../../../../utils/authFetch";
import ServiceDashboard from "../ServiceDashboard";

const mockAuthFetch = vi.mocked(authFetch);

// ── Fixture ──────────────────────────────────────────────────────────────────

const VEHICLE_ID = "VEH-0000000000013";
const ALERT_TYPE = "maintenance.coolant_critical_overheat";
const OLDER_ALERT_ID = "alert-older-aaa-111";
const NEWER_ALERT_ID = "alert-newer-bbb-222";
// Different createdDate values so we can assert which row survived.
// NEWER_CREATED > OLDER_CREATED so the newer one (bbb-222) should survive.
const OLDER_CREATED = 1_700_000_001_000; // ms epoch — earlier
const NEWER_CREATED = 1_700_000_002_000; // ms epoch — later

// The two rows differ by alertId and createdDate only. estimatedCost also
// differs so the table cell gives us a renderable assertion on which row won.
const OLDER_COST = 100;
const NEWER_COST = 200;

const duplicateAlertRows = [
  {
    alertId: OLDER_ALERT_ID,
    vehicleId: VEHICLE_ID,
    vin: "1HTMM5245PH599001",
    alertType: ALERT_TYPE,
    category: "CRITICAL",
    severity: "CRITICAL",
    status: "OPEN",
    message: "Coolant system overheat — older occurrence",
    estimatedCost: OLDER_COST,
    estimatedDuration: 2,
    createdDate: OLDER_CREATED,
  },
  {
    alertId: NEWER_ALERT_ID,
    vehicleId: VEHICLE_ID,
    vin: "1HTMM5245PH599001",
    alertType: ALERT_TYPE,
    category: "CRITICAL",
    severity: "CRITICAL",
    status: "OPEN",
    message: "Coolant system overheat — newer occurrence",
    estimatedCost: NEWER_COST,
    estimatedDuration: 2,
    createdDate: NEWER_CREATED,
  },
];

/** Returns a Fetch-compatible Response mock for each URL ServiceDashboard calls. */
function dispatchFetch(url: string): { ok: boolean; status: number; json: () => Promise<unknown> } {
  if (url.includes("/maintenance-alerts")) {
    return { ok: true, status: 200, json: () => Promise.resolve({ alerts: duplicateAlertRows }) };
  }
  if (url.includes("/service-history")) {
    // Empty service-history: no SERVICE rows, so dedup output is purely the
    // deduped ALERT rows. Matches the T4.2 investigation (steady-state path).
    return { ok: true, status: 200, json: () => Promise.resolve({ serviceRecords: [] }) };
  }
  if (url.includes("/vehicles")) {
    // VIN map used by the schedule modal — empty is fine for this test.
    return { ok: true, status: 200, json: () => Promise.resolve({ vehicles: [] }) };
  }
  return { ok: false, status: 404, json: () => Promise.resolve({ error: "not found" }) };
}

function renderDashboard() {
  return render(
    <MemoryRouter>
      <ServiceDashboard />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mockAuthFetch.mockImplementation(
    async (url: RequestInfo | URL) => dispatchFetch(String(url)) as unknown as Response,
  );
});

// ── Assertions ───────────────────────────────────────────────────────────────

describe("ServiceDashboard — ALERT dedup by (vehicleId, alertType) — F2.2", () => {
  it("Alerts tab counter shows '(1)' when two ALERT rows share vehicleId+alertType", async () => {
    // BEFORE F2.2 fix: alertId-only dedup keeps BOTH rows (different alertIds),
    // so openAlerts.length = 2 → tab label = "Alerts (2)". This test FAILS.
    // AFTER F2.2 fix: (vehicleId, alertType) dedup collapses to 1 row → "Alerts (1)".
    const { container } = renderDashboard();
    await waitFor(
      () => {
        expect(container.textContent).toContain("Alerts (1)");
      },
      { timeout: 4000 },
    );
    // Confirm we are NOT seeing the pre-fix "(2)" count.
    expect(container.textContent).not.toContain("Alerts (2)");
  });

  it("table pager shows '1-1 of 1' (one row), not two rows, after dedup", async () => {
    // The counter prop on the Table Header: `(1-1 of 1)` for 1 row.
    // BEFORE fix: `(1-2 of 2)` — two rows visible.
    const { container } = renderDashboard();
    await waitFor(
      () => {
        expect(container.textContent).toContain("1-1 of 1");
      },
      { timeout: 4000 },
    );
    expect(container.textContent).not.toContain("1-2 of 2");
  });

  it("the surviving row is the NEWER one — estimatedCost $200, not $100", async () => {
    // The Est. Cost column renders `$${item.estimatedCost}`. The NEWER row has
    // estimatedCost=200, the OLDER has 100. After dedup, only the newer survives.
    const { container } = renderDashboard();
    await waitFor(
      () => {
        expect(container.textContent).toContain("$200");
      },
      { timeout: 4000 },
    );
    // The older row must NOT appear.
    expect(container.textContent).not.toContain("$100");
  });
});
