// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Faults tab of the Service page (AVX spec 2026-10-05 fi-fleet-health-stage-d, D4/D17).
// One row per vehicle and fault code from the health cache, filtered and paged by the
// route. Each row links to the vehicle page and to the vehicle's fleet-health booking
// item. An operator selects rows and approves their vehicles' booking items together;
// each item is its own approve request and its own decision (Stage C D15's pattern),
// shown with its stop-driving directive before anything is sent.

import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Header,
  Link,
  Modal,
  Pagination,
  Select,
  SpaceBetween,
  StatusIndicator,
  Table,
  TextFilter,
} from "@cloudscape-design/components";
import type { TableProps } from "@cloudscape-design/components";
import { fetchFaults, NOT_IN_FLEET_HISTORY, unavailableSentence, type FaultRow } from "./fleetHealthApi";
import {
  approveItem, fetchQueue, QueueApiError, type QueueItem,
} from "../fleet-intelligence/action-queue/actionQueueApi";
import { canDecideQueue, errorSentence } from "../fleet-intelligence/action-queue/labels";
import { useUserRole } from "../../auth/useUserRole";

const PAGE_SIZE = 25;
/** The fleet-health agent's booking action (spec D9). */
export const BOOKING_KIND = "book_fleet_service";
const CODE_RE = /^[A-Z0-9_]{2,32}$/;

type LoadState =
  | { phase: "loading" }
  | { phase: "ok"; rows: FaultRow[]; nextToken: string | null; total: number; notInHistory: boolean; dataAsOf: string | null }
  | { phase: "unavailable"; reason: string }
  | { phase: "error"; message: string };

/** Pending booking items by VIN, or why they couldn't be read. */
type ItemsState =
  | { phase: "loading" }
  | { phase: "ok"; byVin: Map<string, QueueItem> }
  | { phase: "error"; message: string };

export interface FaultsTabProps {
  /** The selected fleet, or "" for every fleet the caller can see. */
  fleetId: string;
  /** Opens the Recommendations tab, where every item can be reviewed in full. */
  onOpenRecommendations?: () => void;
}

const SEV_OPTIONS = [
  { value: "", label: "All severities" },
  { value: "p0", label: "P0" },
  { value: "attention", label: "Attention" },
  { value: "soon", label: "Soon" },
  { value: "routine", label: "Routine" },
];

const STATUS_OPTIONS = [
  { value: "", label: "All statuses" },
  { value: "open", label: "Open" },
  { value: "cleared", label: "Cleared" },
];

const rowKey = (r: FaultRow) => `${r.vin}|${r.code}`;

function fmtDate(d: string | null): string {
  if (!d) return "—";
  const ms = Date.parse(d);
  if (!Number.isFinite(ms)) return d;
  return new Date(ms).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric", timeZone: "UTC" });
}

function sevBadge(band: string): React.ReactNode {
  const colors: Record<string, string> = { p0: "#d91515", attention: "#e07941", soon: "#f89256", routine: "#0073bb" };
  return (
    <span style={{ background: colors[band] ?? "#666", color: "#fff", borderRadius: 3, padding: "1px 6px", fontSize: 11, fontWeight: 700 }}>
      {band.toUpperCase()}
    </span>
  );
}

function errorText(e: unknown): string {
  return e instanceof QueueApiError ? errorSentence(e.code, e.status) : "The request didn't go through.";
}

const FaultsTab: React.FC<FaultsTabProps> = ({ fleetId, onOpenRecommendations }) => {
  const [state, setState] = useState<LoadState>({ phase: "loading" });
  const [items, setItems] = useState<ItemsState>({ phase: "loading" });
  const [pageIndex, setPageIndex] = useState(1);
  // pageTokens[i] is the token for page i+1; page 1 has none.
  const pageTokens = useRef<(string | null)[]>([null]);
  const [codeText, setCodeText] = useState("");
  const [filterCode, setFilterCode] = useState("");
  const [filterSev, setFilterSev] = useState("");
  const [filterStatus, setFilterStatus] = useState("");
  const [selected, setSelected] = useState<FaultRow[]>([]);
  const [confirming, setConfirming] = useState(false);
  const [approving, setApproving] = useState(false);
  const [results, setResults] = useState<{ vin: string; ok: boolean; text: string }[]>([]);
  const role = useUserRole();
  const canDecide = canDecideQueue(role);

  const load = useCallback(async (page: number, token: string | null) => {
    setState({ phase: "loading" });
    setSelected([]);
    const r = await fetchFaults({
      fleetId,
      ...(filterCode ? { code: filterCode } : {}),
      ...(filterSev ? { severity: filterSev } : {}),
      ...(filterStatus ? { status: filterStatus } : {}),
      ...(token ? { pageToken: token } : {}),
      limit: PAGE_SIZE,
    });
    if (r.kind === "unavailable") { setState({ phase: "unavailable", reason: unavailableSentence(r.reason, r.lastComputedAt) }); return; }
    if (r.kind === "error") {
      setState({ phase: "error", message: r.status === 403 ? "Your account can't see this fleet's faults." : "Faults couldn't be loaded." });
      return;
    }
    const next = r.nextPageToken ?? null;
    pageTokens.current[page] = next;
    const dataAsOf = typeof r.dataAsOf === "string" ? r.dataAsOf : null;
    setState({ phase: "ok", rows: r.data, nextToken: next, total: r.total, notInHistory: r.fleetCovered === false, dataAsOf });
  }, [fleetId, filterCode, filterSev, filterStatus]);

  const loadItems = useCallback(async () => {
    setItems({ phase: "loading" });
    try {
      const q = await fetchQueue({ features: ["fleet-health"], statuses: ["pending"], ...(fleetId ? { fleetId } : {}) });
      if (q.queueState === "unavailable") { setItems({ phase: "error", message: "The booking items couldn't be read." }); return; }
      const byVin = new Map<string, QueueItem>();
      for (const it of q.items) {
        if (it.queueStatus !== "pending" || it.informational) continue;
        if (it.recommendedAction?.actionKind !== BOOKING_KIND || !it.vin) continue;
        if (!byVin.has(it.vin)) byVin.set(it.vin, it);
      }
      setItems({ phase: "ok", byVin });
    } catch (e: unknown) {
      setItems({ phase: "error", message: errorText(e) });
    }
  }, [fleetId]);

  useEffect(() => {
    setPageIndex(1);
    pageTokens.current = [null];
    void load(1, null);
  }, [load]);

  useEffect(() => { void loadItems(); }, [loadItems]);

  const handlePage = (idx: number) => {
    const token = pageTokens.current[idx - 1] ?? null;
    setPageIndex(idx);
    void load(idx, token);
  };

  const rows = state.phase === "ok" ? state.rows : [];
  const byVin = items.phase === "ok" ? items.byVin : null;

  // One item per vehicle, however many of its codes were ticked.
  // Items whose dealer_id is null need a rooftop chosen on the Recommendations tab first
  // (G7-D17): leave them out of the bulk approve and tell the operator where to go.
  const toApprove: QueueItem[] = [];
  const noItem: string[] = [];
  const noDealer: string[] = [];
  if (byVin) {
    for (const vin of Array.from(new Set(selected.map((r) => r.vin)))) {
      const it = byVin.get(vin);
      if (!it) { noItem.push(vin); continue; }
      const params = it.recommendedAction?.parameters as Record<string, unknown> | undefined;
      if (params?.dealer_id === null) { noDealer.push(vin); continue; }
      toApprove.push(it);
    }
  }

  const runApprove = async () => {
    setConfirming(false);
    setApproving(true);
    const settled = await Promise.allSettled(toApprove.map((it) => approveItem(it.findingId)));
    setResults(settled.map((s, i) => ({
      vin: toApprove[i].vin ?? "",
      ok: s.status === "fulfilled",
      text: s.status === "fulfilled" ? "Approved." : errorText(s.reason),
    })));
    setApproving(false);
    setSelected([]);
    void loadItems();
  };

  const itemCell = (r: FaultRow): React.ReactNode => {
    if (items.phase === "loading") return <StatusIndicator type="loading">Checking</StatusIndicator>;
    if (items.phase === "error") return "Unavailable";
    const it = items.byVin.get(r.vin);
    if (!it) return "None waiting";
    return (
      <Link
        href="/alerts/maintenance?tab=recommendations"
        onFollow={(e) => { if (onOpenRecommendations) { e.preventDefault(); onOpenRecommendations(); } }}
      >
        Booking awaiting a decision
      </Link>
    );
  };

  const columns: TableProps.ColumnDefinition<FaultRow>[] = [
    {
      id: "vin", header: "VIN", minWidth: 170,
      cell: (r) => r.vehicleId
        ? <Link href={`/vehicles/management/${encodeURIComponent(r.vehicleId)}`}>{r.vin}</Link>
        : r.vin,
    },
    { id: "code", header: "Code", cell: (r) => r.code, minWidth: 80 },
    { id: "severity", header: "Severity", cell: (r) => sevBadge(r.severityBand), minWidth: 90 },
    { id: "system", header: "System", cell: (r) => r.system.replace(/_/g, " "), minWidth: 100 },
    { id: "status", header: "Status", cell: (r) => r.status, minWidth: 80 },
    { id: "lastSeen", header: "Last seen", cell: (r) => fmtDate(r.lastSeen), minWidth: 110 },
    { id: "occurrences", header: "Occurrences", cell: (r) => r.occurrences, minWidth: 90 },
    { id: "repairedOn", header: "Repaired", cell: (r) => fmtDate(r.repairedOn), minWidth: 110 },
    { id: "item", header: "Booking item", cell: itemCell, minWidth: 160 },
  ];

  const hasNext = state.phase === "ok" && state.nextToken !== null;
  const knownPages = pageTokens.current.length;

  return (
    <SpaceBetween size="m">
      {state.phase === "ok" && state.notInHistory && (
        <Alert type="info" data-testid="faults-not-in-history">{NOT_IN_FLEET_HISTORY}</Alert>
      )}
      {items.phase === "error" && canDecide && (
        <Alert type="warning" data-testid="faults-items-error">
          Booking items couldn't be read, so they can't be approved here: {items.message}
        </Alert>
      )}
      {noDealer.length > 0 && (
        <Box color="text-body-secondary" data-testid="faults-needs-rooftop">
          {noDealer.join(", ")} {noDealer.length === 1 ? "needs" : "need"} a rooftop chosen
          on the Recommendations tab before {noDealer.length === 1 ? "it" : "they"} can be
          approved here.
        </Box>
      )}
      {state.phase === "ok" && state.dataAsOf && (
        <Box color="text-body-secondary" fontSize="body-s" data-testid="faults-data-as-of">
          ADP data as of {state.dataAsOf}
        </Box>
      )}
      {results.length > 0 && (
        <Alert
          type={results.every((x) => x.ok) ? "success" : "warning"}
          dismissible onDismiss={() => setResults([])}
          data-testid="faults-approve-results"
        >
          <SpaceBetween size="xxs">
            {results.map((x) => <div key={x.vin}>{x.vin}: {x.text}</div>)}
          </SpaceBetween>
        </Alert>
      )}
      <Table
        loading={state.phase === "loading"}
        loadingText="Loading faults…"
        selectionType={canDecide ? "multi" : undefined}
        selectedItems={selected}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        items={rows}
        columnDefinitions={columns}
        trackBy={rowKey}
        wrapLines
        empty={
          state.phase === "unavailable" ? (
            <Box data-testid="faults-unavailable"><StatusIndicator type="stopped">Unavailable</StatusIndicator> {state.reason}</Box>
          ) : state.phase === "error" ? (
            <Box><StatusIndicator type="error">{state.message}</StatusIndicator></Box>
          ) : state.phase === "ok" && state.notInHistory ? (
            <Box>No fault history for this fleet yet.</Box>
          ) : (
            <Box>No faults match your filters.</Box>
          )
        }
        header={
          <Header
            counter={state.phase === "ok" ? `(${state.total})` : undefined}
            actions={canDecide ? (
              <Button
                loading={approving}
                disabled={selected.length === 0 || !byVin || toApprove.length === 0}
                onClick={() => setConfirming(true)}
                data-testid="faults-approve-btn"
              >
                Approve bookings ({toApprove.length})
              </Button>
            ) : undefined}
          >
            Faults
          </Header>
        }
        filter={
          <SpaceBetween direction="horizontal" size="s">
            <TextFilter
              filteringText={codeText}
              filteringPlaceholder="Fault code, e.g. P0A0F"
              onChange={({ detail }) => setCodeText(detail.filteringText.toUpperCase())}
              onDelayedChange={({ detail }) => {
                const v = detail.filteringText.trim().toUpperCase();
                setFilterCode(v === "" || CODE_RE.test(v) ? v : filterCode);
              }}
            />
            <Select
              selectedOption={SEV_OPTIONS.find((o) => o.value === filterSev) ?? SEV_OPTIONS[0]}
              onChange={({ detail }) => setFilterSev(detail.selectedOption.value ?? "")}
              options={SEV_OPTIONS}
            />
            <Select
              selectedOption={STATUS_OPTIONS.find((o) => o.value === filterStatus) ?? STATUS_OPTIONS[0]}
              onChange={({ detail }) => setFilterStatus(detail.selectedOption.value ?? "")}
              options={STATUS_OPTIONS}
            />
          </SpaceBetween>
        }
        pagination={
          <Pagination
            currentPageIndex={pageIndex}
            pagesCount={hasNext ? Math.max(knownPages, pageIndex + 1) : Math.max(pageIndex, knownPages - 1)}
            openEnd={hasNext}
            onChange={({ detail }) => handlePage(detail.currentPageIndex)}
          />
        }
      />
      <Modal
        visible={confirming}
        onDismiss={() => setConfirming(false)}
        header={`Approve ${toApprove.length} booking${toApprove.length === 1 ? "" : "s"}`}
        footer={
          <Box float="right">
            <SpaceBetween direction="horizontal" size="xs">
              <Button variant="link" onClick={() => setConfirming(false)}>Cancel</Button>
              <Button variant="primary" onClick={() => void runApprove()} data-testid="faults-approve-confirm">
                Approve each
              </Button>
            </SpaceBetween>
          </Box>
        }
      >
        <SpaceBetween size="s">
          <Box>Each booking is approved as recommended, as its own decision.</Box>
          {toApprove.map((it) => (
            <SpaceBetween key={it.findingId} size="xxxs">
              <Box fontWeight="bold">{it.vin}: {it.headline}</Box>
              {it.disclosureTxt && (
                <Alert type="error" data-testid={`faults-directive-${it.findingId}`}>{it.disclosureTxt}</Alert>
              )}
            </SpaceBetween>
          ))}
          {noItem.length > 0 && (
            <Box color="text-body-secondary" data-testid="faults-no-item">
              No booking is waiting for {noItem.join(", ")}, so {noItem.length === 1 ? "it isn't" : "they aren't"} included.
            </Box>
          )}
        </SpaceBetween>
      </Modal>
    </SpaceBetween>
  );
};

export default FaultsTab;
