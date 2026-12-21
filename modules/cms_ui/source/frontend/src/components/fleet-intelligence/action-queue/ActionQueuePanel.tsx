// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Shared FI Action Queue panel (AVX spec 2026-10-02-fi-action-queue-stage-a, Group 5).
// Used by:
//   - tco/ActionQueue (features: cost)
//   - recall-warranty/RecallActionQueue (features: recall, warranty, health)
//   - rebalancing/RebalanceActionQueue (features: rebalancing)
//
// Reads CMS's GET /api/v1/fleet-intelligence/actions for the ambient fleet filter
// (route reference: modules/cms_ui/source/handlers/main_api/docs/fi-action-queue-api.md).
// Every request goes to CMS, never AVX (decision R4).
//
// Rules this panel keeps:
//   * Loading, unavailable, no fleets, agent-never-ran, empty and data are distinct.
//     An empty list is "nothing to decide" only when the route says `empty`.
//   * Each item shows its own "as of" time and evidence; each agent shows when it
//     last ran, or that it hasn't (PRD Must Have 6).
//   * blocked, refused and failed items show the recorded reason (or the fixed
//     sentence when none was recorded), and the HTTP status; stalled items show the
//     § 3 sentence. The approve response carries the new status, so it shows at once.
//   * Items with no recommended action are informational: no approve or decline.
//   * Write controls only for callers who can write.

import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useCollection } from "@cloudscape-design/collection-hooks";
import {
  Alert,
  Box,
  Button,
  ExpandableSection,
  FormField,
  Header,
  Input,
  Modal,
  Pagination,
  Select,
  SpaceBetween,
  StatusIndicator,
  Table,
} from "@cloudscape-design/components";
import { useFleetFilter } from "../../fleet-filter/FleetFilter";
import { ALL_FLEETS_ID } from "../../fleet-picker/useFleetSelection";
import { useUserRole } from "../../../auth/useUserRole";
import {
  approveItem,
  approveGroundAndBook,
  declineItem,
  fetchQueue,
  NO_REASON,
  STALLED_REASON,
  QueueApiError,
  type GroupDecision,
  type BookingOutcome,
  type QueueFeature,
  type QueueGroup,
  type QueueItem,
  type QueueResponse,
  type RecallBookingGroup,
  type FleetHealthGroup,
} from "./actionQueueApi";
import { groupToken, pageGroupKey } from "./groupToken";
import { bookingItemUpdate, wantsGroundAndBook } from "./groundBookUtils";
import { RecallServerGroupCard } from "./RecallGroupApprove";
import {
  actionKindLabel,
  agentRunLine,
  bookingNotMadeSentence,
  bookingOutcomeLine,
  canDecideQueue,
  decidedBySentence,
  errorSentence,
  evidenceValue,
  fmtWhen,
  namesHave,
  STATUS_LABELS,
  statusIndicatorType,
  unavailableSentence,
  wasGrounded,
} from "./labels";
import { causeLabel } from "./queueLabels";
import AutoApprovalRules from "../../tco/AutoApprovalRules";
import { RecallDealerPicker } from "./RecallDealerPicker";
import { RecallGroupApprove } from "./RecallGroupApprove";
import { FleetHealthGroupCard } from "./FleetHealthGroupCard";
import { MoveVehiclesPicker } from "./MoveVehiclesPicker";
import { MoveLocationPairCard } from "./MoveLocationPairCard";
import { useDealerOptions } from "../../../hooks/useDealerOptions";
import type { DealerOption } from "../../../hooks/useDealerOptions";

// ─── Savings display (G6-D8) — production formatter used by cost items in the queue ──────────
/**
 * Format an estimated saving as "$X,XXX.XX per month" with the basis on the
 * second line. This is the canonical display format driven by savings_golden.json.
 * Exported so savings_golden.test.ts (and other tests) call the production formatter.
 */
export function fmtSavingDisplay(
  valueUsd: number | null | undefined,
  basis: string | null | undefined,
): React.ReactNode {
  if (valueUsd === null || valueUsd === undefined || !isFinite(valueUsd)) {
    return "—";
  }
  const amount = `$${valueUsd.toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })} per month`;
  if (basis) {
    return (
      <SpaceBetween size="xxxs">
        <span data-testid="saving-amount">{amount}</span>
        <Box color="text-body-secondary" fontSize="body-s">
          <span data-testid="saving-basis">{basis}</span>
        </Box>
      </SpaceBetween>
    );
  }
  return <span data-testid="saving-amount">{amount}</span>;
}

/**
 * Format a USD amount for move columns: null/undefined → "—" (never "$0.00" for a
 * missing figure); a real 0 still shows "$0.00".
 * Exported so tests can drive the production formatter directly.
 */
export function fmtUsd(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return `$${value.toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

/**
 * Extract from/to names from a move headline ("Move N vehicles from FROM to TO: …").
 * Falls back to the supplied IDs when the headline doesn't match the expected format.
 */
export function parseMoveLocations(
  headline: string,
  fromId: string,
  toId: string,
): { from: string; to: string } {
  const m = headline.match(/^Move \d+ vehicles? from (.+?) to (.+?): /);
  return m ? { from: m[1], to: m[2] } : { from: fromId, to: toId };
}

/** A booking need's id for a fault (AVX `agents/fi_fleet_health/bands.py`: `fault:${code}`). */
const FAULT_NEED_PREFIX = "fault:";

/**
 * Derive the fault-code list a fleet-health item names, used by the client-side
 * `fleetHealthGroups` memo. Mirrors the server's `_fleet_health_fault_codes`
 * (fi_action_queue.py). Returns sorted, deduped codes.
 *
 * Live AVX shape (AVX `agents/fi_fleet_health/loop.py` and live items, checked 2026-11-07):
 *   - ground_vehicle:     parameters.fault_codes = ["<DTC>", ...]
 *   - book_fleet_service: parameters.needs = [{need_id, labor_op, description, pay_type}, ...],
 *                         need_id "fault:<DTC>" | "pm:<task>" | "a2:<kind>"; the code is only
 *                         in need_id. (The 2026-11-02 rule read needs[].kind/code, which only
 *                         AVX's internal needs carry, so every booking keyed on no codes:
 *                         issue 2026-11-07-fi-booking-groups-mix-severities.)
 * Legacy test shape (pre-live-shape fixtures):
 *   - parameters.fault_code / faultCode = "<DTC>" (singular)
 *
 * Returns [] when no fault codes are derivable. Chain tries the live shapes first so
 * a real item whose writer only sets `fault_codes` cannot fall through to the
 * singular's absent value (the 2026-11-02 bug: issue
 * 2026-11-02-fi-fleet-health-groups-merge-faults).
 *
 * Exported so tests can drive the derivation directly.
 */
export function fleetHealthFaultCodes(params: unknown): string[] {
  const p = (params ?? {}) as Record<string, unknown>;
  const fcs = p.fault_codes;
  if (Array.isArray(fcs) && fcs.length > 0) {
    const out = fcs.filter((c): c is string => typeof c === "string" && c.length > 0);
    if (out.length > 0) return Array.from(new Set(out)).sort();
  }
  const needs = p.needs;
  if (Array.isArray(needs)) {
    const out: string[] = [];
    for (const n of needs) {
      const id = n && typeof n === "object" ? (n as Record<string, unknown>).need_id : undefined;
      if (typeof id === "string" && id.startsWith(FAULT_NEED_PREFIX) && id.length > FAULT_NEED_PREFIX.length) {
        out.push(id.slice(FAULT_NEED_PREFIX.length));
      }
    }
    if (out.length > 0) return Array.from(new Set(out)).sort();
  }
  const fc = (p.fault_code ?? p.faultCode) as unknown;
  if (typeof fc === "string" && fc.length > 0) return [fc];
  return [];
}


// ─── Ground-and-book confirmation dialog (spec 2026-11-02-fi-ground-book-return D4) ─

/**
 * Shown before approving a fleet-health grounding item.
 * Displays the fault (headline), which dealer the booking will go to (or why not),
 * each distinct disclosureTxt once verbatim, and sends {"bookService": true} on confirm.
 */
const GroundBookDialog: React.FC<{
  item: QueueItem;
  busy: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}> = ({ item, busy, onCancel, onConfirm }) => {
  const pb = item.pairedBooking;
  const confirmLabel = pb?.willBook ? "Ground and book service" : "Ground the vehicle";
  return (
    <Modal
      visible
      onDismiss={onCancel}
      header="Ground and book service"
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onCancel} disabled={busy}>
              Cancel
            </Button>
            <Button variant="primary" loading={busy} onClick={onConfirm}>
              {confirmLabel}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="s">
        <Box>{item.headline}</Box>
        {pb && (
          pb.willBook
            ? <Box data-testid="gb-dialog-dealer">{`Service will be booked at ${pb.dealerId}.`}</Box>
            : <Box data-testid="gb-dialog-reason">{`No booking will be made: ${bookingNotMadeSentence(pb.reason)}`}</Box>
        )}
        {item.disclosureTxt && (
          <Alert type="error" data-testid="gb-dialog-disclosure">{item.disclosureTxt}</Alert>
        )}
      </SpaceBetween>
    </Modal>
  );
};

export interface ActionQueuePanelProps {
  features: QueueFeature[];
}

type FetchState =
  | { status: "loading" }
  | { status: "error"; message: string }
  // `key`: the query key a view=page answer was read for (absent for view=full answers and
  // NO_FLEETS). Lets a same-key re-read tell this query's answer from another query's.
  | { status: "ok"; data: QueueResponse; key?: string };

/**
 * Whether the panel is showing a usable view=page answer for this query. Only then may a
 * same-key re-read (page turn, Retry) keep it on screen while loading or after failing.
 * Another query's answer, or an `unavailable` one, gives way to loading or to this query's
 * own failure (CMS issues/2026-11-02-fi-group-decline-shows-approved/, review cycle 1 W).
 */
function showsAnswerFor(s: FetchState, key: string): boolean {
  return s.status === "ok" && s.key === key && s.data.queueState !== "unavailable";
}

type Busy = { findingId: string; action: "approve" | "decline" | "override" } | null;

/**
 * The sentence to show beside a blocked, refused, failed or stalled status
 * (contract § 3); null for any other status.
 */
export function itemStatusReason(item: QueueItem): string | null {
  if (item.queueStatus === "stalled") return STALLED_REASON;
  if (!["blocked", "refused", "failed"].includes(item.queueStatus)) return null;
  return item.statusReason ?? NO_REASON;
}

/** Returns true when an item is pending and requires a human decision (not informational). */
function isAwaitingDecision(item: QueueItem): boolean {
  return item.queueStatus === "pending" && !item.informational;
}

const PAGE_SIZE = 10;

/** The Recommendations table's column headers, shared by the loaded and the loading table. */
const COLUMN_HEADERS = {
  item: "Recommendation",
  action: "Recommended action",
  status: "Status",
  actions: "Decision",
} as const;

const NO_FLEETS: QueueResponse = {
  queueState: "no_fleets", checkedAt: "", asOf: null, fleetsChecked: 0, items: [],
  summary: { total: 0, awaitingDecision: 0, informational: 0, byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: null },
  activity: [], activityTotal: 0, agents: [], neverRan: [],
};

/** Override editor: one text field per recommended parameter. */
const OverrideModal: React.FC<{
  item: QueueItem;
  busy: boolean;
  onCancel: () => void;
  onSubmit: (parameters: Record<string, unknown>) => void;
}> = ({ item, busy, onCancel, onSubmit }) => {
  const original = item.recommendedAction?.parameters ?? {};
  const [values, setValues] = useState<Record<string, string>>(() =>
    Object.fromEntries(Object.entries(original).map(([k, v]) => [k, typeof v === "string" ? v : JSON.stringify(v)])),
  );
  const parsed = useMemo(() => {
    const out: Record<string, unknown> = {};
    for (const [k, raw] of Object.entries(values)) {
      const was = original[k];
      if (typeof was === "string") out[k] = raw;
      else {
        try {
          out[k] = JSON.parse(raw);
        } catch {
          return null;
        }
      }
    }
    return out;
  }, [values, original]);
  return (
    <Modal
      visible
      onDismiss={onCancel}
      header={`Approve with changes: ${item.headline}`}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onCancel}>Cancel</Button>
            <Button variant="primary" loading={busy} disabled={parsed === null} onClick={() => parsed && onSubmit(parsed)}>
              Approve with changes
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="s">
        <Box variant="p">AVX records this as approved with changes, next to what was recommended.</Box>
        {Object.keys(values).map((k) => (
          <FormField key={k} label={k}>
            <Input
              data-testid={`override-${k}`}
              value={values[k]}
              onChange={({ detail }) => setValues((v) => ({ ...v, [k]: detail.value }))}
            />
          </FormField>
        ))}
      </SpaceBetween>
    </Modal>
  );
};

const Evidence: React.FC<{ item: QueueItem }> = ({ item }) => {
  if (item.evidenceTotal === 0) return <Box fontSize="body-s" color="text-body-secondary">No evidence recorded</Box>;
  return (
    <span data-testid={`evidence-${item.findingId}`}>
      <ExpandableSection headerText={`Evidence (${item.evidenceTotal})`} variant="footer">
        <ul style={{ margin: 0, paddingLeft: "18px" }}>
          {item.evidence.map((e, i) => {
            const value = evidenceValue(e.value);
            return (
              <li key={i}>
                {`${e.kind ?? e.source ?? "evidence"}${value ? `: ${value}` : ""}`}
                {e.vin ? ` (${e.vin})` : ""}
                {e.computedAt ? ` · as of ${fmtWhen(e.computedAt)}` : ""}
              </li>
            );
          })}
        </ul>
        {item.evidenceTotal > item.evidence.length && (
          <Box variant="small" color="text-body-secondary">
            {`Showing ${item.evidence.length} of ${item.evidenceTotal} evidence items.`}
          </Box>
        )}
      </ExpandableSection>
    </span>
  );
};

const ActionQueuePanel: React.FC<ActionQueuePanelProps> = ({ features }) => {
  const { selectedFleetId, setSelectedFleetId } = useFleetFilter();
  // The server's write gate: platform-admin or fleet-operator, not read-only.
  const canWrite = canDecideQueue(useUserRole());

  const [fetchState, setFetchState] = useState<FetchState>({ status: "loading" });  /** Items as the approve/decline responses returned them, merged over the read. */
  const [updatedItems, setUpdatedItems] = useState<Map<string, QueueItem>>(() => new Map());
  const [busy, setBusy] = useState<Busy>(null);
  const [declining, setDeclining] = useState<string | null>(null);
  const [declineReason, setDeclineReason] = useState("");
  const [overriding, setOverriding] = useState<QueueItem | null>(null);
  const [recallPicking, setRecallPicking] = useState<QueueItem | null>(null);
  const [movePicking, setMovePicking] = useState<string | null>(null); // findingId of the item being picked
  const [decideError, setDecideError] = useState<string | null>(null);
  // Ground-and-book: confirmation dialog before approving a fleet-health grounding item.
  const [groundBookPicking, setGroundBookPicking] = useState<QueueItem | null>(null);
  // Booking outcomes stored by findingId, shown in the Decision column after approval.
  const [bookingOutcomes, setBookingOutcomes] = useState<Map<string, BookingOutcome>>(() => new Map());  // Filter state for the Status Select + VIN substring search
  // (issues/2026-10-09-fi-cost-queue-defects/; backlog row `Cost queue history filter`).
  const [statusFilter, setStatusFilter] = useState<"all" | "pending" | "executed" | "rejected">("all");
  // Starts from `?vin=` when the overview tile's link opened this screen (spec
  // 2026-10-30-fi-queue-tile-approve D6). Read once from window.location: the panel runs
  // without a router in its tests, and only the initial value comes from the URL.
  const [vinQuery, setVinQuery] = useState<string>(initialVinParam);
  // `?group=` from the overview tile's group row (spec 2026-11-02-fi-tile-groups D5): while set,
  // only that server group card shows; "Show all recommendations" clears it.
  const [groupFilter, setGroupFilter] = useState<string>(initialGroupParam);
  const featureKey = features.join(",");

  // ── view=page state (FC4 restructure, decisions.md 2026-10-28 ~21:45Z item 1) ──
  // queryKey encodes all fetch parameters. A change means a fresh query; state stored
  // with a different key reads as empty state — no refs, no reset effects, no onChange
  // resets. A page-1 answer to the SAME key keeps the visited cursor stack (PA3).
  const [usePagedView, setUsePagedView] = useState(true);
  // nonPagedFallback: the `${fleetId}|${featureKey}` string for which the server
  // returned a full-view response to our view=page request (FC5 W3 — scoped to
  // fleet+features so a fleet or features change re-tries view=page).
  // invalid_filter still calls setUsePagedView(false) to trigger view=full permanently.
  const [nonPagedFallback, setNonPagedFallback] = useState("");
  // pageFetching: true during a same-key page-navigation fetch (the Table shows its loading state).
  const [pageFetching, setPageFetching] = useState(false);
  // Debounced VIN for server-side page fetches (decision 3).
  // Same start as vinQuery, so the first page request already carries the VIN.
  const [vinDebounced, setVinDebounced] = useState<string>(initialVinParam);

  /** `undefined` = every fleet the caller can see; `null` = a scoped caller with no fleets. */
  const fleetId: string | undefined | null =
    selectedFleetId === "" ? null : selectedFleetId === ALL_FLEETS_ID ? undefined : selectedFleetId;

  // The query key encodes every parameter that determines the server result.
  const queryKey = `${fleetId ?? ""}|${featureKey}|${statusFilter}|${vinDebounced}`;

  // ── Paging state: {key, cursors, pageIdx, endReached} stored per query key ─
  // Reading when key doesn't match returns the empty-state defaults.
  const [pagedState, setPagedState] = useState<{
    key: string;
    cursors: (string | undefined)[];
    pageIdx: number;
    endReached: boolean;
  }>({ key: "", cursors: [undefined], pageIdx: 0, endReached: false });

  const currentCursors = pagedState.key === queryKey ? pagedState.cursors : [undefined];
  const currentPageIdx = pagedState.key === queryKey ? pagedState.pageIdx : 0;
  const currentEndReached = pagedState.key === queryKey ? pagedState.endReached : false;
  const currentCursor = usePagedView ? currentCursors[currentPageIdx] : undefined;

  // ── A failed or `unavailable` read, shown inside the table with Retry (P3i) ──
  // Stored with the query key and page it belongs to. A same-key page read that fails keeps
  // the last answer on screen (header counter, group cards, page control) and shows this in
  // the table body instead of replacing the panel; Retry re-runs the same read
  // (CMS issues/2026-11-02-fi-group-decline-shows-approved/).
  const [pageError, setPageError] = useState<{
    key: string;
    pageIdx: number;
    kind: "error" | "unavailable";
    message: string;
  } | null>(null);
  // Bumped by Retry: the fetch effects re-run for the same query and page.
  const [retryNonce, setRetryNonce] = useState(0);
  const retry = useCallback(() => setRetryNonce((n) => n + 1), []);

  // ── Server groups from page 1, stored with their query key ─────────────────
  const [keyedGroups, setKeyedGroups] = useState<{
    key: string;
    groups: QueueGroup[] | null;
  }>({ key: "", groups: null });
  const serverGroups = keyedGroups.key === queryKey ? keyedGroups.groups : null;

  // ── Panel-level group decisions (FC5 W1): findingId → GroupDecision ──────────
  // Flat map for the panel's lifetime — not keyed. A finding's decision doesn't depend
  // on the filter; key changes, invalid_cursor resets, and page-1 answers never reset
  // this map. Cards read on every render through the groupDecisions prop; they hold no
  // copy (decisions.md 2026-10-29 ~12:15Z item 1).
  const [groupDecisions, setGroupDecisions] = useState<Map<string, GroupDecision>>(() => new Map());

  // ── VIN debounce effect (FC4: no cursor reset — queryKey change handles it) ─
  useEffect(() => {
    const trimmed = vinQuery.trim();
    if (trimmed === vinDebounced) return;
    if (!trimmed) {
      setVinDebounced("");
      return;
    }
    const t = setTimeout(() => setVinDebounced(trimmed), 400);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [vinQuery]);

  // ── view=page fetch ──────────────────────────────────────────────────────────
  // Fetch effect uses queryKey (encodes all params). No fleet/feature change refs needed:
  // when queryKey changes, currentPageIdx/currentCursor return to empty-state (0/undefined)
  // automatically, so the effect fires for page 1 of the new query.
  useEffect(() => {
    if (!usePagedView) return;
    // nonPagedFallback (W3): a 200-without-view response was received for this
    // fleet+features combination. Skip re-fetching while fleet+features match.
    // A fleet or features change updates fleetFeaturesKey → paged effect re-runs.
    const fleetFeaturesKey = `${fleetId ?? ""}|${featureKey}`;
    if (nonPagedFallback === fleetFeaturesKey) return;
    if (fleetId === null) {
      setFetchState({ status: "ok", data: NO_FLEETS });
      setPageFetching(false);
      return;
    }
    // A new read (page turn, query change or Retry) clears the last read's inline error.
    setPageError(null);
    // For same-key page navigation (e.g. Next/Prev), keep the current fetchState visible
    // so group cards don't unmount while the next page loads (PA5 fix); the Table shows its own loading state.
    // For a new query key, show the loading spinner.
    if (keyedGroups.key !== queryKey) {
      setFetchState({ status: "loading" });
      setPageFetching(false);
    } else {
      // Same key, but what's on screen may be another query's answer or failure (the user
      // went to another query and came back): then show loading instead of keeping it.
      setFetchState((prev) => (showsAnswerFor(prev, queryKey) ? prev : { status: "loading" }));
      setPageFetching(true);
    }
    // In paged mode: don't clear updatedItems at fetch start (W2 fix —
    // in-place row results survive page navigation; pruning happens on answer arrival).
    const ctrl = new AbortController();
    void (async () => {
      try {
        const data = await fetchQueue({
          features,
          fleetId,
          view: "page",
          limit: PAGE_SIZE,
          cursor: currentCursor,
          status: statusFilter,
          vin: vinDebounced || undefined,
          signal: ctrl.signal,
        });
        if (ctrl.signal.aborted) return;
        if (data.queueState === "unavailable") {
          // P3i: shown inside the table with Retry. A same-key page read keeps the last
          // answer on screen; a new query shows the table with the sentence. Checked before
          // the view check, so an unavailable answer never switches this fleet off view=page,
          // and no paging state moves (Retry asks for the same page).
          setPageError({ key: queryKey, pageIdx: currentPageIdx, kind: "unavailable", message: unavailableSentence(data.reason) });
          setFetchState((prev) => (showsAnswerFor(prev, queryKey) ? prev : { status: "ok", data, key: queryKey }));
          setPageFetching(false);
          return;
        }
        if ((data as { view?: string }).view !== "page") {
          // Non-paged response (older main_api without view=page support):
          // adopt the data and block further paged fetches for this fleet+features.
          // Don't call setUsePagedView(false) — that would trigger the view=full effect
          // unnecessarily (we already have the data). isPagedDisplay becomes false
          // automatically because data.view !== "page".
          setFetchState({ status: "ok", data });
          setNonPagedFallback(fleetFeaturesKey);
          setPageFetching(false);
          return;
        }
        setFetchState({ status: "ok", data, key: queryKey });
        // Prune updatedItems on every paged answer (W2 fix; cycle 4 S1). An entry is
        // dropped only when this answer carries its finding and shows it no longer
        // pending: the server's copy is then newer. It is kept when the answer still
        // shows it pending (the read predates the decision) or doesn't carry it at all
        // (another page, or a lagging GSI read after a page round trip). pagedItems
        // overlays only rows in the answer, so a kept entry changes nothing else.
        setUpdatedItems((prev) => {
          if (!prev.size) return prev;
          const pruned = new Map<string, QueueItem>();
          for (const [id, entry] of prev) {
            const serverItem = data.items.find((i: QueueItem) => i.findingId === id);
            if (!serverItem || (serverItem.queueStatus === "pending" && entry.queueStatus !== "pending")) {
              pruned.set(id, entry);
            }
          }
          return pruned;
        });
        setPageFetching(false);
        if (!currentCursor) {
          // Page 1: set groups for this query key (decisions are never reset, W1).
          setKeyedGroups({ key: queryKey, groups: data.groups ?? null });
          // W1: groupDecisions is a flat map — page-1 answers never reset it.
          // Update cursor stack (P3l fix): truncate or update based on nextCursor.
          setPagedState((prev) => {
            const isSameKey = prev.key === queryKey;
            const prevCursors = isSameKey ? prev.cursors : [undefined];
            const prevEndReached = isSameKey ? prev.endReached : false;
            const prevPageIdx = isSameKey ? prev.pageIdx : 0;
            let newCursors: (string | undefined)[];
            let newEndReached: boolean;
            if (!data.nextCursor) {
              // No next page: page 1 only, truncate the cursor stack (P3l).
              newCursors = [undefined];
              newEndReached = true;
            } else if (isSameKey && prevCursors.length >= 2 && prevCursors[1] === data.nextCursor) {
              // Same page-2 cursor: stack is stable; preserve endReached (from page 3+ etc.).
              newCursors = [...prevCursors];
              newEndReached = prevEndReached;
            } else {
              // New page-2 cursor: update cursors[1], drop pages 3+ (P3l), reset endReached.
              newCursors = [undefined, data.nextCursor];
              newEndReached = false;
            }
            return { key: queryKey, cursors: newCursors, pageIdx: prevPageIdx, endReached: newEndReached };
          });
        } else {
          // Subsequent pages: extend cursor stack if the server signals more pages.
          if (data.nextCursor) {
            setPagedState((prev) => {
              if (prev.key !== queryKey) return prev; // stale response; discard
              const updated = [...prev.cursors];
              if (currentPageIdx + 1 >= updated.length) updated.push(data.nextCursor!);
              return { ...prev, cursors: updated };
            });
          } else {
            // Last page: set endReached so openEnd goes false.
            setPagedState((prev) =>
              prev.key === queryKey ? { ...prev, endReached: true } : prev,
            );
          }
        }
      } catch (err) {
        if (ctrl.signal.aborted) return;
        setPageFetching(false);
        if (err instanceof QueueApiError && err.code === "invalid_filter") {
          // Older main_api without view=page support: fall back permanently (decision 8).
          setUsePagedView(false);
        } else if (err instanceof QueueApiError && err.code === "invalid_cursor") {
          // Stale cursor (e.g. fleet membership changed): reset paging state.
          // W1: groupDecisions is not reset (finding decisions survive cursor resets).
          setPagedState({ key: "", cursors: [undefined], pageIdx: 0, endReached: false });
          setKeyedGroups({ key: "", groups: null });
        } else {
          // P3i: inline with Retry. A same-key page read keeps the last answer on screen
          // (the table shows this error in its body); a new query shows the table with it.
          const message =
            err instanceof QueueApiError && err.status === 403
              ? errorSentence(err.code, err.status)
              : "The queue couldn't be loaded.";
          setPageError({ key: queryKey, pageIdx: currentPageIdx, kind: "error", message });
          setFetchState((prev) => (showsAnswerFor(prev, queryKey) ? prev : { status: "error", message }));
        }
      }
    })();
    return () => ctrl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [usePagedView, nonPagedFallback, fleetId, featureKey, queryKey, currentPageIdx, currentCursor, retryNonce]);

  // ── view=full fetch (fallback when usePagedView=false after invalid_filter or
  //    when server returned a non-paged response to our view=page request) ──────
  useEffect(() => {
    if (usePagedView) return;
    if (fleetId === null) {
      setFetchState({ status: "ok", data: NO_FLEETS });
      return;
    }
    const ctrl = new AbortController();
    setFetchState({ status: "loading" });
    setUpdatedItems(new Map());
    fetchQueue({ features, fleetId, signal: ctrl.signal })
      .then((data) => {
        if (!ctrl.signal.aborted) setFetchState({ status: "ok", data });
      })
      .catch((err: unknown) => {
        if (ctrl.signal.aborted) return;
        setFetchState({
          status: "error",
          message: err instanceof QueueApiError && err.status === 403
            ? errorSentence(err.code, err.status)
            : "The queue couldn't be loaded.",
        });
      });
    return () => ctrl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [usePagedView, fleetId, featureKey, retryNonce]);

  // ── Panel-level group decision callbacks (FC5 W1) ─────────────────────────
  // Write to the flat groupDecisions map. No key check; findings survive key changes.
  // G2 W4 (review cycle 2): a ground-and-book answer carries the booking's own queue item
  // (`booking.item`, spec D3). Show the booking row as decided (no Approve on a repair order
  // that already exists), and mark it done for any server group card it sits in.
  const applyBookingItem = useCallback((booking: BookingOutcome) => {
    const bookingItem = bookingItemUpdate(booking);
    if (!bookingItem) return;
    setUpdatedItems((prev) => new Map(prev).set(bookingItem.findingId, bookingItem));
    setGroupDecisions((prev) => {
      const m = new Map(prev);
      m.set(bookingItem.findingId, { status: "done", queueStatus: bookingItem.queueStatus });
      return m;
    });
  }, []);

  const onMemberRunning = useCallback((id: string) => {
    setGroupDecisions((prev) => {
      const m = new Map(prev);
      m.set(id, { status: "running" });
      return m;
    });
  }, []);

  const onMemberDone = useCallback((id: string, updated: QueueItem, booking?: BookingOutcome) => {
    setUpdatedItems((prev) => new Map(prev).set(id, updated));
    setGroupDecisions((prev) => {
      const m = new Map(prev);
      m.set(id, { status: "done", queueStatus: updated.queueStatus });
      return m;
    });
    if (booking) {
      setBookingOutcomes((prev) => new Map(prev).set(id, booking));
      applyBookingItem(booking);
    }
  }, [applyBookingItem]);

  const onMemberError = useCallback((id: string, msg: string) => {
    setGroupDecisions((prev) => {
      const m = new Map(prev);
      m.set(id, { status: "error", msg });
      return m;
    });
  }, []);

  const decide = useCallback(
    async (item: QueueItem, action: "approve" | "decline" | "override", payload?: Record<string, unknown> | string) => {
      setBusy({ findingId: item.findingId, action });
      setDecideError(null);
      try {
        const resp = action === "decline"
          ? await declineItem(item.findingId, (payload as string) || undefined)
          : await approveItem(
              item.findingId,
              (action === "override" || (action === "approve" && typeof payload === "object" && payload !== null))
                ? (payload as Record<string, unknown>)
                : undefined,
            );
        setUpdatedItems((prev) => new Map(prev).set(item.findingId, resp.item));
        setDeclining(null);
        setDeclineReason("");
        setOverriding(null);
        setMovePicking(null);
      } catch (err: unknown) {
        setDecideError(err instanceof QueueApiError ? errorSentence(err.code, err.status) : "The request didn't go through. Try again.");
      } finally {
        setBusy(null);
      }
    },
    [],
  );

  /** Ground-and-book: called from GroundBookDialog's confirm button. Sends bookService=true. */
  const decideGroundAndBook = useCallback(async (item: QueueItem) => {
    setBusy({ findingId: item.findingId, action: "approve" });
    setDecideError(null);
    setGroundBookPicking(null);
    try {
      const resp = await approveGroundAndBook(item.findingId);
      setUpdatedItems((prev) => new Map(prev).set(item.findingId, resp.item));
      if (resp.booking) {
        setBookingOutcomes((prev) => new Map(prev).set(item.findingId, resp.booking!));
        applyBookingItem(resp.booking);
      }
    } catch (err: unknown) {
      setDecideError(err instanceof QueueApiError ? errorSentence(err.code, err.status) : "The request didn't go through. Try again.");
    } finally {
      setBusy(null);
    }
  }, [applyBookingItem]);

  // ── view=page derived values (C2) ────────────────────────────────────────────
  // True when the current data is a paged response (view=page was requested and the
  // server confirmed it). When false, the full-view rendering path is used.
  // Defined here — before the client-side group memos — so those memos can gate on it.
  // FC3 Critical: in paged mode the server has already done all grouping; the
  // client-side group-id sets must be empty so no individual row's Approve is hidden.
  const isPagedDisplay =
    usePagedView &&
    fetchState.status === "ok" &&
    (fetchState.data as { view?: string }).view === "page";

  // ── Fleet-health groups (T2.2) ────────────────────────────────────────────────
  // Pending fleet-health items sharing (faultCodes, locationId, severity, actionKind)
  // collapse into one group card above the table. Grouped items are removed from allItems
  // so they do not appear as individual table rows.
  //
  // Grouping key: faultCodes\0locationId\0severity\0actionKind (the server's
  // `_compute_page_groups` key; actionKind stays last, the paged branch below pops it)
  //   faultCodes: sorted deduped list derived from parameters by `fleetHealthFaultCodes`
  //               (live AVX ground_vehicle carries parameters.fault_codes; booking carries
  //               parameters.needs[].need_id "fault:<code>"). Legacy fault_code/faultCode
  //               singular is the last fallback for pre-fix test fixtures.
  //   severity:   so one card never mixes a stop-driving item with attention or soon ones
  //               (its title is the first member's headline; issue
  //               2026-11-07-fi-booking-groups-mix-severities).
  //   The pre-fix rule read parameters.fault_code / faultCode only; live items never
  //   set it, so every item collapsed under the empty-string segment and mixed distinct
  //   faults into one group (issue 2026-11-02-fi-fleet-health-groups-merge-faults).
  // Groups of 1 are NOT grouped (same rule as RecallGroupApprove).
  // In paged mode: return empty — the server already grouped; no individual row should
  // be filtered out by a client-side groupedId set (FC3 Critical fix, suggestion).
  const { fleetHealthGroups, fleetHealthGroupedIds } = useMemo(() => {
    if (isPagedDisplay) return { fleetHealthGroups: [], fleetHealthGroupedIds: new Set<string>() };
    const fetchedItems = fetchState.status === "ok" ? fetchState.data.items : [];
    const map = new Map<string, QueueItem[]>();
    for (const item of fetchedItems) {
      if (item.queueStatus !== "pending" || item.feature !== "fleet-health") continue;
      if (!item.recommendedAction) continue;
      const params = item.recommendedAction.parameters;
      const codes = fleetHealthFaultCodes(params);  // sorted deduped list; may be []
      const codesStr = codes.join("|");
      const locationId = String(params?.locationId ?? params?.location_id ?? params?.dealer_id ?? "");
      const actionKind = item.recommendedAction.actionKind;
      const severity = typeof item.severity === "string" ? item.severity : "";
      const key = `${codesStr}\0${locationId}\0${severity}\0${actionKind}`;
      const arr = map.get(key) ?? [];
      arr.push(item);
      map.set(key, arr);
    }
    const groups: { key: string; items: QueueItem[] }[] = [];
    const ids = new Set<string>();
    for (const [key, arr] of map) {
      if (arr.length < 2) continue;
      groups.push({ key, items: arr });
      arr.forEach((i) => ids.add(i.findingId));
    }
    return { fleetHealthGroups: groups, fleetHealthGroupedIds: ids };
  }, [isPagedDisplay, fetchState]);

  const allItems = useMemo(() => {
    // In paged mode: no client-side collection needed; pagedItems handles the display.
    // Returning [] keeps useCollection fast and ensures fleetHealthGroupedIds (also
    // empty in paged mode) doesn't falsely filter any row. (FC3 Critical suggestion.)
    if (isPagedDisplay) return [];
    const raw = fetchState.status === "ok" ? fetchState.data.items : [];
    const merged = raw.map((item) => updatedItems.get(item.findingId) ?? item);
    // Deduplicate recall items: for each (vin, campaign_id, item, slot), keep only the
    // newest attempt. Earlier attempts stay reachable in the activity feed (G3-23b).
    const seen = new Map<string, { attempt: number; findingId: string }>();
    const deduped: typeof merged = [];
    for (const item of merged) {
      const ev = item.evidence.find((e) => e.kind === "recall.item");
      if (ev && typeof ev.value === "object" && ev.value) {
        const v = ev.value as Record<string, unknown>;
        if (typeof v.campaign_id === "string" && typeof v.item === "string") {
          const deKey = `${item.vin ?? ""}\0${v.campaign_id}\0${v.item}\0${v.slot ?? ""}`;
          const attempt = typeof v.attempt === "number" ? v.attempt : 0;
          const prev = seen.get(deKey);
          if (prev && prev.attempt >= attempt) continue; // older; skip
          if (prev) {
            const idx = deduped.findIndex((i) => i.findingId === prev.findingId);
            if (idx >= 0) deduped.splice(idx, 1);
          }
          seen.set(deKey, { attempt, findingId: item.findingId });
        }
      }
      deduped.push(item);
    }
    // Apply the Status Select + VIN substring filter (both client-side) to the
    // deduplicated list, before sort. Each filter is independent: a cleared one is a no-op.
    // issues/2026-10-09-fi-cost-queue-defects/.
    const q = vinQuery.trim().toLowerCase();
    const filtered = deduped.filter((item) => {
      // Fleet-health grouped items are rendered via FleetHealthGroupCard above the
      // table; do not show them as individual rows. (spec 2026-10-26 § Group 2 T2.2)
      if (item.feature === "fleet-health" && fleetHealthGroupedIds.has(item.findingId)) return false;
      if (statusFilter !== "all") {
        if (statusFilter === "pending" && !isAwaitingDecision(item)) return false;
        // "Carried out" groups approved/overridden/auto_approved/executed as a
        // single reader-friendly bucket, matching STATUS_LABELS. "Declined" is
        // either queueStatus=rejected (a decline) or decision=declined.
        if (statusFilter === "executed") {
          const EXE = new Set(["approved", "overridden", "auto_approved", "executed"]);
          if (!EXE.has(item.queueStatus)) return false;
        }
        if (statusFilter === "rejected") {
          const DEC = new Set(["rejected", "refused", "cancelled", "expired"]);
          const declinedByAct = item.decision?.decision === "declined";
          if (!DEC.has(item.queueStatus) && !declinedByAct) return false;
        }
      }
      if (q && !(item.vin ?? "").toLowerCase().includes(q)) return false;
      return true;
    });
    // Waiting items first, then newest first.
    return [...filtered].sort((a, b) =>
      Number(isAwaitingDecision(b)) - Number(isAwaitingDecision(a))
      || (b.computedAt ?? "").localeCompare(a.computedAt ?? ""));
  }, [isPagedDisplay, fetchState, updatedItems, statusFilter, vinQuery, fleetHealthGroupedIds]);

  // Recall groups are computed from the original FETCHED items, not from allItems, so
  // group membership stays stable after partial approval: a 2-member group stays visible
  // even when one member succeeds (and drops out of "pending") while the other failed.
  const { recallGroups, groupedIds } = useMemo(() => {
    // In paged mode: empty — server groups already handled (FC3 Critical suggestion).
    if (isPagedDisplay) return { recallGroups: [], groupedIds: new Set<string>() };
    const fetchedItems = fetchState.status === "ok" ? fetchState.data.items : [];
    const map = new Map<string, QueueItem[]>();
    for (const item of fetchedItems) {
      if (item.queueStatus !== "pending" || item.recommendedAction?.actionKind !== "book_recall_service") continue;
      const ev = item.evidence.find((e) => e.kind === "recall.item");
      if (!ev || typeof ev.value !== "object" || !ev.value) continue;
      const v = ev.value as Record<string, unknown>;
      if (typeof v.campaign_id !== "string" || typeof v.item !== "string") continue;
      const key = `${v.campaign_id}\0${v.item}\0${v.slot ?? ""}`;
      const arr = map.get(key) ?? []; arr.push(item); map.set(key, arr);
    }
    const groups: { key: string; label: string; items: QueueItem[] }[] = [];
    const ids = new Set<string>();
    for (const [key, arr] of map) {
      if (arr.length < 2) continue;
      const [cid, itm] = key.split("\0", 2);
      const sorted = [...arr].sort((a, b) => {
        const av = (a.evidence.find((e) => e.kind === "recall.item")?.value as Record<string, unknown> | undefined);
        const bv = (b.evidence.find((e) => e.kind === "recall.item")?.value as Record<string, unknown> | undefined);
        return Number(bv?.attempt ?? 0) - Number(av?.attempt ?? 0);
      });
      groups.push({ key, label: `${cid} — ${itm}`, items: sorted });
      arr.forEach((i) => ids.add(i.findingId));
    }
    return { recallGroups: groups, groupedIds: ids };
  }, [isPagedDisplay, allItems]);

  // ── Move location pairs (card-pair rule G7E-D9) ────────────────────────────
  // Two live pending rebalancing items for the same (from, to) move pair, or the
  // same gap locationId, in different forecast weeks → one pair card above the table.
  // Computed from the FETCHED items (stable group membership across approvals).
  const { movePairs, movePairIds } = useMemo(() => {
    // In paged mode: empty — server groups already handled (FC3 Critical suggestion).
    if (isPagedDisplay) return { movePairs: [], movePairIds: new Set<string>() };
    const fetchedItems = fetchState.status === "ok" ? fetchState.data.items : [];
    const byMoveLoc = new Map<string, QueueItem[]>();
    const byGapLoc = new Map<string, QueueItem[]>();
    for (const item of fetchedItems) {
      if (item.queueStatus !== "pending" || item.feature !== "rebalancing") continue;
      if (
        item.findingKind === "fleet.rebalance.move" &&
        item.location && "fromLocationId" in item.location
      ) {
        const k = `${item.location.fromLocationId}\u0000${item.location.toLocationId}`;
        byMoveLoc.set(k, [...(byMoveLoc.get(k) ?? []), item]);
      } else if (
        item.findingKind === "fleet.rebalance.gap" &&
        item.location && "locationId" in item.location
      ) {
        const k = item.location.locationId;
        byGapLoc.set(k, [...(byGapLoc.get(k) ?? []), item]);
      }
    }
    const pairs: { key: string; label: string; items: QueueItem[] }[] = [];
    const ids = new Set<string>();
    for (const [, arr] of [...byMoveLoc, ...byGapLoc]) {
      if (arr.length < 2) continue;
      const first = arr[0];
      const loc = first.location;
      const label = loc && "fromLocationId" in loc
        ? `${loc.fromLocationId} → ${loc.toLocationId}`
        : loc && "locationId" in loc
          ? loc.locationId
          : first.headline;
      pairs.push({ key: first.findingId, label, items: arr });
      arr.forEach((i) => ids.add(i.findingId));
    }
    return { movePairs: pairs, movePairIds: ids };
  }, [isPagedDisplay, fetchState]);

  const { items, paginationProps, collectionProps } = useCollection(allItems, { pagination: { pageSize: PAGE_SIZE } });

  // In paged mode, items come from the server (already sorted/filtered/deduped).
  // Decision 7: no client-side re-filter — a row decided in-place stays visible until
  // the next fetch regardless of the current status filter.
  const pagedItems = useMemo(() => {
    if (!isPagedDisplay) return [];
    const raw = fetchState.status === "ok" ? fetchState.data.items : [];
    return raw.map((item) => updatedItems.get(item.findingId) ?? item);
  }, [isPagedDisplay, fetchState, updatedItems]);

  // Counter: itemsTotal from server in paged mode, allItems.length in full mode.
  const itemsTotal = isPagedDisplay
    ? ((fetchState.data as { itemsTotal?: number }).itemsTotal ?? pagedItems.length)
    : allItems.length;

  // The current query and page's failed read, if any (P3i). Only in paged display: a failed
  // read with no answer yet for this query renders the shell table instead.
  const currentPageError =
    isPagedDisplay && pageError && pageError.key === queryKey && pageError.pageIdx === currentPageIdx
      ? pageError
      : null;

  // Group cards visible only under "All" or "Waiting" (decision 4).
  const showGroupCards = statusFilter === "all" || statusFilter === "pending";

  // Server-side groups from page 1, client-side filtered by the debounced VIN query.
  // Decision 4: only show groups with at least one member VIN containing the query.
  // FC4 item 2: cards read panel decisions on every render; serverGroups is used here
  // to filter by VIN and to compute hasRecallGroup (PB1).
  const visibleServerGroups = useMemo((): QueueGroup[] => {
    if (!isPagedDisplay || !serverGroups || !showGroupCards) return [];
    const pool = groupFilter
      ? serverGroups.filter((g) => groupToken(g.groupType, pageGroupKey(g)) === groupFilter)
      : serverGroups;
    const vq = vinDebounced.toLowerCase();
    if (!vq) return pool;
    return pool.filter((g) => {
      const members = (g as { members: Array<{ vin?: string | null }> }).members ?? [];
      return members.some((m) => (m.vin ?? "").toLowerCase().includes(vq));
    });
  }, [isPagedDisplay, serverGroups, showGroupCards, vinDebounced, groupFilter]);

  // FC4 vin-empty suggestion: count only groups with at least one undecided member,
  // so a fully-decided group doesn't suppress the "No recommendations" state.
  const visibleGroupsWithUndecided = useMemo(
    () =>
      visibleServerGroups.filter((g) => {
        const ids = (g as { memberIds?: string[] }).memberIds ?? [];
        return ids.some((id) => {
          const d = groupDecisions.get(id);
          return !d || d.status !== "done";
        });
      }),
    [visibleServerGroups, groupDecisions],
  );

  // Number of pages in the cursor stack; drives Cloudscape Pagination pagesCount.
  const pagedPagesCount = currentCursors.length;

  // FC4: call useDealerOptions once at panel level, enabled when page-1 groups have a
  // recall group. Using serverGroups (persists across page loads, stable during loading)
  // instead of visibleServerGroups (empty during loading → PB1 dealer hook flicker fix).
  const hasRecallGroup = serverGroups?.some((g) => g.groupType === "recall_booking") ?? false;
  const { options: dealerOptions } = useDealerOptions(hasRecallGroup);

  // The Status and VIN filters: one element for the loaded table and the loading one, so the
  // controls are drawn (and usable) before the first answer arrives.
  const queueFilter = (
    <SpaceBetween direction="horizontal" size="s">
      <Select
        data-testid="queue-status-filter"
        selectedOption={{
          value: statusFilter,
          label:
            statusFilter === "all" ? "All statuses"
            : statusFilter === "pending" ? "Waiting"
            : statusFilter === "executed" ? "Carried out"
            : "Declined",
        }}
        onChange={({ detail }) => {
          const val = (detail.selectedOption.value as typeof statusFilter) ?? "all";
          setStatusFilter(val);
          // FC4: no cursor reset needed — queryKey change handles it automatically.
        }}
        options={[
          { value: "all", label: "All statuses" },
          { value: "pending", label: "Waiting" },
          { value: "executed", label: "Carried out" },
          { value: "rejected", label: "Declined" },
        ]}
        placeholder="Filter by status"
      />
      <Input
        data-testid="queue-vin-filter"
        type="search"
        value={vinQuery}
        onChange={({ detail }) => setVinQuery(detail.value)}
        placeholder="Search VIN"
        ariaLabel="Search VIN"
      />
    </SpaceBetween>
  );

  const rulesSection = (
    <ExpandableSection headerText="Auto-approval rules" defaultExpanded={false} variant="container">
      <AutoApprovalRules />
    </ExpandableSection>
  );

  // The sentence and Retry shown inside the table body when a read failed or answered
  // `unavailable` (P3i). The test ids are the ones the panel's error lines always had.
  const inlineError = (testId: "queue-error" | "queue-unavailable", text: React.ReactNode) => (
    <SpaceBetween size="s">
      <Box data-testid={testId} textAlign="center" color="text-status-error">
        {text}
      </Box>
      <Box textAlign="center">
        <Button data-testid="queue-retry" onClick={retry}>Retry</Button>
      </Box>
    </SpaceBetween>
  );

  // Before an answer for this query: the table with its header, filters and columns, and
  // either the Table's own loading state (user, 2026-10-29: the container first, then the
  // loading in the table, not a line above the auto-approval rules) or a failed read's
  // sentence with Retry in its body (P3i), so the filters stay usable.
  const shellTable = (
    state: { kind: "loading" } | { kind: "failed"; testId: "queue-error" | "queue-unavailable"; text: React.ReactNode },
  ) => (
    <SpaceBetween size="l">
      <Table
        data-testid={state.kind === "loading" ? "queue-loading" : "queue-failed"}
        items={[]}
        loading={state.kind === "loading"}
        loadingText="Loading recommendations"
        empty={state.kind === "failed" ? inlineError(state.testId, state.text) : undefined}
        variant="container"
        wrapLines
        header={<Header>Recommendations</Header>}
        filter={queueFilter}
        columnDefinitions={[
          { id: "item", header: COLUMN_HEADERS.item, minWidth: 320, cell: () => null },
          { id: "action", header: COLUMN_HEADERS.action, cell: () => null },
          { id: "status", header: COLUMN_HEADERS.status, cell: () => null },
          ...(canWrite ? [{ id: "actions", header: COLUMN_HEADERS.actions, minWidth: 200, cell: () => null }] : []),
        ]}
      />
      {rulesSection}
    </SpaceBetween>
  );

  const message = (testId: string, text: React.ReactNode, tone: "info" | "warning" | "error" = "info") => (
    <SpaceBetween size="l">
      <Box data-testid={testId} textAlign="center" padding="xl" color={tone === "error" ? "text-status-error" : "text-body-secondary"}>
        {text}
      </Box>
      {rulesSection}
    </SpaceBetween>
  );

  if (fetchState.status === "loading") return shellTable({ kind: "loading" });
  if (fetchState.status === "error") return shellTable({ kind: "failed", testId: "queue-error", text: fetchState.message });

  const { data } = fetchState;
  const agentLines = (
    <div data-testid="queue-agent-runs">
      {data.agents.map((a) => (
        <Box key={a.agentId} fontSize="body-s" color={a.stale ? "text-status-warning" : "text-body-secondary"}>
          {agentRunLine(a)}
        </Box>
      ))}
    </div>
  );

  if (data.queueState === "no_fleets") return message("queue-no-fleets", "No fleets are assigned to your account.");
  if (data.queueState === "unavailable") {
    return shellTable({ kind: "failed", testId: "queue-unavailable", text: unavailableSentence(data.reason) });
  }
  if (data.queueState === "agent_never_ran") {
    const labels = data.agents.filter((a) => a.state === "never_ran").map((a) => a.label);
    return (
      <SpaceBetween size="l">
        <Box data-testid="queue-never-ran" textAlign="center" padding="xl" color="text-body-secondary">
          {`${namesHave(labels)} not run yet, so this queue can't say there is nothing to do.`}
        </Box>
        {agentLines}
        {rulesSection}
      </SpaceBetween>
    );
  }
  if (data.queueState === "empty") {
    return (
      <SpaceBetween size="l">
        <Box data-testid="queue-empty" textAlign="center" padding="xl" color="text-body-secondary">
          {`Nothing to decide, as of ${fmtWhen(data.asOf)}.`}
        </Box>
        {agentLines}
        {rulesSection}
      </SpaceBetween>
    );
  }

  const actionsColumn = canWrite
    ? [{
        id: "actions",
        header: COLUMN_HEADERS.actions,
        minWidth: 200,
        cell: (item: QueueItem) => {
          if (item.informational || !item.recommendedAction) {
            return <Box fontSize="body-s" color="text-body-secondary">Informational: nothing to approve</Box>;
          }
          const decided = decidedBySentence(item.decision);
          if (decided || item.queueStatus !== "pending") {
            const booking = bookingOutcomes.get(item.findingId);
            const bookingLine = booking
              ? bookingOutcomeLine(booking, wasGrounded(item.queueStatus, booking), item.pairedBooking?.dealerId ?? null)
              : null;
            return (
              <SpaceBetween size="xxs">
                <Box fontSize="body-s" color="text-body-secondary">{decided ?? "Closed"}</Box>
                {bookingLine && (
                  <Box fontSize="body-s" data-testid={`booking-outcome-${item.findingId}`}>{bookingLine}</Box>
                )}
              </SpaceBetween>
            );
          }
          if (groupedIds.has(item.findingId)) return null;
          if (fleetHealthGroupedIds.has(item.findingId)) return null;
          if (movePairIds.has(item.findingId)) return null;
          const isBusy = busy?.findingId === item.findingId;
          if (declining === item.findingId) {
            return (
              <SpaceBetween size="xs">
                <Input
                  data-testid={`decline-reason-${item.findingId}`}
                  placeholder="Reason (optional, up to 500 characters)"
                  value={declineReason}
                  onChange={({ detail }) => setDeclineReason(detail.value.slice(0, 500))}
                />
                <SpaceBetween size="xs" direction="horizontal">
                  <Button variant="primary" loading={isBusy && busy?.action === "decline"} disabled={!!busy}
                    onClick={() => decide(item, "decline", declineReason)}>Confirm decline</Button>
                  <Button disabled={!!busy} onClick={() => { setDeclining(null); setDeclineReason(""); }}>Cancel</Button>
                </SpaceBetween>
              </SpaceBetween>
            );
          }
          const hasParameters = Object.keys(item.recommendedAction.parameters ?? {}).length > 0;
          const isRecallService = item.recommendedAction.actionKind === "book_recall_service";
          const isMoveVehicles = item.recommendedAction.actionKind === "move_vehicles";
          // move_vehicles: show the vehicle picker so the operator can drop VINs.
          if (isMoveVehicles && movePicking === item.findingId) {
            return (
              <MoveVehiclesPicker
                vins={(item.recommendedAction.parameters?.vehicle_vins as string[] | undefined) ?? []}
                busy={isBusy}
                onConfirm={(vins) => {
                  setMovePicking(null);
                  void decide(item, "approve", { vehicle_vins: vins });
                }}
                onCancel={() => setMovePicking(null)}
              />
            );
          }
          // Every recall booking gets the rooftop picker (spec D15), preselecting the
          // agent's rooftop when the roster has it; the operator can still change it.
          // A fleet-health booking with no rooftop assigned yet (dealer_id: null) also
          // needs the picker — AVX records the chosen dealer_id as the override (G7-D17).
          const isFleetServiceNullDealer =
            item.recommendedAction.actionKind === "book_fleet_service" &&
            (item.recommendedAction.parameters as Record<string, unknown> | undefined)
              ?.dealer_id === null;
          const needsDealerPick = isRecallService || isFleetServiceNullDealer;
          const suggestedDealer = (item.recommendedAction.parameters as Record<string, unknown> | undefined)?.dealer_id;
          if (needsDealerPick && recallPicking?.findingId === item.findingId) {
            return (
              <RecallDealerPicker
                busy={isBusy}
                initialDealerId={typeof suggestedDealer === "string" ? suggestedDealer : undefined}
                onConfirm={(dealerId) => {
                  setRecallPicking(null);
                  decide(item, "override", { dealer_id: dealerId });
                }}
                onCancel={() => setRecallPicking(null)}
              />
            );
          }
          return (
            <SpaceBetween size="xs" direction="horizontal">
              <Button variant="primary" loading={isBusy && busy?.action === "approve"} disabled={!!busy}
                onClick={() =>
                  wantsGroundAndBook(item) ? setGroundBookPicking(item)
                  : isMoveVehicles ? setMovePicking(item.findingId)
                  : needsDealerPick ? setRecallPicking(item)
                  : decide(item, "approve")}>Approve</Button>
              {hasParameters && !needsDealerPick && !isMoveVehicles && !wantsGroundAndBook(item) && (
                <Button disabled={!!busy} onClick={() => setOverriding(item)}>Approve with changes</Button>
              )}
              <Button disabled={!!busy} onClick={() => { setDeclining(item.findingId); setDeclineReason(""); }}>Decline</Button>
            </SpaceBetween>
          );
        },
      }]
    : [];

  return (
    <SpaceBetween size="l">
      {decideError && (
        <Alert type="error" dismissible onDismiss={() => setDecideError(null)}>{decideError}</Alert>
      )}
      {groundBookPicking && (
        <GroundBookDialog
          item={groundBookPicking}
          busy={busy?.findingId === groundBookPicking.findingId}
          onCancel={() => setGroundBookPicking(null)}
          onConfirm={() => void decideGroundAndBook(groundBookPicking)}
        />
      )}
      {isPagedDisplay && groupFilter && (
        <Alert
          type="info"
          data-testid="queue-group-filter"
          action={
            <Button data-testid="queue-group-filter-clear" onClick={() => setGroupFilter("")}>
              Show all recommendations
            </Button>
          }
        >
          {!showGroupCards
            ? "Showing one group from the overview. Choose All or Waiting in Status to see it."
            : serverGroups && visibleServerGroups.length === 0
              ? (vinDebounced
                ? `No vehicle in that group from the overview matches VIN ${vinDebounced}.`
                : "That group from the overview has nothing waiting now.")
              : "Showing one group from the overview."}
        </Alert>
      )}
      {/* view=page server-side group cards (C2, decision 5-6). */}
      {isPagedDisplay && showGroupCards && visibleServerGroups.map((g) => {
        if (g.groupType === "recall_booking") {
          return (
            <RecallServerGroupCard
              key={`${g.campaignId}-${g.dealerId ?? "null"}`}
              group={g as RecallBookingGroup}
              canWrite={canWrite}
              dealerOptions={dealerOptions}
              groupDecisions={groupDecisions}
              onMemberRunning={onMemberRunning}
              onMemberDone={onMemberDone}
              onMemberError={onMemberError}
            />
          );
        }
        if (g.groupType === "fleet_health") {
          const fhg = g as FleetHealthGroup;
          // Reconstruct minimal QueueItem stubs for FleetHealthGroupCard from server members.
          const stubItems: QueueItem[] = fhg.members.map((m) => ({
            findingId: m.findingId,
            agentId: null,
            findingKind: "fleet.health",
            feature: "fleet-health" as const,
            severity: null,
            confidence: null,
            headline: m.headline,
            detail: null,
            computedAt: null,
            expiresAt: null,
            agentVersion: null,
            vin: m.vin,
            location: null,
            recommendedAction: (m.pairedBooking != null && m.actionKind != null) ? {
              actionKind: m.actionKind,
              targetSystem: "cms",
              parameters: {},
              estimatedValueUsd: null,
              estimatedValueBasis: null,
            } : null,
            informational: false,
            autoApprovable: false,
            operatorRequiredReason: null,
            disclosureTxt: null,
            evidence: [],
            evidenceTotal: 0,
            queueStatus: "pending" as const,
            statusReason: null,
            errorStatus: null,
            decision: null,
            pairedBooking: m.pairedBooking,
          }));
          return (
            <FleetHealthGroupCard
              key={fhg.key}
              items={stubItems}
              canWrite={canWrite}
              serverDisclosures={fhg.disclosureTxt}
              onUpdated={onMemberDone}
              groupDecisions={groupDecisions}
              bookingOutcomes={bookingOutcomes}
              onMemberRunning={onMemberRunning}
              onMemberDone={onMemberDone}
              onMemberError={onMemberError}
              groupActionKind={fhg.key.split("\0").pop() || undefined}
              faultCodes={Array.isArray(fhg.faultCodes) ? fhg.faultCodes : undefined}
            />
          );
        }
        // move_pair groups from server: use existing MoveLocationPairCard with reconstructed stubs.
        if (g.groupType === "move_pair") {
          const mpg = g as import("./actionQueueApi").MovePairGroup;
          const stubItems: QueueItem[] = mpg.members.map((m) => ({
            findingId: m.findingId,
            agentId: null,
            findingKind: m.location && "fromLocationId" in m.location ? "fleet.rebalance.move" : "fleet.rebalance.gap",
            feature: "rebalancing" as const,
            severity: null,
            confidence: m.confidence,
            headline: m.headline,
            detail: null,
            computedAt: m.computedAt,
            expiresAt: null,
            agentVersion: null,
            vin: m.vin,
            location: m.location,
            recommendedAction: m.recommendedAction,
            informational: m.informational,
            autoApprovable: false,
            operatorRequiredReason: null,
            disclosureTxt: null,
            evidence: [],
            evidenceTotal: 0,
            queueStatus: "pending" as const,
            statusReason: null,
            errorStatus: null,
            decision: null,
          }));
          // Derive pairLabel from the first member's location (decision F4).
          const firstLoc = mpg.members[0]?.location;
          const pairLabel =
            firstLoc && "fromLocationId" in firstLoc
              ? `${firstLoc.fromLocationId} → ${firstLoc.toLocationId}`
              : firstLoc && "locationId" in firstLoc
                ? firstLoc.locationId
                : mpg.members[0]?.headline ?? mpg.key;
          return (
            <MoveLocationPairCard
              key={mpg.key}
              items={stubItems}
              pairLabel={pairLabel}
              canWrite={canWrite}
              onUpdated={onMemberDone}
              groupDecisions={groupDecisions}
              onMemberRunning={onMemberRunning}
              onMemberDone={onMemberDone}
              onMemberError={onMemberError}
            />
          );
        }
        return null;
      })}
      {/* view=full group cards (existing path; only rendered when NOT in paged display mode). */}
      {!isPagedDisplay && canWrite && recallGroups.map((g) => (
        <RecallGroupApprove key={g.key} items={g.items} groupLabel={g.label}
          onApproved={(id, updated) => setUpdatedItems((prev) => new Map(prev).set(id, updated))} />
      ))}
      {/* Fleet-health group cards (T2.2): visible to all callers; write controls inside are
          gated by canWrite. Grouped items are excluded from the table below (filtered in
          allItems useMemo so no individual row appears for a grouped item). */}
      {!isPagedDisplay && fleetHealthGroups.map((g) => (
        <FleetHealthGroupCard
          key={g.key}
          items={g.items}
          canWrite={canWrite}
          onUpdated={(id, updated) => setUpdatedItems((prev) => new Map(prev).set(id, updated))}
          faultCodes={fleetHealthFaultCodes(g.items[0]?.recommendedAction?.parameters)}
        />
      ))}
      {/* Move location pair cards: shown for all callers (canWrite controls the approve buttons inside). */}
      {!isPagedDisplay && movePairs.map((p) => (
        <MoveLocationPairCard
          key={p.key}
          items={p.items}
          pairLabel={p.label}
          canWrite={canWrite}
          onUpdated={(id, updated) => setUpdatedItems((prev) => new Map(prev).set(id, updated))}
        />
      ))}
      {data.neverRan.length > 0 && (
        <Alert type="info" data-testid="queue-partial">
          {`${namesHave(data.agents.filter((a) => data.neverRan.includes(a.agentId)).map((a) => a.label))} not run yet, `
            + "so this list may not be complete."}
        </Alert>
      )}
      <Table
        {...collectionProps}
        // A page turn shows the Table's own loading state (Cloudscape renders no rows while
        // `loading`); the filters and page control stay (user, 2026-10-29, replacing cycle 3
        // W2's notice above the table). In-place row results live in updatedItems and come
        // back with their rows.
        items={currentPageError ? [] : isPagedDisplay ? (groupFilter ? [] : pagedItems) : items}
        loading={isPagedDisplay && pageFetching}
        loadingText={`Loading page ${currentPageIdx + 1}`}
        variant="container"
        wrapLines
        trackBy="findingId"
        empty={
          // A same-key page read that failed or answered `unavailable` (P3i): its sentence
          // and Retry in the table body; header, filters and page control stay.
          currentPageError
            ? inlineError(currentPageError.kind === "unavailable" ? "queue-unavailable" : "queue-error", currentPageError.message)
          // view=page: empty state when itemsTotal=0 AND no group card is visible (decision 4).
          // view=full: empty state when VIN query is active and no items match.
          : isPagedDisplay && groupFilter
            ? <Box textAlign="center" color="text-body-secondary" padding="s" data-testid="queue-group-only">Only the group from the overview is shown.</Box>
          : isPagedDisplay
            ? (vinDebounced && itemsTotal === 0 && visibleGroupsWithUndecided.length === 0
              ? (
                <SpaceBetween size="s">
                  <Box
                    textAlign="center"
                    color="text-body-secondary"
                    padding="s"
                    data-testid="queue-vin-empty"
                  >
                    {`No recommendations found for VIN ${vinDebounced}.`}
                  </Box>
                  {selectedFleetId !== ALL_FLEETS_ID && (
                    <Box textAlign="center">
                      <Button
                        data-testid="queue-clear-fleet-filter"
                        onClick={() => setSelectedFleetId(ALL_FLEETS_ID)}
                      >
                        Clear fleet filter
                      </Button>
                    </Box>
                  )}
                </SpaceBetween>
              )
              : undefined)
            : (vinQuery.trim().length >= 3 && allItems.length === 0
              ? (
                <SpaceBetween size="s">
                  <Box
                    textAlign="center"
                    color="text-body-secondary"
                    padding="s"
                    data-testid="queue-vin-empty"
                  >
                    {`No recommendations found for VIN ${vinQuery.trim()}.`}
                  </Box>
                  {selectedFleetId !== ALL_FLEETS_ID && (
                    <Box textAlign="center">
                      <Button
                        data-testid="queue-clear-fleet-filter"
                        onClick={() => setSelectedFleetId(ALL_FLEETS_ID)}
                      >
                        Clear fleet filter
                      </Button>
                    </Box>
                  )}
                </SpaceBetween>
              )
              : collectionProps.empty)
        }
        header={
          <Header
            counter={`(${itemsTotal})`}
            description={<span data-testid="queue-as-of">{`As of ${fmtWhen(data.asOf)}`}</span>}
          >
            Recommendations
          </Header>
        }
        filter={queueFilter}
        pagination={
          isPagedDisplay && groupFilter
            ? undefined
          : isPagedDisplay
            ? (
              <Pagination
                currentPageIndex={currentPageIdx + 1}
                pagesCount={pagedPagesCount}
                openEnd={!currentEndReached}
                ariaLabels={{
                  nextPageLabel: "Next page",
                  previousPageLabel: "Previous page",
                  pageLabel: (n) => `Page ${n}`,
                }}
                onChange={({ detail }) => {
                  const newIdx = detail.currentPageIndex - 1;
                  if (newIdx === currentPageIdx || newIdx < 0 || newIdx >= currentCursors.length) return;
                  setPagedState((prev) =>
                    prev.key === queryKey
                      ? { ...prev, pageIdx: newIdx }
                      : prev, // stale; ignore
                  );
                }}
              />
            )
            : <Pagination {...paginationProps} />
        }
        columnDefinitions={[
          {
            id: "item",
            header: COLUMN_HEADERS.item,
            minWidth: 320,
            cell: (item: QueueItem) => (
              <SpaceBetween size="xxxs">
                <Box fontWeight="bold" data-testid={`headline-${item.findingId}`}>{item.headline}</Box>
                {item.detail && item.detail !== item.headline && (
                  <Box fontSize="body-s" color="text-body-secondary">{item.detail}</Box>
                )}
                {item.vin && <Box fontSize="body-s" color="text-body-secondary">{`VIN ${item.vin}`}</Box>}
                {item.location && (
                  <Box fontSize="body-s" color="text-body-secondary">
                    {"locationId" in item.location
                      ? `Location ${item.location.locationId}`
                      : `Move from ${item.location.fromLocationId} to ${item.location.toLocationId}`}
                  </Box>
                )}
                <Box fontSize="body-s" color="text-body-secondary" data-testid={`item-as-of-${item.findingId}`}>
                  {`As of ${fmtWhen(item.computedAt)}${item.confidence ? ` · Confidence: ${item.confidence}` : ""}`}
                </Box>
                <Evidence item={item} />
                {item.disclosureTxt && item.feature === "fleet-health" && (
                  <Alert type="error" data-testid={`queue-directive-${item.findingId}`}>{item.disclosureTxt}</Alert>
                )}
              </SpaceBetween>
            ),
          },
          {
            id: "action",
            header: COLUMN_HEADERS.action,
            minWidth: 180,
            cell: (item: QueueItem) =>
              item.recommendedAction ? (
                <SpaceBetween size="xxxs">
                  <Box>{actionKindLabel(item.recommendedAction.actionKind)}</Box>
                  {/* Cost items: show cause, month, and $X,XXX.XX per month + basis (C3/call 11). */}
                  {item.feature === "cost" ? (
                    <>
                      {item.recommendedAction.parameters?.cause && (
                        <Box fontSize="body-s" color="text-body-secondary" data-testid={`cost-cause-${item.findingId}`}>
                          {`Cause: ${causeLabel(item.recommendedAction.parameters.cause)}`}
                        </Box>
                      )}
                      {item.recommendedAction.parameters?.month && (
                        <Box fontSize="body-s" color="text-body-secondary" data-testid={`cost-month-${item.findingId}`}>
                          {`Month: ${item.recommendedAction.parameters.month as string}`}
                        </Box>
                      )}
                      <Box fontSize="body-s" color="text-body-secondary" data-testid={`cost-saving-${item.findingId}`}>
                        {fmtSavingDisplay(
                          item.recommendedAction.estimatedValueUsd,
                          item.recommendedAction.estimatedValueBasis,
                        )}
                      </Box>
                    </>
                  ) : item.feature === "rebalancing" && item.recommendedAction.actionKind === "move_vehicles" ? (
                    // Move-vehicles columns (G7E-D9): from, to, vehicles, costs, timing.
                    // A missing figure shows "—"; a real 0 still shows "$0.00".
                    (() => {
                      const params = item.recommendedAction.parameters;
                      const loc = item.location && "fromLocationId" in item.location ? item.location : null;
                      const names = loc
                        ? parseMoveLocations(item.headline, loc.fromLocationId, loc.toLocationId)
                        : null;
                      const vins = Array.isArray(params?.vehicle_vins)
                        ? (params.vehicle_vins as string[])
                        : null;
                      const transferCost =
                        typeof params?.transfer_cost_usd === "number"
                          ? (params.transfer_cost_usd as number)
                          : null;
                      const netBenefit = item.recommendedAction.estimatedValueUsd;
                      const revenueImpact =
                        transferCost !== null && netBenefit !== null
                          ? transferCost + netBenefit
                          : null;
                      const forecastWeek =
                        typeof params?.forecast_week === "string" ? (params.forecast_week as string) : null;
                      return (
                        <>
                          {names && (
                            <Box fontSize="body-s" color="text-body-secondary">
                              {`From: ${names.from}`}
                            </Box>
                          )}
                          {names && (
                            <Box fontSize="body-s" color="text-body-secondary">
                              {`To: ${names.to}`}
                            </Box>
                          )}
                          {vins && (
                            <Box fontSize="body-s" color="text-body-secondary">
                              {`Vehicles: ${vins.length}`}
                            </Box>
                          )}
                          <Box
                            fontSize="body-s"
                            color="text-body-secondary"
                            data-testid={`move-transfer-cost-${item.findingId}`}
                          >
                            {`Transfer cost: ${fmtUsd(transferCost)}`}
                          </Box>
                          <Box
                            fontSize="body-s"
                            color="text-body-secondary"
                            data-testid={`move-revenue-impact-${item.findingId}`}
                          >
                            {`Revenue impact: ${fmtUsd(revenueImpact)}`}
                          </Box>
                          <Box
                            fontSize="body-s"
                            color="text-body-secondary"
                            data-testid={`move-net-benefit-${item.findingId}`}
                          >
                            {`Net benefit: ${fmtUsd(netBenefit)}`}
                          </Box>
                          {forecastWeek && (
                            <Box fontSize="body-s" color="text-body-secondary">
                              {`Timing: ${forecastWeek}`}
                            </Box>
                          )}
                        </>
                      );
                    })()
                  ) : (
                    item.recommendedAction.estimatedValueUsd != null && (
                      <Box fontSize="body-s" color="text-body-secondary">
                        {`Est. $${item.recommendedAction.estimatedValueUsd.toLocaleString()}`}
                      </Box>
                    )
                  )}
                  {item.operatorRequiredReason && (
                    <Box fontSize="body-s" color="text-body-secondary" data-testid={`operator-required-${item.findingId}`}>
                      {`Never auto-approved: ${item.operatorRequiredReason}`}
                    </Box>
                  )}
                </SpaceBetween>
              ) : (
                <Box color="text-body-secondary">Informational</Box>
              ),
          },
          {
            id: "status",
            header: COLUMN_HEADERS.status,
            minWidth: 190,
            cell: (item: QueueItem) => {
              const reason = itemStatusReason(item);
              return (
                <SpaceBetween size="xxxs">
                  <StatusIndicator type={item.informational ? "info" : statusIndicatorType(item.queueStatus)}>
                    {/* Pin the label to one line so a short column + wrapLines on the
                        Table can't break "Waiting for a decision" to "Waiting for a
                        decisi/on". issues/2026-10-09-fi-cost-queue-defects/. */}
                    <span style={{ whiteSpace: "nowrap" }}>
                      {item.informational ? "For information" : STATUS_LABELS[item.queueStatus] ?? STATUS_LABELS.unknown}
                    </span>
                  </StatusIndicator>
                  {reason && (
                    <Box data-testid={`status-reason-${item.findingId}`} fontSize="body-s" color="text-body-secondary">
                      {reason}
                    </Box>
                  )}
                  {item.errorStatus != null && (
                    <Box data-testid={`error-status-${item.findingId}`} fontSize="body-s" color="text-body-secondary">
                      {`HTTP ${item.errorStatus}`}
                    </Box>
                  )}
                  {!canWrite && decidedBySentence(item.decision) && (
                    <Box fontSize="body-s" color="text-body-secondary">{decidedBySentence(item.decision)}</Box>
                  )}
                </SpaceBetween>
              );
            },
          },
          ...actionsColumn,
        ]}
      />
      {agentLines}
      {overriding && (
        <OverrideModal
          item={overriding}
          busy={busy?.action === "override"}
          onCancel={() => setOverriding(null)}
          onSubmit={(parameters) => decide(overriding, "override", parameters)}
        />
      )}
      {rulesSection}
    </SpaceBetween>
  );
};


/** The `?group=` token the overview tile's group row link adds, trimmed; "" when absent. */
function initialGroupParam(): string {
  if (typeof window === "undefined") return "";
  return (new URLSearchParams(window.location.search).get("group") ?? "").trim();
}

/** The `?vin=` the overview tile's Recommendation link adds, trimmed; "" when absent. */
function initialVinParam(): string {
  if (typeof window === "undefined") return "";
  return (new URLSearchParams(window.location.search).get("vin") ?? "").trim();
}

export default ActionQueuePanel;
