// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The provider sign-in button's label and identity provider come from runtimeConfig.json (prompt 366): defaults that
 * name no provider, invalid values rejected, and the Hosted UI redirect carries `identity_provider` only when set.
 */
import React from 'react';
import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { DEFAULT_SIGN_IN_LABEL, signInIdentityProvider, signInLabel } from './signInSettings';
import { SimpleAuthProvider } from './SimpleAuthProvider';
import { ProtectedRoute } from './ProtectedRoute';

vi.mock('@aws-sdk/client-cognito-identity-provider', () => ({
  CognitoIdentityProviderClient: vi.fn(() => ({ send: vi.fn() })),
  InitiateAuthCommand: vi.fn(),
  AuthFlowType: { USER_PASSWORD_AUTH: 'USER_PASSWORD_AUTH' },
}));

const mockAuth = { isAuthenticated: false, isLoading: false, error: null, user: null, login: vi.fn(),
  loginWithFederate: vi.fn() };
vi.mock('./useAuth', () => ({ useAuth: () => mockAuth }));
// The test setup's Cloudscape stand-in renders Alert's `action` prop as a child; ProtectedRoute's sign-in button is
// not in the Alert, so a plain Alert is enough here.
vi.mock('@cloudscape-design/components', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  Alert: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
}));

const realLocation = window.location;

beforeEach(() => {
  delete (window as any).runtimeConfig;
  sessionStorage.clear();
});

afterEach(() => {
  Object.defineProperty(window, 'location', { value: realLocation, writable: true, configurable: true });
});

describe('signInLabel', () => {
  it('defaults to a label that names no provider', () => {
    expect(signInLabel()).toBe(DEFAULT_SIGN_IN_LABEL);
    expect(DEFAULT_SIGN_IN_LABEL).toBe('Sign in with single sign-on');
    expect(DEFAULT_SIGN_IN_LABEL.toLowerCase()).not.toMatch(/amazon|federate/);
  });

  it('uses a valid runtimeConfig label', () => {
    (window as any).runtimeConfig = { signInLabel: 'Sign in with Amazon (Federate)' };
    expect(signInLabel()).toBe('Sign in with Amazon (Federate)');
  });

  it.each([['<img src=x onerror=alert(1)>'], ['x'.repeat(65)], [''], [42], [null]])(
    'falls back for an invalid label %s', (value) => {
      (window as any).runtimeConfig = { signInLabel: value };
      expect(signInLabel()).toBe(DEFAULT_SIGN_IN_LABEL);
    });
});

describe('signInIdentityProvider', () => {
  it('is undefined when unset', () => {
    expect(signInIdentityProvider()).toBeUndefined();
  });

  it('uses a valid provider name', () => {
    (window as any).runtimeConfig = { identityProvider: 'ExampleIdP' };
    expect(signInIdentityProvider()).toBe('ExampleIdP');
  });

  it.each([['COGNITO'], ['cognito-only'], ['a&b=c'], ['x'.repeat(33)], [7]])(
    'rejects %s', (value) => {
      (window as any).runtimeConfig = { identityProvider: value };
      expect(signInIdentityProvider()).toBeUndefined();
    });
});

const hostedUiRedirect = async (): Promise<URL> => {
  const location = { href: '', pathname: '/', search: '', origin: 'http://localhost', replace: vi.fn() };
  Object.defineProperty(window, 'location', { value: location, writable: true, configurable: true });
  render(
    <SimpleAuthProvider userPoolId="us-east-1_EXAMPLE" clientId="test-client" region="us-east-1">
      <div />
    </SimpleAuthProvider>,
  );
  fireEvent.click(await screen.findByText(signInLabel()));
  await waitFor(() => expect(location.href).not.toBe(''));
  return new URL(location.href);
};

describe('the Hosted UI redirect', () => {
  it('names the configured provider', async () => {
    (window as any).runtimeConfig = { cognitoDomain: 'login.example.test',
      identityProvider: 'ExampleIdP' };
    const url = await hostedUiRedirect();
    expect(url.host).toBe('login.example.test');
    expect(url.searchParams.get('identity_provider')).toBe('ExampleIdP');
  });

  it('leaves identity_provider out when none is configured', async () => {
    (window as any).runtimeConfig = { cognitoDomain: 'login.example.test' };
    const url = await hostedUiRedirect();
    expect(url.searchParams.has('identity_provider')).toBe(false);
  });
});

describe('ProtectedRoute', () => {
  it('shows the configured label on its sign-in button', () => {
    (window as any).runtimeConfig = { signInLabel: 'Sign in with Example SSO' };
    render(<ProtectedRoute><div>secret</div></ProtectedRoute>);
    expect(screen.getByText('Sign in with Example SSO')).toBeTruthy();
    expect(screen.queryByText('secret')).toBeNull();
  });

  it('shows the default label when none is configured', () => {
    render(<ProtectedRoute><div>secret</div></ProtectedRoute>);
    expect(screen.getByText(DEFAULT_SIGN_IN_LABEL)).toBeTruthy();
  });
});
