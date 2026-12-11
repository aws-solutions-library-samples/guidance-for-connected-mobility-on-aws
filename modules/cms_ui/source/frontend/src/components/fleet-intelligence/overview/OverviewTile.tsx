// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Frame shared by every Fleet Intelligence overview tile: title, links to the
// full screen, "as of" from the source, and the three states kept apart.
// Loading and unavailable never render numbers; data renders whatever the
// source returned, including zero.

import React from "react";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Container,
  Header,
  Link,
  SpaceBetween,
  StatusIndicator,
} from "@cloudscape-design/components";
import { formatAsOf, type TileState } from "./tileContract";
import { FIELD_UNAVAILABLE } from "./overviewFormat";

export interface TileLink {
  text: string;
  href: string;
}

/** In-app link that navigates without a full page reload (a reload drops the session). */
export const RouteLink: React.FC<{ href: string; children: React.ReactNode }> = ({ href, children }) => {
  const navigate = useNavigate();
  return (
    <Link
      href={href}
      onFollow={(e) => {
        e.preventDefault();
        navigate(href);
      }}
    >
      {children}
    </Link>
  );
};

export function OverviewTile<T>({
  tileId,
  title,
  description,
  links,
  state,
  now,
  children,
}: {
  tileId: string;
  title: string;
  description?: string;
  links: TileLink[];
  state: TileState<T>;
  now?: Date;
  children: (data: T) => React.ReactNode;
}) {
  return (
    <div data-testid={`fi-tile-${tileId}`} data-tile-state={state.state} style={{ height: "100%" }}>
      <Container
        fitHeight
        header={
          <Header
            variant="h2"
            description={
              <span>
                {description}
                {description && state.state === "data" ? " · " : null}
                {state.state === "data" ? (
                  <span data-testid={`fi-tile-${tileId}-as-of`}>{formatAsOf(state.as_of, now)}</span>
                ) : null}
              </span>
            }
            actions={
              <SpaceBetween direction="horizontal" size="m">
                {links.map((l) => (
                  <RouteLink key={l.text} href={l.href}>
                    {l.text}
                  </RouteLink>
                ))}
              </SpaceBetween>
            }
          >
            {title}
          </Header>
        }
      >
        {state.state === "loading" && <StatusIndicator type="loading">Loading</StatusIndicator>}
        {state.state === "unavailable" && (
          <SpaceBetween size="xxs">
            <StatusIndicator type="stopped">Unavailable</StatusIndicator>
            <Box color="text-body-secondary" fontSize="body-s">
              {state.reason}
            </Box>
          </SpaceBetween>
        )}
        {state.state === "data" && children(state.data)}
      </Container>
    </div>
  );
}

/** KPI cell in the CMS dashboard convention (12px label, 32px value, support line). */
export const Kpi: React.FC<{
  label: string;
  value: React.ReactNode;
  support?: React.ReactNode;
  /** The period the value covers, shown under it (e.g. "Last 12 months"). */
  period?: string;
  testId?: string;
}> = ({ label, value, support, period, testId }) => (
  <div data-testid={testId}>
    <SpaceBetween size="xxs">
      <span
        style={{
          fontSize: "12px",
          fontWeight: 700,
          textTransform: "uppercase",
          color: "#656871",
          letterSpacing: "0.5px",
        }}
      >
        {label}
      </span>
      <span
        data-testid={testId ? `${testId}-value` : undefined}
        style={{ fontSize: "32px", fontWeight: 700, display: "block", lineHeight: 1.2 }}
      >
        {value}
      </span>
      {period ? <span data-testid={testId ? `${testId}-period` : undefined}><Support>{period}</Support></span> : null}
      {support}
    </SpaceBetween>
  </div>
);

export const KpiRow: React.FC<{ columns: number; children: React.ReactNode }> = ({ columns, children }) => (
  <div style={{ display: "grid", gridTemplateColumns: `repeat(${columns}, minmax(0, 1fr))`, gap: "16px" }}>
    {children}
  </div>
);

export const Support: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <Box color="text-body-secondary" fontSize="body-s">
    {children}
  </Box>
);

/**
 * In place of one field the source doesn't provide, inside a tile that has data.
 * Grey, like a tile-level "Unavailable", so a missing field never reads as 0 or as a finding.
 */
export const FieldUnavailable: React.FC<{ text?: string }> = ({ text = FIELD_UNAVAILABLE }) => (
  <span data-field-unavailable="" style={{ fontSize: "14px", fontWeight: 400, lineHeight: "20px", display: "inline-block" }}>
    <StatusIndicator type="stopped">{text}</StatusIndicator>
  </span>
);
