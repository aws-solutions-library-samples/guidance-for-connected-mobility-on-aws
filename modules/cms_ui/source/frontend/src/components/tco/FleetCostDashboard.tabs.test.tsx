// SPDX-License-Identifier: Apache-2.0
//
// 1.3a: FleetCostDashboard tab container and tab selection.
// Pins: Container data-testid, default tab (cpm), URL ?tab=energy activates
// the Energy tab, unknown tab → cpm, setSearchParams replace keeps other params,
// energy tab renders the EnergyTab stub.

import React from "react";
import { render, screen, act } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation, useNavigationType } from "react-router-dom";
import { describe, it, expect, vi, beforeEach } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

vi.mock("../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com",
  isDemoMode: () => false,
}));
vi.mock("@/auth/useUserRole", () => ({
  useUserRole: () => ({
    isAdmin: true,
    isOperator: false,
    isViewer: false,
    isGuest: false,
    isConnectAgent: false,
    isEngineer: false,
    isDispatcher: false,
    canWrite: true,
    fleetIds: [] as string[],
  }),
}));

import { authFetch } from "../../utils/authFetch";
import FleetCostDashboard from "./FleetCostDashboard";
import { FleetFilterProvider } from "../fleet-filter/FleetFilter";

const mockFetch = vi.mocked(authFetch);

/** Stub all endpoints with empty-but-valid responses. */
function stubAll() {
  mockFetch.mockResolvedValue({
    ok: true,
    status: 200,
    json: () =>
      Promise.resolve({
        groupBy: "oem",
        data: [],
        provenance: "simulated",
        breakdown: {},
        summary: null,
        trend: [],
        rows: undefined,
        fleetMeanCpm: 0,
        totalCost: null,
        cost_per_mile: null,
        period_label: "",
      }),
  } as unknown as Response);
}

/** Renders the location search string and navigation type into DOM for assertion. */
function LocationProbe() {
  const { search } = useLocation();
  const navType = useNavigationType();
  return (
    <>
      <div data-testid="probe-search">{search}</div>
      <div data-testid="probe-nav-type">{navType}</div>
    </>
  );
}

function renderAt(path = "/fleet-costs") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route
          path="*"
          element={
            <FleetFilterProvider>
              <FleetCostDashboard />
              <LocationProbe />
            </FleetFilterProvider>
          }
        />
      </Routes>
    </MemoryRouter>
  );
}

describe("FleetCostDashboard — tabs container", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    stubAll();
  });

  it("renders a Container with data-testid=fleet-cost-tabs-container", () => {
    renderAt();
    expect(screen.getByTestId("fleet-cost-tabs-container")).toBeInTheDocument();
  });

  it("renders Tabs inside the container", () => {
    const { container } = renderAt();
    const wrapper = createWrapper(container);
    const tabs = wrapper.findTabs();
    expect(tabs).not.toBeNull();
  });

  it("has 'Cost per mile' (id=cpm) and 'Energy' (id=energy) tabs", () => {
    const { container } = renderAt();
    const wrapper = createWrapper(container);
    const tabs = wrapper.findTabs()!;
    expect(tabs.findTabLinkById("cpm")).not.toBeNull();
    expect(tabs.findTabLinkById("energy")).not.toBeNull();
  });
});

describe("FleetCostDashboard — default tab is cpm", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    stubAll();
  });

  it("activates the cpm tab when no ?tab param is present", () => {
    const { container } = renderAt("/fleet-costs");
    const wrapper = createWrapper(container);
    const tabs = wrapper.findTabs()!;
    // The active tab link has aria-selected=true
    const cpmTab = tabs.findTabLinkById("cpm")!;
    expect(cpmTab.getElement().getAttribute("aria-selected")).toBe("true");
  });

  it("does not render the energy-tab stub when cpm is active", () => {
    renderAt("/fleet-costs");
    expect(screen.queryByTestId("energy-tab")).not.toBeInTheDocument();
  });
});

describe("FleetCostDashboard — ?tab=energy activates Energy tab", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    stubAll();
  });

  it("activates the energy tab when ?tab=energy", () => {
    const { container } = renderAt("/fleet-costs?tab=energy");
    const wrapper = createWrapper(container);
    const tabs = wrapper.findTabs()!;
    const energyTab = tabs.findTabLinkById("energy")!;
    expect(energyTab.getElement().getAttribute("aria-selected")).toBe("true");
  });

  it("renders the EnergyTab stub when ?tab=energy", () => {
    renderAt("/fleet-costs?tab=energy");
    expect(screen.getByTestId("energy-tab")).toBeInTheDocument();
  });

  it("falls back to cpm for unknown tab param", () => {
    const { container } = renderAt("/fleet-costs?tab=unknown");
    const wrapper = createWrapper(container);
    const tabs = wrapper.findTabs()!;
    const cpmTab = tabs.findTabLinkById("cpm")!;
    expect(cpmTab.getElement().getAttribute("aria-selected")).toBe("true");
  });
});

describe("FleetCostDashboard — tab selection with setSearchParams replace", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    stubAll();
  });

  it("clicking Energy tab sets ?tab=energy and renders EnergyTab stub", async () => {
    const { container } = renderAt("/fleet-costs");
    const wrapper = createWrapper(container);
    const tabs = wrapper.findTabs()!;
    const energyLink = tabs.findTabLinkById("energy")!;
    await act(async () => {
      energyLink.click();
    });
    expect(screen.getByTestId("energy-tab")).toBeInTheDocument();
  });

  it("clicking back to cpm tab removes the energy-tab stub", async () => {
    const { container } = renderAt("/fleet-costs?tab=energy");
    const wrapper = createWrapper(container);
    const tabs = wrapper.findTabs()!;
    const cpmLink = tabs.findTabLinkById("cpm")!;
    await act(async () => {
      cpmLink.click();
    });
    expect(screen.queryByTestId("energy-tab")).not.toBeInTheDocument();
  });

  it("other URL params are preserved when switching tabs", async () => {
    const { container } = renderAt("/fleet-costs?foo=bar");
    const wrapper = createWrapper(container);
    const tabs = wrapper.findTabs()!;
    const energyLink = tabs.findTabLinkById("energy")!;
    await act(async () => {
      energyLink.click();
    });
    // energy tab is now active and EnergyTab stub is visible
    expect(screen.getByTestId("energy-tab")).toBeInTheDocument();
    // foo=bar preserved, tab=energy added
    const params1 = new URLSearchParams(screen.getByTestId("probe-search").textContent!);
    expect(params1.get("foo")).toBe("bar");
    expect(params1.get("tab")).toBe("energy");
    // navigation must be a replace, not a push
    expect(screen.getByTestId("probe-nav-type").textContent).toBe("REPLACE");

    // click back to cpm: tab param goes away, foo=bar stays
    const cpmLink = tabs.findTabLinkById("cpm")!;
    await act(async () => {
      cpmLink.click();
    });
    const params2 = new URLSearchParams(screen.getByTestId("probe-search").textContent!);
    expect(params2.has("tab")).toBe(false);
    expect(params2.get("foo")).toBe("bar");
  });
});
