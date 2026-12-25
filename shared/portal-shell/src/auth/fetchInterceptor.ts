// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Fetch wrapper that adds the Cognito ID token to requests for the portal's own APIs.
 *
 * Shared copy of the CS portal's and the fleet console's `auth/fetchInterceptor.ts`. Where
 * they differed, the difference is an option with the safer default; see RECONCILE.md.
 *
 * Checks every configuration keeps:
 * - A request is stamped only when its URL has the same origin as a configured base and its
 *   path starts with the base path on a `/` boundary (`matchesBase`). A bare string prefix is
 *   not enough: base `https://api.example.invalid` would also match
 *   `https://api.example.invalid.attacker.test/steal`.
 * - Relative and malformed URLs are never stamped and never throw.
 * - Empty or whitespace bases match nothing.
 * - An `Authorization` header already on the request is never overwritten. For a `Request`
 *   input with no `init`, the Request's own headers are the starting point and are all kept.
 * - No token: no header. Unavailable storage reads as no token.
 * - The token is never logged.
 *
 * Unlike the two portal copies, importing this module installs nothing. Each portal calls
 * `installFetchInterceptor` once from its entry point.
 */

import { readStoredToken, STORAGE_KEY_ID_TOKEN, type TokenStorage } from "./session";

/**
 * Header form.
 * - `"bearer"` (default): `Authorization: Bearer <idToken>`. The CS portal's form, with a
 *   measured HTTP 200 against the Cognito-authorized simulation API.
 * - `"raw"`: `Authorization: <idToken>`. The fleet console's form. Keep it until a live probe
 *   shows the fleet console's APIs accept the Bearer form.
 */
export type AuthHeaderScheme = "bearer" | "raw";

export interface FetchInterceptorOptions {
  /**
   * The API bases to stamp, read on every request so runtime config changes apply. Null,
   * undefined, empty and whitespace entries are ignored. If the function throws (for
   * example, runtime config not loaded yet), nothing is stamped.
   */
  readonly bases: () => ReadonlyArray<string | null | undefined>;
  readonly headerScheme?: AuthHeaderScheme;
  /** Where the ID token is read from. Default `"session"`. */
  readonly tokenStorage?: TokenStorage;
  /** Storage key of the ID token. Default `idToken`. */
  readonly tokenKey?: string;
}

/** Trim whitespace and one trailing `/`. Empty input gives `""`. */
export function normalizeBase(raw: string | null | undefined): string {
  const trimmed = (raw ?? "").trim();
  return trimmed.endsWith("/") ? trimmed.slice(0, -1) : trimmed;
}

/**
 * True when `url` has the same origin as `base` and its path begins with the base path on a
 * `/` boundary. Relative or malformed input returns false.
 */
export function matchesBase(url: string, base: string): boolean {
  let urlObj: URL;
  let baseObj: URL;
  try {
    urlObj = new URL(url);
    baseObj = new URL(base);
  } catch {
    return false;
  }
  if (urlObj.origin !== baseObj.origin) return false;
  const basePath = baseObj.pathname.endsWith("/") ? baseObj.pathname : baseObj.pathname + "/";
  return urlObj.pathname === baseObj.pathname || urlObj.pathname.startsWith(basePath);
}

function requestUrl(input: RequestInfo | URL): string {
  if (typeof input === "string") return input;
  if (input instanceof URL) return input.toString();
  return input.url;
}

function configuredBases(options: FetchInterceptorOptions): string[] {
  let raw: ReadonlyArray<string | null | undefined>;
  try {
    raw = options.bases();
  } catch {
    return [];
  }
  return raw.map(normalizeBase).filter((b) => b.length > 0);
}

/** Wrap `underlyingFetch` so matching requests carry the ID token. */
export function createAuthFetch(underlyingFetch: typeof fetch, options: FetchInterceptorOptions): typeof fetch {
  const scheme: AuthHeaderScheme = options.headerScheme ?? "bearer";
  const tokenStorage: TokenStorage = options.tokenStorage ?? "session";
  const tokenKey = options.tokenKey ?? STORAGE_KEY_ID_TOKEN;

  return async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = requestUrl(input);
    if (configuredBases(options).some((base) => matchesBase(url, base))) {
      const idToken = readStoredToken(tokenKey, tokenStorage);
      if (idToken) {
        // Start from the Request's own headers when no init is given, so its Authorization
        // and other headers are kept rather than replaced by init.headers.
        const headers = new Headers(init?.headers ?? (input instanceof Request ? input.headers : undefined));
        if (!headers.has("Authorization")) {
          headers.set("Authorization", scheme === "bearer" ? `Bearer ${idToken}` : idToken);
        }
        init = { ...init, headers };
      }
    }
    return underlyingFetch(input, init);
  };
}

/**
 * Replace `window.fetch` with the wrapper. Call once from the portal's entry point.
 * Returns a function that restores the previous `window.fetch`.
 */
export function installFetchInterceptor(
  options: FetchInterceptorOptions,
  underlyingFetch: typeof fetch = window.fetch,
): () => void {
  const previous = window.fetch;
  window.fetch = createAuthFetch(underlyingFetch, options);
  return () => {
    window.fetch = previous;
  };
}
