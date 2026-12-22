// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Spec: .kiro/specs/2026-10-30-fi-queue-tile-approve — T2.2 s2
// Group rows: .kiro/specs/2026-11-02-fi-tile-groups D6 (a group row approves every member).
// Ground-and-book: .kiro/specs/2026-11-02-fi-ground-book-return 4.1b (paired ids use bookService:true).

import React, { useCallback, useMemo, useRef, useState } from "react";
import { Alert, Box, Button, Modal, SpaceBetween, StatusIndicator } from "@cloudscape-design/components";
import type { QueueItem } from "./overviewTypes";
import {
  approveForTile, checkApproved, runTileApprovals, TILE_CONCURRENCY, tileMemberIds,
  type TileApprovalOutcome,
} from "./tileApprove";
import { approveGroundAndBook, type BookingOutcome } from "../action-queue/actionQueueApi";
import { bookingNotMadeSentence, bookingOutcomeLine, groundCarsSentence, groupFaultCodesLine } from "../action-queue/labels";
import { TypedCountConfirm, isCountConfirmed } from "../action-queue/TypedCountConfirm";

export interface TileApproveModalProps {
  visible: boolean;
  /** Snapshot of selected rows taken when the modal was opened. */
  rows: readonly QueueItem[];
  getFleetLabel: (fleet_id: string | null | undefined) => string;
  onCancel: () => void;
  onClose: () => void;
  /** Called once per run (confirm or retry) with each finding id's outcome. */
  onRunComplete: (outcomes: Map<string, TileApprovalOutcome>) => void;
}

/** "1 vehicle" / "n vehicles" for a group row. */
function vehiclesLabel(n: number): string {
  return `${n.toLocaleString()} vehicle${n === 1 ? "" : "s"}`;
}

export const TileApproveModal: React.FC<TileApproveModalProps> = ({
  visible,
  rows,
  getFleetLabel,
  onCancel,
  onClose,
  onRunComplete,
}) => {
  const [outcomes, setOutcomes] = useState<Map<string, TileApprovalOutcome>>(new Map());
  const [hasRun, setHasRun] = useState(false);
  const [running, setRunning] = useState(false);
  // Findings whose call has started in the current run; each shows Approving until its own outcome lands.
  const [started, setStarted] = useState<Set<string>>(new Set());
  // D9d: typed-count gate for > 10 IDs.
  const [typed, setTyped] = useState("");

  /** Every finding the selected rows reach: a group row's members, a single row's own id. */
  const allIds = useMemo(() => rows.flatMap((r) => tileMemberIds(r)), [rows]);

  /** Finding ids with no outcome or a failed outcome (used for Retry). */
  const failedIds = useMemo(
    () => allIds.filter((id) => { const o = outcomes.get(id); return !o || o.status === "failed"; }),
    [allIds, outcomes],
  );

  /** Each distinct non-null disclosure, in first-seen order (a group's own list, verbatim). */
  const disclosures = useMemo(() => {
    const seen = new Set<string>();
    const result: string[] = [];
    for (const r of rows) {
      const texts = r.group ? r.group.disclosures : r.disclosure != null ? [r.disclosure] : [];
      for (const d of texts) {
        if (d != null && !seen.has(d)) { seen.add(d); result.push(d); }
      }
    }
    return result;
  }, [rows]);

  /**
   * Ground-and-book: the set of finding ids that should use approveGroundAndBook.
   * Single rows: r.id when r.paired_booking is present.
   * Group rows: each key in r.group.member_bookings.
   */
  const pairedIds = useMemo(() => {
    const set = new Set<string>();
    for (const r of rows) {
      if (!r.group && r.paired_booking) {
        set.add(r.id);
      } else if (r.group?.member_bookings) {
        for (const id of Object.keys(r.group.member_bookings)) {
          set.add(id);
        }
      }
    }
    return set;
  }, [rows]);

  /**
   * Per-id call function: paired ids use approveGroundAndBook(id).then(checkApproved);
   * all others use approveForTile(id) unchanged (spec 4.1b).
   */
  const callFn = useCallback((id: string): Promise<unknown> => {
    if (pairedIds.has(id)) return approveGroundAndBook(id).then(checkApproved);
    return approveForTile(id);
  }, [pairedIds]);

  // One run at a time: a second click before React re-renders must not approve twice.
  const inFlight = useRef(false);

  const doRun = useCallback(async (idsToRun: string[]) => {
    if (inFlight.current || idsToRun.length === 0) return;
    inFlight.current = true;
    setRunning(true);
    setStarted(new Set());
    let newOutcomes = new Map<string, TileApprovalOutcome>();
    try {
      newOutcomes = await runTileApprovals(idsToRun, callFn, TILE_CONCURRENCY, {
        // A retried finding drops its old error and shows Approving again.
        onRunning: (ids) => {
          setOutcomes((prev) => {
            const next = new Map(prev);
            ids.forEach((id) => next.delete(id));
            return next;
          });
          setStarted((prev) => new Set([...prev, ...ids]));
        },
        // Each result shows as it lands, not when the whole run ends.
        onOutcome: (id, outcome) => setOutcomes((prev) => new Map(prev).set(id, outcome)),
      });
      setOutcomes((prev) => {
        const merged = new Map(prev);
        for (const [id, o] of newOutcomes) merged.set(id, o);
        return merged;
      });
    } finally {
      // Whatever happens, the modal leaves its running state (Close and dismissal come back).
      setHasRun(true);
      setRunning(false);
      inFlight.current = false;
    }
    onRunComplete(newOutcomes);
  }, [onRunComplete, callFn]);

  const handleConfirm = useCallback(() => doRun(allIds), [doRun, allIds]);
  const handleRetry = useCallback(() => doRun(failedIds), [doRun, failedIds]);
  // Closing mid-run would hide results still arriving; the run is short (4 at a time).
  const handleDismiss = () => {
    if (running) return;
    if (!hasRun) onCancel(); else onClose();
  };

  const footer = (
    <Box float="right">
      <SpaceBetween direction="horizontal" size="xs">
        {!hasRun && (
          <Button formAction="none" variant="link" data-testid="aq-approve-cancel" disabled={running} onClick={onCancel}>
            Cancel
          </Button>
        )}
        {!hasRun && (
          <Button formAction="none" variant="primary" data-testid="aq-approve-confirm"
            loading={running}
            disabled={running || !isCountConfirmed(allIds.length, typed)}
            onClick={handleConfirm}>
            Approve {allIds.length}
          </Button>
        )}
        {hasRun && failedIds.length > 0 && (
          <Button formAction="none" data-testid="aq-approve-retry"
            loading={running} onClick={handleRetry}>
            Retry failed ({failedIds.length})
          </Button>
        )}
        {hasRun && (
          <Button formAction="none" variant="primary" data-testid="aq-approve-close" disabled={running} onClick={onClose}>
            Close
          </Button>
        )}
      </SpaceBetween>
    </Box>
  );

  const groupRow = (r: QueueItem) => {
    const g = r.group!;
    const ids = g.member_ids;
    const approved = ids.filter((id) => outcomes.get(id)?.status === "approved").length;
    const failed = ids.filter((id) => outcomes.get(id)?.status === "failed");
    const inProgress = running && ids.some((id) => started.has(id) && !outcomes.has(id));
    const fleets = g.fleet_ids.length > 1 ? `${g.fleet_ids.length} fleets` : getFleetLabel(r.fleet_id);

    // Ground-and-book: paired member counts for before/after summary.
    const mb = g.member_bookings;
    const pairedMemberIds = mb ? Object.keys(mb) : [];
    const G = pairedMemberIds.length;

    // Before approve: willBook count and not-booked reasons.
    const willBookCount = mb ? pairedMemberIds.filter((id) => mb![id]?.willBook === true).length : 0;
    const preReasonCounts = new Map<string, number>();
    if (mb) {
      for (const id of pairedMemberIds) {
        if (!mb![id].willBook) {
          const key = mb![id].reason ?? "";
          preReasonCounts.set(key, (preReasonCounts.get(key) ?? 0) + 1);
        }
      }
    }

    // After approve: booked count and not-booked reasons, over every member outcome that carries a
    // booking (an approved grounding, or a 200 whose grounding was not approved).
    const bookedCount = pairedMemberIds.filter((id) => outcomes.get(id)?.booking?.status === "booked").length;
    const postReasonCounts = new Map<string, number>();
    for (const id of pairedMemberIds) {
      const booking = outcomes.get(id)?.booking;
      if (booking && booking.status !== "booked") {
        const key = booking.reason ?? "";
        postReasonCounts.set(key, (postReasonCounts.get(key) ?? 0) + 1);
      }
    }

    return (
      <div key={r.id} data-testid={`aq-approve-row-${r.id}`}>
        <SpaceBetween size="xxs">
          <div data-testid={`aq-approve-group-count-${r.id}`}>{vehiclesLabel(g.vehicle_count ?? ids.length)}</div>
          <div>{fleets}</div>
          <div>{r.recommendation}</div>
          {/* Which fault codes this row's cars share, when the title doesn't say (issue 2026-11-07). */}
          {(() => {
            const codes = groupFaultCodesLine(g.fault_codes, r.recommendation);
            return codes ? <div data-testid={`aq-approve-group-codes-${r.id}`}>{codes}</div> : null;
          })()}
          {/* Before approve: ground-and-book booking summary */}
          {!hasRun && mb && G > 0 && (
            <SpaceBetween size="xxs">
              <div data-testid={`aq-approve-pre-group-booking-${r.id}`}>
                {groundCarsSentence(G, willBookCount)}
              </div>
              {[...preReasonCounts.entries()].map(([reason, count]) => (
                <div key={reason} data-testid={`aq-approve-pre-group-reason-${r.id}-${reason || "unknown"}`}>
                  {`${count} car${count === 1 ? "" : "s"}: ${bookingNotMadeSentence(reason || null)}`}
                </div>
              ))}
            </SpaceBetween>
          )}
          {inProgress && (
            <StatusIndicator type="loading">{`Approving (${approved + failed.length} of ${ids.length} done)`}</StatusIndicator>
          )}
          {/* The groundings' own outcome always shows; the booking summary sits beside it. */}
          {!inProgress && hasRun && approved === ids.length && (
            <StatusIndicator type="success">{`Approved ${ids.length} of ${ids.length}`}</StatusIndicator>
          )}
          {!inProgress && hasRun && approved < ids.length && (
            <StatusIndicator type={failed.length > 0 ? "error" : "info"}>{`Approved ${approved} of ${ids.length}`}</StatusIndicator>
          )}
          {/* After approve: ground-and-book booking summary */}
          {!inProgress && hasRun && G > 0 && (
            <SpaceBetween size="xxs">
              <div data-testid={`aq-approve-group-booked-${r.id}`}>{`Booked service for ${bookedCount} of ${G}`}</div>
              {[...postReasonCounts.entries()].map(([reason, count]) => (
                <div key={reason} data-testid={`aq-approve-group-not-booked-${r.id}-${reason || "unknown"}`}>
                  {`${count} car${count === 1 ? "" : "s"} not booked: ${bookingNotMadeSentence(reason || null)}`}
                </div>
              ))}
            </SpaceBetween>
          )}
          {failed.map((id) => {
            const o = outcomes.get(id) as { status: "failed"; message: string };
            return (
              <Box key={id} fontSize="body-s" data-testid={`aq-approve-member-failed-${id}`}>
                {`${g.member_vins[id] ?? id}: ${o.message}`}
              </Box>
            );
          })}
        </SpaceBetween>
      </div>
    );
  };

  return (
    <Modal visible={visible} data-testid="aq-approve-modal"
      header={`Approve ${allIds.length} item${allIds.length === 1 ? "" : "s"}`}
      footer={footer} onDismiss={handleDismiss} size="large">
      <SpaceBetween size="m">
        {disclosures.map((txt, i) => (
          <Alert key={i} type="error" data-testid="aq-approve-disclosure">{txt}</Alert>
        ))}
        {/* D9d: typed-count gate for > 10 IDs (before hasRun) */}
        {!hasRun && <TypedCountConfirm count={allIds.length} typed={typed} onChange={setTyped} />}
        {rows.map((r) => {
          if (r.group) return groupRow(r);
          const outcome = outcomes.get(r.id);
          const pb = r.paired_booking;
          return (
            <div key={r.id} data-testid={`aq-approve-row-${r.id}`}>
              <SpaceBetween size="xxs">
                <div>{r.vin ?? "—"}</div>
                <div>{getFleetLabel(r.fleet_id)}</div>
                <div>{r.recommendation}</div>
                {/* Before approve: booking intent from paired_booking */}
                {!hasRun && pb && (
                  <div data-testid={`aq-approve-pre-booking-${r.id}`}>
                    {pb.willBook
                      ? `Service will be booked at ${pb.dealerId}.`
                      : `No booking will be made: ${bookingNotMadeSentence(pb.reason)}`}
                  </div>
                )}
                {running && !outcome && started.has(r.id) && <StatusIndicator type="loading">Approving</StatusIndicator>}
                {/* The grounding's own outcome always shows; the booking line sits under it. */}
                {outcome?.status === "approved" && <StatusIndicator type="success">Approved</StatusIndicator>}
                {outcome?.status === "failed" && <StatusIndicator type="error">{outcome.message}</StatusIndicator>}
                {outcome?.booking && (
                  <Box fontSize="body-s" data-testid={`aq-approve-booking-outcome-${r.id}`}>
                    {/* "grounded" here is tileApprove's `approved` outcome (APPROVED_STATUSES, incl.
                        `stalled`), not labels.ts groundingWentThrough: the tile outcome carries no
                        queue status. Same answer today, because main_api answers
                        `grounding_not_made` for a stalled (`pending_execution`) grounding and
                        bookingOutcomeLine never says "Grounded." for that reason (Fix Group 6-2,
                        decisions.md). */}
                    {bookingOutcomeLine(outcome.booking, outcome.status === "approved", pb?.dealerId ?? null)}
                  </Box>
                )}
              </SpaceBetween>
            </div>
          );
        })}
      </SpaceBetween>
    </Modal>
  );
};
