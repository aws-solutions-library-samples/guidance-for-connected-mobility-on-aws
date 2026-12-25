// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * routeErrorBoundary.test.tsx — a malformed URL must not blank the portal.
 *
 * Issue: issues/2026-09-20-no-errorboundary-malformed-url-blanks-spa/
 *
 * Two properties:
 *   1. The four detail routes that decode a path parameter during render
 *      (signal, decoder manifest, vehicle model, critical event) land in their own
 *      "not found" state for an undecodable parameter (`cms%fleet`), not in a throw.
 *   2. Any render-time throw in a screen shows an error panel with the portal's
 *      navigation still on the page (screen boundary inside AppShell), and moving to
 *      another URL clears it. A throw outside a screen is caught by the app boundary.
 */

import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { MemoryRouter, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AppRoutes } from "../App";
import { RouteErrorBoundary } from "../components/layout/RouteErrorBoundary";
import { safeDecodeURIComponent } from "../components/commons/safeDecode";

vi.mock("../components/RequireAuth", () => ({
  default: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));

// Every detail screen's list fetch resolves empty, so a parameter that matches nothing
// lands in that screen's not-found state.
vi.mock("../api/dataModelClient", async (importOriginal) => {
  const orig = await importOriginal<typeof import("../api/dataModelClient")>();
  return {
    ...orig,
    fetchSignals: vi.fn(async () => ({ signals: [], count: 0 })),
    fetchDecoderManifests: vi.fn(async () => ({ decoderManifests: [], count: 0 })),
    fetchVehicleModels: vi.fn(async () => ({ modelManifests: [], count: 0 })),
    fetchCriticalEventRules: vi.fn(async () => ({ rules: [], count: 0 })),
    fetchCriticalEventsCoverage: vi.fn(async () => ({ coverage: [], count: 0 })),
  };
});

// NotFound (rendered outside AppShell for an unknown path) throws on one path only, so
// the app-level boundary can be exercised without breaking every other route.
const notFoundThrows = vi.hoisted(() => ({ on: false }));
vi.mock("../components/layout/NotFound", () => ({
  default: () => {
    if (notFoundThrows.on) {
      throw new Error("boom from NotFound");
    }
    return <div data-testid="not-found-stub">not found</div>;
  },
}));

// A screen that throws during render, standing in for any render-time defect.
vi.mock("../components/screens/compliance/AuditLogView", () => ({
  default: () => {
    throw new Error("boom from AuditLogView");
  },
}));

let consoleError: ReturnType<typeof vi.spyOn>;
beforeEach(() => {
  // React logs caught render errors; keep the run output readable.
  consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => {
  cleanup();
  consoleError.mockRestore();
});

describe("safeDecodeURIComponent", () => {
  it("decodes a valid sequence and returns a malformed one unchanged", () => {
    expect(safeDecodeURIComponent("Vehicle.Speed%2Fraw")).toBe("Vehicle.Speed/raw");
    expect(safeDecodeURIComponent("cms%fleet")).toBe("cms%fleet");
  });
});

describe("detail routes with an undecodable path parameter", () => {
  const CASES: ReadonlyArray<[string, string]> = [
    ["/data-model/signals/cms%fleet", "signal-detail-not-found"],
    ["/data-model/decoder-manifests/cms%fleet", "decoder-manifest-detail-not-found"],
    ["/data-model/vehicle-models/cms%fleet", "vehicle-model-detail-not-found"],
    ["/data-model/critical-events/cms%fleet", "critical-event-detail-not-found"],
  ];

  it.each(CASES)("%s renders its not-found state", async (url, notFoundId) => {
    render(
      <MemoryRouter initialEntries={[url]}>
        <AppRoutes />
      </MemoryRouter>,
    );
    expect(
      await screen.findByTestId(notFoundId, undefined, { timeout: 5000 }),
      `${url}: an undecodable id matches nothing, so the screen's own not-found state ` +
        "is the right landing, not an error panel or a blank page",
    ).toBeTruthy();
    expect(screen.queryByTestId("route-error-boundary")).toBeNull();
  });
});

describe("render-time throw in a screen", () => {
  it("shows the error panel with the navigation still up", async () => {
    render(
      <MemoryRouter initialEntries={["/compliance/audit-log"]}>
        <AppRoutes />
      </MemoryRouter>,
    );
    const panel = await screen.findByTestId("route-error-boundary", undefined, {
      timeout: 5000,
    });
    expect(panel.textContent).toContain("This screen couldn't be displayed");
    expect(panel.textContent).toContain("boom from AuditLogView");
    expect(
      screen.queryByTestId("side-navigation"),
      "the screen boundary sits inside AppShell, so the operator can still navigate away",
    ).toBeTruthy();
    // The panel is inside the main content area, not replacing the shell.
    expect(screen.getByTestId("app-main-content").contains(panel)).toBe(true);
  });
});

describe("render-time throw outside a screen", () => {
  afterEach(() => {
    notFoundThrows.on = false;
  });

  it("is caught by the app-level boundary", async () => {
    notFoundThrows.on = true;
    render(
      <MemoryRouter initialEntries={["/no-such-screen"]}>
        <AppRoutes />
      </MemoryRouter>,
    );
    const panel = await screen.findByTestId("route-error-boundary");
    expect(panel.textContent).toContain("The portal couldn't be displayed");
    expect(panel.textContent).toContain("boom from NotFound");
  });
});

describe("RouteErrorBoundary", () => {
  const Thrower: React.FC<{ when: boolean }> = ({ when }) => {
    if (when) throw new Error("child failed");
    return <div data-testid="child-ok">ok</div>;
  };

  it("catches a child throw and clears when resetKey changes", () => {
    const { rerender } = render(
      <RouteErrorBoundary variant="app" resetKey="/a">
        <Thrower when />
      </RouteErrorBoundary>,
    );
    expect(screen.getByTestId("route-error-boundary").textContent).toContain(
      "The portal couldn't be displayed",
    );
    // Same key: the error stays even though the child would now render.
    rerender(
      <RouteErrorBoundary variant="app" resetKey="/a">
        <Thrower when={false} />
      </RouteErrorBoundary>,
    );
    expect(screen.queryByTestId("child-ok")).toBeNull();
    // New key (the operator navigated): the child renders again.
    rerender(
      <RouteErrorBoundary variant="app" resetKey="/b">
        <Thrower when={false} />
      </RouteErrorBoundary>,
    );
    expect(screen.getByTestId("child-ok")).toBeTruthy();
    expect(screen.queryByTestId("route-error-boundary")).toBeNull();
  });

  it("navigating away from a failed screen in the portal clears the panel", async () => {
    let go: ((to: string) => void) | null = null;
    const Nav: React.FC = () => {
      const navigate = useNavigate();
      go = (to) => void navigate(to);
      return null;
    };
    render(
      <MemoryRouter initialEntries={["/compliance/audit-log"]}>
        <Nav />
        <AppRoutes />
      </MemoryRouter>,
    );
    await screen.findByTestId("route-error-boundary", undefined, { timeout: 5000 });
    await act(async () => {
      go?.("/data-model/signals/cms%fleet");
    });
    await waitFor(() => expect(screen.queryByTestId("route-error-boundary")).toBeNull());
    expect(await screen.findByTestId("signal-detail-not-found")).toBeTruthy();
  });
});
