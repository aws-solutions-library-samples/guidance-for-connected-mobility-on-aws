// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * AuthCallback: the OAuth authorization code callback route.
 *
 * Mount it on the callback path outside RequireAuth. It reads `code` and `state`, calls
 * `handleOAuthCallback` (which checks state and the PKCE verifier before any network call),
 * and replaces the location with the same-origin path recorded before sign-in.
 *
 * The error shown is deliberately generic: the reason (state mismatch, missing verifier,
 * rejected code) is not disclosed to whoever reached this URL.
 */

import Box from "@cloudscape-design/components/box";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import React, { useEffect, useState } from "react";
import { getRuntimeConfig } from "../auth/config";
import { discardOAuthSingleUseValues, handleOAuthCallback, type CallbackOptions } from "../auth/session";

export interface AuthCallbackProps {
  callback?: CallbackOptions;
}

const AuthCallback: React.FC<AuthCallbackProps> = ({ callback }) => {
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const code = params.get("code");
    // Passed through even when absent: handleOAuthCallback fails closed on a null state.
    const state = params.get("state");

    if (!code) {
      discardOAuthSingleUseValues();
      setError("No authorization code received. Please try signing in again.");
      return;
    }

    let config;
    try {
      config = getRuntimeConfig();
    } catch {
      discardOAuthSingleUseValues();
      setError("Runtime configuration is not available. Please contact support.");
      return;
    }

    handleOAuthCallback(code, state, config, callback)
      .then((returnPath) => {
        window.location.replace(returnPath);
      })
      .catch(() => {
        setError("Sign-in could not be completed. Please try signing in again.");
      });
    // Runs once per mount: the code is single-use.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  if (error) {
    return (
      <Box padding="xxl" data-testid="auth-callback-error">
        <Box variant="h2" color="text-status-error">
          Sign-in failed
        </Box>
        <Box variant="p">{error}</Box>
      </Box>
    );
  }

  return (
    <Box padding="xxl" data-testid="auth-callback-loading" textAlign="center">
      <SpaceBetween size="m" direction="vertical">
        <Spinner size="large" />
        <Box variant="p" color="text-body-secondary">
          Completing sign-in…
        </Box>
      </SpaceBetween>
    </Box>
  );
};

export default AuthCallback;
