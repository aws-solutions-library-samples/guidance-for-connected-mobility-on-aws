// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * RouteErrorBoundary — catches a render-time throw so it degrades to an error panel
 * instead of unmounting the whole portal (a blank page).
 *
 * Used twice in App.tsx:
 *   - inside AppShell for every protected route (`variant="screen"`), so the side
 *     navigation and top bar stay up and the operator can move to another screen;
 *   - around the whole route table (`variant="app"`), as the last net for throws outside
 *     a screen (AppShell, the auth callback, NotFound).
 *
 * The boundary is keyed on the location by its callers (`resetKey`), so navigating to
 * another URL clears the error state.
 *
 * Issue: issues/2026-09-20-no-errorboundary-malformed-url-blanks-spa/
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Link from "@cloudscape-design/components/link";
import React from "react";

interface RouteErrorBoundaryProps {
  children: React.ReactNode;
  /** Where the boundary sits; changes the wording only. */
  variant: "screen" | "app";
  /** A change in this value clears a caught error (callers pass the location). */
  resetKey: string;
}

interface RouteErrorBoundaryState {
  error: Error | null;
  /** The resetKey the current error was caught under. */
  errorKey: string | null;
}

export class RouteErrorBoundary extends React.Component<
  RouteErrorBoundaryProps,
  RouteErrorBoundaryState
> {
  state: RouteErrorBoundaryState = { error: null, errorKey: null };

  static getDerivedStateFromError(error: unknown): Partial<RouteErrorBoundaryState> {
    return { error: error instanceof Error ? error : new Error(String(error)) };
  }

  static getDerivedStateFromProps(
    props: RouteErrorBoundaryProps,
    state: RouteErrorBoundaryState,
  ): Partial<RouteErrorBoundaryState> | null {
    if (state.error === null) return null;
    if (state.errorKey === null) return { errorKey: props.resetKey };
    if (state.errorKey !== props.resetKey) return { error: null, errorKey: null };
    return null;
  }

  componentDidCatch(error: unknown, info: React.ErrorInfo): void {
    // Keep the details in the browser console for whoever is debugging; the panel shows
    // only the message.
    console.error("RouteErrorBoundary caught a render error", error, info.componentStack);
  }

  render(): React.ReactNode {
    const { error } = this.state;
    if (error === null) return this.props.children;

    const header =
      this.props.variant === "screen"
        ? "This screen couldn't be displayed"
        : "The portal couldn't be displayed";

    return (
      <Box padding="l" data-testid="route-error-boundary">
        <Alert type="error" header={header}>
          <Box variant="p">
            Something on this page failed while it was being drawn. Check the address and
            reload the page, or go back to the{" "}
            <Link href="/" data-testid="route-error-boundary-home">
              Command Center
            </Link>
            .
          </Box>
          <Box variant="small" color="text-body-secondary">
            Error: {error.message || error.name}
          </Box>
        </Alert>
      </Box>
    );
  }
}

export default RouteErrorBoundary;
