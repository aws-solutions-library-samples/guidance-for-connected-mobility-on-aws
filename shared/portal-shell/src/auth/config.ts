// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Runtime configuration the shell's auth code reads.
 *
 * Each portal loads `/runtime-config.js`, which sets `window.runtimeConfig`. A portal's own
 * config carries more keys (API endpoints and so on); the shell needs only these. The shell
 * does not declare `Window.runtimeConfig` globally, so a portal can keep its own wider type
 * for it without a declaration-merge conflict.
 */
export interface PortalAuthConfig {
  readonly cognitoUserPoolId: string;
  readonly cognitoClientId: string;
  /** Region of the user pool. Derived from `cognitoUserPoolId` when absent. */
  readonly cognitoRegion?: string;
  /** Cognito Hosted UI domain, without scheme. */
  readonly cognitoDomain: string;
  /** `false` hides the email and password form. Absent or `true` shows it. */
  readonly passwordSignIn?: boolean;
  /** Hosted UI `identity_provider`. Left out of the authorize URL when unset. */
  readonly identityProvider?: string;
  /** Label of the single sign-on button. */
  readonly signInLabel?: string;
}

/**
 * Return `window.runtimeConfig`.
 *
 * Throws when it is not set, so a missing config fails loudly at boot rather than as a
 * confusing auth failure later.
 */
export function getRuntimeConfig<T extends PortalAuthConfig = PortalAuthConfig>(): T {
  const cfg = (window as unknown as { runtimeConfig?: T }).runtimeConfig;
  if (!cfg) {
    throw new Error(
      "window.runtimeConfig is not set. Ensure /runtime-config.js is deployed and loaded " +
        "before the app bundle.",
    );
  }
  return cfg;
}
