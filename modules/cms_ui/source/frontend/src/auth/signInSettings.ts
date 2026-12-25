// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The provider sign-in button's text and identity provider, from runtimeConfig.json (prompt 366).
 *
 * Deploy settings CMS_UI_SIGN_IN_LABEL and CMS_UI_IDENTITY_PROVIDER (deployment/stacks/cms_ui_sign_in.py) land in
 * runtimeConfig.json as `signInLabel` and `identityProvider`. Both are checked again here with the deploy's rules; a
 * missing or malformed value falls back: the label to DEFAULT_SIGN_IN_LABEL, the provider to none (the Hosted UI then
 * shows its own choice of sign-in).
 */

/** Same text as deployment/stacks/cms_ui_sign_in.py DEFAULT_SIGN_IN_LABEL. Names no provider. */
export const DEFAULT_SIGN_IN_LABEL = 'Sign in with single sign-on';

const LABEL_RE = /^[A-Za-z0-9][A-Za-z0-9 ()'.,&/:_-]{0,63}$/;
const PROVIDER_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$/;
const RESERVED_PROVIDERS = new Set(['cognito', 'cognito-only']);

const runtimeConfigValue = (key: string): unknown =>
  typeof window !== 'undefined' ? (window as any).runtimeConfig?.[key] : undefined;

/** The button's text: runtimeConfig `signInLabel` when it is a valid label, else DEFAULT_SIGN_IN_LABEL. */
export function signInLabel(): string {
  const value = runtimeConfigValue('signInLabel');
  if (typeof value === 'string' && LABEL_RE.test(value.trim())) return value.trim();
  return DEFAULT_SIGN_IN_LABEL;
}

/** The Hosted UI `identity_provider`: runtimeConfig `identityProvider` when it is a valid name, else undefined. */
export function signInIdentityProvider(): string | undefined {
  const value = runtimeConfigValue('identityProvider');
  if (typeof value !== 'string') return undefined;
  const name = value.trim();
  if (!PROVIDER_RE.test(name) || RESERVED_PROVIDERS.has(name.toLowerCase())) return undefined;
  return name;
}
