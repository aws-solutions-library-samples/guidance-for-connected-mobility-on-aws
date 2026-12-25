// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * RequireAuth's `pathPolicy`, exercised with the CS portal's OTA-only rule (ported from the CS
 * portal's RequireAuthOtaOnly.test.tsx): a session holding only `sw-release-manager` /
 * `ota-campaign-operator` opens the Software screens that call the OTA API and nothing else; the
 * portal root sends it to OTA Campaigns. Portal groups keep every route. The rule itself is
 * defined here, as the CS portal would pass it.
 */

import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import RequireAuth from "../components/RequireAuth";
import { isAuthorized, STORAGE_KEY_ID_TOKEN, type Session } from "../auth/session";
import type { PathDecision } from "../components/RequireAuth";

const PORTAL = ["connected-services", "product-engineer", "platform-admin"];
const OTA = ["sw-release-manager", "ota-campaign-operator"];
const ALLOWED = [...PORTAL, ...OTA];
const OTA_ONLY_PATHS = ["/software/catalog", "/software/bundles", "/software/ota-campaigns", "/software/rollout",
  "/software/history"];
const OTA_ONLY_HOME = "/software/ota-campaigns";

function isOtaOnly(session: Session): boolean {
  return !isAuthorized(session, PORTAL) && isAuthorized(session, OTA);
}

function mayOpenPath(session: Session | null, pathname: string): boolean {
  if (!isAuthorized(session, ALLOWED)) return false;
  if (!isOtaOnly(session!)) return true;
  return OTA_ONLY_PATHS.some((p) => pathname === p || pathname.startsWith(p + "/"));
}

function otaPolicy(session: Session, pathname: string): PathDecision {
  if (mayOpenPath(session, pathname)) return true;
  if (isOtaOnly(session) && pathname === "/") return { redirect: OTA_ONLY_HOME };
  return false;
}

function b64url(obj: object): string {
  return btoa(JSON.stringify(obj)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=/g, "");
}

function signIn(groups: string[]) {
  const token = `${b64url({ alg: "RS256" })}.${b64url({ sub: "s1", "cognito:groups": groups,
    exp: Math.floor(Date.now() / 1000) + 3600 })}.sig`;
  sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, token);
}

function renderAt(path: string) {
  const guarded = <RequireAuth allowedGroups={ALLOWED} pathPolicy={otaPolicy}><div data-testid="screen">screen</div></RequireAuth>;
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="*" element={guarded} />
        <Route path="/software/ota-campaigns" element={<div data-testid="ota-home">ota home</div>} />
      </Routes>
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  sessionStorage.clear();
});

describe("OTA-only sessions", () => {
  it.each(["/software/catalog", "/software/bundles", "/software/ota-campaigns/c%2F1", "/software/rollout",
    "/software/history/VIN1"])("open %s", (path) => {
    signIn(["sw-release-manager"]);
    renderAt(path);
    expect(screen.getByTestId("screen")).toBeTruthy();
  });

  it.each(["/vehicles", "/software/campaigns", "/software/workbench", "/data-model/signals",
    "/software/catalogue", "/software/rolloutx"])("are refused %s", (path) => {
    signIn(["ota-campaign-operator"]);
    renderAt(path);
    expect(screen.queryByTestId("screen")).toBeNull();
  });

  it("land on OTA Campaigns from the root", () => {
    signIn(["ota-campaign-operator"]);
    renderAt("/");
    expect(screen.getByTestId("ota-home")).toBeTruthy();
  });
});

describe("portal groups are unchanged", () => {
  it.each([["connected-services"], ["product-engineer"], ["platform-admin"],
    ["platform-admin", "sw-release-manager"]])("%s opens any route", (...groups) => {
    signIn(groups);
    renderAt("/vehicles");
    expect(screen.getByTestId("screen")).toBeTruthy();
  });

  it("an unauthorized session opens nothing", () => {
    expect(mayOpenPath({ alias: "x", groups: ["fleet-viewer"] }, "/software/catalog")).toBe(false);
    expect(mayOpenPath(null, "/software/catalog")).toBe(false);
  });
});

describe("pathPolicy refusals render the unauthorized screen", () => {
  it("a refused path shows unauthorized-view, not an empty page", () => {
    signIn(["ota-campaign-operator"]);
    renderAt("/vehicles");
    expect(screen.getByTestId("unauthorized-view")).toBeTruthy();
  });

  it("a redirect to the current path is refused rather than looping", () => {
    signIn(["connected-services"]);
    render(
      <MemoryRouter initialEntries={["/x"]}>
        <RequireAuth allowedGroups={ALLOWED} pathPolicy={() => ({ redirect: "/x" })}>
          <div data-testid="screen">screen</div>
        </RequireAuth>
      </MemoryRouter>,
    );
    expect(screen.getByTestId("unauthorized-view")).toBeTruthy();
  });
});
