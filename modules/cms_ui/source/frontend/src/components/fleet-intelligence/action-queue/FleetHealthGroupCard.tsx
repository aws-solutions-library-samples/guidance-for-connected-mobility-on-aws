// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Group card for fleet-health items sharing the same (faultCode, locationId, actionKind).
// Spec: 2026-10-26-fi-screens-fix-batch § Design § Group 2 — Recommendations tab T2.2.
//
// Safety contract (enforced by T2.2 mutation in g2-mutants.md):
//   item.disclosureTxt is rendered byte-for-byte as the Alert text — no softening,
//   no omission, no deduplication against other items' texts.
//   Any grouped item that carries disclosureTxt gets exactly that string rendered in
//   an `Alert type="error"` once for the whole group.
//
// FC4 (decisions.md 2026-10-28 ~21:45Z item 2):
//   When groupDecisions + callbacks are provided (view=page mode), the panel holds
//   all decision state; the card reads on every render and holds no copy.
//   When not provided (view=full mode), the card keeps its own local state (existing).

import React, { useState } from "react";
import {
  Alert,
  Box,
  Button,
  ExpandableSection,
  Input,
  Modal,
  SpaceBetween,
  StatusIndicator,
} from "@cloudscape-design/components";
import { approveItem, approveGroundAndBook, declineItem, QueueApiError, type GroupDecision, type BookingOutcome, type QueueItem, type QueueStatus } from "./actionQueueApi";
import { wantsGroundAndBook } from "./groundBookUtils";
import { bookingNotMadeSentence, bookingOutcomeLine, errorSentence, groundCarsSentence, groundedCarsSentence, groupFaultCodesLine, STATUS_LABELS, statusIndicatorType, wasGrounded } from "./labels";
import { TypedCountConfirm, isCountConfirmed } from "./TypedCountConfirm";

export interface FleetHealthGroupCardProps {
  /** ≥2 pending fleet-health items sharing (faultCode, locationId, actionKind). */
  items: QueueItem[];
  canWrite: boolean;
  /** Called when an item is decided (view=full path, or paged path via onMemberDone). */
  onUpdated: (id: string, updated: QueueItem) => void;
  /**
   * When provided (view=page mode), these are the server's distinct disclosureTxt
   * values for the group — rendered verbatim instead of deriving from the first
   * item. Decision 6 (decisions.md 2026-10-28 ~17:50Z).
   */
  serverDisclosures?: string[];
  // ─── FC4 paged-mode props (optional; view=full mode ignores them) ──────────
  /** Panel-level group decisions keyed by findingId. When present, the card is in
   *  paged mode and holds no local decision copy (FC4 item 2). */
  groupDecisions?: ReadonlyMap<string, GroupDecision>;
  /** Panel-level booking outcomes keyed by findingId. Provided in paged mode (3.1c). */
  bookingOutcomes?: ReadonlyMap<string, BookingOutcome>;
  onMemberRunning?: (id: string) => void;
  onMemberDone?: (id: string, updated: QueueItem, booking?: BookingOutcome) => void;
  onMemberError?: (id: string, msg: string) => void;
  /** Optional: the group's own action kind (from the group key). When provided, `grounds` in
   *  `BookGroupCountDialog` is derived from this rather than from pending members' `recommendedAction`,
   *  which may be null in paged stubs that only set the field when `pairedBooking` is present (S2). */
  groupActionKind?: string;
  /** The group's fault codes (server `faultCodes`, or derived by the panel in view=full). Shown under
   *  the title when the title doesn't name them all (`groupFaultCodesLine`): a dealer's attention bookings
   *  split by fault code, and their titles name none (issue 2026-11-07-fi-booking-groups-mix-severities). */
  faultCodes?: string[];
}

type ItemResult =
  | { status: "ok"; queueStatus: QueueStatus; booking?: BookingOutcome | null }
  | { status: "err"; message: string };

/**
 * Group confirmation dialog for grounding approvals (spec D4).
 * Shows the fault headline, summary count, not-booked reasons counted, and each distinct
 * disclosure text verbatim before the operator confirms.
 * F3: items is the pending-only slice; fault headline from items[0].headline.
 */
/** D9d: a booking (non-grounding) group over 10 cars approves only after the operator
 * types the car count; 10 or fewer keep the direct approve. */
const BookGroupCountDialog: React.FC<{
  count: number;
  grounds: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}> = ({ count, grounds, onCancel, onConfirm }) => {
  const [typed, setTyped] = React.useState("");
  return (
    <Modal
      visible
      onDismiss={onCancel}
      header={`Approve ${count} recommendations`}
      data-testid="fh-group-count-dialog"
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onCancel}>Cancel</Button>
            <Button
              variant="primary"
              data-testid="fh-group-count-confirm-btn"
              disabled={!isCountConfirmed(count, typed)}
              onClick={onConfirm}
            >
              {`Approve ${count}`}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="s">
        <Box data-testid="fh-group-count-sentence">
          {grounds ? `This grounds ${count} cars, one approval each.`
                   : `This books service for ${count} cars, one approval each.`}
        </Box>
        <TypedCountConfirm count={count} typed={typed} onChange={setTyped} />
      </SpaceBetween>
    </Modal>
  );
};

const GroundBookGroupDialog: React.FC<{
  items: QueueItem[];
  willBookCount: number;
  faultHeadline: string | null;
  disclosures: string[];
  onCancel: () => void;
  onConfirm: () => void;
}> = ({ items, willBookCount, faultHeadline, disclosures, onCancel, onConfirm }) => {
  // Count not-booked reasons from items where wantsGroundAndBook is true but willBook is false.
  const reasonCounts = new Map<string, number>();
  for (const item of items) {
    if (wantsGroundAndBook(item) && !item.pairedBooking!.willBook) {
      const r = item.pairedBooking!.reason ?? "";
      reasonCounts.set(r, (reasonCounts.get(r) ?? 0) + 1);
    }
  }
  const total = items.length;
  // D9d: typed-count gate for groups > 10 cars.
  const [typed, setTyped] = React.useState("");
  return (
    <Modal
      visible
      onDismiss={onCancel}
      header="Ground and book service"
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onCancel}>Cancel</Button>
            <Button
              variant="primary"
              data-testid="fh-group-confirm-btn"
              disabled={!isCountConfirmed(total, typed)}
              onClick={onConfirm}
            >
              {willBookCount > 0 ? "Ground and book service" : total === 1 ? "Ground the vehicle" : "Ground vehicles"}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="s">
        {faultHeadline && (
          <Box fontWeight="bold" data-testid="fh-group-dialog-fault">{faultHeadline}</Box>
        )}
        <Box data-testid="fh-group-dialog-summary">{groundCarsSentence(total, willBookCount)}</Box>
        {reasonCounts.size > 0 && (
          <SpaceBetween size="xxs">
            {[...reasonCounts.entries()].map(([reason, count]) => (
              <Box key={reason} data-testid={`fh-group-dialog-reason-${reason}`}>
                {`${count} ${count === 1 ? "car" : "cars"}: ${bookingNotMadeSentence(reason || null)}`}
              </Box>
            ))}
          </SpaceBetween>
        )}
        {disclosures.map((txt, i) => (
          <Alert key={i} type="error">{txt}</Alert>
        ))}
        {/* D9d: typed-count gate when > 10 cars */}
        <TypedCountConfirm count={total} typed={typed} onChange={setTyped} />
      </SpaceBetween>
    </Modal>
  );
};

/**
 * A decided member's outcome, worded and coloured as the table's Status column shows that
 * status. It comes from the item the API returned, so a decline reads "Declined" (CMS
 * issues/2026-11-02-fi-group-decline-shows-approved/: both card modes said "Approved").
 */
const DecidedStatus: React.FC<{ queueStatus: string }> = ({ queueStatus }) => (
  <StatusIndicator type={statusIndicatorType(queueStatus)}>
    {STATUS_LABELS[queueStatus] ?? STATUS_LABELS.unknown}
  </StatusIndicator>
);

/** How many members' approve or decline calls run at once (same as RecallServerGroupCard). */
const GROUP_CONCURRENCY = 4;

export const FleetHealthGroupCard: React.FC<FleetHealthGroupCardProps> = ({
  items, canWrite, onUpdated, serverDisclosures,
  groupDecisions, bookingOutcomes: pagedBookingOutcomes, onMemberRunning, onMemberDone, onMemberError,
  groupActionKind, faultCodes,
}) => {
  const pagedMode = groupDecisions !== undefined;

  // ─── view=full (non-paged) local state ─────────────────────────────────────
  const [busy, setBusy] = useState(false);
  const [declining, setDeclining] = useState(false);
  const [declineReason, setDeclineReason] = useState("");
  const [results, setResults] = useState<Map<string, ItemResult>>(() => new Map());
  // Local done set for non-paged path.
  const [done, setDone] = useState<Set<string>>(() => new Set());
  // Group confirmation dialog: true when the operator has clicked Approve and not yet confirmed.
  const [showGroupConfirm, setShowGroupConfirm] = useState(false);
  // Booking outcomes keyed by findingId — used in both paged and non-paged paths.
  const [bookingOutcomes, setBookingOutcomes] = useState<Map<string, BookingOutcome>>(() => new Map());

  // ─── Derived values (both paths) ──────────────────────────────────────────
  // Safety contract: render disclosureTxt verbatim as error Alerts.
  const disclosures: string[] = serverDisclosures != null
    ? serverDisclosures
    : (() => {
        const disclosingItem = items.find((i) => i.disclosureTxt && i.feature === "fleet-health");
        return disclosingItem?.disclosureTxt ? [disclosingItem.disclosureTxt] : [];
      })();

  const headline = items[0].headline;
  const faultCodesLine = groupFaultCodesLine(faultCodes, headline);

  // Ground-and-book: this is a grounding group when at least one item wants ground-and-book
  // (spec D4: "The grounding headline shows only when at least one member wants ground-and-book").
  // wantsGroundAndBook requires both ground_vehicle actionKind AND a non-null pairedBooking —
  // a grounding without pairedBooking takes today's plain approveItem path (spec D3).
  const isGroundingGroup = items.some(wantsGroundAndBook);

  // S2: groups are keyed by actionKind; paged stubs may have null recommendedAction when there is
  // no pairedBooking (ActionQueuePanel ~1323). Use groupActionKind (the key's authoritative value)
  // when provided, falling back to items[0] for the view=full path where items are real QueueItems.
  const isGroundingKind =
    (groupActionKind ?? items[0]?.recommendedAction?.actionKind) === "ground_vehicle";

  // How many members the approve will also book (comes from pairedBooking.willBook).
  const willBookCount = isGroundingGroup
    ? items.filter((i) => i.pairedBooking?.willBook === true).length
    : 0;

  // ─── Paged-mode: read decisions from panel ─────────────────────────────────
  if (pagedMode) {
    const pendingItems = items.filter((i) => {
      const d = groupDecisions.get(i.findingId);
      return !d || d.status !== "done";
    });
    const hasErrors = items.some((i) => groupDecisions.get(i.findingId)?.status === "error");
    const anyRunning = items.some((i) => groupDecisions.get(i.findingId)?.status === "running");

    // Stay visible while any member is pending/running, has an error, or has a booking outcome
    // (3.1c: FC4 — panel holds booking outcomes; card stays until all outcomes are seen).
    if (pendingItems.length < 1 && !hasErrors && !items.some((i) => pagedBookingOutcomes?.get(i.findingId))) return null;

    // F3 W4: N and K computed over pending members only (members still to send).
    const pendingWillBook = pendingItems.filter((i) => i.pairedBooking?.willBook === true).length;

    // F3 W4d: post-run summary counts (over all members with booking outcomes).
    const G = items.filter(wantsGroundAndBook).length;
    // G2 W3: members whose grounding was made, for the past-tense first line. Fix Group 6-3
    // (cycle 3 W1): the same rule as each member's line (labels.ts wasGrounded), so a
    // `pending_execution` grounding (reads "approved", answered grounding_not_made) isn't counted.
    const groundedCount = items.filter((i) => {
      const d = groupDecisions.get(i.findingId);
      return d?.status === "done" && wasGrounded(d.queueStatus, pagedBookingOutcomes?.get(i.findingId));
    }).length;
    const bookedCount = items.filter(
      (i) => pagedBookingOutcomes?.get(i.findingId)?.status === "booked",
    ).length;
    const postReasonCounts = new Map<string, number>();
    for (const item of items) {
      const bk = pagedBookingOutcomes?.get(item.findingId);
      if (bk && bk.status !== "booked") {
        const key = bk.reason ?? "";
        postReasonCounts.set(key, (postReasonCounts.get(key) ?? 0) + 1);
      }
    }

    // Members go 4 at a time, as the recall group card does (user, 2026-10-29: "approve worked,
    // but it was slow"; one at a time, a 38-car group took ~30 s on staging). Each batch is
    // marked running before any of its calls resolves.
    const runMembers = async (callFn: (item: QueueItem) => Promise<{ item: QueueItem; booking?: BookingOutcome }>) => {
      const snapshot = groupDecisions;
      const toRun = items.filter((item) => {
        const d = snapshot.get(item.findingId);
        return !(d?.status === "done" || d?.status === "running");
      });
      for (let i = 0; i < toRun.length; i += GROUP_CONCURRENCY) {
        const batch = toRun.slice(i, i + GROUP_CONCURRENCY);
        batch.forEach((item) => onMemberRunning!(item.findingId));
        const callResults = await Promise.allSettled(batch.map((item) => callFn(item)));
        callResults.forEach((r, idx) => {
          const item = batch[idx];
          const id = item.findingId;
          if (r.status === "fulfilled") {
            onMemberDone!(id, r.value.item, r.value.booking);
            onUpdated(id, r.value.item);
            // In paged mode: panel holds bookingOutcomes via onMemberDone third arg; no local state.
          } else {
            const e = r.reason;
            onMemberError!(
              id,
              e instanceof QueueApiError ? errorSentence(e.code, e.status) : "The request didn't go through. Try again.",
            );
          }
        });
      }
    };

    const runApprove = () => {
      setShowGroupConfirm(false);
      return runMembers((item) =>
        wantsGroundAndBook(item) ? approveGroundAndBook(item.findingId) : approveItem(item.findingId),
      );
    };

    const runDecline = async () => {
      await runMembers((item) => declineItem(item.findingId, declineReason || undefined));
      setDeclineReason("");
      setDeclining(false);
    };

    return (
      <Box padding="m" variant="div" data-testid="fh-group-card">
        <SpaceBetween size="s">
          <Box fontWeight="bold" data-testid="fh-group-headline">
            {isGroundingGroup
              // F3 W4: N and K are over pending members, not all items. G2 W3: once none is
              // left to send, the line is past tense and the "(N vehicles)" count goes.
              ? (pendingItems.length > 0
                  ? groundCarsSentence(pendingItems.length, pendingWillBook)
                  : groundedCarsSentence(groundedCount, items.length))
              : headline}
            {(!isGroundingGroup || pendingItems.length > 0) && (
              <Box display="inline" fontSize="body-s" color="text-body-secondary" data-testid="fh-group-count">
                {` (${pendingItems.length} vehicle${pendingItems.length === 1 ? "" : "s"})`}
              </Box>
            )}
          </Box>
          {/* F3 W3: fault headline shown below the count sentence for grounding groups. */}
          {isGroundingGroup && headline && (
            <Box data-testid="fh-group-fault-headline">{headline}</Box>
          )}
          {faultCodesLine && (
            <Box color="text-body-secondary" data-testid="fh-group-fault-codes">{faultCodesLine}</Box>
          )}
          {disclosures.map((txt, i) => (
            <Alert key={i} type="error" data-testid={i === 0 ? "fh-group-disclosure" : `fh-group-disclosure-${i}`}>
              {txt}
            </Alert>
          ))}
          <ExpandableSection headerText={`${items.length} vehicles`} data-testid="fh-group-vins">
            <SpaceBetween size="xxs">
              {items.map((item) => {
                const d = groupDecisions.get(item.findingId);
                const bk = pagedBookingOutcomes?.get(item.findingId);
                // The grounding was made (labels.ts wasGrounded, the count's rule).
                const grounded = d?.status === "done" && wasGrounded(d.queueStatus, bk);
                return (
                  <Box key={item.findingId} data-testid={`fh-group-vin-${item.findingId}`}>
                    <SpaceBetween direction="horizontal" size="xxs">
                      <span>{item.vin ?? item.findingId}</span>
                      {d?.status === "done" && <DecidedStatus queueStatus={d.queueStatus} />}
                      {d?.status === "error" && (
                        <StatusIndicator type="error">
                          {(d as { status: "error"; msg: string }).msg}
                        </StatusIndicator>
                      )}
                      {bk && (
                        <Box fontSize="body-s" data-testid={`fh-member-booking-${item.findingId}`}>
                          {bookingOutcomeLine(bk, grounded, item.pairedBooking?.dealerId ?? null)}
                        </Box>
                      )}
                    </SpaceBetween>
                  </Box>
                );
              })}
            </SpaceBetween>
          </ExpandableSection>
          {/* F3 W4d: post-run summary when all members are done. */}
          {isGroundingGroup && pendingItems.length === 0 && G > 0 && (
            <SpaceBetween size="xxs">
              <Box data-testid="fh-group-post-run-booked">{`Booked service for ${bookedCount} of ${G}`}</Box>
              {[...postReasonCounts.entries()].map(([reason, count]) => (
                <Box key={reason} data-testid={`fh-group-post-run-reason-${reason || "unknown"}`}>
                  {`${count} car${count === 1 ? "" : "s"} not booked: ${bookingNotMadeSentence(reason || null)}`}
                </Box>
              ))}
            </SpaceBetween>
          )}
          {/* F3 W4c: hide Approve/Decline when all members are done (nothing to send). */}
          {canWrite && pendingItems.length > 0 && (
            declining ? (
              <SpaceBetween size="xs">
                <Input
                  data-testid="fh-group-decline-reason"
                  placeholder="Reason (optional, up to 500 characters)"
                  value={declineReason}
                  onChange={({ detail }) => setDeclineReason(detail.value.slice(0, 500))}
                />
                <SpaceBetween direction="horizontal" size="xs">
                  <Button
                    variant="primary"
                    loading={anyRunning}
                    disabled={anyRunning}
                    data-testid="fh-group-decline-confirm"
                    onClick={() => void runDecline()}
                  >
                    Confirm decline
                  </Button>
                  <Button
                    disabled={anyRunning}
                    onClick={() => { setDeclining(false); setDeclineReason(""); }}
                  >
                    Cancel
                  </Button>
                </SpaceBetween>
              </SpaceBetween>
            ) : (
              <SpaceBetween direction="horizontal" size="xs">
                <Button
                  variant="primary"
                  loading={anyRunning}
                  disabled={anyRunning}
                  data-testid="fh-group-approve-btn"
                  onClick={() => (isGroundingGroup || pendingItems.length > 10) ? setShowGroupConfirm(true) : void runApprove()}
                >
                  Approve
                </Button>
                <Button
                  disabled={anyRunning}
                  data-testid="fh-group-decline-btn"
                  onClick={() => setDeclining(true)}
                >
                  Decline
                </Button>
              </SpaceBetween>
            )
          )}
          {showGroupConfirm && !isGroundingGroup && (
            <BookGroupCountDialog
              count={pendingItems.length}
              grounds={isGroundingKind}
              onCancel={() => setShowGroupConfirm(false)}
              onConfirm={() => { setShowGroupConfirm(false); void runApprove(); }}
            />
          )}
          {showGroupConfirm && isGroundingGroup && (
            <GroundBookGroupDialog
              // F3 W4: pass pendingItems and pending will-book count to dialog.
              items={pendingItems}
              willBookCount={pendingWillBook}
              faultHeadline={headline ?? null}
              disclosures={disclosures}
              onCancel={() => setShowGroupConfirm(false)}
              onConfirm={() => void runApprove()}
            />
          )}
        </SpaceBetween>
      </Box>
    );
  }

  // ─── Non-paged (view=full) path: existing local-state behavior ─────────────
  const pendingItems = items.filter((i) => !done.has(i.findingId));
  if (pendingItems.length < 2 && results.size === 0) return null;

  const runApproveLocal = async () => {
    setBusy(true);
    const newResults = new Map(results);
    const newDone = new Set(done);
    const newBookingOutcomes = new Map(bookingOutcomes);
    for (const item of items) {
      if (done.has(item.findingId)) continue;
      try {
        const approveFn = wantsGroundAndBook(item) ? approveGroundAndBook : approveItem;
        const resp = await approveFn(item.findingId);
        onUpdated(item.findingId, resp.item);
        newDone.add(item.findingId);
        newResults.set(item.findingId, { status: "ok", queueStatus: resp.item.queueStatus, booking: resp.booking });
        if (resp.booking) newBookingOutcomes.set(item.findingId, resp.booking);
      } catch (e: unknown) {
        const msg =
          e instanceof QueueApiError
            ? errorSentence(e.code, e.status)
            : "The request didn't go through. Try again.";
        newResults.set(item.findingId, { status: "err", message: msg });
      }
    }
    setResults(newResults);
    setDone(newDone);
    setBookingOutcomes(newBookingOutcomes);
    setBusy(false);
  };

  const runDeclineLocal = async () => {
    setBusy(true);
    const newResults = new Map(results);
    const newDone = new Set(done);
    for (const item of items) {
      if (done.has(item.findingId)) continue;
      try {
        const resp = await declineItem(item.findingId, declineReason || undefined);
        onUpdated(item.findingId, resp.item);
        newDone.add(item.findingId);
        newResults.set(item.findingId, { status: "ok", queueStatus: resp.item.queueStatus });
      } catch (e: unknown) {
        const msg =
          e instanceof QueueApiError
            ? errorSentence(e.code, e.status)
            : "The request didn't go through. Try again.";
        newResults.set(item.findingId, { status: "err", message: msg });
      }
    }
    setResults(newResults);
    setDone(newDone);
    setBusy(false);
    setDeclineReason("");
    setDeclining(false);
  };

  return (
    <Box padding="m" variant="div" data-testid="fh-group-card">
      <SpaceBetween size="s">
        <Box fontWeight="bold" data-testid="fh-group-headline">
          {isGroundingGroup
            ? groundCarsSentence(items.length, willBookCount)
            : headline}
          <Box display="inline" fontSize="body-s" color="text-body-secondary" data-testid="fh-group-count">
            {` (${pendingItems.length} vehicles)`}
          </Box>
        </Box>
        {/* F3 W3: fault headline shown below the count sentence for grounding groups. */}
        {isGroundingGroup && headline && (
          <Box data-testid="fh-group-fault-headline">{headline}</Box>
        )}
        {faultCodesLine && (
          <Box color="text-body-secondary" data-testid="fh-group-fault-codes">{faultCodesLine}</Box>
        )}
        {disclosures.map((txt, i) => (
          <Alert key={i} type="error" data-testid={i === 0 ? "fh-group-disclosure" : `fh-group-disclosure-${i}`}>
            {txt}
          </Alert>
        ))}
        <ExpandableSection headerText={`${items.length} vehicles`} data-testid="fh-group-vins">
          <SpaceBetween size="xxs">
            {items.map((item) => {
              const result = results.get(item.findingId);
              const bk = bookingOutcomes.get(item.findingId);
              // The grounding was made (labels.ts wasGrounded).
              const grounded = result?.status === "ok" && wasGrounded(result.queueStatus, bk);
              return (
                <Box key={item.findingId} data-testid={`fh-group-vin-${item.findingId}`}>
                  <SpaceBetween direction="horizontal" size="xxs">
                    <span>{item.vin ?? item.findingId}</span>
                    {result?.status === "ok" && <DecidedStatus queueStatus={result.queueStatus} />}
                    {result?.status === "err" && (
                      <StatusIndicator type="error">
                        {(result as { status: "err"; message: string }).message}
                      </StatusIndicator>
                    )}
                    {bk && (
                      <Box fontSize="body-s" data-testid={`fh-member-booking-${item.findingId}`}>
                        {bookingOutcomeLine(bk, grounded, item.pairedBooking?.dealerId ?? null)}
                      </Box>
                    )}
                  </SpaceBetween>
                </Box>
              );
            })}
          </SpaceBetween>
        </ExpandableSection>
        {/* F3 W4c: hide Approve/Decline when all members are done (nothing left to send). */}
        {canWrite && pendingItems.length > 0 && (
          declining ? (
            <SpaceBetween size="xs">
              <Input
                data-testid="fh-group-decline-reason"
                placeholder="Reason (optional, up to 500 characters)"
                value={declineReason}
                onChange={({ detail }) => setDeclineReason(detail.value.slice(0, 500))}
              />
              <SpaceBetween direction="horizontal" size="xs">
                <Button
                  variant="primary"
                  loading={busy}
                  disabled={busy}
                  data-testid="fh-group-decline-confirm"
                  onClick={() => void runDeclineLocal()}
                >
                  Confirm decline
                </Button>
                <Button
                  disabled={busy}
                  onClick={() => { setDeclining(false); setDeclineReason(""); }}
                >
                  Cancel
                </Button>
              </SpaceBetween>
            </SpaceBetween>
          ) : (
            <SpaceBetween direction="horizontal" size="xs">
              <Button
                variant="primary"
                loading={busy}
                disabled={busy}
                data-testid="fh-group-approve-btn"
                onClick={() => (isGroundingGroup || pendingItems.length > 10) ? setShowGroupConfirm(true) : void runApproveLocal()}
              >
                Approve
              </Button>
              <Button
                disabled={busy}
                data-testid="fh-group-decline-btn"
                onClick={() => setDeclining(true)}
              >
                Decline
              </Button>
            </SpaceBetween>
          )
        )}
        {showGroupConfirm && !isGroundingGroup && (
          <BookGroupCountDialog
            count={pendingItems.length}
            grounds={isGroundingKind}
            onCancel={() => setShowGroupConfirm(false)}
            onConfirm={() => { setShowGroupConfirm(false); void runApproveLocal(); }}
          />
        )}
        {showGroupConfirm && isGroundingGroup && (
          <GroundBookGroupDialog
            items={pendingItems}
            willBookCount={pendingItems.filter((i) => i.pairedBooking?.willBook === true).length}
            faultHeadline={headline ?? null}
            disclosures={disclosures}
            onCancel={() => setShowGroupConfirm(false)}
            onConfirm={() => {
              setShowGroupConfirm(false);
              void runApproveLocal();
            }}
          />
        )}
      </SpaceBetween>
    </Box>
  );
};

export default FleetHealthGroupCard;
