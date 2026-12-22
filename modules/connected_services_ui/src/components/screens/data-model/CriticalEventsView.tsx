// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * CriticalEventsView — read-only list of critical-event rules.
 *
 * Spec: `.kiro/specs/2026-12-08-critical-events-engine/spec.md` D11
 *
 * Columns: event_id, alert_code, template_name, rule_version, enabled.
 * Read-only in stage 1; no write buttons. Clicking a row navigates to the
 * detail page. Registered in screenRegistry under section "data-model",
 * next to Data Collection Campaigns.
 *
 * Below the rules: the episodes panel (Command Center spec § D7, answer 2), the Safety
 * tile's click-through (`?window=24h&status=all`, matching the headline "opened in the last
 * 24 h"). Reads `GET /api/v1/critical-events/episodes`; `?status=open` asks for still-open
 * episodes (any age), titled "Open episodes"; anything else for every episode opened in the
 * last 24 h, titled "Episodes opened in the last 24 h"; `?window=` only ever means `24h`. An Open / All control writes `?status=`. When
 * the server reports `truncated`, the panel says the list is incomplete and its counter
 * never states a complete count. The panel loads and fails independently of the rules.
 *
 * settleMarker: cs-settle-critical-events-table
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import SegmentedControl from "@cloudscape-design/components/segmented-control";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import React, { useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";

import {
  fetchCriticalEventEpisodes,
  fetchCriticalEventRules,
  type CriticalEventEpisode,
  type CriticalEventEpisodesResponse,
  type CriticalEventRule,
  type CriticalEventRulesResponse,
} from "../../../api/dataModelClient";

/** Unique settle marker — asserted by registryCompleteness.test.tsx P1. */
export const SETTLE_MARKER = "cs-settle-critical-events-table";

type LoadStatus = "loading" | "error" | "empty" | "ready";

export const EPISODES_TRUNCATED_TEXT =
  "This list is incomplete: too many episodes to read in one pass.";

type EpisodesState =
  | { kind: "loading" }
  | { kind: "error"; message: string }
  | { kind: "not_configured" }
  | { kind: "ok"; body: CriticalEventEpisodesResponse };

function formatTime(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  return d.toLocaleString("en-US", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    timeZone: "UTC",
    timeZoneName: "short",
  });
}

/** The event id without a fence subject suffix (`critical_event.geofence_enter@gf-n01` → the id). */
function episodeEventLabel(eventId: string): string {
  const at = eventId.indexOf("@");
  return at === -1 ? eventId : eventId.slice(0, at);
}

/** The episodes panel — reads ?status= (and ?window=, only 24h) from the URL. */
const EpisodesPanel: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();
  const status: "open" | "all" =
    searchParams.get("status") === "open" ? "open" : "all";
  const [state, setState] = useState<EpisodesState>({ kind: "loading" });

  useEffect(() => {
    let cancelled = false;
    setState({ kind: "loading" });
    fetchCriticalEventEpisodes({ window: "24h", status })
      .then((body) => {
        if (cancelled) return;
        setState(
          body === null ? { kind: "not_configured" } : { kind: "ok", body },
        );
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setState({
          kind: "error",
          message: err instanceof Error ? err.message : String(err),
        });
      });
    return () => {
      cancelled = true;
    };
  }, [status]);

  const setStatus = (next: string) => {
    setSearchParams(
      (prev) => {
        const p = new URLSearchParams(prev);
        p.set("status", next === "open" ? "open" : "all");
        p.set("window", "24h");
        return p;
      },
      { replace: true },
    );
  };

  const body = state.kind === "ok" ? state.body : null;
  const counter = body
    ? body.truncated
      ? `(≥${String(body.episodes.length)})`
      : `(${String(body.episodes.length)})`
    : undefined;

  return (
    <SpaceBetween size="s">
      {body?.truncated && (
        <Alert type="warning" data-testid="critical-events-episodes-truncated">
          {EPISODES_TRUNCATED_TEXT}
        </Alert>
      )}
      {state.kind === "error" && (
        <Alert
          type="error"
          header="Failed to load episodes"
          data-testid="critical-events-episodes-error"
        >
          {state.message}
        </Alert>
      )}
      {state.kind === "not_configured" && (
        <Alert
          type="info"
          data-testid="critical-events-episodes-not-configured"
        >
          The connected-services API isn&apos;t configured for this portal.
        </Alert>
      )}
      {state.kind !== "error" && state.kind !== "not_configured" && (
        <div data-testid="critical-events-episodes-table">
          <Table
            header={
              <Header
                variant="h2"
                counter={counter}
                actions={
                  <SegmentedControl
                    data-testid="critical-events-episodes-status"
                    selectedId={status}
                    onChange={({ detail }) => setStatus(detail.selectedId)}
                    label="Episode status"
                    options={[
                      { id: "open", text: "Open" },
                      { id: "all", text: "All" },
                    ]}
                  />
                }
              >
                {status === "open" ? "Open episodes" : "Episodes opened in the last 24 h"}
              </Header>
            }
            loading={state.kind === "loading"}
            loadingText="Loading episodes"
            columnDefinitions={[
              {
                id: "vehicle",
                header: "Vehicle",
                cell: (e: CriticalEventEpisode) => e.vehicleId ?? "—",
              },
              {
                id: "event",
                header: "Event",
                cell: (e: CriticalEventEpisode) => episodeEventLabel(e.eventId),
              },
              {
                // Geofencing spec D12: the fence's name; "—" for non-fence episodes.
                id: "fence",
                header: "Fence",
                cell: (e: CriticalEventEpisode) => e.fenceName ?? e.geofenceId ?? "—",
              },
              {
                id: "status",
                header: "Status",
                cell: (e: CriticalEventEpisode) =>
                  e.status === "OPEN" ? (
                    <StatusIndicator type="warning">Open</StatusIndicator>
                  ) : e.status === "CLOSED" ? (
                    <StatusIndicator type="stopped">Closed</StatusIndicator>
                  ) : (
                    (e.status ?? "—")
                  ),
              },
              {
                id: "opened",
                header: "Opened",
                cell: (e: CriticalEventEpisode) => formatTime(e.openedAt),
              },
              {
                id: "closed",
                header: "Closed",
                cell: (e: CriticalEventEpisode) => formatTime(e.closedAt),
              },
              {
                id: "notified",
                header: "Alerted",
                cell: (e: CriticalEventEpisode) => (e.notified ? "Yes" : "No"),
              },
            ]}
            items={body ? (body.episodes as CriticalEventEpisode[]) : []}
            empty={
              <Box textAlign="center">
                {status === "open"
                  ? "No open episodes."
                  : "No episodes in the last 24 h."}
              </Box>
            }
          />
        </div>
      )}
    </SpaceBetween>
  );
};

const CriticalEventsView: React.FC = () => {
  const navigate = useNavigate();
  const [status, setStatus] = useState<LoadStatus>("loading");
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [rules, setRules] = useState<ReadonlyArray<CriticalEventRule>>([]);

  useEffect(() => {
    let cancelled = false;
    setStatus("loading");
    setErrorMsg(null);

    fetchCriticalEventRules()
      .then((resp: CriticalEventRulesResponse | null) => {
        if (cancelled) return;
        const rows = resp?.rules ?? [];
        setRules(rows);
        setStatus(rows.length === 0 ? "empty" : "ready");
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setErrorMsg(err instanceof Error ? err.message : String(err));
        setStatus("error");
      });

    return () => {
      cancelled = true;
    };
  }, []);

  let rulesSection: React.ReactNode;
  if (status === "loading") {
    rulesSection = (
      <Box data-testid="critical-events-loading" padding="l" textAlign="center">
        <Spinner size="large" />
      </Box>
    );
  } else if (status === "error") {
    rulesSection = (
      <Box data-testid="critical-events-error" padding="l">
        <Alert type="error" header="Failed to load critical-event rules">
          {errorMsg}
        </Alert>
      </Box>
    );
  } else if (status === "empty") {
    rulesSection = (
      <Box data-testid="critical-events-empty" padding="l" textAlign="center">
        No critical-event rules found.
      </Box>
    );
  } else {
    rulesSection = (
      <SpaceBetween size="l" data-testid="critical-events-ready">
        <Table
          header={
            <Header variant="h1" counter={`(${String(rules.length)})`}>
              Critical Events
            </Header>
          }
          columnDefinitions={[
            {
              id: "event_id",
              header: "Event",
              cell: (rule: CriticalEventRule) => (
                <Link
                  data-testid={`critical-event-id-${rule.event_id}`}
                  onFollow={(e) => {
                    e.preventDefault();
                    void navigate(
                      `/data-model/critical-events/${encodeURIComponent(rule.event_id)}`,
                    );
                  }}
                  href={`/data-model/critical-events/${encodeURIComponent(rule.event_id)}`}
                >
                  {rule.event_id}
                </Link>
              ),
            },
            {
              id: "alert_code",
              header: "Alert code",
              cell: (rule: CriticalEventRule) => rule.alert_code,
            },
            {
              id: "template_name",
              header: "Instruction template",
              cell: (rule: CriticalEventRule) => rule.template_name,
            },
            {
              id: "rule_version",
              header: "Version",
              cell: (rule: CriticalEventRule) => rule.rule_version,
            },
            {
              id: "enabled",
              header: "Enabled",
              cell: (rule: CriticalEventRule) =>
                rule.enabled ? (
                  <StatusIndicator type="success">Yes</StatusIndicator>
                ) : (
                  <StatusIndicator type="stopped">No</StatusIndicator>
                ),
            },
          ]}
          items={rules as CriticalEventRule[]}
          onRowClick={({ detail }) => {
            void navigate(
              `/data-model/critical-events/${encodeURIComponent(detail.item.event_id)}`,
            );
          }}
          empty={<Box textAlign="center">No critical-event rules.</Box>}
        />
      </SpaceBetween>
    );
  }

  return (
    <SpaceBetween size="l">
      {/* settleMarker — unique to this screen, required by registryCompleteness P1. Rendered
          in every load state (loading, error, empty, ready), as the other live screens do; it
          used to sit inside the ready branch only, so a failed or empty load never settled. */}
      <span
        data-settle-marker={SETTLE_MARKER}
        data-testid="critical-events-settle-marker"
        style={{ display: "none" }}
        aria-hidden="true"
      >
        {SETTLE_MARKER}
      </span>
      {rulesSection}
      <EpisodesPanel />
    </SpaceBetween>
  );
};

export default CriticalEventsView;
