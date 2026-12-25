// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Shared fetch interceptor. Ports the behavioural cases of both portals' suites:
 * - CS portal `src/auth/__tests__/fetchInterceptor.test.ts` sections 1-6b (one simulation
 *   base, Bearer form, sessionStorage, normalizer).
 * - Fleet console `src/auth/__tests__/fetchInterceptor.test.ts` sections 1-6 (five bases,
 *   raw form, localStorage then sessionStorage, superstring hosts).
 * Their section 7 guards (every `*Endpoint` key in the portal's CDK stack is classified) and
 * the "index.tsx installs it" check read portal files, so they stay in each portal.
 *
 * Each option has a test for both settings.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  createAuthFetch,
  installFetchInterceptor,
  matchesBase,
  normalizeBase,
  type FetchInterceptorOptions,
} from "../fetchInterceptor";
import { STORAGE_KEY_ID_TOKEN } from "../session";

const SIM = "https://simulation.example.invalid";
const API = "https://api.example.invalid";
const DATA = "https://data-processing.example.invalid";
const VSA = "https://vsa.example.invalid";
const CMD = "https://commands.example.invalid";
const OTHER_URL = "https://third-party.example.invalid/resource";
const ID_TOKEN = "ID.TOKEN.shared-test";
const EXPLICIT = "Bearer EXPLICIT.TOKEN.shared-test";

function makeMockFetch() {
  return vi.fn(
    async (_input: RequestInfo | URL, _init?: RequestInit): Promise<Response> =>
      ({ ok: true, status: 200, json: async () => ({}), headers: new Headers() }) as unknown as Response,
  );
}

function authHeader(mock: ReturnType<typeof makeMockFetch>, i = 0): string | null {
  const init = mock.mock.calls[i]?.[1] as RequestInit | undefined;
  if (!init?.headers) return null;
  return new Headers(init.headers).get("Authorization");
}

/** CS portal configuration: one base, defaults (Bearer, sessionStorage). */
function csOptions(base: () => string | null | undefined = () => SIM): FetchInterceptorOptions {
  return { bases: () => [base()] };
}

/** Fleet console configuration: five bases, raw header, localStorage then sessionStorage. */
const FLEET: FetchInterceptorOptions = {
  bases: () => [API, DATA, VSA, SIM, CMD],
  headerScheme: "raw",
  tokenStorage: "local-then-session",
};

const savedFetch = window.fetch;

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
  sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, ID_TOKEN);
});

afterEach(() => {
  window.fetch = savedFetch;
  sessionStorage.clear();
  localStorage.clear();
  vi.restoreAllMocks();
});

describe("stamps configured bases (CS sections 1, fleet sections 1-3)", () => {
  it("adds Bearer <idToken> to the CS simulation base", async () => {
    const mock = makeMockFetch();
    installFetchInterceptor(csOptions(), mock);
    await window.fetch(`${SIM}/api/simulation/agent/status`);
    expect(authHeader(mock)).toBe(`Bearer ${ID_TOKEN}`);
  });

  it("stamps a POST with a body and keeps the other headers", async () => {
    const mock = makeMockFetch();
    installFetchInterceptor(csOptions(), mock);
    await window.fetch(`${SIM}/api/simulation/start`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    const headers = new Headers((mock.mock.calls[0][1] as RequestInit).headers);
    expect(headers.get("Authorization")).toBe(`Bearer ${ID_TOKEN}`);
    expect(headers.get("Content-Type")).toBe("application/json");
  });

  it.each([API, DATA, VSA, SIM, CMD])("fleet configuration stamps %s with the raw token", async (base) => {
    const mock = makeMockFetch();
    installFetchInterceptor(FLEET, mock);
    await window.fetch(`${base}/api/x`);
    expect(authHeader(mock)).toBe(ID_TOKEN);
  });

  it("stamps a URL object and a Request object", async () => {
    const mock = makeMockFetch();
    installFetchInterceptor(csOptions(), mock);
    await window.fetch(new URL(`${SIM}/a`));
    await window.fetch(new Request(`${SIM}/b`));
    expect(authHeader(mock, 0)).toBe(`Bearer ${ID_TOKEN}`);
    expect(authHeader(mock, 1)).toBe(`Bearer ${ID_TOKEN}`);
  });
});

describe("explicit Authorization is not overwritten (CS section 2, fleet section 4)", () => {
  it("plain-object headers", async () => {
    const mock = makeMockFetch();
    installFetchInterceptor(csOptions(), mock);
    await window.fetch(`${SIM}/x`, { headers: { Authorization: EXPLICIT } });
    expect(authHeader(mock)).toBe(EXPLICIT);
  });

  it("Headers instance, fleet configuration", async () => {
    const mock = makeMockFetch();
    installFetchInterceptor(FLEET, mock);
    await window.fetch(`${CMD}/api/commands/VH-0001`, { headers: new Headers({ Authorization: EXPLICIT }) });
    expect(authHeader(mock)).toBe(EXPLICIT);
  });
});

describe("a Request input keeps its own headers", () => {
  it("keeps the Request's Authorization and Content-Type when no init is given", async () => {
    const mock = makeMockFetch();
    installFetchInterceptor(csOptions(), mock);
    const req = new Request(`${SIM}/x`, {
      headers: { Authorization: EXPLICIT, "Content-Type": "application/json", "X-Other": "1" },
    });
    await window.fetch(req);
    const sent = mock.mock.calls[0];
    // What the browser would send: init.headers replaces the Request's headers when present.
    const init = sent[1] as RequestInit | undefined;
    const headers = new Headers(init?.headers ?? (sent[0] as Request).headers);
    expect(headers.get("Authorization")).toBe(EXPLICIT);
    expect(headers.get("Content-Type")).toBe("application/json");
    expect(headers.get("X-Other")).toBe("1");
  });

  it("stamps a Request without Authorization and keeps its Content-Type", async () => {
    const mock = makeMockFetch();
    installFetchInterceptor(csOptions(), mock);
    await window.fetch(new Request(`${SIM}/x`, { headers: { "Content-Type": "application/json" } }));
    const headers = new Headers((mock.mock.calls[0][1] as RequestInit).headers);
    expect(headers.get("Authorization")).toBe(`Bearer ${ID_TOKEN}`);
    expect(headers.get("Content-Type")).toBe("application/json");
  });

  it("keeps the Request's headers when init has no headers (e.g. only a method)", async () => {
    const mock = makeMockFetch();
    installFetchInterceptor(csOptions(), mock);
    const req = new Request(`${SIM}/x`, { headers: { Authorization: EXPLICIT, "Content-Type": "application/json" } });
    await window.fetch(req, { method: "POST" });
    const init = mock.mock.calls[0][1] as RequestInit;
    const headers = new Headers(init.headers);
    expect(init.method).toBe("POST");
    expect(headers.get("Authorization")).toBe(EXPLICIT);
    expect(headers.get("Content-Type")).toBe("application/json");
  });

  it("uses init.headers over the Request's and keeps an Authorization given there", async () => {
    const mock = makeMockFetch();
    installFetchInterceptor(csOptions(), mock);
    const req = new Request(`${SIM}/x`, { headers: { Authorization: "Bearer FROM-REQUEST" } });
    await window.fetch(req, { headers: { Authorization: EXPLICIT } });
    const headers = new Headers((mock.mock.calls[0][1] as RequestInit).headers);
    expect(headers.get("Authorization")).toBe(EXPLICIT);
  });
});

describe("only configured bases are stamped (CS section 3, fleet section 5)", () => {
  it("a third-party URL gets no header", async () => {
    const mock = makeMockFetch();
    installFetchInterceptor(FLEET, mock);
    await window.fetch(OTHER_URL);
    expect(authHeader(mock)).toBeNull();
  });

  it("another portal API that is not in the CS bases gets no header", async () => {
    const mock = makeMockFetch();
    installFetchInterceptor(csOptions(), mock);
    await window.fetch(`${API}/api/vehicles`);
    expect(authHeader(mock)).toBeNull();
  });

  it.each(["", "   ", null, undefined])("an empty base (%j) matches nothing", async (base) => {
    const mock = makeMockFetch();
    installFetchInterceptor(csOptions(() => base), mock);
    await window.fetch(`${SIM}/x`);
    await window.fetch("/relative");
    expect(authHeader(mock, 0)).toBeNull();
    expect(authHeader(mock, 1)).toBeNull();
  });

  it("a bases() that throws (runtime config absent) stamps nothing and does not throw", async () => {
    const mock = makeMockFetch();
    installFetchInterceptor(
      {
        bases: () => {
          throw new Error("window.runtimeConfig is not set");
        },
      },
      mock,
    );
    await expect(window.fetch(`${SIM}/x`)).resolves.toBeDefined();
    expect(authHeader(mock)).toBeNull();
  });
});

describe("no token, no header (CS section 4)", () => {
  it("no idToken in storage", async () => {
    sessionStorage.clear();
    const mock = makeMockFetch();
    installFetchInterceptor(csOptions(), mock);
    await window.fetch(`${SIM}/x`);
    expect(authHeader(mock)).toBeNull();
  });

  it("storage that throws reads as no token", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("SecurityError");
    });
    const mock = makeMockFetch();
    installFetchInterceptor(FLEET, mock);
    await expect(window.fetch(`${SIM}/x`)).resolves.toBeDefined();
    expect(authHeader(mock)).toBeNull();
  });
});

describe("origin and path boundary (CS section 5, fleet section 6)", () => {
  it.each([SIM, CMD, API])("does not stamp a superstring host of %s", async (base) => {
    const mock = makeMockFetch();
    installFetchInterceptor(FLEET, mock);
    await window.fetch(`${base}.attacker.test/steal`);
    expect(authHeader(mock)).toBeNull();
  });

  it("does not stamp another scheme or port on the same host", async () => {
    const mock = makeMockFetch();
    installFetchInterceptor(csOptions(), mock);
    await window.fetch("http://simulation.example.invalid/x");
    await window.fetch("https://simulation.example.invalid:8443/x");
    expect(authHeader(mock, 0)).toBeNull();
    expect(authHeader(mock, 1)).toBeNull();
  });

  it("a base with a path matches on a / boundary only", async () => {
    const mock = makeMockFetch();
    installFetchInterceptor(csOptions(() => `${API}/prod`), mock);
    await window.fetch(`${API}/prod/vehicles`);
    await window.fetch(`${API}/production/vehicles`);
    await window.fetch(`${API}/other`);
    expect(authHeader(mock, 0)).toBe(`Bearer ${ID_TOKEN}`);
    expect(authHeader(mock, 1)).toBeNull();
    expect(authHeader(mock, 2)).toBeNull();
  });

  it.each(["/relative/path", "not-a-url"])("does not throw and does not stamp %s", async (url) => {
    const mock = makeMockFetch();
    installFetchInterceptor(FLEET, mock);
    await expect(window.fetch(url)).resolves.toBeDefined();
    expect(authHeader(mock)).toBeNull();
  });

  it("matchesBase is structural", () => {
    expect(matchesBase(`${SIM}/a`, SIM)).toBe(true);
    expect(matchesBase(SIM, SIM)).toBe(true);
    expect(matchesBase(`${SIM}.evil.test/a`, SIM)).toBe(false);
    expect(matchesBase("/a", SIM)).toBe(false);
    expect(matchesBase(`${SIM}/a`, "")).toBe(false);
  });
});

describe("base normalizer (CS section 6b)", () => {
  it("a base with a leading space or trailing slash still stamps", async () => {
    const mock = makeMockFetch();
    installFetchInterceptor(csOptions(() => ` ${SIM}/ `), mock);
    await window.fetch(`${SIM}/api/simulation/agent/status`);
    expect(authHeader(mock)).toBe(`Bearer ${ID_TOKEN}`);
  });

  it("normalizeBase trims and drops one trailing slash", () => {
    expect(normalizeBase(` ${SIM}/ `)).toBe(SIM);
    expect(normalizeBase(null)).toBe("");
  });
});

describe("option: headerScheme", () => {
  it('"bearer" (default) sends Bearer <token>', async () => {
    const mock = makeMockFetch();
    await createAuthFetch(mock, { bases: () => [SIM] })(`${SIM}/x`);
    expect(authHeader(mock)).toBe(`Bearer ${ID_TOKEN}`);
  });

  it('"raw" sends the token alone', async () => {
    const mock = makeMockFetch();
    await createAuthFetch(mock, { bases: () => [SIM], headerScheme: "raw" })(`${SIM}/x`);
    expect(authHeader(mock)).toBe(ID_TOKEN);
  });
});

describe("option: tokenStorage", () => {
  it('"session" (default) ignores a token in localStorage', async () => {
    sessionStorage.clear();
    localStorage.setItem(STORAGE_KEY_ID_TOKEN, "LOCAL.TOKEN");
    const mock = makeMockFetch();
    await createAuthFetch(mock, { bases: () => [SIM] })(`${SIM}/x`);
    expect(authHeader(mock)).toBeNull();
  });

  it('"local-then-session" prefers localStorage and falls back to sessionStorage', async () => {
    const mock = makeMockFetch();
    const f = createAuthFetch(mock, { bases: () => [SIM], tokenStorage: "local-then-session" });
    localStorage.setItem(STORAGE_KEY_ID_TOKEN, "LOCAL.TOKEN");
    await f(`${SIM}/x`);
    localStorage.clear();
    await f(`${SIM}/y`);
    expect(authHeader(mock, 0)).toBe("Bearer LOCAL.TOKEN");
    expect(authHeader(mock, 1)).toBe(`Bearer ${ID_TOKEN}`);
  });
});

describe("installation", () => {
  it("importing the module installs nothing", () => {
    expect(window.fetch).toBe(savedFetch);
  });

  it("installFetchInterceptor returns a function that restores the previous fetch", () => {
    const mock = makeMockFetch();
    const before = window.fetch;
    const uninstall = installFetchInterceptor(csOptions(), mock);
    expect(window.fetch).not.toBe(before);
    uninstall();
    expect(window.fetch).toBe(before);
  });

  it("reads bases on every request, so a config change applies", async () => {
    let base = "";
    const mock = makeMockFetch();
    installFetchInterceptor(csOptions(() => base), mock);
    await window.fetch(`${SIM}/x`);
    base = SIM;
    await window.fetch(`${SIM}/x`);
    expect(authHeader(mock, 0)).toBeNull();
    expect(authHeader(mock, 1)).toBe(`Bearer ${ID_TOKEN}`);
  });
});
