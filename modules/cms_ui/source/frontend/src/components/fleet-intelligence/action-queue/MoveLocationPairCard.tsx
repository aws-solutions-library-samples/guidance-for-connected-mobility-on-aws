// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Pair card for rebalancing items that share a location but differ by forecast week
// ("the Monday twin", spec 2026-10-06-fi-rebalancing-stage-e § 2.3 G7E-D9).
//
// Two live pending items for the same (from_location_id, to_location_id) move pair,
// or the same gap location_id, are shown as ONE card instead of two table rows.
// Each item retains its own approve/decline controls.

import React, { useState } from "react";
import {
  Alert,
  Box,
  Button,
  Input,
  SpaceBetween,
} from "@cloudscape-design/components";
import { approveItem, declineItem, QueueApiError, type GroupDecision, type QueueItem } from "./actionQueueApi";
import { decidedBySentence, errorSentence, fmtWhen } from "./labels";
import { MoveVehiclesPicker } from "./MoveVehiclesPicker";

export interface MoveLocationPairCardProps {
  /** Exactly 2 pending items sharing a (from, to) pair or a gap locationId. */
  items: QueueItem[];
  /** E.g. "LAX-Downtown → LAX-Airport (2 weeks)" */
  pairLabel: string;
  canWrite: boolean;
  onUpdated: (findingId: string, updated: QueueItem) => void;
  /** Panel-level ids of members decided this session; initialises done set on
   *  (re)mount so that decided members don't reappear after a page change. FC3 W1.
   *  Ignored when groupDecisions is provided (FC4 paged mode). */
  panelDoneIds?: ReadonlySet<string>;
  // ─── FC4 paged-mode props (optional; non-paged mode uses panelDoneIds) ─────
  /** Panel-level group decisions keyed by findingId. When present, the card is in
   *  paged mode and holds no local decision copy (FC4 item 2). */
  groupDecisions?: ReadonlyMap<string, GroupDecision>;
  onMemberRunning?: (id: string) => void;
  onMemberDone?: (id: string, updated: QueueItem) => void;
  onMemberError?: (id: string, msg: string) => void;
}

export const MoveLocationPairCard: React.FC<MoveLocationPairCardProps> = ({
  items, pairLabel, canWrite, onUpdated, panelDoneIds = new Set() as ReadonlySet<string>,
  groupDecisions, onMemberRunning, onMemberDone, onMemberError,
}) => {
  const pagedMode = groupDecisions !== undefined;
  const [movePicking, setMovePicking] = useState<string | null>(null);
  const [declining, setDeclining] = useState<string | null>(null);
  const [declineReason, setDeclineReason] = useState("");
  const [busy, setBusy] = useState<string | null>(null); // findingId that is busy
  const [errors, setErrors] = useState<Map<string, string>>(() => new Map());
  // Local decision tracking for non-paged path.
  const [done, setDone] = useState<Set<string>>(() => new Set(panelDoneIds));

  const runApprove = async (item: QueueItem, vehicleVins?: string[]) => {
    setBusy(item.findingId);
    setErrors((prev) => { const m = new Map(prev); m.delete(item.findingId); return m; });
    if (pagedMode) onMemberRunning!(item.findingId);
    try {
      const resp = await approveItem(
        item.findingId,
        vehicleVins !== undefined ? { vehicle_vins: vehicleVins } : undefined,
      );
      onUpdated(item.findingId, resp.item);
      if (pagedMode) {
        onMemberDone!(item.findingId, resp.item);
      } else {
        setDone((prev) => { const s = new Set(prev); s.add(item.findingId); return s; });
      }
    } catch (err: unknown) {
      const msg = err instanceof QueueApiError ? errorSentence(err.code, err.status) : "The request didn't go through.";
      setErrors((prev) => new Map(prev).set(item.findingId, msg));
      if (pagedMode) onMemberError!(item.findingId, msg);
    } finally {
      setBusy(null);
    }
  };

  const runDecline = async (item: QueueItem, reason: string) => {
    setBusy(item.findingId);
    setErrors((prev) => { const m = new Map(prev); m.delete(item.findingId); return m; });
    if (pagedMode) onMemberRunning!(item.findingId);
    try {
      const resp = await declineItem(item.findingId, reason || undefined);
      onUpdated(item.findingId, resp.item);
      if (pagedMode) {
        onMemberDone!(item.findingId, resp.item);
      } else {
        setDone((prev) => { const s = new Set(prev); s.add(item.findingId); return s; });
      }
      setDeclining(null);
      setDeclineReason("");
    } catch (err: unknown) {
      const msg = err instanceof QueueApiError ? errorSentence(err.code, err.status) : "The request didn't go through.";
      setErrors((prev) => new Map(prev).set(item.findingId, msg));
      if (pagedMode) onMemberError!(item.findingId, msg);
    } finally {
      setBusy(null);
    }
  };

  // In paged mode: any member running → all buttons disabled (panel is the source of truth).
  const anyBusy = pagedMode
    ? items.some((i) => groupDecisions!.get(i.findingId)?.status === "running")
    : !!busy;

  return (
    <Box data-testid="move-pair" padding={{ vertical: "s" }}>
      <SpaceBetween size="xs">
        <Box fontWeight="bold" data-testid="move-pair-label">{pairLabel}</Box>
        <Box fontSize="body-s" color="text-body-secondary">
          Two overlapping recommendations for this location — decide each separately.
        </Box>
        {items.map((item) => {
          const decided = decidedBySentence(item.decision);
          // In paged mode: read running/error from panel decisions (FC5 W1 suggestion).
          const isBusy = pagedMode
            ? groupDecisions!.get(item.findingId)?.status === "running"
            : busy === item.findingId;
          const isDone = pagedMode
            ? groupDecisions!.get(item.findingId)?.status === "done"
            : done.has(item.findingId);
          const panelDecision = pagedMode ? groupDecisions!.get(item.findingId) : undefined;
          const errorMsg = pagedMode
            ? (panelDecision?.status === "error" ? (panelDecision as { status: "error"; msg: string }).msg : undefined)
            : errors.get(item.findingId);
          const isActionable = canWrite && !!item.recommendedAction && item.queueStatus === "pending" && !decided && !isDone;
          return (
            <Box key={item.findingId} padding={{ vertical: "xs" }} data-testid={`pair-item-${item.findingId}`}>
              <SpaceBetween size="xxxs">
                <Box fontWeight="bold" data-testid={`pair-headline-${item.findingId}`}>{item.headline}</Box>
                <Box fontSize="body-s" color="text-body-secondary">
                  {`As of ${fmtWhen(item.computedAt)}${item.confidence ? ` · Confidence: ${item.confidence}` : ""}`}
                </Box>
                {errorMsg && (
                  <Alert type="error" data-testid={`pair-err-${item.findingId}`}>
                    {errorMsg}
                  </Alert>
                )}
                {isActionable && movePicking === item.findingId ? (
                  <MoveVehiclesPicker
                    vins={(item.recommendedAction!.parameters?.vehicle_vins as string[]) ?? []}
                    busy={isBusy}
                    onConfirm={(vins) => { setMovePicking(null); void runApprove(item, vins); }}
                    onCancel={() => setMovePicking(null)}
                  />
                ) : isActionable && declining === item.findingId ? (
                  <SpaceBetween size="xs">
                    <Input
                      data-testid={`pair-decline-reason-${item.findingId}`}
                      placeholder="Reason (optional, up to 500 characters)"
                      value={declineReason}
                      onChange={({ detail }) => setDeclineReason(detail.value.slice(0, 500))}
                    />
                    <SpaceBetween direction="horizontal" size="xs">
                      <Button variant="primary" loading={isBusy} disabled={anyBusy}
                        onClick={() => void runDecline(item, declineReason)}>
                        Confirm decline
                      </Button>
                      <Button disabled={anyBusy} onClick={() => { setDeclining(null); setDeclineReason(""); }}>
                        Cancel
                      </Button>
                    </SpaceBetween>
                  </SpaceBetween>
                ) : isActionable ? (
                  <SpaceBetween direction="horizontal" size="xs">
                    <Button
                      variant="primary"
                      loading={isBusy}
                      disabled={anyBusy}
                      data-testid={`pair-approve-${item.findingId}`}
                      onClick={() => setMovePicking(item.findingId)}
                    >
                      Approve
                    </Button>
                    <Button
                      disabled={anyBusy}
                      data-testid={`pair-decline-${item.findingId}`}
                      onClick={() => { setDeclining(item.findingId); setDeclineReason(""); }}
                    >
                      Decline
                    </Button>
                  </SpaceBetween>
                ) : (
                  <Box fontSize="body-s" color="text-body-secondary">
                    {item.informational
                      ? "Informational"
                      : decided ?? (isDone ? "Decided" : item.queueStatus === "pending" ? "Awaiting decision" : "Closed")}
                  </Box>
                )}
              </SpaceBetween>
            </Box>
          );
        })}
      </SpaceBetween>
    </Box>
  );
};
