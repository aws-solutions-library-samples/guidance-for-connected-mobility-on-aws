// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * AuthCallback early returns: a callback that ends before the token exchange (no `code`,
 * or no runtime config) still discards the stored state and verifier.
 */

import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { STORAGE_KEY_CODE_VERIFIER, STORAGE_KEY_OAUTH_STATE } from "../auth/session";
import AuthCallback from "../components/AuthCallback";

type W = { runtimeConfig?: unknown };

describe("AuthCallback discards state and verifier on early returns", () => {
  let savedConfig: unknown;
  beforeEach(() => {
    savedConfig = (window as unknown as W).runtimeConfig;
    sessionStorage.setItem(STORAGE_KEY_OAUTH_STATE, "st");
    sessionStorage.setItem(STORAGE_KEY_CODE_VERIFIER, "v");
  });
  afterEach(() => {
    (window as unknown as W).runtimeConfig = savedConfig;
    window.history.replaceState(null, "", "/");
    sessionStorage.clear();
  });

  it("a callback with no code (Hosted UI error) discards both", async () => {
    window.history.replaceState(null, "", "/auth/callback?error=access_denied&state=st");
    render(<AuthCallback />);
    expect(await screen.findByTestId("auth-callback-error")).toBeInTheDocument();
    expect(sessionStorage.getItem(STORAGE_KEY_OAUTH_STATE)).toBeNull();
    expect(sessionStorage.getItem(STORAGE_KEY_CODE_VERIFIER)).toBeNull();
  });

  it("a callback with a code but no runtime config discards both", async () => {
    delete (window as unknown as W).runtimeConfig;
    window.history.replaceState(null, "", "/auth/callback?code=abc&state=st");
    render(<AuthCallback />);
    expect(await screen.findByTestId("auth-callback-error")).toBeInTheDocument();
    expect(sessionStorage.getItem(STORAGE_KEY_OAUTH_STATE)).toBeNull();
    expect(sessionStorage.getItem(STORAGE_KEY_CODE_VERIFIER)).toBeNull();
  });
});
