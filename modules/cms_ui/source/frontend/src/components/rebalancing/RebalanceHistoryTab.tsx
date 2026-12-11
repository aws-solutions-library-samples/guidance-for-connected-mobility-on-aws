// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Rebalance History tab for the Fleet Rebalancing dashboard (spec G7E-D9, D6, D11).
//
// Reads /moves?fleetId via rebalanceSource.fetchMoves.
// When an outcome exists, shows actual hours gain and the ratio.
// When outcome is null, shows "Review on <reviewAvailableOn>" (spec D6).
// When outcomesUnavailable is true, outcomes are shown as "—", never 0 (spec D6, D11).
// No buttons or links — only <Pagination onChange>.

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Box,
  Button,
  Container,
  Header,
  Pagination,
  SpaceBetween,
  StatusIndicator,
  Table,
} from "@cloudscape-design/components";
import { fetchMoves, type MovesRead, type MoveRow, type LocationItem } from "./rebalanceSource";
import { PanelUnavailable } from "../tco/PanelUnavailable";

// ── Constants ──────────────────────────────────────────────────────────────────

const PAGE_SIZE = 25;

const NO_FLEET_REASON = "Select a fleet to view rebalance history.";

// ── Loading sentinel ────────────────────────────────────────────────────────────

const LOADING = { state: "loading" as const };
type Loading = typeof LOADING;

// ── Outcome cell renderer ─────────────────────────────────────────────────────

/**
 * Renders the outcome cell for a move row.
 * - outcome present: actual hours gain + ratio (e.g. "31.2 hrs (1.11×)").
 * - outcome null, outcomesUnavailable true: "—" (unavailable; never 0).
 * - outcome null, outcomesUnavailable false: "Review on <reviewAvailableOn>" or "—".
 */
function outcomeCell(row: MoveRow, outcomesUnavailable: boolean): React.ReactNode {
  if (row.outcome !== null && row.outcome !== undefined) {
    const hrs =
      row.outcome.actualOnRentHoursGain !== null
        ? `${row.outcome.actualOnRentHoursGain} hrs`
        : "—";
    const ratio =
      row.outcome.ratioHours !== null ? ` (${row.outcome.ratioHours}×)` : "";
    return <span data-testid="outcome-actual">{`${hrs}${ratio}`}</span>;
  }
  // Outcomes cache unavailable: show dash, never 0 (spec D6).
  if (outcomesUnavailable) {
    return <span data-testid="outcome-unavailable">—</span>;
  }
  // Too early for outcome: show review date.
  if (row.reviewAvailableOn) {
    return (
      <span data-testid="outcome-review">{`Review on ${row.reviewAvailableOn}`}</span>
    );
  }
  return <span>—</span>;
}

// ── Component ──────────────────────────────────────────────────────────────────

export interface RebalanceHistoryTabProps {
  fleetId: string;
  /** Location items from the parent's /locations response, used to resolve names. */
  locationItems?: LocationItem[];
}

const RebalanceHistoryTab: React.FC<RebalanceHistoryTabProps> = ({ fleetId, locationItems = [] }) => {
  const [read, setRead] = useState<MovesRead | Loading>(LOADING);
  const [page, setPage] = useState(1);
  /** Rows appended via Load more calls. */
  const [extraRows, setExtraRows] = useState<MoveRow[]>([]);
  const [nextToken, setNextToken] = useState<string | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  /** Reason text when a Load-more page returned unavailable; null when none. */
  const [loadMoreError, setLoadMoreError] = useState<string | null>(null);
  /** true once any extra page reports outcomesUnavailable=true. */
  const [extraOutcomesUnavail, setExtraOutcomesUnavail] = useState(false);
  /** Cancel function for the in-flight Load-more, if any. */
  const loadMoreCancelRef = useRef<(() => void) | null>(null);

  useEffect(() => {
    if (!fleetId) {
      setRead({ state: "unavailable", reason: NO_FLEET_REASON });
      return;
    }
    // Cancel any in-flight Load-more from the previous fleet so its response
    // cannot append rows to the new fleet's state.
    if (loadMoreCancelRef.current) {
      loadMoreCancelRef.current();
      loadMoreCancelRef.current = null;
    }
    let live = true;
    setRead(LOADING);
    setExtraRows([]);
    setNextToken(null);
    setLoadMoreError(null);
    setExtraOutcomesUnavail(false);
    void fetchMoves({ fleetId }).then((r) => {
      if (live) {
        setRead(r);
        if (r.state === "data") setNextToken(r.nextToken);
      }
    });
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fleetId]);

  useEffect(() => {
    setPage(1);
  }, [fleetId]);

  const handleLoadMore = useCallback(() => {
    if (!nextToken || !fleetId) return;
    setLoadingMore(true);
    setLoadMoreError(null);
    let live = true;
    loadMoreCancelRef.current = () => { live = false; };
    void fetchMoves({ fleetId, nextToken }).then((r) => {
      if (!live) {
        setLoadingMore(false);
        return;
      }
      if (r.state === "data") {
        setExtraRows((prev) => [...prev, ...r.rows]);
        setNextToken(r.nextToken);
        if (r.outcomesUnavailable) setExtraOutcomesUnavail(true);
      } else {
        setLoadMoreError(r.reason);
      }
      setLoadingMore(false);
    });
  }, [fleetId, nextToken]);

  const baseRows: MoveRow[] = read.state === "data" ? read.rows : [];
  const rows: MoveRow[] = [...baseRows, ...extraRows];

  // Merge outcomesUnavailable across first page and any extra pages loaded via
  // Load-more.  Once any page reports the cache is unavailable, all outcome cells
  // for the current fleet render as "—" (spec D6, D11).
  const outcomesUnavailable: boolean =
    (read.state === "data" && read.outcomesUnavailable === true) || extraOutcomesUnavail;

  const pagedRows = useMemo(() => {
    const start = (page - 1) * PAGE_SIZE;
    return rows.slice(start, start + PAGE_SIZE);
  }, [rows, page]);

  /** Resolve a location's display name from the parent's /locations data. */
  const locName = (id: string | null): string => {
    if (!id) return "—";
    return locationItems.find((l) => l.locationId === id)?.name ?? id;
  };

  // Build column definitions as a closure so outcomeCell gets outcomesUnavailable.
  const columnDefs = useMemo(
    () => [
      {
        id: "from",
        header: "From",
        cell: (r: MoveRow) => locName(r.fromLocationId),
      },
      {
        id: "to",
        header: "To",
        cell: (r: MoveRow) => locName(r.toLocationId),
      },
      {
        id: "vehicles",
        header: "Vehicles",
        cell: (r: MoveRow) =>
          r.vehiclesApproved !== null ? String(r.vehiclesApproved) : "—",
      },
      {
        id: "effectiveDate",
        header: "Date",
        cell: (r: MoveRow) => r.effectiveDate ?? "—",
      },
      {
        id: "predictedHours",
        header: "Predicted Hrs Gain",
        cell: (r: MoveRow) =>
          r.predictedOnRentHoursGain !== null
            ? String(r.predictedOnRentHoursGain)
            : "—",
      },
      {
        id: "outcome",
        header: "Outcome",
        cell: (r: MoveRow) => outcomeCell(r, outcomesUnavailable),
      },
    ],
    [outcomesUnavailable, locationItems],
  );

  return (
    <div data-testid="rebalance-panel-history">
      <Container header={<Header variant="h2">Rebalance History</Header>}>
        {read.state === "loading" && (
          <StatusIndicator type="loading">Loading</StatusIndicator>
        )}
        {read.state === "unavailable" && <PanelUnavailable reason={read.reason} />}
        {read.state === "data" && (
          <SpaceBetween size="s">
            {outcomesUnavailable && (
              <Box
                color="text-body-secondary"
                fontSize="body-s"
                data-testid="history-outcomes-unavailable"
              >
                Outcome data is currently unavailable.
              </Box>
            )}
            {rows.length === 0 ? (
              <Box color="text-body-secondary" padding={{ vertical: "s" }}>
                No moves recorded.
              </Box>
            ) : (
              <Table
                columnDefinitions={columnDefs}
                items={pagedRows}
                variant="embedded"
                pagination={
                  rows.length > PAGE_SIZE ? (
                    <Pagination
                      currentPageIndex={page}
                      pagesCount={Math.ceil(rows.length / PAGE_SIZE)}
                      onChange={({ detail }) => setPage(detail.currentPageIndex)}
                    />
                  ) : undefined
                }
              />
            )}
            {nextToken && (
              <SpaceBetween size="xs" direction="horizontal">
                <Box
                  color="text-body-secondary"
                  fontSize="body-s"
                  data-testid="history-load-more-note"
                >
                  Earlier moves not shown.
                </Box>
                <Button
                  variant="link"
                  loading={loadingMore}
                  onClick={handleLoadMore}
                  data-testid="history-load-more-btn"
                >
                  Load more
                </Button>
              </SpaceBetween>
            )}
            {loadMoreError && (
              <Box
                color="text-status-error"
                fontSize="body-s"
                data-testid="history-load-more-error"
              >
                {loadMoreError}
              </Box>
            )}
          </SpaceBetween>
        )}
      </Container>
    </div>
  );
};

export default RebalanceHistoryTab;
