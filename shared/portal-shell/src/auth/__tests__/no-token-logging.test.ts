// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * No token material reaches `console` from the shell.
 *
 * Ported from the fleet console's `src/auth/__tests__/no-token-logging.test.ts`, which guarded
 * `SimpleAuthProvider.tsx` after it logged a whole `InitiateAuth` response (access, ID and
 * refresh tokens). Two layers here:
 * 1. The fleet console's source assertion, run over every non-test source file of the shell.
 * 2. A behavioural check the fleet console could not run: drive password sign-in, the OAuth
 *    callback and the fetch interceptor with console spied, and assert no console argument
 *    contains a token, the verifier or the code.
 *
 * The fleet console's positive control ("logs a redacted shape summary") is not ported: the
 * shell does not log a shape summary.
 */

import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { mockSend } = vi.hoisted(() => ({ mockSend: vi.fn() }));
vi.mock("@aws-sdk/client-cognito-identity-provider", async (importOriginal) => {
  const original = await importOriginal<typeof import("@aws-sdk/client-cognito-identity-provider")>();
  return {
    ...original,
    CognitoIdentityProviderClient: vi.fn().mockImplementation(function () {
      return { send: mockSend };
    }),
  };
});

import { createAuthFetch } from "../fetchInterceptor";
import {
  STORAGE_KEY_CODE_VERIFIER,
  STORAGE_KEY_ID_TOKEN,
  STORAGE_KEY_OAUTH_STATE,
  handleOAuthCallback,
  signInWithPassword,
} from "../session";

const SRC_ROOT = join(__dirname, "..", "..");

function sourceFiles(dir: string): string[] {
  const out: string[] = [];
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) {
      if (name !== "__tests__") out.push(...sourceFiles(p));
    } else if (/\.(ts|tsx)$/.test(name) && !/\.test\.(ts|tsx)$/.test(name)) {
      out.push(p);
    }
  }
  return out;
}

const consoleCalls = (text: string): string[] =>
  text.match(/console\.(?:log|debug|info|warn|error|trace)\([^;]*\)/g) ?? [];

/** Identifiers that hold, or transitively hold, token material. */
const TOKEN_BEARING = [
  "response",
  "AuthenticationResult",
  "accessToken",
  "idTokenValue",
  "idToken",
  "RefreshToken",
  "codeVerifier",
  "code_verifier",
  "data",
  "err",
  "init",
  "headers",
];

describe("source: no token-bearing identifier is passed to console", () => {
  const files = sourceFiles(SRC_ROOT);

  it("found the shell's source files (anti-vacuity)", () => {
    const names = files.map((f) => f.slice(SRC_ROOT.length + 1));
    expect(names).toEqual(expect.arrayContaining(["auth/session.ts", "auth/fetchInterceptor.ts", "auth/pkce.ts"]));
  });

  it.each(sourceFiles(SRC_ROOT).map((f) => [f.slice(SRC_ROOT.length + 1), f]))("%s", (_name, file) => {
    const source = readFileSync(file, "utf8");
    const offenders = consoleCalls(source).filter((call) => {
      const args = call.slice(call.indexOf("(") + 1);
      return TOKEN_BEARING.some((id) => new RegExp(`[,(]\\s*${id}\\s*(?=[,)])`).test(args));
    });
    expect(offenders).toEqual([]);
  });

  it("the matcher detects an offender and ignores a scalar field (anti-vacuity)", () => {
    const matcher = new RegExp("[,(]\\s*response\\s*(?=[,)])");
    const bad = `console.log('Auth response:', response);`;
    const safe = `console.log('x:', response.ChallengeName);`;
    expect(consoleCalls(bad)).toHaveLength(1);
    expect(matcher.test(bad.slice(bad.indexOf("(") + 1))).toBe(true);
    expect(matcher.test(safe.slice(safe.indexOf("(") + 1))).toBe(false);
  });
});

describe("behaviour: no console argument carries a secret", () => {
  const SECRETS = ["ACCESS.SECRET.x", "ID.SECRET.x", "REFRESH.SECRET.x", "VERIFIER-SECRET", "CODE-SECRET"];
  let spies: ReturnType<typeof vi.spyOn>[] = [];

  const logged = (): string =>
    spies
      .flatMap((s) => s.mock.calls)
      .map((args) => args.map((a: unknown) => (typeof a === "string" ? a : JSON.stringify(a) ?? String(a))).join(" "))
      .join("\n");

  beforeEach(() => {
    sessionStorage.clear();
    localStorage.clear();
    spies = (["log", "debug", "info", "warn", "error", "trace"] as const).map((m) =>
      vi.spyOn(console, m).mockImplementation(() => undefined),
    );
  });

  afterEach(() => {
    vi.restoreAllMocks();
    mockSend.mockReset();
  });

  const CFG = { cognitoClientId: "c", cognitoUserPoolId: "us-west-2_p", cognitoDomain: "auth.example.invalid" };

  it("password sign-in: success, challenge and an unknown error carrying tokens", async () => {
    mockSend.mockResolvedValueOnce({
      AuthenticationResult: { AccessToken: SECRETS[0], IdToken: SECRETS[1], RefreshToken: SECRETS[2] },
    });
    mockSend.mockResolvedValueOnce({ ChallengeName: "NEW_PASSWORD_REQUIRED", Session: SECRETS[2] });
    const err = Object.assign(new Error(`boom ${SECRETS[2]}`), { name: "InternalErrorException", token: SECRETS[1] });
    mockSend.mockRejectedValueOnce(err);
    await signInWithPassword("a@example.com", "pw", CFG);
    await signInWithPassword("a@example.com", "pw", CFG);
    await signInWithPassword("a@example.com", "pw", CFG);
    for (const s of SECRETS) expect(logged()).not.toContain(s);
  });

  it("OAuth callback and the interceptor", async () => {
    sessionStorage.setItem(STORAGE_KEY_OAUTH_STATE, "st");
    sessionStorage.setItem(STORAGE_KEY_CODE_VERIFIER, SECRETS[3]);
    vi.spyOn(globalThis, "fetch").mockResolvedValue({
      json: async () => ({ access_token: SECRETS[0], id_token: SECRETS[1], refresh_token: SECRETS[2] }),
    } as Response);
    await handleOAuthCallback(SECRETS[4], "st", CFG);
    expect(sessionStorage.getItem(STORAGE_KEY_ID_TOKEN)).toBe(SECRETS[1]);
    const underlying = vi.fn(async () => ({}) as Response);
    await createAuthFetch(underlying, { bases: () => ["https://api.example.invalid"] })("https://api.example.invalid/x");
    for (const s of SECRETS) expect(logged()).not.toContain(s);
  });
});
