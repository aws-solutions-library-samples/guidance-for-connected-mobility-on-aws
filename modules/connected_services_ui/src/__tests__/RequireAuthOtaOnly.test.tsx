// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * RequireAuth for OTA-only sessions (SDV OTA v1a, review G7 cycle 1 W1): a session holding only
 * `sw-release-manager` / `ota-campaign-operator` opens the Software screens that call the OTA API and nothing
 * else; the portal root sends it to OTA Campaigns. Portal groups keep every route.
 */

import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import RequireAuth from "../components/RequireAuth";
import { mayOpenPath, STORAGE_KEY_ID_TOKEN } from "../auth";

function b64url(obj: object): string {
  return btoa(JSON.stringify(obj)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=/g, "");
}

function signIn(groups: string[]) {
  const token = `${b64url({ alg: "RS256" })}.${b64url({ sub: "s1", "cognito:groups": groups,
    exp: Math.floor(Date.now() / 1000) + 3600 })}.sig`;
  sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, token);
}

function renderAt(path: string) {
  const guarded = <RequireAuth><div data-testid="screen">screen</div></RequireAuth>;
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
