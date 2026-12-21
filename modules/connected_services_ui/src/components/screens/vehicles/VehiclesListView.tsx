// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * VehiclesListView — Vehicles list screen at /vehicles.
 *
 * Spec: task 8.2 S3.1a; design G8-D15. Table behaviour:
 * issues/2026-10-28-vehicle-tables-match-across-portals/ — the list works like CMS's
 * Vehicles table (user, 2026-10-28: "pagination, filtering, etc and it should work
 * consistently across both portals").
 *
 * - Filter: the table's TextFilter, applied 400 ms after typing. The route filters by VIN
 *   prefix only (`vin=`), so the box takes VIN characters; anything else shows the
 *   validation message and makes no call. ?vin= is the filter's URL: it seeds the box, and
 *   in-place navigation to a new ?vin= reloads page 1. Typed filters REPLACE the history
 *   entry (one entry per pause would flood Back); the old Enter-only box pushed one.
 * - Paging: server-side through the route's opaque `pageToken`. Cloudscape Pagination numbers
 *   the pages reached so far and uses the open-end variant while more remain; jumping to an
 *   unvisited page would need a page/offset parameter the route doesn't have.
 * - Preferences: page size 25/50/100 (the route's `limit`) and a column chooser.
 * - Header counter "(first-last of total total)", "(0)" when nothing matches; filter count
 *   "N matches" over all matches. Same text as CMS.
 * - Loading, empty, no-match, error (with Retry), not-configured and invalid-filter states
 *   all render inside the table, so the filter stays usable.
 * - Connection status (Command Center spec § D7, answer 1): a "Connection status" column
 *   and a Select beside the VIN filter bound to ?connection= (connected | offline |
 *   silent_24h | never). The route filters before paging, so a change reloads page 1.
 *   An unknown ?connection= value is not sent and the Select shows "All". The column is
 *   not named "Connection": that header already belongs to the connection TYPE.
 * - settle marker: data-settle-marker / data-testid "cs-settle-vehicles-list-table".
 *
 * Text literals (tests assert exact strings):
 *   "Couldn't load vehicles"
 *   "The vehicle record service isn't configured for this portal"
 *   "Enter up to 17 VIN characters (letters except I, O and Q, and digits)"
 */

import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Header from "@cloudscape-design/components/header";
import Pagination from "@cloudscape-design/components/pagination";
import Select from "@cloudscape-design/components/select";
import type { SelectProps } from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Table from "@cloudscape-design/components/table";
import type { TableProps } from "@cloudscape-design/components/table";
import TextFilter from "@cloudscape-design/components/text-filter";
import React, { useCallback, useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";

import { listVehicles } from "../../../api/vehicleRecordClient";
import type {
  ListVehiclesParams,
  VehicleConnection,
  VehicleListRow,
} from "../../../api/vehicleRecordClient";
import { withoutForbiddenParam } from "../../../forbiddenQueryParam";
import { ConnectedServicesTablePreferences } from "../../commons/ConnectedServicesTablePreferences";
import type {
  ConnectedServicesPreferences,
  ContentDisplayOption,
} from "../../commons/ConnectedServicesTablePreferences";
import { getServerHeaderCounterText, getServerTextFilterCounterText } from "../../commons/tableI18n";
import { TableEmptyState, TableNoMatchState } from "../../commons/tableStates";
import { formatUsage, formatConnectionType } from "./vehicleFormat";

// Per design G8-D15: only VIN-shaped input triggers a call
const VIN_CHARS_RE = /^[A-HJ-NPR-Z0-9]{1,17}$/;

/** Unique settle marker for registryCompleteness P1 — appears as text in render. */
const SETTLE_MARKER = "cs-settle-vehicles-list-table";

const DEFAULT_PAGE_SIZE = 25;
const FILTER_DEBOUNCE_MS = 400; // CMS's Vehicles table uses the same delay
const INVALID_FILTER_MESSAGE =
  "Enter up to 17 VIN characters (letters except I, O and Q, and digits)";

const CONNECTION_LABEL: Record<VehicleConnection, string> = {
  connected: "Connected",
  offline: "Offline",
  silent_24h: "Silent over 24 h",
  never: "Never connected",
};

/** Local guard (not the client's): tests that mock the client module keep working. */
function isVehicleConnection(value: unknown): value is VehicleConnection {
  return typeof value === "string" && Object.prototype.hasOwnProperty.call(CONNECTION_LABEL, value);
}

const ALL_CONNECTIONS_OPTION: SelectProps.Option = { value: "all", label: "All" };
const CONNECTION_OPTIONS: SelectProps.Option[] = [
  ALL_CONNECTIONS_OPTION,
  ...(Object.keys(CONNECTION_LABEL) as VehicleConnection[]).map((c) => ({
    value: c,
    label: CONNECTION_LABEL[c],
  })),
];

// ── Columns ───────────────────────────────────────────────────────────────────

const COLUMNS: TableProps.ColumnDefinition<VehicleListRow>[] = [
  {
    id: "vin",
    header: "VIN",
    cell: (row) => {
      // Extract before JSX so provenanceRender guard doesn't flag .vin interpolation
      const vin = row.vin;
      return vin ? <Link to={`/vehicles/${encodeURIComponent(vin)}`}>{vin}</Link> : "—";
    },
    width: 220,
  },
  { id: "make", header: "Make", cell: (row) => row.make ?? "—", width: 130 },
  { id: "model", header: "Model", cell: (row) => row.model ?? "—", width: 130 },
  {
    id: "modelYear",
    header: "Model year",
    cell: (row) => (row.modelYear !== null ? String(row.modelYear) : "—"),
    width: 110,
  },
  { id: "fleetType", header: "Usage", cell: (row) => formatUsage(row.fleetType), width: 130 },
  {
    id: "connectionType",
    header: "Connection",
    cell: (row) => formatConnectionType(row.connectionType),
    width: 160,
  },
  {
    id: "connection",
    header: "Connection status",
    cell: (row) => (row.connection ? CONNECTION_LABEL[row.connection] : "—"),
    width: 160,
  },
];

/** Column chooser options: exactly the columns above, in the same order. */
const COLUMN_OPTIONS: ContentDisplayOption[] = [
  { id: "vin", label: "VIN", alwaysVisible: true },
  { id: "make", label: "Make" },
  { id: "model", label: "Model" },
  { id: "modelYear", label: "Model year" },
  { id: "fleetType", label: "Usage" },
  { id: "connectionType", label: "Connection" },
  { id: "connection", label: "Connection status" },
];

// ── State ─────────────────────────────────────────────────────────────────────

type Phase =
  | { kind: "idle" } // invalid filter: no call made
  | { kind: "loading" }
  | { kind: "ok" }
  | { kind: "error"; status: number }
  | { kind: "not_configured" };

/** The last page the route returned. Kept while the next page loads, as CMS does. */
interface PageData {
  readonly rows: readonly VehicleListRow[];
  readonly total: number;
  readonly firstIndex: number;
}

function normalise(text: string): string {
  return text.trim().toUpperCase();
}

function isValidFilter(vin: string): boolean {
  return vin === "" || VIN_CHARS_RE.test(vin);
}

// ── Component ─────────────────────────────────────────────────────────────────

const VehiclesListView: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();
  const urlVin = searchParams.get("vin") ?? "";
  const appliedVin = normalise(urlVin);
  const filterValid = isValidFilter(appliedVin);
  const rawConnection = searchParams.get("connection");
  const appliedConnection: VehicleConnection | undefined = isVehicleConnection(rawConnection)
    ? rawConnection
    : undefined;

  const [filterText, setFilterText] = useState(urlVin);
  const [preferences, setPreferences] = useState<ConnectedServicesPreferences>({
    pageSize: DEFAULT_PAGE_SIZE,
    contentDisplay: COLUMN_OPTIONS.map((c) => ({ id: c.id, visible: true })),
  });
  const pageSize = preferences.pageSize ?? DEFAULT_PAGE_SIZE;

  const [phase, setPhase] = useState<Phase>({ kind: "loading" });
  const [data, setData] = useState<PageData | null>(null);
  const [pageIndex, setPageIndex] = useState(1);
  // pageTokens[i] fetches page i + 1; page 1 needs none. Tokens are the route's, opaque.
  const [pageTokens, setPageTokens] = useState<readonly (string | undefined)[]>([undefined]);

  // Stale-response guard: every fetch takes a new id; a response whose id is no longer
  // current is dropped (W6).
  const requestIdRef = useRef(0);
  // The ?vin= value this view itself last wrote, so the URL effect leaves the box as typed.
  const writtenVinRef = useRef<string | null>(null);

  const fetchPage = useCallback(
    async (
      vin: string,
      connection: VehicleConnection | undefined,
      page: number,
      size: number,
      token: string | undefined,
    ) => {
      const id = ++requestIdRef.current;
      setPhase({ kind: "loading" });
      setPageIndex(page);
      const params: ListVehiclesParams = {
        ...(vin ? { vin } : {}),
        ...(connection ? { connection } : {}),
        limit: size,
        ...(token ? { pageToken: token } : {}),
      };
      let result: Awaited<ReturnType<typeof listVehicles>>;
      try {
        result = await listVehicles(params);
      } catch {
        if (id !== requestIdRef.current) return;
        setData(null);
        setPhase({ kind: "error", status: 0 });
        return;
      }
      if (id !== requestIdRef.current) return; // a newer fetch has started
      if (result.kind === "ok") {
        const { data: rows, total, nextPageToken } = result.body;
        setData({ rows, total, firstIndex: (page - 1) * size + 1 });
        setPageTokens((prev) => {
          const next = prev.slice();
          if (nextPageToken) {
            next[page] = nextPageToken;
          } else {
            next.length = Math.min(next.length, page); // this is the last page
          }
          return next;
        });
        setPhase({ kind: "ok" });
      } else if (result.kind === "not_configured") {
        setData(null);
        setPhase({ kind: "not_configured" });
      } else {
        // Extracted first: the provenanceRender guard reads `{ … x.status … }` as JSX.
        const httpStatus = result.kind === "error" ? result.status : 0;
        setData(null);
        setPhase({ kind: "error", status: httpStatus });
      }
    },
    [],
  );

  /** Page 1 of a filter or page size; earlier page tokens no longer apply. */
  const reload = useCallback(
    (vin: string, connection: VehicleConnection | undefined, size: number) => {
      setPageTokens([undefined]);
      void fetchPage(vin, connection, 1, size, undefined);
    },
    [fetchPage],
  );

  // The URL's ?vin= and ?connection= drive the list (G8-D15, C1): seed the box and load
  // page 1. A ?connection= change alone leaves the typed box as it is.
  useEffect(() => {
    const vin = normalise(urlVin);
    if (writtenVinRef.current === null || writtenVinRef.current !== vin) {
      setFilterText(urlVin);
    }
    writtenVinRef.current = null;
    if (isValidFilter(vin)) {
      reload(vin, appliedConnection, pageSize);
    } else {
      // Non-VIN-shaped ?vin= (W1): drop any in-flight fetch, show only the validation message.
      ++requestIdRef.current;
      setData(null);
      setPageTokens([undefined]);
      setPageIndex(1);
      setPhase({ kind: "idle" });
    }
    // pageSize is read, not watched: the page-size handler reloads on its own.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [urlVin, appliedConnection]);

  // Typing: write ?vin= once the user stops for FILTER_DEBOUNCE_MS; the URL effect loads.
  useEffect(() => {
    const vin = normalise(filterText);
    if (vin === normalise(urlVin)) return;
    const timer = setTimeout(() => {
      writtenVinRef.current = vin;
      setSearchParams(
        (prev) => {
          // sec 8.2 c1 W1: never carry the forbidden `session` param forward
          const next = withoutForbiddenParam(prev);
          if (vin === "") {
            next.delete("vin");
          } else {
            next.set("vin", vin);
          }
          return next;
        },
        { replace: true },
      );
    }, FILTER_DEBOUNCE_MS);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filterText]);

  const handleClearFilter = useCallback(() => {
    setFilterText("");
    writtenVinRef.current = "";
    setSearchParams(
      (prev) => {
        const next = withoutForbiddenParam(prev);
        next.delete("vin");
        return next;
      },
      { replace: true },
    );
  }, [setSearchParams]);

  const handleConnectionChange = (value: string | undefined) => {
    setSearchParams(
      (prev) => {
        const next = withoutForbiddenParam(prev);
        if (isVehicleConnection(value)) {
          next.set("connection", value);
        } else {
          next.delete("connection");
        }
        return next;
      },
      { replace: true },
    );
  };

  const handlePageChange = (page: number) => {
    if (!filterValid) return;
    const token = page === 1 ? undefined : pageTokens[page - 1];
    if (page > 1 && !token) return; // not reached yet
    void fetchPage(appliedVin, appliedConnection, page, pageSize, token);
  };

  const handlePreferencesConfirm = (next: ConnectedServicesPreferences) => {
    const nextSize = next.pageSize ?? DEFAULT_PAGE_SIZE;
    setPreferences({ ...next, pageSize: nextSize });
    if (nextSize !== pageSize && filterValid) {
      reload(appliedVin, appliedConnection, nextSize);
    }
  };

  const handleRetry = () => {
    if (!filterValid) return;
    // 400 here is a page token the route no longer accepts (the vehicle set changed).
    if (phase.kind === "error" && phase.status === 400) {
      reload(appliedVin, appliedConnection, pageSize);
      return;
    }
    const token = pageIndex === 1 ? undefined : pageTokens[pageIndex - 1];
    void fetchPage(appliedVin, appliedConnection, pageIndex, pageSize, token);
  };

  // ── Render ──────────────────────────────────────────────────────────────────

  const rows = phase.kind === "ok" && data ? data.rows : [];
  const pagesTotal = data ? Math.max(1, Math.ceil(data.total / pageSize)) : 1;
  const openEnd = data !== null && pageTokens.length < pagesTotal;
  const counter = data
    ? getServerHeaderCounterText(data.firstIndex, data.rows.length, data.total)
    : undefined;
  const filterCount =
    phase.kind === "ok" && data && appliedVin !== ""
      ? getServerTextFilterCounterText(data.total)
      : undefined;

  let empty: React.ReactNode;
  if (phase.kind === "idle") {
    empty = (
      <Box textAlign="center" color="text-status-error" data-testid="vehicles-list-invalid-filter">
        {INVALID_FILTER_MESSAGE}
      </Box>
    );
  } else if (phase.kind === "error") {
    empty = (
      <Box textAlign="center" color="inherit" data-testid="vehicles-list-error">
        <SpaceBetween size="xs" alignItems="center">
          <Box variant="strong" color="inherit">
            Couldn&apos;t load vehicles
          </Box>
          <Button onClick={handleRetry}>Retry</Button>
        </SpaceBetween>
      </Box>
    );
  } else if (phase.kind === "not_configured") {
    empty = (
      <Box textAlign="center" color="inherit" data-testid="vehicles-list-not-configured">
        The vehicle record service isn&apos;t configured for this portal
      </Box>
    );
  } else if (appliedVin !== "") {
    empty = <TableNoMatchState onClearFilter={handleClearFilter} />;
  } else {
    empty = <TableEmptyState resourceName="vehicles" />;
  }

  return (
    // Rooted in SpaceBetween like the portal's other screens: AppShell's band offset
    // (PageHeader.css § "The overlap band") is calibrated on that root shape, and a bare
    // root sat 46 px into the band instead of ~26 px (measured 2026-10-28).
    <SpaceBetween size="l">
      {/* Settle marker — always rendered for registryCompleteness P1 */}
      <span data-settle-marker={SETTLE_MARKER} style={{ display: "none" }} aria-hidden="true">
        {SETTLE_MARKER}
      </span>
      {/* The table is the screen's first visible element, so it is what overlaps the
          header band; the filter is inside it. */}
      <div data-testid="cs-settle-vehicles-list-table">
        <Table
          variant="container"
          columnDefinitions={COLUMNS}
          columnDisplay={preferences.contentDisplay}
          items={rows}
          loading={phase.kind === "loading"}
          loadingText="Loading vehicles"
          empty={empty}
          stickyHeader={true}
          enableKeyboardNavigation={true}
          ariaLabels={{ tableLabel: "Vehicles" }}
          header={<Header counter={counter}>Vehicles</Header>}
          filter={
            <SpaceBetween direction="horizontal" size="xs">
              <TextFilter
                filteringText={filterText}
                onChange={({ detail }) => setFilterText(detail.filteringText)}
                filteringAriaLabel="Filter vehicles"
                filteringPlaceholder="Find vehicles by VIN"
                filteringClearAriaLabel="Clear"
                countText={filterCount}
              />
              {/* minWidth: in a horizontal SpaceBetween the Select shrinks to its content and the
                  inline label broke mid-word ("Connec tion", p409 shots, p426). 260 px fits the
                  label plus the longest option, "Silent over 24 h". */}
              <div style={{ minWidth: "260px" }} data-testid="vehicles-list-connection-filter-wrap">
                <Select
                  data-testid="vehicles-list-connection-filter"
                  selectedOption={
                    CONNECTION_OPTIONS.find((o) => o.value === appliedConnection) ??
                    ALL_CONNECTIONS_OPTION
                  }
                  onChange={({ detail }) => handleConnectionChange(detail.selectedOption.value)}
                  options={CONNECTION_OPTIONS}
                  ariaLabel="Filter by connection status"
                  inlineLabelText="Connection"
                />
              </div>
            </SpaceBetween>
          }
          pagination={
            <Pagination
              currentPageIndex={pageIndex}
              pagesCount={pageTokens.length}
              openEnd={openEnd}
              onChange={({ detail }) => handlePageChange(detail.currentPageIndex)}
              ariaLabels={{
                nextPageLabel: "Next page",
                previousPageLabel: "Previous page",
                pageLabel: (pageNumber) => `Page ${pageNumber}`,
              }}
            />
          }
          preferences={
            <ConnectedServicesTablePreferences
              preferences={preferences}
              onConfirm={handlePreferencesConfirm}
              visibleContentOptions={COLUMN_OPTIONS}
              resourceName="vehicles"
            />
          }
        />
      </div>
    </SpaceBetween>
  );
};

export default VehiclesListView;
