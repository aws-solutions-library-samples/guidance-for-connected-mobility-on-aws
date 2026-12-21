// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * CommandCenterView: ten exception tiles over the Command Center route.
 *
 * Spec: .kiro/specs/2026-12-11-command-center/spec.md § D1, D2, D6, D7, D10.
 *
 * - One call to GET /api/v1/command-center on mount and every 5 minutes while the
 *   document is visible. No per-tile calls (§ D6).
 * - Tiles render in the response order; the route already sorts exceptions first (§ D2).
 * - Every number on screen comes from the response. An `unavailable`, `not_connected`
 *   or `not_in_role` tile shows its text and no number (§ D1 "no zero for missing data").
 * - A route failure or malformed body renders ten placeholder tiles in § D2 order, each
 *   `unavailable`. A 403 renders a single access alert.
 * - Links come from the tile (`link.path`). Recall and Warranty have no link. The route
 *   still sends `managed_in` for them ("Managed in Fleet Intelligence"); this portal does
 *   not show it, because those screens are in the fleet console, not here (p431). No
 *   activity feed.
 *
 * This module must not import sample data: importGraph.test.ts walks its imports and
 * fails on any `*.fixture.ts`, `__fixtures__/` or `data/` module (§ D10 test 1).
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Grid from "@cloudscape-design/components/grid";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import type { StatusIndicatorProps } from "@cloudscape-design/components/status-indicator";
import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";

import {
  fetchCommandCenter,
  TILE_IDS,
  type CommandCenterTile,
  type TileState,
} from "../../../api/commandCenterClient";

// ── Constants ─────────────────────────────────────────────────────────────────

/** settleMarker, unique to this screen, asserted by registry-completeness P1. */
const SETTLE_MARKER = "cs-settle-command-center-overview-grid";

const REFRESH_MS = 5 * 60 * 1000;

/** Placeholder labels, used only when the route fails (§ D2 order). */
const TILE_LABELS: Record<string, string> = {
  safety: "Safety",
  ota: "OTA",
  connectivity: "Connectivity",
  data_collection: "Data collection",
  quality: "Quality",
  recall: "Recall",
  warranty: "Warranty",
  service: "Service",
  build: "Build",
  order: "Order",
};

const STATE_INDICATOR: Record<TileState, { type: StatusIndicatorProps.Type; text: string }> = {
  action: { type: "error", text: "Action needed" },
  attention: { type: "warning", text: "Attention" },
  ok: { type: "success", text: "OK" },
  unavailable: { type: "stopped", text: "Unavailable" },
  not_connected: { type: "pending", text: "Not connected" },
  not_in_role: { type: "info", text: "Not available for your role" },
};

function placeholderTile(id: string): CommandCenterTile {
  return {
    id,
    label: TILE_LABELS[id] ?? id,
    state: "unavailable",
    stale: false,
    headline: { value: null, unit: "", text: "unavailable" },
    supporting: [],
    computed_at: null,
    snapshot_at: null,
    expected_refresh_s: 0,
    source: { kind: "none", ref: "", owner: "" },
    rule: { id: "", attention: "", action: "", hover: "" },
    link: null,
    integration_point: null,
    managed_in: null,
  };
}

const PLACEHOLDER_TILES: readonly CommandCenterTile[] = TILE_IDS.map(placeholderTile);

function formatNumber(n: number | string | null): string {
  if (n === null) return "—";
  return typeof n === "string" ? n : n.toLocaleString("en-US");
}

// ── Tile ──────────────────────────────────────────────────────────────────────

function CommandTile({ tile }: { tile: CommandCenterTile }): React.ReactElement {
  const navigate = useNavigate();
  const indicator = STATE_INDICATOR[tile.state];
  // The route sends `headline.value: null` for unavailable / not_connected / not_in_role
  // (§ D1). Never substitute a number for null.
  const value = tile.headline.value;
  const linkPath = tile.link?.path ?? "";
  const hover = tile.rule.hover ?? "";
  const testId = `cc-tile-${tile.id}`;

  return (
    <div
      data-testid={testId}
      data-stale={tile.stale ? "true" : "false"}
      style={tile.stale ? { opacity: 0.55, filter: "grayscale(1)" } : undefined}
    >
      <Container
        header={
          <Header variant="h2" description={hover || undefined}>
            {tile.label}
          </Header>
        }
        footer={
          linkPath ? (
            <Button variant="link" data-testid={`${testId}-link`} onClick={() => navigate(linkPath)}>
              {`View ${tile.label}`}
            </Button>
          ) : undefined
        }
      >
        <SpaceBetween size="xs">
          <StatusIndicator type={indicator.type}>{indicator.text}</StatusIndicator>
          <div data-testid={`${testId}-headline`}>
            {value !== null && (
              <Box variant="h1" data-testid={`${testId}-value`}>
                {formatNumber(value)}
              </Box>
            )}
            <Box variant="p">{tile.headline.text}</Box>
          </div>
          {tile.supporting.slice(0, 3).map((fig, i) => (
            <Box key={`${fig.label}-${i}`} variant="small" data-testid={`${testId}-supporting-${i}`}>
              <span>{fig.label}</span>
              {`: ${formatNumber(fig.value)}${fig.unit ? ` ${fig.unit}` : ""}`}
            </Box>
          ))}
          {tile.state === "not_connected" && tile.integration_point && (
            <Box variant="small" color="text-body-secondary">
              {`Integration point: ${tile.integration_point}`}
            </Box>
          )}
          {tile.computed_at && (
            <Box variant="small" color="text-body-secondary">
              {`as of ${tile.computed_at}`}
            </Box>
          )}
        </SpaceBetween>
      </Container>
    </div>
  );
}

// ── View ──────────────────────────────────────────────────────────────────────

type ViewState =
  | { kind: "loading" }
  | { kind: "tiles"; tiles: readonly CommandCenterTile[] }
  | { kind: "forbidden" };

const CommandCenterView: React.FC = () => {
  const [view, setView] = useState<ViewState>({ kind: "loading" });

  useEffect(() => {
    let active = true;
    const load = async (): Promise<void> => {
      const r = await fetchCommandCenter();
      if (!active) return;
      if (r.ok) setView({ kind: "tiles", tiles: r.data.tiles });
      else if (r.status === 403) setView({ kind: "forbidden" });
      else setView({ kind: "tiles", tiles: PLACEHOLDER_TILES });
    };
    void load();
    const timer = setInterval(() => {
      if (document.visibilityState === "visible") void load();
    }, REFRESH_MS);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, []);

  return (
    <SpaceBetween size="l">
      {/* settle marker, required by registry-completeness P1 */}
      <span data-settle-marker={SETTLE_MARKER} style={{ display: "none" }} aria-hidden="true">
        {SETTLE_MARKER}
      </span>

      {view.kind === "loading" && <StatusIndicator type="loading">Loading the Command Center</StatusIndicator>}

      {view.kind === "forbidden" && (
        <Alert type="error">You don&apos;t have access to the Command Center</Alert>
      )}

      {view.kind === "tiles" && (
        <Grid gridDefinition={view.tiles.map(() => ({ colspan: { default: 12, s: 6, l: 4 } }))}>
          {view.tiles.map((t) => (
            <CommandTile key={t.id} tile={t} />
          ))}
        </Grid>
      )}
    </SpaceBetween>
  );
};

export default CommandCenterView;
