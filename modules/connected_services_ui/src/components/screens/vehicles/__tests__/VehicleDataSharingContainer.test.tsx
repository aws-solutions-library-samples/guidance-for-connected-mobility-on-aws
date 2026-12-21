// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * VehicleDataSharingContainer.test.tsx
 *
 * Spec: `.kiro/specs/2026-11-09-cs-data-products/` Task 6.2 (S4).
 *
 * Data comes from `src/api/__fixtures__/data-sharing-contract.json`;
 * the client module is mocked throughout.
 *
 * Covers:
 *  1. Owner: values in their own row (subject_type, state, explicit)
 *  2. Fleet: subject_type label
 *  3. Latest-3 history newest first; only 3 shown when >3 available
 *  4. Link "Consent & Privacy" → /compliance/consent?vin=<vin>  (click + location probe)
 *  5. VIN A→B rerender: refetches, drops stale answer
 *  6. Each state: loading, not-configured, 404, error
 */

import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import React from "react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import VehicleDataSharingContainer from "../VehicleDataSharingContainer";
import CONTRACT from "../../../../api/__fixtures__/data-sharing-contract.json";
import { SubscriptionsApiError } from "../../../../api/subscriptionsClient";

// ── Mock the client module ────────────────────────────────────────────────────

vi.mock("../../../../api/subscriptionsClient", async (importActual) => {
  const actual = await importActual<typeof import("../../../../api/subscriptionsClient")>();
  return {
    ...actual,
    fetchVehicleConsent: vi.fn(),
  };
});

import { fetchVehicleConsent } from "../../../../api/subscriptionsClient";
const mockFetch = vi.mocked(fetchVehicleConsent);

// ── Helpers ───────────────────────────────────────────────────────────────────

const VIN_OWNER = CONTRACT.consent_vehicle_owner.body.vin; // MRDN0000001000006
const VIN_FLEET = CONTRACT.consent_vehicle_fleet.body.vin; // MRDN0000001000004

function renderDS(vin: string) {
  return render(
    <MemoryRouter>
      <VehicleDataSharingContainer vin={vin} />
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

// ── 1. Owner consent data — values in their own row ───────────────────────────

describe("owner consent: values in their own row", () => {
  it("shows subject_type label 'Owner' in its own cell", async () => {
    mockFetch.mockResolvedValue(CONTRACT.consent_vehicle_owner.body as never);
    renderDS(VIN_OWNER);
    await waitFor(() =>
      expect(screen.getByTestId("ds-subject-type").textContent).toBe("Owner"),
    );
  });

  it("shows consent state 'Revoked' for energy_and_charging in its own cell", async () => {
    mockFetch.mockResolvedValue(CONTRACT.consent_vehicle_owner.body as never);
    renderDS(VIN_OWNER);
    await waitFor(() =>
      expect(screen.getByTestId("ds-state-energy_and_charging").textContent).toBe("Revoked"),
    );
  });

  it("shows explicit 'Yes' for energy_and_charging in its own cell", async () => {
    mockFetch.mockResolvedValue(CONTRACT.consent_vehicle_owner.body as never);
    renderDS(VIN_OWNER);
    await waitFor(() =>
      expect(screen.getByTestId("ds-explicit-energy_and_charging").textContent).toBe("Yes"),
    );
  });
});

// ── 2. Fleet consent data ─────────────────────────────────────────────────────

describe("fleet consent: subject_type label", () => {
  it("shows 'Fleet customer's agreement' for fleet_customer VIN", async () => {
    mockFetch.mockResolvedValue(CONTRACT.consent_vehicle_fleet.body as never);
    renderDS(VIN_FLEET);
    await waitFor(() =>
      expect(screen.getByTestId("ds-subject-type").textContent).toBe(
        "Fleet customer's agreement",
      ),
    );
  });
});

// ── 3. Latest-3 history, newest first ────────────────────────────────────────

describe("history: latest-3 newest first", () => {
  it("shows history rows newest-first for owner contract (2 entries)", async () => {
    mockFetch.mockResolvedValue(CONTRACT.consent_vehicle_owner.body as never);
    renderDS(VIN_OWNER);
    await waitFor(() => expect(screen.getByTestId("ds-history-table")).toBeTruthy());

    const table = screen.getByTestId("ds-history-table");
    const rows = table.querySelectorAll("tbody tr");
    // owner: revoked 2026-11-12 is newer than granted 2026-11-10
    expect(rows[0].textContent).toContain("2026-11-12");
    expect(rows[1].textContent).toContain("2026-11-10");
  });

  it("shows only the 3 newest when there are 4 entries, omitting the oldest", async () => {
    const fourEntries = {
      ...CONTRACT.consent_vehicle_owner.body,
      history: [
        {
          purpose: "energy_and_charging",
          event: "revoked",
          channel: "companion_app",
          notice_version: "v1.0",
          explicit: true,
          at: "2026-11-12T10:00:00.000Z",
        },
        {
          purpose: "energy_and_charging",
          event: "granted",
          channel: "companion_app",
          notice_version: "v1.0",
          explicit: true,
          at: "2026-11-10T10:00:00.000Z",
        },
        {
          purpose: "energy_and_charging",
          event: "revoked",
          channel: "companion_app",
          notice_version: "v1.0",
          explicit: true,
          at: "2026-11-08T10:00:00.000Z",
        },
        {
          purpose: "energy_and_charging",
          event: "granted",
          channel: "companion_app",
          notice_version: "v1.0",
          explicit: false,
          at: "2026-11-05T10:00:00.000Z", // oldest — must NOT appear
        },
      ],
    };
    mockFetch.mockResolvedValue(fourEntries as never);
    renderDS(VIN_OWNER);
    await waitFor(() => expect(screen.getByTestId("ds-history-table")).toBeTruthy());

    const table = screen.getByTestId("ds-history-table");
    const rows = table.querySelectorAll("tbody tr");
    expect(rows).toHaveLength(3);
    expect(table.textContent).not.toContain("2026-11-05");
    expect(rows[0].textContent).toContain("2026-11-12"); // newest first
  });
});

// ── 4. Link: click + location probe ──────────────────────────────────────────

describe("Consent & Privacy link navigation", () => {
  const LocationProbe: React.FC = () => {
    const loc = useLocation();
    return (
      <div
        data-testid="loc-probe"
        data-pathname={loc.pathname}
        data-search={loc.search}
      />
    );
  };

  it("navigates to /compliance/consent?vin=<vin> when the link is clicked", async () => {
    mockFetch.mockResolvedValue(CONTRACT.consent_vehicle_owner.body as never);

    render(
      <MemoryRouter initialEntries={["/"]}>
        <VehicleDataSharingContainer vin={VIN_OWNER} />
        <LocationProbe />
      </MemoryRouter>,
    );

    await waitFor(() => screen.getByText("Consent & Privacy"));
    await userEvent.click(screen.getByText("Consent & Privacy"));

    const probe = screen.getByTestId("loc-probe");
    expect(probe.dataset.pathname).toBe("/compliance/consent");
    expect(probe.dataset.search).toBe(`?vin=${encodeURIComponent(VIN_OWNER)}`);
  });
});

// ── 5. VIN A→B rerender ───────────────────────────────────────────────────────

describe("vin prop change", () => {
  it("drops stale answer: holds first VIN pending, rerenders second, resolves first late, first VIN data never shows", async () => {
    let resolveOwner!: (v: unknown) => void;
    const ownerPending = new Promise<unknown>((res) => { resolveOwner = res; });

    mockFetch
      .mockReturnValueOnce(ownerPending as never)
      .mockResolvedValueOnce(CONTRACT.consent_vehicle_fleet.body as never);

    const { rerender } = render(
      <MemoryRouter>
        <VehicleDataSharingContainer vin={VIN_OWNER} />
      </MemoryRouter>,
    );

    // Owner fetch pending — loading shown, no data yet
    expect(screen.getByTestId("ds-loading")).toBeTruthy();
    expect(screen.queryByTestId("ds-subject-type")).toBeNull();

    // Switch to fleet VIN before owner resolves
    rerender(
      <MemoryRouter>
        <VehicleDataSharingContainer vin={VIN_FLEET} />
      </MemoryRouter>,
    );

    // Fleet resolves — fleet subject_type appears
    await waitFor(() =>
      expect(screen.getByTestId("ds-subject-type").textContent).toBe(
        "Fleet customer's agreement",
      ),
    );

    // Resolve the stale owner fetch; await ownerPending inside act so the continuation
    // runs before act flushes state updates — catches a missing `if (cancelled) return;`
    await act(async () => {
      resolveOwner(CONTRACT.consent_vehicle_owner.body);
      await ownerPending; // let the VIN_OWNER continuation run before act flushes
    });

    // Stale answer dropped — fleet data persists, owner data never appeared
    expect(screen.getByTestId("ds-subject-type").textContent).toBe("Fleet customer's agreement");
    expect(screen.queryByText("Owner")).toBeNull();
  });
});

// ── 6. Each state ─────────────────────────────────────────────────────────────

describe("loading state", () => {
  it("shows the loading indicator and no loaded content while fetch is pending", () => {
    mockFetch.mockReturnValue(new Promise(() => {})); // never resolves
    renderDS(VIN_OWNER);
    expect(screen.getByTestId("ds-loading")).toBeTruthy();
    expect(screen.queryByTestId("ds-subject-type")).toBeNull();
  });
});

describe("not-configured state", () => {
  it("shows the not-configured message when the API returns null", async () => {
    mockFetch.mockResolvedValue(null);
    renderDS(VIN_OWNER);
    await waitFor(() =>
      expect(screen.getByText(/isn't configured for this portal/)).toBeTruthy(),
    );
  });
});

describe("404 state", () => {
  it("shows 'No vehicle with this VIN' message on a 404 error", async () => {
    mockFetch.mockRejectedValue(
      new SubscriptionsApiError("/admin/consent/vehicles/VIN", 404, "Not Found"),
    );
    renderDS(VIN_OWNER);
    await waitFor(() =>
      expect(screen.getByText(/No vehicle with this VIN in the data-sharing service/)).toBeTruthy(),
    );
  });
});

describe("error state", () => {
  it("shows the error message on a non-404 HTTP error", async () => {
    mockFetch.mockRejectedValue(
      new SubscriptionsApiError("/admin/consent/vehicles/VIN", 500, "Internal Server Error"),
    );
    renderDS(VIN_OWNER);
    await waitFor(() =>
      expect(screen.getByText(/Couldn't load data sharing information/)).toBeTruthy(),
    );
  });
});

// ── W11: null subject_type and no-records messages ────────────────────────────

describe("null subject_type with no records (W11)", () => {
  it("shows 'No consent covers this car (no data subject)' when subject_type is null and records empty", async () => {
    mockFetch.mockResolvedValue({
      vin: VIN_OWNER,
      subject_type: null,
      records: [],
      history: [],
    } as never);
    renderDS(VIN_OWNER);
    await waitFor(() =>
      expect(screen.getByText(/No consent covers this car \(no data subject\)/)).toBeTruthy(),
    );
    expect(screen.queryByTestId("ds-records-table")).toBeNull();
  });

  it("shows 'No consent records' when subject exists but records are empty", async () => {
    mockFetch.mockResolvedValue({
      vin: VIN_OWNER,
      subject_type: "owner",
      records: [],
      history: [],
    } as never);
    renderDS(VIN_OWNER);
    await waitFor(() =>
      expect(screen.getByText(/No consent records/)).toBeTruthy(),
    );
    expect(screen.queryByTestId("ds-records-table")).toBeNull();
  });
});

// ── W12: history event labeling ────────────────────────────────────────────────

describe("history event labeling (W12)", () => {
  it("routes event through CONSENT_EVENT_LABELS; unknown event reads 'Unknown (<code>)'", async () => {
    mockFetch.mockResolvedValue({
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
    renderDS(VIN_OWNER);
    await waitFor(() => expect(screen.getByTestId("ds-history-table")).toBeTruthy());
    expect(screen.getByTestId("ds-history-event-0").textContent).toBe("Unknown (unknown_future_code)");
  });
});

// ── Display (dp1 display fixes) ───────────────────────────────────────────────

describe("display: Cloudscape tables and readable times", () => {
  it("records and history are borderless Cloudscape tables, not bare HTML tables", async () => {
    mockFetch.mockResolvedValue(CONTRACT.consent_vehicle_owner.body as never);
    const { container } = renderDS(VIN_OWNER);
    await waitFor(() => expect(screen.getByTestId("ds-history-table")).toBeTruthy());
    for (const id of ["ds-records-table", "ds-history-table"]) {
      const root = screen.getByTestId(id);
      expect(root.querySelector('[class*="awsui_variant-borderless_wih1l"]')).not.toBeNull();
      expect(root.querySelectorAll("th").length).toBeGreaterThan(0);
    }
    // No hand-built <table> outside a Cloudscape table root.
    const bare = Array.from(container.querySelectorAll("table")).filter(
      (t) => !t.closest('[data-testid="ds-records-table"], [data-testid="ds-history-table"]'),
    );
    expect(bare).toHaveLength(0);
  });

  it("shows times as 'YYYY-MM-DD HH:MM UTC' and never a raw ISO string", async () => {
    mockFetch.mockResolvedValue(CONTRACT.consent_vehicle_owner.body as never);
    const { container } = renderDS(VIN_OWNER);
    await waitFor(() => expect(screen.getByTestId("ds-history-table")).toBeTruthy());
    expect(container.textContent).not.toMatch(/\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/);
    expect(screen.getByTestId("ds-history-at-0").textContent).toMatch(
      /^\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC$/,
    );
    expect(screen.getByTestId("ds-granted-at-energy_and_charging").textContent).toMatch(
      /^\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC$/,
    );
  });
});
