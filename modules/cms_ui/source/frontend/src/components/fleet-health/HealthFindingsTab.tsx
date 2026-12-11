// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Health Findings tab for the Fleet Health page (spec fi-health-d D17).
// Shows severity/kind counts then a paged table of findings.

import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  Box,
  ColumnLayout,
  Container,
  Header,
  Link,
  Pagination,
  SpaceBetween,
  StatusIndicator,
  Table,
} from "@cloudscape-design/components";
import type { TableProps } from "@cloudscape-design/components";
import { fetchHealthFindings, unavailableSentence, type FindingRow, type HealthFindingsOkBody } from "./fleetHealthApi";

const PAGE_SIZE = 25;

type LoadState =
  | { phase: "loading" }
  | { phase: "ok"; body: HealthFindingsOkBody; rows: FindingRow[]; nextToken: string | null }
  | { phase: "unavailable"; reason: string }
  | { phase: "error"; message: string };

export interface HealthFindingsTabProps { fleetId: string; }

function fmtTs(ts: string): string {
  const ms = Date.parse(ts);
  if (!Number.isFinite(ms)) return ts;
  return new Date(ms).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

function sevBadge(sev: string): React.ReactNode {
  const colors: Record<string, string> = { p0: "#d91515", attention: "#e07941", soon: "#f89256", routine: "#0073bb", informational: "#555" };
  return (
    <span style={{ background: colors[sev] ?? "#999", color: "#fff", borderRadius: 3, padding: "1px 6px", fontSize: 11, fontWeight: 700 }}>
      {sev.toUpperCase()}
    </span>
  );
}

const SEV_ORDER = ["p0", "attention", "soon", "routine", "informational"] as const;

// ── Summary strip ─────────────────────────────────────────────────────────────
const FindingsSummary: React.FC<{
  summary: HealthFindingsOkBody["summary"];
  byKind: HealthFindingsOkBody["byKind"];
}> = ({ summary, byKind }) => (
  <Container header={<Header variant="h3">Summary</Header>}>
    <SpaceBetween size="m">
      <ColumnLayout columns={5} variant="text-grid">
        {SEV_ORDER.map((sev) => (
          <div key={sev}>
            <Box variant="awsui-key-label">{sev.charAt(0).toUpperCase() + sev.slice(1)}</Box>
            <span style={{ fontSize: "24px", fontWeight: 700 }}>{summary[sev]}</span>
          </div>
        ))}
      </ColumnLayout>
      {Object.keys(byKind).length > 0 && (
        <ColumnLayout columns={Math.min(4, Object.keys(byKind).length)} variant="text-grid">
          {Object.entries(byKind).map(([kind, count]) => (
            <div key={kind}>
              <Box variant="awsui-key-label">{kind.replace(/_/g, " ")}</Box>
              <span style={{ fontWeight: 600 }}>{count}</span>
            </div>
          ))}
        </ColumnLayout>
      )}
    </SpaceBetween>
  </Container>
);

// ── main component ─────────────────────────────────────────────────────────────
const HealthFindingsTab: React.FC<HealthFindingsTabProps> = ({ fleetId }) => {
  const [state, setState] = useState<LoadState>({ phase: "loading" });
  const [pageIndex, setPageIndex] = useState(1);
  const pageTokens = useRef<(string | null)[]>([null]);

  const load = useCallback(async (page: number, token: string | null) => {
    setState({ phase: "loading" });
    const r = await fetchHealthFindings({
      fleetId,
      ...(token ? { pageToken: token } : {}),
      limit: PAGE_SIZE,
    });
    if (r.kind === "unavailable") { setState({ phase: "unavailable", reason: unavailableSentence(r.reason, r.lastComputedAt) }); return; }
    if (r.kind === "error") {
      setState({ phase: "error", message: r.status === 403 ? "Your account can't see this fleet's findings." : "Health findings couldn't be loaded." });
      return;
    }
    const body = r as HealthFindingsOkBody & { kind: "ok" };
    const next = body.nextPageToken ?? null;
    pageTokens.current[page] = next;
    setState({ phase: "ok", body, rows: body.data, nextToken: next });
  }, [fleetId]);

  useEffect(() => {
    setPageIndex(1);
    pageTokens.current = [null];
    void load(1, null);
  }, [load]);

  const handlePage = (idx: number) => {
    const token = pageTokens.current[idx - 1] ?? null;
    setPageIndex(idx);
    void load(idx, token);
  };

  const columns: TableProps.ColumnDefinition<FindingRow>[] = [
    {
      id: "vin", header: "VIN", minWidth: 170,
      cell: (r) => r.vehicleId
        ? <Link href={`/vehicles/management/${encodeURIComponent(r.vehicleId)}`}>{r.vin}</Link>
        : r.vin,
    },
    { id: "kind", header: "Kind", cell: (r) => r.kind.replace(/_/g, " "), minWidth: 110 },
    { id: "severity", header: "Severity", cell: (r) => sevBadge(r.severity), minWidth: 90 },
    { id: "headline", header: "Headline", cell: (r) => r.headline, minWidth: 200 },
    { id: "computedAt", header: "Computed at", cell: (r) => fmtTs(r.computedAt), minWidth: 140 },
  ];

  const hasNext = state.phase === "ok" && state.nextToken !== null;

  return (
    <SpaceBetween size="m">
      {state.phase === "ok" && (
        <FindingsSummary summary={state.body.summary} byKind={state.body.byKind} />
      )}
      <Table
        loading={state.phase === "loading"}
        loadingText="Loading findings…"
        items={state.phase === "ok" ? state.rows : []}
        columnDefinitions={columns}
        trackBy="findingId"
        empty={
          state.phase === "unavailable" ? (
            <Box data-testid="findings-unavailable"><StatusIndicator type="stopped">Unavailable</StatusIndicator> {state.reason}</Box>
          ) : state.phase === "error" ? (
            <Box><StatusIndicator type="error">{state.message}</StatusIndicator></Box>
          ) : (
            <Box>No live health findings.</Box>
          )
        }
        wrapLines
        header={<Header variant="h2" counter={state.phase === "ok" ? `(${state.body.total})` : undefined}>Health findings</Header>}
        pagination={
          <Pagination
            currentPageIndex={pageIndex}
            pagesCount={hasNext ? pageIndex + 1 : pageIndex}
            openEnd={hasNext}
            onChange={({ detail }) => handlePage(detail.currentPageIndex)}
          />
        }
      />
    </SpaceBetween>
  );
};

export default HealthFindingsTab;
