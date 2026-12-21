// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Group-level approve for book_recall_service items sharing (campaign_id, item).
// Spec 2026-10-05-fi-recall-warranty-stage-c § D-group.
//
// RecallGroupApprove — view=full client-side groups (existing, unchanged).
// RecallServerGroupCard — view=page server-side groups (added C2, decisions.md 2026-10-28 ~17:50Z).
//   FC4 (decisions.md 2026-10-28 ~21:45Z): panel holds all group decisions;
//   the card reads them on every render and calls back through the panel callbacks.
//   Cards hold no copy of done/error state.
import React, { useState } from "react";
import { Alert, Box, Button, Checkbox, ExpandableSection, SpaceBetween } from "@cloudscape-design/components";
import { approveItem, QueueApiError, type GroupDecision, type QueueItem, type RecallBookingGroup } from "./actionQueueApi";
import { errorSentence } from "./labels";
import { RecallDealerPicker } from "./RecallDealerPicker";
import { TypedCountConfirm, isCountConfirmed } from "./TypedCountConfirm";

export interface RecallGroupApproveProps {
  /** ≥2 pending book_recall_service items with the same (campaign_id, item), newest attempt first. */
  items: QueueItem[];
  groupLabel: string;
  onApproved: (findingId: string, updated: QueueItem) => void;
}

export const RecallGroupApprove: React.FC<RecallGroupApproveProps> = ({
  items, groupLabel, onApproved,
}) => {
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [picking, setPicking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [itemErrors, setItemErrors] = useState<Map<string, string>>(() => new Map());
  const [done, setDone] = useState<Set<string>>(() => new Set());
  const [typed, setTyped] = useState("");

  const toggle = (id: string) =>
    setSelected((p) => { const s = new Set(p); s.has(id) ? s.delete(id) : s.add(id); return s; });

  const run = async (dealerId: string) => {
    const ticked = items.filter((i) => selected.has(i.findingId) && !done.has(i.findingId));
    // Critical: re-check ticked.length against typed in case selection somehow grew
    // (defence; frozen checkboxes make this unreachable in normal operation).
    if (!isCountConfirmed(ticked.length, typed)) {
      setPicking(false);
      setTyped("");
      return;
    }
    setPicking(false);
    setBusy(true);
    const results = await Promise.allSettled(
      ticked.map((i) => approveItem(i.findingId, { dealer_id: dealerId })),
    );
    const errs = new Map(itemErrors);
    const newDone = new Set(done);
    results.forEach((r, idx) => {
      const id = ticked[idx].findingId;
      if (r.status === "fulfilled") {
        onApproved(id, r.value.item);
        newDone.add(id);
        errs.delete(id);
      } else {
        const e = r.reason;
        errs.set(id, e instanceof QueueApiError ? errorSentence(e.code, e.status) : "The request didn't go through.");
      }
    });
    setItemErrors(errs);
    setDone(newDone);
    setTyped(""); // W1: clear after run so a partial retry never re-uses the old count string
    setBusy(false);
  };

  const pending = items.filter((i) => !done.has(i.findingId));
  // Stay visible while any item has a displayed error (operator must acknowledge).
  if (pending.length < 2 && itemErrors.size === 0) return null;

  // W1: gate count is pending-selected, not all selected; done items stay checked but won't re-send.
  const pendingSelectedCount = pending.filter((i) => selected.has(i.findingId)).length;

  return (
    <SpaceBetween size="xs">
      <Box fontWeight="bold" data-testid="recall-group-label">{groupLabel}</Box>
      {pending.map((item) => (
        <SpaceBetween key={item.findingId} size="xxxs">
          <Checkbox checked={selected.has(item.findingId)} onChange={() => toggle(item.findingId)} disabled={busy || picking}>
            {item.headline}
          </Checkbox>
          {itemErrors.get(item.findingId) && (
            <Alert type="error" data-testid={`group-err-${item.findingId}`}>
              {itemErrors.get(item.findingId)}
            </Alert>
          )}
        </SpaceBetween>
      ))}
      {picking ? (
        <RecallDealerPicker busy={busy} onConfirm={run} onCancel={() => { setTyped(""); setPicking(false); }} />
      ) : (
        <SpaceBetween size="xxs">
          <TypedCountConfirm count={pendingSelectedCount} typed={typed} onChange={setTyped} />
          <Button variant="primary"
            disabled={pendingSelectedCount === 0 || busy || !isCountConfirmed(pendingSelectedCount, typed)}
            data-testid="group-approve-btn"
            onClick={() => setPicking(true)}>
            Approve selected
          </Button>
        </SpaceBetween>
      )}
    </SpaceBetween>
  );
};

// ─── RecallServerGroupCard ──────────────────────────────────────────────────
// Displays a server-side recall booking group (view=page, C2).
// Decision 5 (decisions.md 2026-10-28 ~17:50Z):
//   campaign, dealer name from useDealerOptions passed by the panel (FC3 W4),
//   vehicle count and VIN list reflecting approved-member drop-out,
//   every distinct disclosureTxt verbatim, approve through RecallDealerPicker,
//   at most 4 concurrent approveItem calls.
// FC4 (decisions.md 2026-10-28 ~21:45Z item 2):
//   Group decisions live in the panel, keyed by findingId.
//   Card reads them on every render and calls back; card holds no copy.
//   - pendingMembers: members not done (includes running and errored).
//   - displayVins: drop a VIN only when ALL its members are done (W3/PA6).
//   - buttons disabled while any member is running.
//   - runApprove sends only non-done non-running members (W4/PA7).

export interface RecallServerGroupCardProps {
  group: RecallBookingGroup;
  canWrite: boolean;
  /** Dealer options resolved once by the panel (FC3 W4 fix). */
  dealerOptions: ReadonlyArray<{ value: string; label: string }>;
  /** Panel-level group decisions keyed by findingId (FC4 item 2). */
  groupDecisions: ReadonlyMap<string, GroupDecision>;
  /** Called before each approveItem call starts. */
  onMemberRunning: (findingId: string) => void;
  /** Called when an approveItem call succeeds. */
  onMemberDone: (findingId: string, updated: QueueItem) => void;
  /** Called when an approveItem call fails. */
  onMemberError: (findingId: string, msg: string) => void;
}

export const RecallServerGroupCard: React.FC<RecallServerGroupCardProps> = ({
  group, canWrite, dealerOptions, groupDecisions, onMemberRunning, onMemberDone, onMemberError,
}) => {
  const [picking, setPicking] = useState(false);
  const [typed, setTyped] = useState("");

  // Resolve dealer name: label from options, or id as fallback, or "no service centre assigned".
  const dealerLabel =
    group.dealerId == null
      ? "No service centre assigned"
      : (dealerOptions as { value: string; label: string }[]).find((o) => o.value === group.dealerId)?.label
        ?? group.dealerId;

  // Members not yet done (includes running and errored — shown to the operator).
  const pendingMembers = group.members.filter((m) => {
    const d = groupDecisions.get(m.findingId);
    return !d || d.status !== "done";
  });

  // Buttons disabled while any member's approval is in flight.
  const anyRunning = group.members.some((m) => groupDecisions.get(m.findingId)?.status === "running");

  // FC4 W3/PA6: drop a VIN from the count and list only when ALL its members are done.
  const displayVins = group.vins.filter((vin) => {
    const membersForVin = group.members.filter((m) => m.vin === vin);
    return membersForVin.some((m) => {
      const d = groupDecisions.get(m.findingId);
      return !d || d.status !== "done";
    });
  });
  const displayCount = displayVins.length;

  // Stay visible while any member is pending/running or has an error.
  const hasErrors = group.members.some((m) => groupDecisions.get(m.findingId)?.status === "error");
  if (pendingMembers.length < 1 && !hasErrors) return null;

  // FC4 W4/PA7: send only members that are not done and not currently running.
  const runApprove = async (dealerId: string) => {
    setPicking(false);
    const snapshot = groupDecisions; // closure snapshot
    const toRun = group.members.filter((m) => {
      const d = snapshot.get(m.findingId);
      return !d || d.status === "error"; // undecided or previously errored
    });
    const CONCURRENCY = 4;
    for (let i = 0; i < toRun.length; i += CONCURRENCY) {
      const batch = toRun.slice(i, i + CONCURRENCY);
      // Mark the whole batch as running before any Promise.allSettled resolves.
      batch.forEach((m) => onMemberRunning(m.findingId));
      const results = await Promise.allSettled(
        batch.map((m) => approveItem(m.findingId, { dealer_id: dealerId })),
      );
      results.forEach((r, idx) => {
        const id = batch[idx].findingId;
        if (r.status === "fulfilled") {
          onMemberDone(id, r.value.item);
        } else {
          const e = r.reason;
          onMemberError(
            id,
            e instanceof QueueApiError ? errorSentence(e.code, e.status) : "The request didn't go through.",
          );
        }
      });
    }
    setTyped(""); // W1/W2: clear after run so a partial retry never re-uses the old count string
  };

  const testId = `recall-group-${group.campaignId}-${group.dealerId ?? "null"}`;

  return (
    <Box padding="m" variant="div" data-testid={testId}>
      <SpaceBetween size="s">
        {/* Campaign and dealer */}
        <Box fontWeight="bold" data-testid="recall-group-campaign">
          {group.campaignId}
        </Box>
        <Box fontSize="body-s" color="text-body-secondary" data-testid="recall-group-dealer">
          {dealerLabel}
        </Box>

        {/* Vehicle count — approved VINs drop out only when all their members are done (FC4 W3/PA6) */}
        <Box fontSize="body-s" data-testid="recall-group-vehicle-count">
          {`${displayCount} vehicle${displayCount !== 1 ? "s" : ""}`}
        </Box>

        {/* VIN list — approved VINs drop out (FC4 W3/PA6) */}
        <ExpandableSection headerText={`${displayVins.length} VINs`} defaultExpanded variant="footer">
          <SpaceBetween size="xxs">
            {displayVins.map((vin) => (
              <Box key={vin} fontSize="body-s" data-testid={`recall-group-vin-${vin}`}>
                {vin}
              </Box>
            ))}
          </SpaceBetween>
        </ExpandableSection>

        {/* Every distinct disclosure verbatim (decision 5) */}
        {group.disclosureTxt.map((txt, i) => (
          <Alert key={i} type="error" data-testid={i === 0 ? "recall-group-disclosure" : `recall-group-disclosure-${i}`}>
            {txt}
          </Alert>
        ))}

        {/* Per-member errors — each names the failing member's VIN (FC4 W3) */}
        {group.members.map((m) => {
          const d = groupDecisions.get(m.findingId);
          if (!d || d.status !== "error") return null;
          return (
            <Alert key={m.findingId} type="error" data-testid={`recall-member-error-${m.findingId}`}>
              {m.vin ? <><strong>{m.vin}</strong>{": "}</> : null}
              {d.msg}
            </Alert>
          );
        })}

        {/* Approve: write-gated, opens RecallDealerPicker pre-selected to group's dealer */}
        {canWrite && (
          picking ? (
            <RecallDealerPicker
              busy={anyRunning}
              initialDealerId={group.dealerId ?? undefined}
              onConfirm={runApprove}
              onCancel={() => { setTyped(""); setPicking(false); }}
            />
          ) : (
            <SpaceBetween size="xxs">
              {/* D9d: typed-count gate when > 10 pending VINs (W2: VINs not members, displayCount) */}
              <TypedCountConfirm count={displayCount} typed={typed} onChange={setTyped} />
              <Button
                variant="primary"
                loading={anyRunning}
                disabled={anyRunning || pendingMembers.length < 1 || !isCountConfirmed(displayCount, typed)}
                data-testid="recall-group-approve-btn"
                onClick={() => setPicking(true)}
              >
                Approve all vehicles
              </Button>
            </SpaceBetween>
          )
        )}
      </SpaceBetween>
    </Box>
  );
};
