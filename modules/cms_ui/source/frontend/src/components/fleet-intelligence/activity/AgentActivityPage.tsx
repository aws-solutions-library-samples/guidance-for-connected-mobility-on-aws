// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Full paged Agent Activity screen.
// Spec: 2026-10-29-fi-agent-activity-paging D4.
//
// Layout: one container-variant Table as the first child so it overlaps the
// dark header band like other FI screens (fi-portal-layout memory). The Table
// header shows the counter and description; Area and Event selects live in the
// Table's filter slot; a Cloudscape Pagination sits in the Table's pagination
// slot (top right). Page-turn loading uses the Table's own loading/loadingText
// props per the user preference (table-page-turn-loading-state memory).
//
// Cursor-stack paging is copied from ActionQueuePanel.tsx (spec constraint:
// do NOT import from ActionQueuePanel; copy the logic).

import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  Header,
  Link,
  Pagination,
  Select,
  SpaceBetween,
  StatusIndicator,
  Table,
} from "@cloudscape-design/components";
import type { SelectProps } from "@cloudscape-design/components";
import { useFleetFilter } from "../../fleet-filter/FleetFilter";
import { ALL_FLEETS_ID } from "../../fleet-picker/useFleetSelection";
import { fetchQueue, QueueApiError } from "../action-queue/actionQueueApi";
import type { ActivityEvent, QueueFeature, QueueResponse } from "../action-queue/actionQueueApi";
import { unavailableSentence } from "../action-queue/labels";
import {
  activityAgent,
  activityId,
  activityMessage,
  NOT_AUTHORIZED_REASON,
  NO_FLEETS_REASON,
} from "../overview/fiApiSources";
import { FEATURE_ROUTE } from "../overview/overviewTypes";
import { formatWhen, isIsoTimestamp } from "../overview/tileContract";
import { fmtCount } from "../overview/overviewFormat";

// ─── Constants ────────────────────────────────────────────────────────────────

const PAGE_SIZE = 50;

/** One-line cell text. The table wraps lines (for "What happened"); these columns size to their text. */
const NoWrap: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <span style={{ whiteSpace: "nowrap" }}>{children}</span>
);

const ACTIVITY_UNAVAILABLE_REASON = "Couldn't load agent activity";
const NO_MATCH_TEXT = "No matches";
const NO_ACTIVITY_TEXT = "No agent activity yet.";
// W2 fix: screen-specific catch sentence — does not reference another screen.
const ACTIVITY_CATCH_REASON = "Agent activity couldn't be loaded.";

// ─── Filter options ───────────────────────────────────────────────────────────

const AREA_OPTIONS: readonly SelectProps.Option[] = [
  { value: "", label: "All areas" },
  { value: "cost", label: "Cost" },
  { value: "rebalancing", label: "Rebalancing" },
  { value: "recall,warranty", label: "Recalls & warranty" },
  { value: "fleet-health", label: "Fleet health" },
  { value: "health", label: "Vehicle health" },
];

const EVENT_OPTIONS: readonly SelectProps.Option[] = [
  { value: "", label: "All events" },
  { value: "recommended", label: "Recommendations" },
  { value: "decided", label: "Decisions" },
  { value: "status", label: "Status changes" },
];

function featureLabel(feature: string): string {
  // W1 fix: match options where the feature is contained in the comma-separated value
  // (e.g. "recall" and "warranty" both match the "recall,warranty" option).
  const opt = AREA_OPTIONS.find(
    (o) => o.value === feature || (o.value as string).split(",").includes(feature),
  );
  return opt?.label ?? feature;
}

// ─── Fetch-state discriminated union ─────────────────────────────────────────

type FetchState =
  | { status: "loading" }
  | { status: "ok"; data: QueueResponse }
  | { status: "error"; reason: string }
  | { status: "no_fleets" };

// ─── In-app link ─────────────────────────────────────────────────────────────

const RouteLink: React.FC<{ href: string; children: React.ReactNode }> = ({ href, children }) => {
  const navigate = useNavigate();
  return (
    <Link href={href} onFollow={(e) => { e.preventDefault(); navigate(href); }}>
      {children}
    </Link>
  );
};

// ─── Page component ──────────────────────────────────────────────────────────

const AgentActivityPage: React.FC = () => {
  const { selectedFleetId } = useFleetFilter();

  // Fleet scope: undefined = all visible, null = no fleets (caller has no fleets).
  const fleetId: string | undefined | null =
    selectedFleetId === ""
      ? null
      : selectedFleetId === ALL_FLEETS_ID
      ? undefined
      : selectedFleetId;

  // ── Filter state ──────────────────────────────────────────────────────────
  const [areaFilter, setAreaFilter] = useState<string>("");   // feature csv
  const [eventFilter, setEventFilter] = useState<string>("");  // eventType csv

  const hasActiveFilters = areaFilter !== "" || eventFilter !== "";

  const clearFilters = useCallback(() => {
    setAreaFilter("");
    setEventFilter("");
  }, []);

  // ── Query key ─────────────────────────────────────────────────────────────
  const queryKey = useMemo(
    () => `${fleetId ?? ""}|${areaFilter}|${eventFilter}`,
    [fleetId, areaFilter, eventFilter],
  );

  // ── Cursor-stack paging (copied from ActionQueuePanel — do not import) ────
  const [pagedState, setPagedState] = useState<{
    key: string;
    cursors: (string | undefined)[];
    pageIdx: number;
    endReached: boolean;
  }>({ key: "", cursors: [undefined], pageIdx: 0, endReached: false });

  const currentCursors = pagedState.key === queryKey ? pagedState.cursors : [undefined];
  const currentPageIdx = pagedState.key === queryKey ? pagedState.pageIdx : 0;
  const currentEndReached = pagedState.key === queryKey ? pagedState.endReached : false;
  const currentCursor = currentCursors[currentPageIdx];

  // ── Fetch state ───────────────────────────────────────────────────────────
  const [fetchState, setFetchState] = useState<FetchState>({ status: "loading" });
  // pageTurning: true while a same-key page-turn fetch is in flight; drives
  // the Table's own loading state (user pref table-page-turn-loading-state).
  const [pageTurning, setPageTurning] = useState(false);

  // ── Fetch effect ──────────────────────────────────────────────────────────
  useEffect(() => {
    if (fleetId === null) {
      // W3 fix: no_fleets from the client side → dedicated no_fleets state, not an error.
      setFetchState({ status: "no_fleets" });
      setPageTurning(false);
      return;
    }
    const isNewQuery = pagedState.key !== queryKey;
    if (isNewQuery) {
      setFetchState({ status: "loading" });
      setPageTurning(false);
    } else {
      setPageTurning(true);
    }
    const ctrl = new AbortController();
    const featureArg = areaFilter ? (areaFilter.split(",") as QueueFeature[]) : undefined;
    void (async () => {
      try {
        const response = await fetchQueue({
          fleetId: fleetId ?? undefined,
          view: "activity",
          limit: PAGE_SIZE,
          cursor: currentCursor,
          features: featureArg,
          eventType: eventFilter || undefined,
          signal: ctrl.signal,
        });
        if (ctrl.signal.aborted) return;

        // Non-data queue states map to an error display.
        // W3 fix: no_fleets gets its own state; other non-data states → mapped sentence.
        // W2 fix: route reason code through unavailableSentence() from labels.ts.
        if (response.queueState === "no_fleets") {
          setFetchState({ status: "no_fleets" });
          setPageTurning(false);
          return;
        }
        if (
          response.queueState !== "data" &&
          response.queueState !== "empty" &&
          response.queueState !== "agent_never_ran"
        ) {
          setFetchState({ status: "error", reason: unavailableSentence(response.reason) });
          setPageTurning(false);
          return;
        }

        setFetchState({ status: "ok", data: response });
        setPageTurning(false);

        // Update cursor stack (same pattern as ActionQueuePanel).
        if (!currentCursor) {
          setPagedState((prev) => {
            const isSameKey = prev.key === queryKey;
            const prevCursors = isSameKey ? prev.cursors : [undefined];
            const prevEndReached = isSameKey ? prev.endReached : false;
            const prevPageIdx = isSameKey ? prev.pageIdx : 0;
            if (!response.nextCursor) {
              return { key: queryKey, cursors: [undefined], pageIdx: prevPageIdx, endReached: true };
            }
            if (isSameKey && prevCursors.length >= 2 && prevCursors[1] === response.nextCursor) {
              return { key: queryKey, cursors: [...prevCursors], pageIdx: prevPageIdx, endReached: prevEndReached };
            }
            return {
              key: queryKey,
              cursors: [undefined, response.nextCursor as string],
              pageIdx: prevPageIdx,
              endReached: false,
            };
          });
        } else if (response.nextCursor) {
          setPagedState((prev) => {
            if (prev.key !== queryKey) return prev;
            const updated = [...prev.cursors];
            if (currentPageIdx + 1 >= updated.length) updated.push(response.nextCursor as string);
            return { ...prev, cursors: updated };
          });
        } else {
          setPagedState((prev) =>
            prev.key === queryKey ? { ...prev, endReached: true } : prev,
          );
        }
      } catch (err) {
        if (ctrl.signal.aborted) return;
        setPageTurning(false);
        if (err instanceof QueueApiError && err.code === "invalid_cursor") {
          // Stale cursor: reset to page 1 (the cursor/pageIdx change will re-trigger the effect).
          setPagedState({ key: "", cursors: [undefined], pageIdx: 0, endReached: false });
        } else {
          const reason =
            err instanceof QueueApiError && err.status === 403
              ? NOT_AUTHORIZED_REASON
              : ACTIVITY_CATCH_REASON;
          setFetchState({ status: "error", reason });
        }
      }
    })();
    return () => ctrl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fleetId, queryKey, currentPageIdx, currentCursor]);

  // ── Pagination handlers ───────────────────────────────────────────────────
  const handlePageChange = useCallback(
    ({ detail }: { detail: { currentPageIndex: number } }) => {
      const newIdx = detail.currentPageIndex - 1; // Pagination is 1-based
      setPagedState((prev) => {
        if (prev.key !== queryKey) return prev;
        // FX-UI1 fix: ignore out-of-range indices (ActionQueuePanel pattern).
        // Without this guard, clicking next when page N's cursor is not yet in
        // the stack uses cursors[N] === undefined, causing the component to
        // re-fetch page 1's data but display it as page N.
        if (newIdx < 0 || newIdx >= prev.cursors.length) return prev;
        return { ...prev, pageIdx: newIdx };
      });
    },
    [queryKey],
  );

  // ── Derived display values ────────────────────────────────────────────────
  // C1 fix: use currentCursors.length (not Math.max(pageIdx+1, length-1)). The
  // -1 formula drops the last page after going back: max(0+1,2-1)=1 → page 2 lost.
  const pagesCount = pagedState.key === queryKey ? currentCursors.length : 1;

  const activityTotal = fetchState.status === "ok" ? fetchState.data.activityTotal : undefined;
  const asOf =
    fetchState.status === "ok" && isIsoTimestamp(fetchState.data.asOf)
      ? fetchState.data.asOf
      : undefined;

  const events: ActivityEvent[] = fetchState.status === "ok" ? fetchState.data.activity : [];
  const agentLabels: Map<string, string> =
    fetchState.status === "ok"
      ? new Map(fetchState.data.agents.map((a) => [a.agentId, a.label]))
      : new Map();

  const isLoading =
    fetchState.status === "loading" || (pageTurning && fetchState.status === "ok");
  const loadingText = pageTurning
    ? `Loading page ${currentPageIdx + 1}`
    : "Loading agent activity";

  const errorReason = fetchState.status === "error" ? fetchState.reason : null;
  const noFleets = fetchState.status === "no_fleets";

  // FX-UI1 fix: base isNoMatch on hasActiveFilters only. activityTotal is counted
  // after the eventType/feature filter server-side, so it's 0 when filters produce
  // no results — not a reliable signal for "there was ever any data".
  // Rule: zero events + filter active → "No matches"; zero events + no filter → "No agent activity yet."
  const isEmpty =
    !isLoading && fetchState.status === "ok" && events.length === 0 && !hasActiveFilters;
  const isNoMatch =
    !isLoading && fetchState.status === "ok" && events.length === 0 && hasActiveFilters;

  // ── Empty/error slot content for Table ───────────────────────────────────
  // FX-UI1 fix: all states (error, no-match, empty) go into the Table's empty
  // prop so the container Table is always the page's first child (spec D4).
  // W3 fix: no_fleets gets its own slot (not an error heading).
  const emptyContent = noFleets ? (
    <Box data-testid="activity-no-fleets" color="text-body-secondary" textAlign="center" padding="m">
      {NO_FLEETS_REASON}
    </Box>
  ) : errorReason ? (
    <Box data-testid="activity-error" padding="m">
      <StatusIndicator type="stopped">{ACTIVITY_UNAVAILABLE_REASON}</StatusIndicator>
      <Box color="text-body-secondary" padding={{ top: "xxs" }}>
        {errorReason}
      </Box>
    </Box>
  ) : isNoMatch ? (
    <Box data-testid="activity-no-match" textAlign="center" padding="m">
      <SpaceBetween size="s" direction="vertical">
        <Box color="text-body-secondary">{NO_MATCH_TEXT}</Box>
        <Button onClick={clearFilters}>Clear filters</Button>
      </SpaceBetween>
    </Box>
  ) : isEmpty ? (
    <Box data-testid="activity-empty" color="text-body-secondary" textAlign="center" padding="m">
      {NO_ACTIVITY_TEXT}
    </Box>
  ) : null;

  // ── Header description ────────────────────────────────────────────────────
  // W4 fix: the full sentence lives in App.tsx's getPageConfig (which the page shell
  // renders). The table header description is "As of <asOf>" only — no duplicate.
  const headerDescription = asOf ? `As of ${formatWhen(asOf)}.` : undefined;

  // ── Render ────────────────────────────────────────────────────────────────
  // FX-UI1: no errorContent sibling — the container Table is the page's first
  // child. Error/unavailable/403 live in the Table's empty slot (spec D4).
  return (
    <Table<ActivityEvent>
      variant="container"
      stickyHeader
      // Wrap long messages. Unwrapped, "What happened" grew to its longest message and the
      // table ran past its container on laptop widths, hiding Area and Open
      // (issues/2026-10-30-cms-narrow-layout). Only the message wraps: the other columns keep
      // their text on one line (NoWrap), so they size to it as before.
      wrapLines
      loading={isLoading}
      loadingText={loadingText}
      items={events}
      trackBy={(e) => `${activityId(e)}|${e.at ?? ""}`}
      empty={emptyContent}
      header={
        <Header
          variant="h2"
          counter={activityTotal != null ? `(${fmtCount(activityTotal)})` : undefined}
          description={headerDescription}
        >
          Agent activity
        </Header>
      }
      filter={
        <SpaceBetween direction="horizontal" size="xs">
          <Select
            ariaLabel="Area"
            data-testid="activity-filter-area"
            options={AREA_OPTIONS as SelectProps.Options}
            selectedOption={
              (AREA_OPTIONS.find((o) => o.value === areaFilter) ?? AREA_OPTIONS[0]) as SelectProps.Option
            }
            onChange={({ detail }) => {
              setAreaFilter((detail.selectedOption as SelectProps.Option).value ?? "");
            }}
            placeholder="All areas"
          />
          <Select
            ariaLabel="Event"
            data-testid="activity-filter-event"
            options={EVENT_OPTIONS as SelectProps.Options}
            selectedOption={
              (EVENT_OPTIONS.find((o) => o.value === eventFilter) ?? EVENT_OPTIONS[0]) as SelectProps.Option
            }
            onChange={({ detail }) => {
              setEventFilter((detail.selectedOption as SelectProps.Option).value ?? "");
            }}
            placeholder="All events"
          />
        </SpaceBetween>
      }
      pagination={
        <Pagination
          currentPageIndex={currentPageIdx + 1}
          pagesCount={Math.max(pagesCount, currentPageIdx + 1)}
          openEnd={!currentEndReached}
          onChange={handlePageChange}
          // S2 fix: disable only where a click does nothing. That is when
          // handlePageChange returns prev (no cursor stack for this query key):
          // no-fleets, or a first-load error before any page has been stored.
          disabled={noFleets || (errorReason !== null && pagedState.key !== queryKey)}
          ariaLabels={{
            nextPageLabel: "Next page",
            previousPageLabel: "Previous page",
            pageLabel: (pageNumber) => `Page ${pageNumber}`,
          }}
        />
      }
      columnDefinitions={[
        {
          id: "time",
          header: "Time",
          width: 140,
          cell: (e) => <NoWrap>{isIsoTimestamp(e.at) ? formatWhen(e.at) : "—"}</NoWrap>,
        },
        {
          id: "agent",
          header: "Agent",
          width: 160,
          cell: (e) => <NoWrap>{activityAgent(e, agentLabels)}</NoWrap>,
        },
        {
          id: "message",
          header: "What happened",
          cell: (e) => activityMessage(e),
        },
        {
          id: "area",
          header: "Area",
          width: 160,
          cell: (e) => <NoWrap>{featureLabel(e.feature)}</NoWrap>,
        },
        {
          id: "open",
          header: "",
          width: 70,
          cell: (e) => {
            const href = FEATURE_ROUTE[e.feature as keyof typeof FEATURE_ROUTE];
            return href ? <RouteLink href={href}>Open</RouteLink> : null;
          },
        },
      ]}
    />
  );
};

export default AgentActivityPage;
