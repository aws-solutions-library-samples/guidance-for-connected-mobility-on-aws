// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Options the shared session code adds where the CS portal and the fleet console differed
 * (RECONCILE.md). Each option is tested at both settings, plus the checks added in the merge.
 */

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

import {
  STORAGE_KEY_ACCESS_TOKEN,
  STORAGE_KEY_CODE_VERIFIER,
  STORAGE_KEY_ID_TOKEN,
  STORAGE_KEY_OAUTH_STATE,
  beginFederateSignIn,
  discardOAuthSingleUseValues,
  buildAuthorizeUrl,
  clearAuthStorage,
  getSession,
  handleOAuthCallback,
  safeReturnPath,
  signInWithPassword,
} from "../session";

const b64 = (o: object): string =>
  btoa(JSON.stringify(o)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=/g, "");
const TOKEN = `${b64({ alg: "RS256" })}.${b64({ email: "a@example.com", "cognito:groups": ["g"],
  exp: Math.floor(Date.now() / 1000) + 3600 })}.sig`;
const CFG = { cognitoClientId: "c", cognitoUserPoolId: "us-west-2_p", cognitoDomain: "auth.example.invalid" };

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
});
afterEach(() => {
  vi.restoreAllMocks();
  mockSend.mockReset();
  sessionStorage.clear();
  localStorage.clear();
});

describe("option: getSession tokenStorage", () => {
  it('"session" (default) does not read localStorage', () => {
    localStorage.setItem(STORAGE_KEY_ID_TOKEN, TOKEN);
    expect(getSession()).toBeNull();
  });

  it('"local-then-session" reads localStorage, then sessionStorage', () => {
    localStorage.setItem(STORAGE_KEY_ID_TOKEN, TOKEN);
    expect(getSession({ tokenStorage: "local-then-session" })?.alias).toBe("a@example.com");
    localStorage.clear();
    sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, TOKEN);
    expect(getSession({ tokenStorage: "local-then-session" })?.alias).toBe("a@example.com");
  });
});

describe("option: signInWithPassword remember", () => {
  beforeEach(() => {
    mockSend.mockResolvedValue({ AuthenticationResult: { AccessToken: "AT", IdToken: "IT" } });
  });

  it("default stores tokens in sessionStorage only", async () => {
    await signInWithPassword("a@example.com", "pw", CFG);
    expect(sessionStorage.getItem(STORAGE_KEY_ID_TOKEN)).toBe("IT");
    expect(localStorage.getItem(STORAGE_KEY_ID_TOKEN)).toBeNull();
  });

  it("remember: true stores tokens in localStorage only", async () => {
    await signInWithPassword("a@example.com", "pw", CFG, { remember: true });
    expect(localStorage.getItem(STORAGE_KEY_ACCESS_TOKEN)).toBe("AT");
    expect(sessionStorage.getItem(STORAGE_KEY_ID_TOKEN)).toBeNull();
  });
});

describe("option: callbackPath", () => {
  const SEC = { state: "s", codeChallenge: "c" };
  const redirectUri = (url: string): string | null => new URL(url).searchParams.get("redirect_uri");

  it("default is <origin>/auth/callback", () => {
    expect(redirectUri(buildAuthorizeUrl(CFG, SEC))).toBe(`${window.location.origin}/auth/callback`);
  });

  it("a custom same-origin path is used in the authorize URL and the token request", async () => {
    expect(redirectUri(buildAuthorizeUrl(CFG, SEC, { callbackPath: "/oauth/done" }))).toBe(
      `${window.location.origin}/oauth/done`,
    );
    sessionStorage.setItem(STORAGE_KEY_OAUTH_STATE, "st");
    sessionStorage.setItem(STORAGE_KEY_CODE_VERIFIER, "v");
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue({
      json: async () => ({ access_token: "AT" }),
    } as Response);
    await handleOAuthCallback("code", "st", CFG, { callbackPath: "/oauth/done" });
    const body = fetchSpy.mock.calls[0][1]!.body as URLSearchParams;
    expect(body.get("redirect_uri")).toBe(`${window.location.origin}/oauth/done`);
  });

  it.each(["https://evil.example/cb", "//evil.example/cb", "auth/callback", "/\\evil.example"])(
    "refuses a callbackPath that is not a same-origin path: %s",
    async (callbackPath) => {
      expect(() => buildAuthorizeUrl(CFG, SEC, { callbackPath })).toThrow(/same-origin path/);
      await expect(beginFederateSignIn(CFG, { callbackPath })).rejects.toThrow(/same-origin path/);
    },
  );
});

describe("checks added in the merge", () => {
  it("safeReturnPath refuses a backslash path that browsers read as protocol-relative", () => {
    expect(safeReturnPath("/\\evil.example/x")).toBe("/");
    expect(safeReturnPath("/vehicles?x=1")).toBe("/vehicles?x=1");
  });

  it("clearAuthStorage removes tokens from both storages (fleet console sign-out)", () => {
    for (const s of [sessionStorage, localStorage]) {
      s.setItem(STORAGE_KEY_ID_TOKEN, "x");
      s.setItem(STORAGE_KEY_ACCESS_TOKEN, "x");
    }
    clearAuthStorage();
    for (const s of [sessionStorage, localStorage]) {
      expect(s.getItem(STORAGE_KEY_ID_TOKEN)).toBeNull();
      expect(s.getItem(STORAGE_KEY_ACCESS_TOKEN)).toBeNull();
    }
  });

  it("clearAuthStorage does not throw when reading localStorage throws SecurityError", () => {
    sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, "x");
    const original = Object.getOwnPropertyDescriptor(window, "localStorage");
    Object.defineProperty(window, "localStorage", {
      configurable: true,
      get() {
        throw new DOMException("The operation is insecure.", "SecurityError");
      },
    });
    try {
      expect(() => clearAuthStorage()).not.toThrow();
    } finally {
      if (original) Object.defineProperty(window, "localStorage", original);
    }
    expect(sessionStorage.getItem(STORAGE_KEY_ID_TOKEN)).toBeNull();
  });

  it("a state mismatch also discards the verifier (fleet console kept it)", async () => {
    sessionStorage.setItem(STORAGE_KEY_OAUTH_STATE, "st");
    sessionStorage.setItem(STORAGE_KEY_CODE_VERIFIER, "v");
    await expect(handleOAuthCallback("code", "other", CFG)).rejects.toThrow(/state validation failed/);
    expect(sessionStorage.getItem(STORAGE_KEY_CODE_VERIFIER)).toBeNull();
  });
});

describe("safeReturnPath: control characters and origin check", () => {
  // The URL parser strips ASCII tab, LF and CR, so each of these would resolve to
  // https://evil.test/ if passed through.
  it.each([["/\t/evil.test"], ["/\n/evil.test"], ["/\r/evil.test"], ["/\r\n/evil.test"]])(
    "refuses %j",
    (candidate) => {
      expect(new URL(candidate, window.location.origin).origin).not.toBe(window.location.origin);
      expect(safeReturnPath(candidate)).toBe("/");
    },
  );

  it("refuses other control characters (NUL, ESC, DEL)", () => {
    expect(safeReturnPath("/a\u0000b")).toBe("/");
    expect(safeReturnPath("/a\u001bb")).toBe("/");
    expect(safeReturnPath("/a\u007fb")).toBe("/");
  });

  it('allows "/%09/x": percent-encoded, it stays a path on this origin', () => {
    expect(new URL("/%09/x", window.location.origin).origin).toBe(window.location.origin);
    expect(safeReturnPath("/%09/x")).toBe("/%09/x");
  });

  it("refuses a candidate whose resolved origin differs, even with no control character", () => {
    const realURL = globalThis.URL;
    class OtherOriginURL extends realURL {
      constructor(input: string | URL, base?: string | URL) {
        super("https://evil.test/", base);
        void input;
      }
    }
    vi.stubGlobal("URL", OtherOriginURL);
    try {
      expect(safeReturnPath("/vehicles")).toBe("/");
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("refuses when the URL parser throws", () => {
    vi.stubGlobal(
      "URL",
      class {
        constructor() {
          throw new TypeError("bad url");
        }
      },
    );
    try {
      expect(safeReturnPath("/vehicles")).toBe("/");
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("still allows ordinary paths and still refuses the old cases", () => {
    expect(safeReturnPath("/vehicles?x=1#h")).toBe("/vehicles?x=1#h");
    expect(safeReturnPath("/%2F%2Fevil.test")).toBe("/%2F%2Fevil.test");
    for (const bad of [null, "", "//evil.test", "/\\evil.test", "javascript:alert(1)", "https://evil.test/", " //x"]) {
      expect(safeReturnPath(bad)).toBe("/");
    }
  });
});

describe("signInWithPassword: no account enumeration", () => {
  const SAME = "Incorrect email or password.";
  const err = (name: string): Error => Object.assign(new Error(name), { name });

  it.each([
    ["UserNotFoundException"],
    ["NotAuthorizedException"],
    ["UserNotConfirmedException"],
    ["PasswordResetRequiredException"],
  ])("%s gives the shared message", async (name) => {
    mockSend.mockRejectedValueOnce(err(name));
    expect(await signInWithPassword("a@example.com", "pw", CFG)).toEqual({ ok: false, message: SAME });
  });

  it("all four give the identical result", async () => {
    const names = [
      "UserNotFoundException",
      "NotAuthorizedException",
      "UserNotConfirmedException",
      "PasswordResetRequiredException",
    ];
    const results = [];
    for (const name of names) {
      mockSend.mockRejectedValueOnce(err(name));
      results.push(await signInWithPassword("a@example.com", "pw", CFG));
    }
    expect(new Set(results.map((r) => JSON.stringify(r))).size).toBe(1);
  });

  it("throttling and unknown errors do not return that message", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    mockSend.mockRejectedValueOnce(err("TooManyRequestsException"));
    const throttled = await signInWithPassword("a@example.com", "pw", CFG);
    mockSend.mockRejectedValueOnce(err("SomethingElse"));
    const unknown = await signInWithPassword("a@example.com", "pw", CFG);
    expect(throttled).not.toEqual({ ok: false, message: SAME });
    expect(unknown).not.toEqual({ ok: false, message: SAME });
  });
});

describe("discardOAuthSingleUseValues", () => {
  it("removes the stored state and verifier", () => {
    sessionStorage.setItem(STORAGE_KEY_OAUTH_STATE, "st");
    sessionStorage.setItem(STORAGE_KEY_CODE_VERIFIER, "v");
    discardOAuthSingleUseValues();
    expect(sessionStorage.getItem(STORAGE_KEY_OAUTH_STATE)).toBeNull();
    expect(sessionStorage.getItem(STORAGE_KEY_CODE_VERIFIER)).toBeNull();
  });
});
