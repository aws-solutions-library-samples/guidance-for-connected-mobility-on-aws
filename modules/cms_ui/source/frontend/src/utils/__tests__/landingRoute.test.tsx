// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Where `/` sends each role (spec 2026-10-01-fi-overview-dashboard, follow-on P6.2): pure
// dispatchers, pure product engineers and read-only connect agents land on the first item of their
// own nav; everyone else lands on the Fleet Intelligence overview. The role comes from Cognito
// groups through the real useUserRole, so canWrite and the group combinations are the app's own.
// App.routes.test.tsx ties each narrowed nav's first link in App.tsx to these routes.

import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const auth = vi.hoisted(() => ({ groups: [] as string[] }));
vi.mock("../../auth/useAuth", () => ({
  useAuth: () => ({ user: { username: "u", groups: auth.groups, roles: [] }, isAuthenticated: true, isLoading: false }),
}));
vi.mock("../../config/api", () => ({ isDemoMode: () => false, getApiEndpoint: () => "" }));

import { RootRedirect } from "../../components/common/RootRedirect";
import { LANDING_ROUTES, landingRouteFor } from "../landingRoute";
import { UI_ROUTES } from "../constants";

const Where = () => <div data-testid="where">{useLocation().pathname}</div>;

function landingFor(groups: string[]): string {
  auth.groups = groups;
  render(
    <MemoryRouter initialEntries={["/"]}>
      <Routes>
        <Route path="/" element={<RootRedirect />} />
        <Route path="*" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  );
  return screen.getByTestId("where").textContent ?? "";
}

beforeEach(() => {
  auth.groups = [];
});

describe("`/` sends each role to the first item of its own nav", () => {
  it.each([
    // The three narrowed navs.
    ["dispatcher", ["dispatcher"], UI_ROUTES.VEHICLE_MANAGEMENT],
    ["product engineer", ["product-engineer"], UI_ROUTES.FLEET_MANAGEMENT],
    ["connect agent", ["connect-agent"], UI_ROUTES.VEHICLE_MANAGEMENT],
    ["connect agent (legacy 'agent' group)", ["agent"], UI_ROUTES.VEHICLE_MANAGEMENT],
    // Combinations that keep a narrowed nav.
    ["product engineer who is also a connect agent", ["product-engineer", "connect-agent"], UI_ROUTES.FLEET_MANAGEMENT],
    ["dispatcher who is also a connect agent", ["dispatcher", "connect-agent"], UI_ROUTES.VEHICLE_MANAGEMENT],
    // Everyone else lands on the overview.
    ["platform admin", ["platform-admin"], UI_ROUTES.FI_OVERVIEW],
    ["fleet operator", ["fleet-operator"], UI_ROUTES.FI_OVERVIEW],
    ["fleet viewer", ["fleet-viewer"], UI_ROUTES.FI_OVERVIEW],
    ["fleet guest", ["fleet-guest"], UI_ROUTES.FI_OVERVIEW],
    ["connect agent who is also a fleet operator", ["connect-agent", "fleet-operator"], UI_ROUTES.FI_OVERVIEW],
    ["connect agent who is also a platform admin", ["connect-agent", "platform-admin"], UI_ROUTES.FI_OVERVIEW],
    ["product engineer who is also a fleet operator", ["product-engineer", "fleet-operator"], UI_ROUTES.FI_OVERVIEW],
    ["product engineer who is also a platform admin", ["product-engineer", "platform-admin"], UI_ROUTES.FI_OVERVIEW],
    ["dispatcher who is also a fleet operator", ["dispatcher", "fleet-operator"], UI_ROUTES.FI_OVERVIEW],
    ["no groups", [], UI_ROUTES.FI_OVERVIEW],
  ])("%s lands on %s", (_label, groups, expected) => {
    expect(landingFor(groups as string[])).toBe(expected);
  });

  it("only ever returns a route in LANDING_ROUTES", () => {
    const flags = ["isAdmin", "isOperator", "isEngineer", "isDispatcher", "isConnectAgent", "canWrite"] as const;
    for (let bits = 0; bits < 1 << flags.length; bits++) {
      const role = Object.fromEntries(flags.map((f, i) => [f, Boolean(bits & (1 << i))])) as Record<(typeof flags)[number], boolean>;
      expect(LANDING_ROUTES, JSON.stringify(role)).toContain(landingRouteFor(role));
    }
  });
});
