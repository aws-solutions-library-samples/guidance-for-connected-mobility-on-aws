// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * ConsentPrivacyView tests — Task 5.3
 *
 * Spec: .kiro/specs/2026-11-09-cs-data-products/tasks.md § Group 5 5.3
 *
 * Data comes from the real handler contract JSON
 * (`src/api/__fixtures__/data-sharing-contract.json`) so the screen is
 * tested against the shapes the real API writes.
 *
 * The client module is mocked: each suite configures the three functions
 * (`fetchConsentCoverage`, `fetchVehicleConsent`, `fetchConsentRequests`)
 * to resolve with or reject from the contract fixture cases.
 *
 * ## What is asserted
 *
 * 1. Settle marker present.
 * 2. Coverage: each purpose row shows valid / revoked / never-asked counts.
 * 3. VIN owner: subject_type label, records (state, explicit), history newest first.
 * 4. VIN fleet: fleet_customer subject_type label.
 * 5. `?vin=` in-place change: navigating to a new VIN reloads the lookup.
 * 6. 404 unknown VIN reads plainly (not an error banner).
 * 7. DSR log: type, regime, due date and window (the "check against current law" note once,
 *    in the header, not on each row), state, overdue badge.
 * 10. Display (dp1): counts with thousands separators, timestamps as "YYYY-MM-DD HH:MM UTC",
 *    no raw ISO string anywhere on the screen.
 * 8. No subscriber column in any container.
 * 9. Not-configured state (null return) renders info banner inside each container.
 */

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import ConsentPrivacyView from "../ConsentPrivacyView";
import CONTRACT from "../../../../api/__fixtures__/data-sharing-contract.json";
import { SubscriptionsApiError } from "../../../../api/subscriptionsClient";

// ── Mock the client module ────────────────────────────────────────────────────

vi.mock("../../../../api/subscriptionsClient", async (importActual) => {
  const actual = await importActual<typeof import("../../../../api/subscriptionsClient")>();
  return {
    ...actual,
    fetchConsentCoverage: vi.fn(),
    fetchVehicleConsent: vi.fn(),
    fetchConsentRequests: vi.fn(),
  };
});

import {
  fetchConsentCoverage,
  fetchVehicleConsent,
  fetchConsentRequests,
} from "../../../../api/subscriptionsClient";

const mockCoverage = vi.mocked(fetchConsentCoverage);
const mockVehicle = vi.mocked(fetchVehicleConsent);
const mockRequests = vi.mocked(fetchConsentRequests);

// ── Helpers ───────────────────────────────────────────────────────────────────

function renderView(initialPath = "/compliance/consent") {
  return render(
    <MemoryRouter initialEntries={[initialPath]}>
      <Routes>
        <Route path="/compliance/consent" element={<ConsentPrivacyView />} />
      </Routes>
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

// ── 1. Settle marker ──────────────────────────────────────────────────────────

describe("settle marker", () => {
  beforeEach(() => {
    mockCoverage.mockResolvedValue(CONTRACT.consent_coverage.body as never);
    mockVehicle.mockResolvedValue(null);
    mockRequests.mockResolvedValue(CONTRACT.consent_requests.body as never);
  });

  it("renders the settle marker in the DOM", async () => {
    renderView();
    await waitFor(() =>
      expect(screen.getByTestId("consent-privacy-settle-marker").textContent).toContain(
        "cs-settle-consent-privacy-policy-version-table",
      ),
    );
  });
});

// ── 2. Coverage per purpose ───────────────────────────────────────────────────

describe("consent_coverage", () => {
  beforeEach(() => {
    mockCoverage.mockResolvedValue(CONTRACT.consent_coverage.body as never);
    mockVehicle.mockResolvedValue(null);
    mockRequests.mockResolvedValue(CONTRACT.consent_requests.body as never);
  });

  it("renders the coverage table", async () => {
    renderView();
    await waitFor(() => expect(screen.getByTestId("coverage-table")).toBeTruthy());
  });

  it("shows valid, revoked, never_asked counts for energy_and_charging in their own cells", async () => {
    renderView();
    const purpose = "energy_and_charging";
    await waitFor(() => expect(screen.getByTestId(`coverage-purpose-${purpose}`)).toBeTruthy());

    expect(screen.getByTestId(`coverage-valid-${purpose}`).textContent).toBe("2");
    expect(screen.getByTestId(`coverage-revoked-${purpose}`).textContent).toBe("1");
    expect(screen.getByTestId(`coverage-never-asked-${purpose}`).textContent).toBe("0");
  });

  it("shows never_asked=3 for fleet_operations", async () => {
    renderView();
    await waitFor(() =>
      expect(screen.getByTestId("coverage-never-asked-fleet_operations").textContent).toBe("3"),
    );
  });
});

// ── 3. VIN lookup — owner ─────────────────────────────────────────────────────

describe("consent_vehicle_owner", () => {
  beforeEach(() => {
    mockCoverage.mockResolvedValue(CONTRACT.consent_coverage.body as never);
    mockVehicle.mockResolvedValue(CONTRACT.consent_vehicle_owner.body as never);
    mockRequests.mockResolvedValue(CONTRACT.consent_requests.body as never);
  });

  it("shows subject_type label 'Owner' for owner VIN", async () => {
    renderView("/compliance/consent?vin=MRDN0000001000006");
    await waitFor(() =>
      expect(screen.getByTestId("vehicle-subject-type").textContent).toBe("Owner"),
    );
  });

  it("shows current record state 'Revoked' for energy_and_charging", async () => {
    renderView("/compliance/consent?vin=MRDN0000001000006");
    await waitFor(() =>
      expect(
        screen.getByTestId("record-state-energy_and_charging").textContent,
      ).toContain("Revoked"),
    );
  });

  it("shows explicit=Yes for energy_and_charging record", async () => {
    renderView("/compliance/consent?vin=MRDN0000001000006");
    await waitFor(() =>
      expect(
        screen.getByTestId("record-explicit-energy_and_charging").textContent,
      ).toBe("Yes"),
    );
  });

  it("history is newest first: revoked entry appears before granted", async () => {
    renderView("/compliance/consent?vin=MRDN0000001000006");
    await waitFor(() =>
      expect(screen.getByTestId("vehicle-history-table")).toBeTruthy(),
    );

    const history = screen.getByTestId("vehicle-history-table");
    const revokedAt = history.querySelector(
      '[data-testid="history-at-energy_and_charging-revoked"]',
    );
    const grantedAt = history.querySelector(
      '[data-testid="history-at-energy_and_charging-granted"]',
    );
    expect(revokedAt).toBeTruthy();
    expect(grantedAt).toBeTruthy();

    // Newest first: revoked (2026-11-12) precedes granted (2026-11-10) in DOM order
    const allRows = history.querySelectorAll("tr");
    let revokedRow = -1;
    let grantedRow = -1;
    allRows.forEach((tr, i) => {
      if (tr.textContent?.includes("2026-11-12")) revokedRow = i;
      if (tr.textContent?.includes("2026-11-10")) grantedRow = i;
    });
    expect(revokedRow).toBeGreaterThan(0);
    expect(grantedRow).toBeGreaterThan(0);
    expect(revokedRow).toBeLessThan(grantedRow);
  });
});

// ── 4. VIN lookup — fleet customer ────────────────────────────────────────────

describe("consent_vehicle_fleet", () => {
  beforeEach(() => {
    mockCoverage.mockResolvedValue(CONTRACT.consent_coverage.body as never);
    mockVehicle.mockResolvedValue(CONTRACT.consent_vehicle_fleet.body as never);
    mockRequests.mockResolvedValue(CONTRACT.consent_requests.body as never);
  });

  it("shows subject_type label for fleet_customer", async () => {
    renderView("/compliance/consent?vin=MRDN0000001000004");
    await waitFor(() =>
      expect(screen.getByTestId("vehicle-subject-type").textContent).toBe(
        "Fleet customer's agreement",
      ),
    );
  });

  it("shows current record state 'Consented' for energy_and_charging", async () => {
    renderView("/compliance/consent?vin=MRDN0000001000004");
    await waitFor(() =>
      expect(
        screen.getByTestId("record-state-energy_and_charging").textContent,
      ).toContain("Consented"),
    );
  });
});

// ── 5. ?vin= in-place change ──────────────────────────────────────────────────

describe("?vin= in-place change", () => {
  it("fetches a new VIN when the search button is clicked", async () => {
    mockCoverage.mockResolvedValue(CONTRACT.consent_coverage.body as never);
    mockVehicle.mockResolvedValue(CONTRACT.consent_vehicle_owner.body as never);
    mockRequests.mockResolvedValue(CONTRACT.consent_requests.body as never);

    const user = userEvent.setup();
    renderView("/compliance/consent");

    // Type in the VIN
    const input = screen.getByTestId("vin-input");
    await user.clear(input);
    await user.type(input, "MRDN0000001000006");

    const btn = screen.getByTestId("vin-search-button");
    await user.click(btn);

    // fetchVehicleConsent must be called with the new VIN
    await waitFor(() => expect(mockVehicle).toHaveBeenCalledWith("MRDN0000001000006"));
  });

  it("fetches via Enter key", async () => {
    mockCoverage.mockResolvedValue(CONTRACT.consent_coverage.body as never);
    mockVehicle.mockResolvedValue(CONTRACT.consent_vehicle_owner.body as never);
    mockRequests.mockResolvedValue(CONTRACT.consent_requests.body as never);

    const user = userEvent.setup();
    renderView("/compliance/consent");

    const input = screen.getByTestId("vin-input");
    await user.clear(input);
    await user.type(input, "MRDN0000001000006{Enter}");

    await waitFor(() => expect(mockVehicle).toHaveBeenCalledWith("MRDN0000001000006"));
  });

  it("re-fetches when ?vin= changes from ?vin=A to ?vin=B", async () => {
    // First render with VIN A
    mockCoverage.mockResolvedValue(CONTRACT.consent_coverage.body as never);
    mockVehicle.mockResolvedValue(CONTRACT.consent_vehicle_owner.body as never);
    mockRequests.mockResolvedValue(CONTRACT.consent_requests.body as never);

    const user = userEvent.setup();
    renderView("/compliance/consent?vin=MRDN0000001000006");

    await waitFor(() => expect(mockVehicle).toHaveBeenCalledWith("MRDN0000001000006"));

    // Change to VIN B
    const input = screen.getByTestId("vin-input");
    await user.clear(input);
    await user.type(input, "MRDN0000001000004{Enter}");

    await waitFor(() => expect(mockVehicle).toHaveBeenCalledWith("MRDN0000001000004"));
  });
});

// ── 6. 404 / unknown VIN reads plainly ───────────────────────────────────────

describe("unknown VIN 404", () => {
  it("shows 'No vehicle with this VIN' info message, not an error", async () => {
    mockCoverage.mockResolvedValue(CONTRACT.consent_coverage.body as never);
    mockVehicle.mockRejectedValue(
      new SubscriptionsApiError("/admin/consent/vehicles/BADVIN", 404, "Not Found"),
    );
    mockRequests.mockResolvedValue(CONTRACT.consent_requests.body as never);

    renderView("/compliance/consent?vin=BADVIN");

    await waitFor(() => {
      const el = screen.getByTestId("vin-not-found");
      expect(el).toBeTruthy();
      expect(el.textContent).toContain("No vehicle with this VIN in the data-sharing service");
    });
    // Must not show the error alert
    expect(screen.queryByTestId("vin-error")).toBeNull();
  });
});

// ── 7. DSR log ────────────────────────────────────────────────────────────────

describe("consent_requests", () => {
  beforeEach(() => {
    mockCoverage.mockResolvedValue(CONTRACT.consent_coverage.body as never);
    mockVehicle.mockResolvedValue(null);
    mockRequests.mockResolvedValue(CONTRACT.consent_requests.body as never);
  });

  it("renders the DSR table", async () => {
    renderView();
    await waitFor(() => expect(screen.getByTestId("dsr-table")).toBeTruthy());
  });

  it("shows the deletion DSR type as 'Deletion'", async () => {
    renderView();
    await waitFor(() =>
      expect(screen.getByTestId("dsr-type-dsr-contract-002").textContent).toBe("Deletion"),
    );
  });

  it("shows regime label 'GDPR' for the deletion request", async () => {
    renderView();
    await waitFor(() =>
      expect(screen.getByTestId("dsr-regime-dsr-contract-002").textContent).toBe("GDPR"),
    );
  });

  it("shows the due date as a date and the regime's window for the gdpr request", async () => {
    renderView();
    await waitFor(() =>
      expect(screen.getByTestId("dsr-due-dsr-contract-002").textContent).toBe("2026-12-05"),
    );
    expect(screen.getByTestId("dsr-due-rule-dsr-contract-002").textContent).toBe("One month");
  });

  it("shows the ccpa window without a per-row 'confirm' note", async () => {
    renderView();
    await waitFor(() =>
      expect(screen.getByTestId("dsr-due-rule-dsr-contract-001").textContent).toBe("45 days"),
    );
  });

  it("says once, in the log's header, to check the windows against current law", async () => {
    renderView();
    await waitFor(() => expect(screen.getByTestId("dsr-table")).toBeTruthy());
    const header = screen.getByTestId("dsr-header");
    expect(header.textContent).toMatch(/Check the windows against current law/);
    expect(screen.getByTestId("dsr-container").textContent).not.toMatch(/\(confirm\)/);
  });

  it("shows received times as 'YYYY-MM-DD HH:MM UTC'", async () => {
    renderView();
    await waitFor(() => expect(screen.getByTestId("dsr-table")).toBeTruthy());
    const received = screen.getByTestId("dsr-received-dsr-contract-002").textContent ?? "";
    expect(received).toMatch(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC$/);
  });

  it("shows overdue badge for the overdue request (dsr-contract-001)", async () => {
    renderView();
    await waitFor(() =>
      expect(screen.getByTestId("dsr-overdue-badge-dsr-contract-001")).toBeTruthy(),
    );
  });

  it("does not show overdue badge for a non-overdue request (dsr-contract-002)", async () => {
    renderView();
    await waitFor(() => expect(screen.getByTestId("dsr-table")).toBeTruthy());
    expect(screen.queryByTestId("dsr-overdue-badge-dsr-contract-002")).toBeNull();
  });

  it("shows state label 'In progress' for dsr-contract-002", async () => {
    renderView();
    await waitFor(() =>
      expect(screen.getByTestId("dsr-state-dsr-contract-002").textContent).toBe("In progress"),
    );
  });
});

// ── 8. No subscriber column ───────────────────────────────────────────────────

describe("no subscriber column", () => {
  beforeEach(() => {
    mockCoverage.mockResolvedValue(CONTRACT.consent_coverage.body as never);
    mockVehicle.mockResolvedValue(CONTRACT.consent_vehicle_owner.body as never);
    mockRequests.mockResolvedValue(CONTRACT.consent_requests.body as never);
  });

  it("coverage table has no 'Subscriber' header", async () => {
    renderView("/compliance/consent?vin=MRDN0000001000006");
    await waitFor(() => expect(screen.getByTestId("coverage-table")).toBeTruthy());
    expect(screen.queryByText(/subscriber/i)).toBeNull();
  });
});

// ── 9. Not-configured state ───────────────────────────────────────────────────

describe("not-configured (null return)", () => {
  it("shows info banner inside coverage container when API not configured", async () => {
    mockCoverage.mockResolvedValue(null);
    mockVehicle.mockResolvedValue(null);
    mockRequests.mockResolvedValue(null);

    renderView();

    await waitFor(() =>
      expect(screen.getByTestId("coverage-unavailable")).toBeTruthy(),
    );
    await waitFor(() =>
      expect(screen.getByTestId("dsr-unavailable")).toBeTruthy(),
    );
  });
});

// ── W11: null subject_type and no-records messages ────────────────────────────

describe("VIN lookup null subject and no records (W11)", () => {
  it("shows 'No consent covers this car (no data subject)' when subject_type null and records empty", async () => {
    mockCoverage.mockResolvedValue(CONTRACT.consent_coverage.body as never);
    mockVehicle.mockResolvedValue({
      vin: "MRDN0000001000006",
      subject_type: null,
      records: [],
      history: [],
    } as never);
    mockRequests.mockResolvedValue(CONTRACT.consent_requests.body as never);
    renderView("/compliance/consent?vin=MRDN0000001000006");
    await waitFor(() =>
      expect(screen.getByText(/No consent covers this car \(no data subject\)/)).toBeTruthy(),
    );
    expect(screen.queryByTestId("vehicle-records-table")).toBeNull();
  });

  it("shows 'No consent records' when subject exists but records are empty", async () => {
    mockCoverage.mockResolvedValue(CONTRACT.consent_coverage.body as never);
    mockVehicle.mockResolvedValue({
      vin: "MRDN0000001000006",
      subject_type: "owner",
      records: [],
      history: [],
    } as never);
    mockRequests.mockResolvedValue(CONTRACT.consent_requests.body as never);
    renderView("/compliance/consent?vin=MRDN0000001000006");
    await waitFor(() =>
      expect(screen.getByText(/No consent records/)).toBeTruthy(),
    );
    expect(screen.queryByTestId("vehicle-records-table")).toBeNull();
  });
});

// ── W12: history event labeling ────────────────────────────────────────────────

describe("history event labeling (W12)", () => {
  it("routes event through CONSENT_EVENT_LABELS; unknown event reads 'Unknown (<code>)'", async () => {
    mockCoverage.mockResolvedValue(CONTRACT.consent_coverage.body as never);
    mockVehicle.mockResolvedValue({
      ...CONTRACT.consent_vehicle_owner.body,
      history: [
        {
          purpose: "energy_and_charging",
          event: "unknown_future_code",
          channel: "companion_app",
          notice_version: "v1.0",
          explicit: true,
          at: "2026-11-15T10:00:00.000Z",
        },
      ],
    } as never);
    mockRequests.mockResolvedValue(CONTRACT.consent_requests.body as never);
    renderView("/compliance/consent?vin=MRDN0000001000006");
    await waitFor(() => expect(screen.getByTestId("vehicle-history-table")).toBeTruthy());
    expect(screen.getByTestId("history-event-energy_and_charging").textContent).toBe(
      "Unknown (unknown_future_code)",
    );
  });
});

// ── 10. Display (dp1 display fixes) ──────────────────────────────────────────

describe("display: counts and timestamps", () => {
  it("formats coverage counts with thousands separators", async () => {
    const body = structuredClone(CONTRACT.consent_coverage.body) as {
      purposes: Array<{ purpose: string; valid: number; revoked: number; never_asked: number }>;
    };
    body.purposes[0].valid = 4250;
    body.purposes[0].never_asked = 12000;
    mockCoverage.mockResolvedValue(body as never);
    mockVehicle.mockResolvedValue(null);
    mockRequests.mockResolvedValue(CONTRACT.consent_requests.body as never);
    renderView();
    const purpose = body.purposes[0].purpose;
    await waitFor(() =>
      expect(screen.getByTestId(`coverage-valid-${purpose}`).textContent).toBe("4,250"),
    );
    expect(screen.getByTestId(`coverage-never-asked-${purpose}`).textContent).toBe("12,000");
  });

  it("no raw ISO timestamp reaches the screen (lookup, history, requests)", async () => {
    mockCoverage.mockResolvedValue(CONTRACT.consent_coverage.body as never);
    mockVehicle.mockResolvedValue(CONTRACT.consent_vehicle_owner.body as never);
    mockRequests.mockResolvedValue(CONTRACT.consent_requests.body as never);
    renderView("/compliance/consent?vin=MRDN0000001000006");
    await waitFor(() => expect(screen.getByTestId("vehicle-history-table")).toBeTruthy());
    await waitFor(() => expect(screen.getByTestId("dsr-table")).toBeTruthy());
    expect(document.body.textContent).not.toMatch(/\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/);
    const at = screen.getByTestId("history-at-energy_and_charging-revoked").textContent ?? "";
    expect(at).toMatch(/^2026-11-12 \d{2}:\d{2} UTC$/);
  });
});

