// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Sign-in screen.
 *
 * Shows the email and password form plus a single sign-on button, or only the single
 * sign-on button when runtime config sets `passwordSignIn: false`. The single sign-on
 * button starts the Hosted UI flow with PKCE and state (`redirectToFederate`).
 *
 * Portal-specific text (title, description, a notice under the form) comes in as props.
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Form from "@cloudscape-design/components/form";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import SpaceBetween from "@cloudscape-design/components/space-between";
import React, { useRef, useState } from "react";
import { getRuntimeConfig } from "../auth/config";
import { redirectToFederate, signInWithPassword, type CallbackOptions } from "../auth/session";

export const DEFAULT_SIGN_IN_LABEL = "Sign in with single sign-on";

function readPasswordSignIn(): boolean {
  try {
    return getRuntimeConfig().passwordSignIn !== false;
  } catch {
    return true;
  }
}

function readSignInLabel(): string {
  try {
    return (getRuntimeConfig().signInLabel ?? "").trim() || DEFAULT_SIGN_IN_LABEL;
  } catch {
    return DEFAULT_SIGN_IN_LABEL;
  }
}

export interface SignInProps {
  /** Heading, usually the portal name. */
  title?: string;
  description?: string;
  /** Rendered under the form, for example a data notice. */
  notice?: React.ReactNode;
  /** Passed to the Hosted UI flow. */
  callback?: CallbackOptions;
}

const SignIn: React.FC<SignInProps> = ({
  title = "Sign in",
  description = "Sign in to access this portal.",
  notice,
  callback,
}) => {
  const passwordSignIn = readPasswordSignIn();
  const signInLabel = readSignInLabel();
  const [error, setError] = useState<string | null>(null);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [loading, setLoading] = useState(false);
  // Blocks a second submit before React re-renders with `loading`.
  const submittingRef = useRef(false);

  const isSubmitDisabled = email.trim() === "" || password === "" || loading;

  const handlePasswordSignIn = (e?: React.FormEvent): void => {
    if (e) e.preventDefault();
    if (!passwordSignIn || isSubmitDisabled || submittingRef.current) return;
    submittingRef.current = true;
    setError(null);
    setLoading(true);
    let config;
    try {
      config = getRuntimeConfig();
    } catch {
      setError("Runtime configuration is not available. Please contact support.");
      setLoading(false);
      submittingRef.current = false;
      return;
    }
    void signInWithPassword(email, password, config)
      .then((result) => {
        if (result.ok) {
          window.location.reload();
        } else {
          setError(result.message);
          setLoading(false);
          submittingRef.current = false;
        }
      })
      .catch(() => {
        setError("Sign-in failed. Please try again.");
        setLoading(false);
        submittingRef.current = false;
      });
  };

  const handleFederateSignIn = (): void => {
    setError(null);
    try {
      const config = getRuntimeConfig();
      void redirectToFederate(config, callback).catch(() => {
        setError("Could not start sign-in. Refresh the page and try again; if it persists, contact support.");
      });
    } catch {
      setError("Runtime configuration is not available. Please contact support.");
    }
  };

  return (
    <div
      style={{
        display: "flex",
        justifyContent: "center",
        alignItems: "center",
        minHeight: "100vh",
        backgroundColor: "var(--color-background-layout-main-5ilwcb, #f2f3f3)",
      }}
      data-testid="sign-in-view"
    >
      <Container>
        <div style={{ width: "400px", maxWidth: "100%", margin: "0 auto" }}>
          <SpaceBetween size="l" direction="vertical">
            <Header variant="h1" description={description}>
              {title}
            </Header>

            {error !== null && (
              <Alert type="error" data-testid="sign-in-error">
                {error}
              </Alert>
            )}

            {!passwordSignIn && (
              <Button variant="primary" onClick={handleFederateSignIn} fullWidth data-testid="federate-sign-in-button">
                {signInLabel}
              </Button>
            )}

            {passwordSignIn && (
              // Native <form> so Enter submits and the browser treats these as credential fields.
              <form onSubmit={handlePasswordSignIn} data-testid="password-sign-in-form">
                <Form>
                  <SpaceBetween size="m" direction="vertical">
                    <FormField label="Email">
                      <Input
                        type="email"
                        value={email}
                        onChange={({ detail }) => setEmail(detail.value)}
                        placeholder="Enter your email"
                        disabled={loading}
                        autoComplete="email"
                        autoFocus
                        data-testid="email-input"
                      />
                    </FormField>

                    <FormField label="Password">
                      <Input
                        type="password"
                        value={password}
                        onChange={({ detail }) => setPassword(detail.value)}
                        placeholder="Enter your password"
                        disabled={loading}
                        autoComplete="current-password"
                        data-testid="password-input"
                      />
                    </FormField>

                    <Button
                      variant="primary"
                      loading={loading}
                      disabled={isSubmitDisabled}
                      fullWidth
                      data-testid="password-sign-in-button"
                    >
                      Sign in
                    </Button>

                    <Box textAlign="center" color="text-body-secondary" variant="small">
                      or
                    </Box>

                    <Button
                      variant="normal"
                      onClick={handleFederateSignIn}
                      fullWidth
                      formAction="none"
                      data-testid="federate-sign-in-button"
                    >
                      {signInLabel}
                    </Button>
                  </SpaceBetween>
                </Form>
              </form>
            )}

            {notice}
          </SpaceBetween>
        </div>
      </Container>
    </div>
  );
};

export default SignIn;
