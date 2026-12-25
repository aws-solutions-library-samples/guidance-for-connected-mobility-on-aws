// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

export { base64urlEncode, computeCodeChallenge, randomBase64url } from "./auth/pkce";
export { getRuntimeConfig, type PortalAuthConfig } from "./auth/config";
export {
  DEFAULT_CALLBACK_PATH,
  STORAGE_KEY_ACCESS_TOKEN,
  STORAGE_KEY_CODE_VERIFIER,
  STORAGE_KEY_ID_TOKEN,
  STORAGE_KEY_OAUTH_STATE,
  STORAGE_KEY_PRE_AUTH_URL,
  beginFederateSignIn,
  buildAuthorizeUrl,
  clearAuthStorage,
  getSession,
  handleOAuthCallback,
  isAuthorized,
  readStoredToken,
  redirectToFederate,
  safeReturnPath,
  signInWithPassword,
  signOut,
  type AuthorizeSecurityParams,
  type CallbackOptions,
  type Session,
  type TokenStorage,
} from "./auth/session";
export {
  createAuthFetch,
  installFetchInterceptor,
  matchesBase,
  normalizeBase,
  type AuthHeaderScheme,
  type FetchInterceptorOptions,
} from "./auth/fetchInterceptor";
export { default as RequireAuth, type PathDecision, type RequireAuthProps } from "./components/RequireAuth";
export { default as SignIn, DEFAULT_SIGN_IN_LABEL, type SignInProps } from "./components/SignIn";
export { default as AuthCallback, type AuthCallbackProps } from "./components/AuthCallback";
export { default as Unauthorized, type UnauthorizedProps } from "./components/Unauthorized";
export { default as AppShell, type AppShellProps, type PageChrome } from "./components/layout/AppShell";
export { default as PageHeader, type PageHeaderProps } from "./components/commons/PageHeader";
export {
  TableEmptyState,
  TableNoMatchState,
  type TableEmptyStateProps,
  type TableNoMatchStateProps,
} from "./components/commons/tableStates";
export { default as KpiCard, type KpiCardProps, type KpiColorToken } from "./components/commons/KpiCard";
export { default as KpiCardGrid, type KpiCardGridProps } from "./components/commons/KpiCardGrid";
export type { NavSection, ScreenAvailability, ScreenDataSource, ScreenEntry } from "./registry";
