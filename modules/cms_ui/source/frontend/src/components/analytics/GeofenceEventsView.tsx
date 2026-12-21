// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Geofence Events (/geofence-events), spec 2026-12-12-geofencing D12. Reads main_api
// `GET /api/v1/geofence-events?window=&status=` (fleet-scoped: admins see every car, operators their
// fleets' cars, an operator with no fleets an empty list). The event column is the signed D8 fleet
// label; EVT_ codes and raw episode keys are never shown. Episodes the old GeofenceProcessor wrote to the
// safety-events table are reached through "Earlier events" (D10). The page header comes from App.tsx.

import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Alert, Box, Container, Link, SegmentedControl, SpaceBetween, Spinner, StatusIndicator, Table } from "@cloudscape-design/components";
import type { StatusIndicatorProps } from "@cloudscape-design/components";
import { getGeofenceEvents, type GeofenceEventEpisode } from "../../api/criticalEventsClient";
import { episodeGeofenceId } from "../../api/episodeKey";
import { fleetEventLabel, type SpeedUnit } from "./geofenceEventLabels";
import { asSpeedUnitName } from "../../utils/units";

type Window = "24h" | "7d";
type StatusFilter = "open" | "all";
type LoadState =
  | { kind: "loading" }
  | { kind: "ok"; episodes: GeofenceEventEpisode[]; truncated: boolean }
  | { kind: "no-access" }
  | { kind: "error" };

const EARLIER_EVENTS_HREF = "/alerts/safety?eventType=geofence_*";

function episodeTimeMs(ep: GeofenceEventEpisode): number | null {
  if (ep.openedAt) {
    const ms = Date.parse(ep.openedAt);
    if (Number.isFinite(ms)) return ms;
  }
  if (typeof ep.detectedAt === "number") return ep.detectedAt;
  return typeof ep.openedAtCarMs === "number" ? ep.openedAtCarMs : null;
}

function formatTime(ms: number | null): string {
  return ms === null ? "—" : new Date(ms).toLocaleString();
}

function isOpen(ep: GeofenceEventEpisode): boolean {
  return ep.status === "OPEN";
}

function severityText(sev: GeofenceEventEpisode["severity"]): string {
  if (sev === "high") return "High";
  if (sev === "p0") return "P0";
  if (sev === "info") return "Info";
  return "—";
}

function rowLabel(ep: GeofenceEventEpisode): string {
  const unit: SpeedUnit = asSpeedUnitName(ep.speedUnit);
  return fleetEventLabel(
    {
      eventId: ep.eventId,
      episodeKey: ep.episodeKey,
      geofenceId: ep.geofenceId ?? undefined,
      fenceName: ep.fenceName ?? undefined,
      form: ep.form ?? undefined,
      activeHours: ep.activeHours ?? null,
      minutes: ep.minutes ?? undefined,
      limitKph: ep.limitKph ?? undefined,
    },
    { speedUnit: unit },
  );
}

function fenceCell(ep: GeofenceEventEpisode): string {
  return ep.fenceName || episodeGeofenceId({ geofenceId: ep.geofenceId ?? undefined, episodeKey: ep.episodeKey }) || "—";
}

/** Severity as a status icon, like Status (look row E5). */
function severityType(sev: GeofenceEventEpisode["severity"]): StatusIndicatorProps.Type {
  // Look row E5: info for info, error for high and P0. (Warning stays the Open status colour.)
  if (sev === "p0" || sev === "high") return "error";
  return "info";
}

/** In-app link: Cloudscape look, client-side navigation. */
function AppLink({ href, children }: { href: string; children: React.ReactNode }) {
  const navigate = useNavigate();
  return (
    <Link href={href} onFollow={(e) => { e.preventDefault(); navigate(href); }}>
      {children}
    </Link>
  );
}

const NOWRAP: React.CSSProperties = { whiteSpace: "nowrap" };

function EpisodesTable({ episodes }: { episodes: GeofenceEventEpisode[] }) {
  // Cloudscape Table (look row E2). Long fence names and event labels wrap; Time, Status and Severity don't
  // (nowrap spans), so "Closed" never breaks mid-word. Turning wrapping off table-wide pushed Status and Severity
  // off-screen into a horizontal scroll at 1440 px (after shot, prompt 291).
  return (
    <div data-testid="geofence-events-table">
      <Table
        variant="embedded"
        wrapLines
        trackBy={(ep) => `${ep.vehicleId}|${ep.episodeKey}`}
        items={episodes}
        columnDefinitions={[
          { id: "time", header: "Time", cell: (ep) => <span style={NOWRAP}>{formatTime(episodeTimeMs(ep))}</span> },
          {
            id: "vehicle",
            header: "Vehicle",
            cell: (ep) => (ep.vehicleId ? <AppLink href={`/vehicles/management/${encodeURIComponent(ep.vehicleId)}`}>{ep.vehicleId}</AppLink> : "—"),
          },
          { id: "fence", header: "Fence", cell: (ep) => fenceCell(ep) },
          { id: "event", header: "Event", cell: (ep) => rowLabel(ep) },
          {
            id: "status",
            header: "Status",
            cell: (ep) => <span style={NOWRAP}><StatusIndicator type={isOpen(ep) ? "warning" : "stopped"}>{isOpen(ep) ? "Open" : "Closed"}</StatusIndicator></span>,
          },
          {
            id: "severity",
            header: "Severity",
            cell: (ep) => (severityText(ep.severity) === "—" ? "—" : <span style={NOWRAP}><StatusIndicator type={severityType(ep.severity)}>{severityText(ep.severity)}</StatusIndicator></span>),
          },
        ]}
      />
    </div>
  );
}

function Count({ testId, label, value }: { testId: string; label: string; value: number }) {
  return (
    <div data-testid={testId}>
      <Box variant="awsui-key-label">{label}</Box>{" "}
      <Box variant="h2">{value}</Box>
    </div>
  );
}

export default function GeofenceEventsView() {
  const [timeWindow, setTimeWindow] = useState<Window>("24h");
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [state, setState] = useState<LoadState>({ kind: "loading" });

  useEffect(() => {
    let cancelled = false;
    setState({ kind: "loading" });
    getGeofenceEvents({ window: timeWindow, status: statusFilter })
      .then((r) => {
        if (cancelled) return;
        // Anything but an explicit `false` reads as truncated, as the CS portal client does.
        setState({ kind: "ok", episodes: Array.isArray(r?.episodes) ? r.episodes : [], truncated: r?.truncated !== false });
      })
      .catch((e: unknown) => {
        if (cancelled) return;
        const status = (e as { status?: number } | null)?.status;
        setState(status === 403 ? { kind: "no-access" } : { kind: "error" });
      });
    return () => {
      cancelled = true;
    };
  }, [timeWindow, statusFilter]);

  const episodes = state.kind === "ok" ? state.episodes : [];
  const earlier = (
    <div data-testid="geofence-events-earlier-link">
      <AppLink href={EARLIER_EVENTS_HREF}>Earlier events</AppLink>
    </div>
  );

  return (
    <div data-testid="geofence-events">
      <SpaceBetween size="m">
        <SpaceBetween size="m" direction="horizontal">
          <SegmentedControl
            label="Window"
            selectedId={timeWindow}
            onChange={({ detail }) => setTimeWindow(detail.selectedId as Window)}
            options={[{ id: "24h", text: "Last 24 hours" }, { id: "7d", text: "Last 7 days" }]}
          />
          <SegmentedControl
            label="Status"
            selectedId={statusFilter}
            onChange={({ detail }) => setStatusFilter(detail.selectedId as StatusFilter)}
            options={[{ id: "all", text: "All" }, { id: "open", text: "Open only" }]}
          />
        </SpaceBetween>
        {state.kind === "no-access" ? (
          <Container footer={earlier}>
            <div data-testid="geofence-events-no-access">You don't have access to geofence events for any fleet.</div>
          </Container>
        ) : (
          <Container footer={earlier}>
            <SpaceBetween size="m">
              {state.kind === "ok" && state.truncated && (
                <div data-testid="geofence-events-truncated">
                  <Alert type="info">List incomplete: counts cover the first page of results.</Alert>
                </div>
              )}
              <SpaceBetween size="xxl" direction="horizontal">
                <Count testId="geofence-events-count-total" label="Events" value={episodes.length} />
                <Count testId="geofence-events-count-open" label="Open" value={episodes.filter(isOpen).length} />
                <Count testId="geofence-events-count-high" label="High" value={episodes.filter((e) => e.severity === "high").length} />
              </SpaceBetween>
              {state.kind === "loading" && <Spinner />}
              {state.kind === "error" && <StatusIndicator type="error">Couldn't load geofence events.</StatusIndicator>}
              {state.kind === "ok" && episodes.length === 0 && (
                <div data-testid="geofence-events-empty">No geofence events in this window.</div>
              )}
              {state.kind === "ok" && episodes.length > 0 && <EpisodesTable episodes={episodes} />}
            </SpaceBetween>
          </Container>
        )}
      </SpaceBetween>
    </div>
  );
}
