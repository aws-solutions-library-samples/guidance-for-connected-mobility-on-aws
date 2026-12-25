// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Session, sign-in and sign-out for a Cognito-backed portal.
 *
 * Ported from the CS portal's `src/auth.ts`, with the portal-specific group rules removed
 * (each portal passes its own admitting groups). The fleet console's OAuth flow in
 * `SimpleAuthProvider.tsx` makes the same checks; where it differs the difference is an
 * option here, recorded in RECONCILE.md.
 *
 * Not an authorization boundary. The group check runs in the browser against a token whose
 * signature is not verified here. It decides what to render; every backend route must
 * enforce its own server-side check.
 */

import {
  AuthFlowType,
  CognitoIdentityProviderClient,
  InitiateAuthCommand,
} from "@aws-sdk/client-cognito-identity-provider";
import type { PortalAuthConfig } from "./config";
import { computeCodeChallenge, randomBase64url } from "./pkce";

export const STORAGE_KEY_ID_TOKEN = "idToken" as const;
export const STORAGE_KEY_ACCESS_TOKEN = "authToken" as const;
export const STORAGE_KEY_PRE_AUTH_URL = "preAuthUrl" as const;
export const STORAGE_KEY_CODE_VERIFIER = "oauth.code_verifier" as const;
export const STORAGE_KEY_OAUTH_STATE = "oauth.state" as const;

/** Default path of the OAuth callback route, on the portal's own origin. */
export const DEFAULT_CALLBACK_PATH = "/auth/callback" as const;

const CODE_VERIFIER_BYTES = 32;
const STATE_BYTES = 16;

/**
 * Where tokens are read from.
 *
 * - `"session"` (default): `sessionStorage` only. Tokens end with the tab.
 * - `"local-then-session"`: `localStorage` first, then `sessionStorage`. The fleet console's
 *   "remember me" behaviour. Tokens in `localStorage` outlive the tab and are readable by any
 *   script on the origin for longer, so this is opt-in.
 */
export type TokenStorage = "session" | "local-then-session";

export interface AuthorizeSecurityParams {
  readonly state: string;
  readonly codeChallenge: string;
}

export interface Session {
  alias: string;
  groups: readonly string[];
  /** The `sub` claim, when present. */
  sub?: string;
  /** The ID token's `exp` claim (seconds since the epoch), when present. */
  exp?: number;
}

interface IdTokenPayload {
  sub?: string;
  email?: string;
  "cognito:groups"?: string[];
  exp?: number;
  [key: string]: unknown;
}

type AuthorizeConfig = Pick<PortalAuthConfig, "cognitoClientId" | "cognitoDomain" | "identityProvider">;
type TokenConfig = Pick<PortalAuthConfig, "cognitoClientId" | "cognitoDomain">;
type PasswordConfig = Pick<PortalAuthConfig, "cognitoClientId" | "cognitoRegion" | "cognitoUserPoolId">;

export interface CallbackOptions {
  /** Path of the callback route. Must be a same-origin path. Default `/auth/callback`. */
  readonly callbackPath?: string;
}

function decodeJwtPayload(token: string): IdTokenPayload | null {
  try {
    const parts = token.split(".");
    if (parts.length !== 3) return null;
    const base64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    const padded = base64.padEnd(base64.length + ((4 - (base64.length % 4)) % 4), "=");
    return JSON.parse(atob(padded)) as IdTokenPayload;
  } catch {
    return null;
  }
}

/**
 * Read a stored token under `key` from the storage `mode` names. Never throws: storage that
 * is unavailable reads as no token.
 */
export function readStoredToken(key: string, mode: TokenStorage = "session"): string | null {
  try {
    if (mode === "local-then-session") {
      const local = localStorage.getItem(key);
      if (local) return local;
    }
    return sessionStorage.getItem(key);
  } catch {
    return null;
  }
}

/**
 * The current session from the stored ID token, or `null` when the token is absent,
 * malformed or expired (fail closed).
 */
export function getSession(options: { tokenStorage?: TokenStorage } = {}): Session | null {
  const rawToken = readStoredToken(STORAGE_KEY_ID_TOKEN, options.tokenStorage ?? "session");
  if (!rawToken) return null;
  const payload = decodeJwtPayload(rawToken);
  if (!payload) return null;
  const now = Math.floor(Date.now() / 1000);
  // No numeric exp is refused too (fail closed): such a token would never expire.
  if (typeof payload.exp !== "number" || payload.exp < now) return null;
  const alias = payload.email ?? payload.sub ?? "unknown";
  const groups: string[] = Array.isArray(payload["cognito:groups"])
    ? (payload["cognito:groups"] as string[])
    : [];
  const sub = typeof payload.sub === "string" && payload.sub ? payload.sub : undefined;
  const session: Session = sub ? { alias, groups, sub } : { alias, groups };
  return { ...session, exp: payload.exp };
}

/**
 * True when the session holds at least one of `allowedGroups`. Case-sensitive. A null
 * session or an empty `allowedGroups` is never authorized.
 */
export function isAuthorized(session: Session | null, allowedGroups: readonly string[]): boolean {
  if (session == null) return false;
  return allowedGroups.some((g) => session.groups.includes(g));
}

/**
 * Validate a callback path: it must be an absolute path on this origin. Anything else
 * (protocol-relative, absolute URL, empty) is refused rather than silently replaced, since
 * it is a configuration error, not user input.
 */
function callbackRedirectUri(callbackPath: string | undefined): string {
  const path = callbackPath ?? DEFAULT_CALLBACK_PATH;
  if (!path.startsWith("/") || path.startsWith("//") || path.includes("\\")) {
    throw new Error(`callbackPath must be a same-origin path, got ${JSON.stringify(path)}`);
  }
  return `${window.location.origin}${path}`;
}

/** Build the Hosted UI authorize URL with `state` and the S256 `code_challenge`. */
export function buildAuthorizeUrl(
  config: AuthorizeConfig,
  security: AuthorizeSecurityParams,
  options: CallbackOptions = {},
): string {
  const params = new URLSearchParams({
    response_type: "code",
    client_id: config.cognitoClientId,
    redirect_uri: callbackRedirectUri(options.callbackPath),
  });
  const provider = (config.identityProvider ?? "").trim();
  if (provider) params.set("identity_provider", provider);
  params.set("scope", "openid email profile");
  params.set("state", security.state);
  params.set("code_challenge", security.codeChallenge);
  params.set("code_challenge_method", "S256");
  return `https://${config.cognitoDomain}/oauth2/authorize?${params.toString()}`;
}

/**
 * Start a Hosted UI sign-in: store a fresh verifier and state in `sessionStorage`, record
 * the current path for the return, and return the authorize URL.
 */
export async function beginFederateSignIn(
  config: AuthorizeConfig,
  options: CallbackOptions = {},
): Promise<string> {
  const codeVerifier = randomBase64url(CODE_VERIFIER_BYTES);
  const state = randomBase64url(STATE_BYTES);
  const codeChallenge = await computeCodeChallenge(codeVerifier);
  sessionStorage.setItem(STORAGE_KEY_CODE_VERIFIER, codeVerifier);
  sessionStorage.setItem(STORAGE_KEY_OAUTH_STATE, state);
  const callbackPath = options.callbackPath ?? DEFAULT_CALLBACK_PATH;
  if (window.location.pathname !== callbackPath) {
    sessionStorage.setItem(STORAGE_KEY_PRE_AUTH_URL, window.location.pathname + window.location.search);
  }
  return buildAuthorizeUrl(config, { state, codeChallenge }, options);
}

/** Navigate to the Hosted UI. */
export async function redirectToFederate(config: AuthorizeConfig, options: CallbackOptions = {}): Promise<void> {
  window.location.href = await beginFederateSignIn(config, options);
}

/**
 * Read and remove the stored state and verifier together, before either is checked, so a
 * rejected callback cannot leave a verifier behind for a second attempt.
 */
function consumeOAuthSingleUseValues(): { storedState: string | null; codeVerifier: string | null } {
  let storedState: string | null = null;
  let codeVerifier: string | null = null;
  try {
    storedState = sessionStorage.getItem(STORAGE_KEY_OAUTH_STATE);
    codeVerifier = sessionStorage.getItem(STORAGE_KEY_CODE_VERIFIER);
    sessionStorage.removeItem(STORAGE_KEY_OAUTH_STATE);
    sessionStorage.removeItem(STORAGE_KEY_CODE_VERIFIER);
  } catch {
    // Storage unavailable: both stay null and the checks below fail closed.
  }
  return { storedState, codeVerifier };
}

/**
 * Discard the stored state and verifier without checking them. For callbacks that end
 * before `handleOAuthCallback` (no `code`, no runtime config), so every callback leaves
 * neither value behind.
 */
export function discardOAuthSingleUseValues(): void {
  consumeOAuthSingleUseValues();
}

/**
 * Same-origin path or `/`. Refuses protocol-relative and absolute URLs (open redirect),
 * any control character (the URL parser strips tab, LF and CR, so `/\t/evil.test` would
 * become `//evil.test`), and anything that does not resolve to this origin.
 */
export function safeReturnPath(candidate: string | null): string {
  if (!candidate) return "/";
  if (!candidate.startsWith("/")) return "/";
  if (candidate.startsWith("//")) return "/";
  if (candidate.includes("\\")) return "/";
  // eslint-disable-next-line no-control-regex
  if (/[\u0000-\u001f\u007f]/.test(candidate)) return "/";
  try {
    if (new URL(candidate, window.location.origin).origin !== window.location.origin) return "/";
  } catch {
    return "/";
  }
  return candidate;
}

/**
 * Complete the authorization code flow.
 *
 * Fails closed, before any network call, when the incoming `state` is absent, the stored
 * state is absent, or they differ, and when the verifier is missing. State and verifier are
 * single-use. Tokens go to `sessionStorage`. Returns the same-origin path to return to.
 */
export async function handleOAuthCallback(
  code: string,
  incomingState: string | null,
  config: TokenConfig,
  options: CallbackOptions = {},
): Promise<string> {
  const { storedState, codeVerifier } = consumeOAuthSingleUseValues();
  if (!storedState || !incomingState || storedState !== incomingState) {
    throw new Error(
      "OAuth state validation failed: the callback is not bound to a sign-in started in this " +
        "browser. Refusing to exchange the authorization code.",
    );
  }
  if (!codeVerifier) {
    throw new Error("OAuth code_verifier is missing; cannot complete the PKCE exchange.");
  }

  const response = await fetch(`https://${config.cognitoDomain}/oauth2/token`, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      grant_type: "authorization_code",
      client_id: config.cognitoClientId,
      code,
      redirect_uri: callbackRedirectUri(options.callbackPath),
      code_verifier: codeVerifier,
    }),
  });

  let data: Record<string, unknown>;
  try {
    data = (await response.json()) as Record<string, unknown>;
  } catch {
    throw new Error("Token exchange failed: the token endpoint returned a non-JSON body");
  }
  if (!data.access_token) {
    throw new Error("Token exchange failed: no access_token in response");
  }
  sessionStorage.setItem(STORAGE_KEY_ACCESS_TOKEN, data.access_token as string);
  if (data.id_token) sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, data.id_token as string);

  const preAuthUrl = sessionStorage.getItem(STORAGE_KEY_PRE_AUTH_URL);
  sessionStorage.removeItem(STORAGE_KEY_PRE_AUTH_URL);
  return safeReturnPath(preAuthUrl);
}

/**
 * Email and password sign-in through `USER_PASSWORD_AUTH`.
 *
 * Tokens go to `sessionStorage` unless `remember` is true, which puts them in
 * `localStorage` (the fleet console's "remember me"). Error messages do not say whether the
 * account exists. Nothing token-bearing is logged.
 */
export async function signInWithPassword(
  email: string,
  password: string,
  config: PasswordConfig,
  options: { remember?: boolean } = {},
): Promise<{ ok: true } | { ok: false; message: string }> {
  const region =
    config.cognitoRegion ??
    (config.cognitoUserPoolId.includes("_") ? config.cognitoUserPoolId.split("_")[0] : undefined);
  if (region === undefined || region === "") {
    return { ok: false, message: "Sign-in is not configured correctly. Please contact support." };
  }
  try {
    const client = new CognitoIdentityProviderClient({ region });
    const command = new InitiateAuthCommand({
      AuthFlow: AuthFlowType.USER_PASSWORD_AUTH,
      ClientId: config.cognitoClientId,
      AuthParameters: { USERNAME: email, PASSWORD: password },
    });
    const response = await client.send(command);
    const accessToken = response.AuthenticationResult?.AccessToken;
    const idTokenValue = response.AuthenticationResult?.IdToken;
    if (accessToken && idTokenValue) {
      const store = options.remember === true ? localStorage : sessionStorage;
      store.setItem(STORAGE_KEY_ACCESS_TOKEN, accessToken);
      store.setItem(STORAGE_KEY_ID_TOKEN, idTokenValue);
      return { ok: true };
    }
    if (response.ChallengeName) {
      return {
        ok: false,
        message: `Additional sign-in steps are required (${response.ChallengeName}). Please contact support.`,
      };
    }
    return { ok: false, message: "Sign-in failed. Please try again." };
  } catch (err: unknown) {
    const name: string =
      err != null && typeof err === "object" && "name" in err ? String((err as { name: unknown }).name) : "";
    if (
      name === "NotAuthorizedException" ||
      name === "UserNotFoundException" ||
      name === "UserNotConfirmedException" ||
      name === "PasswordResetRequiredException"
    ) {
      return { ok: false, message: "Incorrect email or password." };
    }
    if (name === "TooManyRequestsException" || name === "LimitExceededException") {
      return { ok: false, message: "Too many attempts. Please wait and try again." };
    }
    console.error("signInWithPassword failed", name);
    return { ok: false, message: "Sign-in failed. Please try again." };
  }
}

const TOKEN_KEYS = [
  STORAGE_KEY_ID_TOKEN,
  STORAGE_KEY_ACCESS_TOKEN,
  STORAGE_KEY_PRE_AUTH_URL,
  STORAGE_KEY_OAUTH_STATE,
  STORAGE_KEY_CODE_VERIFIER,
];

/** Remove every auth value from both storages. Never throws. */
export function clearAuthStorage(): void {
  // Reading the global itself throws SecurityError when storage is disabled, so the
  // read is inside the try as well.
  const stores: ReadonlyArray<() => Storage> = [() => sessionStorage, () => localStorage];
  for (const getStore of stores) {
    try {
      const store = getStore();
      for (const key of TOKEN_KEYS) store.removeItem(key);
    } catch {
      // Storage unavailable: nothing to clear.
    }
  }
}

/** Clear tokens from both storages and send the browser to the Hosted UI logout. */
export function signOut(config: TokenConfig): void {
  clearAuthStorage();
  const params = new URLSearchParams({
    client_id: config.cognitoClientId,
    logout_uri: `${window.location.origin}/`,
  });
  window.location.href = `https://${config.cognitoDomain}/logout?${params.toString()}`;
}
