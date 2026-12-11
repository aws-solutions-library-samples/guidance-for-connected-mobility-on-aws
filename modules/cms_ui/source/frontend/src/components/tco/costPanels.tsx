// SPDX-License-Identifier: Apache-2.0
//
// Shared panel primitives extracted from FleetCostDashboard (spec
// 2026-10-27-fi-energy-tab, task 1.3a) so EnergyTab can reuse them.
//
// Exports: Panel, KpiCardBody, ShapeError, readPanel, usePanel, KpiCard, PanelBody.

import React, { useEffect, useState } from "react";
import {
  Box,
  Container,
  SpaceBetween,
  StatusIndicator,
} from "@cloudscape-design/components";
import { authFetch } from "../../utils/authFetch";
import { PanelUnavailable, NO_DATA_REASON } from "./PanelUnavailable";
import { SOURCE_FAILED_REASON } from "../fleet-intelligence/overview/tileContract";
import { UNEXPECTED_SHAPE_REASON } from "../fleet-intelligence/overview/fiApiSources";
import { NO_FLEETS_REASON } from "../fleet-intelligence/overview/useTileSource";

// ─── Panel state ─────────────────────────────────────────────────────────────
export type Panel<T> =
  | { state: "loading" }
  | { state: "unavailable"; reason: string }
  | { state: "data"; data: T };

export type KpiCardBody =
  | { state: "loading" }
  | { state: "unavailable"; reason: string }
  | { state: "data"; value: string; support: React.ReactNode };

// ─── ShapeError ───────────────────────────────────────────────────────────────
// Used by parsers (FleetCostDashboard, EnergyTab) to signal a bad API shape
// that should render as UNEXPECTED_SHAPE_REASON rather than SOURCE_FAILED_REASON.
export class ShapeError extends Error {}

// ─── Panel reader ─────────────────────────────────────────────────────────────
export async function readPanel<T>(
  url: string,
  parse: (b: Record<string, unknown>) => T | null,
): Promise<Panel<T>> {
  try {
    const r = await authFetch(url);
    if (!r.ok) return { state: "unavailable", reason: SOURCE_FAILED_REASON };
    const body: unknown = await r.json();
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      return { state: "unavailable", reason: SOURCE_FAILED_REASON };
    }
    const data = parse(body as Record<string, unknown>);
    if (data === null) return { state: "unavailable", reason: NO_DATA_REASON };
    return { state: "data", data };
  } catch (e) {
    return {
      state: "unavailable",
      reason: e instanceof ShapeError ? UNEXPECTED_SHAPE_REASON : SOURCE_FAILED_REASON,
    };
  }
}

export function usePanel<T>(
  url: string,
  parse: (b: Record<string, unknown>) => T | null,
): Panel<T> {
  const [panel, setPanel] = useState<Panel<T>>({ state: "loading" });
  useEffect(() => {
    // Empty URL signals "do not fetch" — keep loading state or use unavailable.
    if (!url) {
      setPanel({ state: "unavailable", reason: NO_FLEETS_REASON });
      return;
    }
    let live = true;
    setPanel({ state: "loading" });
    readPanel(url, parse).then((p) => { if (live) setPanel(p); });
    return () => { live = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [url]);
  return panel;
}

// ─── KPI card ─────────────────────────────────────────────────────────────────
export const KpiCard: React.FC<{
  testId: string;
  label: string;
  body: KpiCardBody;
}> = ({ testId, label, body }) => (
  <div data-testid={testId} data-panel-state={body.state} style={{ height: "100%" }}>
    <Container fitHeight>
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
        {body.state === "loading" && <StatusIndicator type="loading">Loading</StatusIndicator>}
        {body.state === "unavailable" && <PanelUnavailable reason={body.reason} />}
        {body.state === "data" && (
          <>
            <span
              data-testid={`${testId}-value`}
              style={{ fontSize: "32px", fontWeight: 700, display: "block", lineHeight: 1.2 }}
            >
              {body.value}
            </span>
            <Box color="text-body-secondary" fontSize="body-s">
              {body.support}
            </Box>
          </>
        )}
      </SpaceBetween>
    </Container>
  </div>
);

/** A titled panel whose body is unavailable, loading or the given content. */
export function PanelBody<T>({
  panel,
  children,
}: {
  panel: Panel<T>;
  children: (data: T) => React.ReactNode;
}) {
  if (panel.state === "loading") return <StatusIndicator type="loading">Loading</StatusIndicator>;
  if (panel.state === "unavailable") return <PanelUnavailable reason={panel.reason} />;
  return <>{children(panel.data)}</>;
}

// ─── Money formatters ─────────────────────────────────────────────────────────
// Defined here so EnergyTab can import without creating a cycle with
// FleetCostDashboard. FleetCostDashboard re-exports both for backward compat.

/** G6-D8: "$X,XXX.XX" — always 2 decimal places, commas for thousands. */
export const fmtMoney = (n: number): string =>
  `$${n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

/** Whole-dollar format for KPI headline values so four cards fit at 1440 px.
 * Tables and savings rows keep fmtMoney (cents). */
export const fmtMoneyWhole = (n: number): string =>
  `$${Math.round(n).toLocaleString("en-US")}`;
