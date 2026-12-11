// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Tests for ChargingView — T4.3 of spec 2026-09-02-cms-fleet-intelligence-v1.
 *
 * Coverage:
 *   - Reads sessions from /api/v1/charging/sessions (not hardcoded arrays)
 *   - Reads summary from /api/v1/charging/summary
 *   - Empty state when no sessions
 *   - Error state when API fails
 *   - ProvenanceBadge visible on simulated values
 *   - Stations tab shows explicit "not implemented" (not a fabricated list)
 *   - no-fabricated-records guard will verify the hardcoded arrays are gone
 */

import React from "react";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import ChargingView from "./ChargingView";

// ---------------------------------------------------------------------------
// Mocks
// ---------------------------------------------------------------------------

vi.mock("../../utils/authFetch", () => ({
  authFetch: vi.fn(),
}));

vi.mock("../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com",
}));

import { authFetch } from "../../utils/authFetch";
const mockAuthFetch = vi.mocked(authFetch);

/** Sets up mock responses for the three endpoints in order they are called:
 *  summary, sessions, trend */
function mockAllEndpoints({
  summary = null,
  sessions = [],
  trend = null,
  summaryOk = true,
  sessionsOk = true,
}: {
  summary?: object | null;
  sessions?: object[];
  trend?: object | null;
  summaryOk?: boolean;
  sessionsOk?: boolean;
} = {}) {
  // summary
  mockAuthFetch.mockResolvedValueOnce({
    ok: summaryOk,
    status: summaryOk ? 200 : 500,
    json: () => Promise.resolve(summary ?? {}),
  } as unknown as Response);

  // sessions
  mockAuthFetch.mockResolvedValueOnce({
    ok: sessionsOk,
    status: sessionsOk ? 200 : 500,
    json: () =>
      Promise.resolve(
        sessionsOk ? { sessions } : {}
      ),
  } as unknown as Response);

  // trend (always ok with empty)
  mockAuthFetch.mockResolvedValueOnce({
    ok: true,
    json: () => Promise.resolve(trend ? { trend } : {}),
  } as unknown as Response);
}

const SAMPLE_SUMMARY = {
  sessionsToday: 5,
  bevVehicles: 12,
  kwhToday: 420,
  costMTD: 850,
  totalSessionsMTD: 47,
  provenance: "simulated",
};

const SAMPLE_SESSION = {
  sessionId: "CS-001",
  vehicleId: "VEH-007",
  startTime: "2025-09-24T09:30:00Z",
  energyKwh: 35.5,
  currentCharge: 72,
  targetCharge: 90,
  chargingRateKw: 22,
  cost: 8.50,
  provenance: "simulated",
};

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe("ChargingView — summary tiles", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders summary KPI tiles from the API response", async () => {
    mockAllEndpoints({ summary: SAMPLE_SUMMARY, sessions: [] });
    render(<ChargingView />);

    await waitFor(() => {
      // sessionsToday
      expect(screen.getByText("5")).toBeInTheDocument();
      // bevVehicles
      expect(screen.getByText("12")).toBeInTheDocument();
      // kwhToday
      expect(screen.getByText("420 kWh")).toBeInTheDocument();
    });
  });

  it("renders '—' when summary is loading / unavailable", async () => {
    mockAllEndpoints({ summary: null, sessionsOk: false, summaryOk: false });
    render(<ChargingView />);

    // During loading, KPIs show '—'
    const dashes = screen.getAllByText("—");
    expect(dashes.length).toBeGreaterThan(0);
  });
});

describe("ChargingView — sessions from live API", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders session row from API response", async () => {
    mockAllEndpoints({ summary: SAMPLE_SUMMARY, sessions: [SAMPLE_SESSION] });
    render(<ChargingView />);

    await waitFor(() => {
      expect(screen.getByText("CS-001")).toBeInTheDocument();
      expect(screen.getByText("VEH-007")).toBeInTheDocument();
    });
  });

  it("calls /api/v1/charging/sessions endpoint", async () => {
    mockAllEndpoints({ summary: SAMPLE_SUMMARY, sessions: [] });
    render(<ChargingView />);

    await waitFor(() => {
      const urls = mockAuthFetch.mock.calls.map((c) => c[0] as string);
      expect(urls.some((u) => u.includes("/api/v1/charging/sessions"))).toBe(
        true
      );
    });
  });

  it("calls /api/v1/charging/summary endpoint", async () => {
    mockAllEndpoints({ summary: SAMPLE_SUMMARY, sessions: [] });
    render(<ChargingView />);

    await waitFor(() => {
      const urls = mockAuthFetch.mock.calls.map((c) => c[0] as string);
      expect(urls.some((u) => u.includes("/api/v1/charging/summary"))).toBe(
        true
      );
    });
  });

  it("renders empty state when sessions list is empty", async () => {
    mockAllEndpoints({ summary: SAMPLE_SUMMARY, sessions: [] });
    render(<ChargingView />);

    await waitFor(() => {
      expect(screen.getByText("No charging sessions")).toBeInTheDocument();
    });
  });
});

describe("ChargingView — error states", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows error alert when summary API fails", async () => {
    mockAllEndpoints({ summaryOk: false, sessions: [] });
    render(<ChargingView />);

    await waitFor(() => {
      expect(
        screen.getByText("Failed to load charging summary")
      ).toBeInTheDocument();
    });
  });

  it("shows error alert when sessions API fails", async () => {
    mockAllEndpoints({ summary: SAMPLE_SUMMARY, sessionsOk: false });
    render(<ChargingView />);

    await waitFor(() => {
      expect(
        screen.getByText("Failed to load sessions")
      ).toBeInTheDocument();
    });
  });
});

// Simulated data carries no badge: every figure in CMS is simulated, so the
// label said nothing (user direction 2026-09-30;
// issues/2026-10-01-cms-ig-capture-defects/). Wait for real content first so
// the absence is checked against a rendered panel, not a loading spinner.
describe("ChargingView — no 'Simulated' label", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders a simulated session with no Simulated badge", async () => {
    mockAllEndpoints({ summary: SAMPLE_SUMMARY, sessions: [SAMPLE_SESSION] });
    render(<ChargingView />);

    await waitFor(() => {
      expect(screen.getAllByText(/VEH-007/).length).toBeGreaterThan(0);
    });
    expect(document.querySelector('[data-provenance="simulated"]')).toBeNull();
    expect(document.body.textContent).not.toMatch(/Simulated/);
  });
});

describe("ChargingView — station infrastructure tab", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("stations tab shows explicit not-implemented message (not fabricated data)", async () => {
    mockAllEndpoints({ summary: SAMPLE_SUMMARY, sessions: [] });
    render(<ChargingView />);

    // Wait for initial load
    await waitFor(() => {
      expect(screen.getByText("No charging sessions")).toBeInTheDocument();
    });

    // Click the Charging Infrastructure tab
    const stationsTab = screen.getByText("Charging Infrastructure");
    fireEvent.click(stationsTab);

    await waitFor(() => {
      const placeholder = document.querySelector(
        '[data-testid="stations-not-implemented"]'
      );
      expect(placeholder).not.toBeNull();
    });
  });
});




// ── issues/2026-10-09-charging-fleet-filter/ ──

describe("ChargingView — fleet filter wiring (all-fleets default)", () => {
  beforeEach(() => vi.clearAllMocks());

  it("does NOT append ?fleetId when the picker is on ALL fleets (default)", async () => {
    mockAllEndpoints({ summary: SAMPLE_SUMMARY, sessions: [] });
    render(<ChargingView />);
    await waitFor(() => expect(mockAuthFetch).toHaveBeenCalled());
    const urls = mockAuthFetch.mock.calls.map((c) => String(c[0]));
    expect(urls.some((u) => u.endsWith("/api/v1/charging/summary"))).toBe(true);
    expect(urls.every((u) => !u.includes("fleetId="))).toBe(true);
  });
});

describe("ChargingView — fleet picker narrows the fetches", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.resetModules();
  });

  it("appends ?fleetId=<id> to summary, sessions, and trend when a specific fleet is selected", async () => {
    // Replace the FleetFilter module with a stub that reports a specific fleet.
    vi.doMock("../fleet-filter/FleetFilter", () => ({
      useFleetFilter: () => ({ selectedFleetId: "FLEET-A" }),
      FleetFilterProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
    }));
    const { default: ChargingViewFresh } = await import("./ChargingView");

    mockAllEndpoints({ summary: SAMPLE_SUMMARY, sessions: [] });
    render(<ChargingViewFresh />);
    await waitFor(() => expect(mockAuthFetch).toHaveBeenCalledTimes(3));

    const urls = mockAuthFetch.mock.calls.map((c) => String(c[0]));
    for (const path of ["summary", "sessions", "trend"]) {
      const u = urls.find((x) => x.endsWith(`/api/v1/charging/${path}?fleetId=FLEET-A`));
      expect(u, `${path} should carry fleetId=FLEET-A`).toBeTruthy();
    }
  });
});
