// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Grounded-vehicle banner with Return to Service button (G6-9, spec D11).
// Shown when recalls.grounding.grounded is true. The RTS button is offered
// only to admins and operators (the roles that can make decisions on the
// action queue). A 409 names the reason in plain words and keeps the banner.
// FI Stage D (D17): a fault grounding names its stop-driving codes, and return to
// service stays refused, with the server's reason, until a repair is recorded.
//
// Spec D8 (Group 9): after a fault_not_repaired refusal, an override button lets
// an authorised operator return the car without a repair record (when the fault
// has disappeared from the health view). The override requires a reason (10-500
// chars, trimmed) and is refused while a live P0 fault or open safety recall exists.

import React, { useState } from 'react';
import {
  Alert,
  Box,
  Button,
  FormField,
  Modal,
  SpaceBetween,
  Textarea,
} from '@cloudscape-design/components';
import { getApiEndpoint } from '../../../config/api';
import { authFetch } from '../../../utils/authFetch';
import type { RecallLookup } from './vehicleDetailTypes';

const FI_BASE = '/api/v1/fleet-intelligence';

const RTS_REASONS: Record<string, string> = {
  not_grounded: 'This vehicle has no open grounding.',
  recall_status_unavailable: 'Recall status is unavailable; return to service is not permitted until the recall feed can be read.',
  open_safety_recall: 'This vehicle has an open safety recall that must be remedied before it can be returned to service.',
  health_cache_unavailable: "Fault repair records can't be read right now, so return to service isn't permitted. Try again shortly.",
};

/** Refusals whose server message names the codes and must be shown as sent ("No repair is recorded for P0AA6 yet."). */
const SERVER_MESSAGE_REASONS = new Set(['fault_not_repaired']);

// ── Override refusal messages (spec D8) ────────────────────────────────────────
// current_stop_driving_fault: show server message verbatim (has a code-named message)
// All others: map to plain words.
const OVERRIDE_REASONS: Record<string, string> = {
  not_grounded: 'This vehicle has no open grounding.',
  no_fault_grounding: 'No fault grounding is open for this vehicle. Only fault groundings can be overridden.',
  recall_status_unavailable: 'Recall status is unavailable; this override is not permitted until the recall feed can be read.',
  open_safety_recall: 'This vehicle has an open safety recall that prevents returning it to service.',
  health_cache_unavailable: "Fault health data can't be read right now. Try again shortly.",
  // D9c: server message always names the date; this fallback covers a missing message.
  fault_feed_not_live: "The fault feed data is unavailable or stale. Override is refused while the feed may not be live.",
};

const OVERRIDE_MIN = 10;
const OVERRIDE_MAX = 500;

type OpenGrounding = NonNullable<RecallLookup['grounding']>['open'][number];

/** "Grounded for safety recall MRD-2026-004 and stop-driving fault P0AA6". */
export function groundingHeader(open: OpenGrounding[]): string {
  const campaigns = open.filter((o) => o.reason !== 'fault' && o.campaign_id).map((o) => o.campaign_id as string);
  const codes = Array.from(new Set(open.filter((o) => o.reason === 'fault').flatMap((o) => o.fault_codes ?? []))).sort();
  const parts: string[] = [];
  if (campaigns.length) parts.push(`safety recall${campaigns.length === 1 ? '' : 's'} ${campaigns.join(', ')}`);
  if (codes.length) parts.push(`stop-driving fault${codes.length === 1 ? '' : 's'} ${codes.join(', ')}`);
  if (open.some((o) => o.reason === 'fault') && codes.length === 0) parts.push('a stop-driving fault');
  return parts.length ? `Grounded for ${parts.join(' and ')}` : 'Grounded';
}

interface GroundingBannerProps {
  recalls: RecallLookup;
  vehicleId: string;
  /** True for platform-admin and fleet-operator (the roles that act on the queue). */
  canReturnToService: boolean;
  /** Called on a 200 so the page reloads vehicle + recall state. */
  onReturned: () => void;
}

export default function GroundingBanner({ recalls, vehicleId, canReturnToService, onReturned }: GroundingBannerProps) {
  const [rtsError, setRtsError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // D8: track whether the last RTS refusal was fault_not_repaired (override button trigger)
  const [lastRtsReasonCode, setLastRtsReasonCode] = useState<string | null>(null);

  // Override modal state
  const [showOverrideModal, setShowOverrideModal] = useState(false);
  const [overrideReason, setOverrideReason] = useState('');
  const [overrideValidationError, setOverrideValidationError] = useState<string | null>(null);
  const [overrideError, setOverrideError] = useState<string | null>(null);
  const [overrideBusy, setOverrideBusy] = useState(false);

  if (!recalls.grounding?.grounded) return null;

  const header = groundingHeader(recalls.grounding.open);

  // Show the override button when: last RTS refusal was fault_not_repaired AND caller has write gate
  const showOverrideButton = lastRtsReasonCode === 'fault_not_repaired' && canReturnToService;

  async function returnToService() {
    setBusy(true);
    setRtsError(null);
    try {
      const base = (getApiEndpoint() ?? '').replace(/\/$/, '');
      const res = await authFetch(`${base}${FI_BASE}/groundings/${encodeURIComponent(vehicleId)}/return-to-service`, { method: 'POST' });
      if (res.status === 409) {
        let reason = 'Return to service refused.';
        let reasonCode = '';
        try {
          const b = await res.json() as { reason?: string; message?: string; campaign_ids?: string[] };
          reasonCode = b.reason ?? '';
          if (SERVER_MESSAGE_REASONS.has(reasonCode) && typeof b.message === 'string' && b.message) {
            reason = b.message;
          } else {
            reason = RTS_REASONS[reasonCode] ?? b.message ?? (reasonCode || 'Return to service refused.');
            if (b.campaign_ids?.length) reason += ` (${b.campaign_ids.join(', ')})`;
          }
        } catch { /* */ }
        setLastRtsReasonCode(reasonCode);
        setRtsError(reason);
        return;
      }
      if (!res.ok) { setRtsError('Return to service failed. Please try again.'); return; }
      setLastRtsReasonCode(null);
      onReturned();
    } catch {
      setRtsError('Return to service failed. Please try again.');
    } finally {
      setBusy(false);
    }
  }

  function openOverrideModal() {
    setOverrideReason('');
    setOverrideValidationError(null);
    setOverrideError(null);
    setShowOverrideModal(true);
  }

  async function submitOverride() {
    const trimmed = overrideReason.trim();
    if (trimmed.length < OVERRIDE_MIN) {
      setOverrideValidationError(`Reason must be at least ${OVERRIDE_MIN} characters (${trimmed.length} so far).`);
      return;
    }
    if (trimmed.length > OVERRIDE_MAX) {
      setOverrideValidationError(`Reason must be at most ${OVERRIDE_MAX} characters (${trimmed.length} entered).`);
      return;
    }
    setOverrideValidationError(null);
    setOverrideError(null);
    setOverrideBusy(true);
    try {
      const base = (getApiEndpoint() ?? '').replace(/\/$/, '');
      const res = await authFetch(
        `${base}${FI_BASE}/groundings/${encodeURIComponent(vehicleId)}/return-to-service-override`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ reason: trimmed }),
        },
      );
      if (res.status === 409) {
        let msg = 'Override refused.';
        try {
          const b = await res.json() as { reason?: string; message?: string; campaign_ids?: string[] };
          const code = b.reason ?? '';
          // D9c: fault_feed_not_live message names the date — show verbatim like current_stop_driving_fault.
          const OVERRIDE_SERVER_MSG = new Set(['current_stop_driving_fault', 'fault_feed_not_live']);
          if (OVERRIDE_SERVER_MSG.has(code) && typeof b.message === 'string' && b.message) {
            msg = b.message;
          } else {
            msg = OVERRIDE_REASONS[code] ?? b.message ?? (code || 'Override refused.');
            if (b.campaign_ids?.length) msg += ` (${b.campaign_ids.join(', ')})`;
          }
        } catch { /* */ }
        setOverrideError(msg);
        return;
      }
      if (res.status === 400) {
        let msg = 'Override not applied. Please try again.';
        try {
          const b = await res.json() as { error?: string };
          if (typeof b.error === 'string' && b.error) msg = b.error;
        } catch { /* */ }
        setOverrideError(msg);
        return;
      }
      if (!res.ok) {
        setOverrideError('Override not applied. Please try again.');
        return;
      }
      setShowOverrideModal(false);
      onReturned();
    } catch {
      setOverrideError('Override not applied. Please try again.');
    } finally {
      setOverrideBusy(false);
    }
  }

  return (
    <>
      <Alert
        type="error"
        data-testid="grounding-banner"
        header={header}
        action={
          canReturnToService ? (
            <SpaceBetween size="xs" direction="horizontal">
              <Button
                data-testid="rts-button"
                variant="primary"
                loading={busy}
                onClick={() => void returnToService()}
              >
                Return to service
              </Button>
              {showOverrideButton && (
                <Button
                  data-testid="rts-override-button"
                  variant="normal"
                  onClick={openOverrideModal}
                >
                  Return without a repair record…
                </Button>
              )}
            </SpaceBetween>
          ) : undefined
        }
      >
        <SpaceBetween size="xs">
          <span>This vehicle has been grounded and must not be operated until returned to service by an authorised operator.</span>
          {rtsError && <span data-testid="rts-error">{rtsError}</span>}
        </SpaceBetween>
      </Alert>

      {/* D8: Override modal — returns the car when the fault has disappeared from the health view */}
      <Modal
        visible={showOverrideModal}
        header="Return to service without a repair record"
        onDismiss={() => setShowOverrideModal(false)}
        footer={
          <Box float="right">
            <SpaceBetween size="xs" direction="horizontal">
              <Button variant="link" onClick={() => setShowOverrideModal(false)}>Cancel</Button>
              <Button
                data-testid="rts-override-confirm"
                variant="primary"
                loading={overrideBusy}
                onClick={() => void submitOverride()}
              >
                Return to service
              </Button>
            </SpaceBetween>
          </Box>
        }
      >
        <div data-testid="rts-override-modal">
          <SpaceBetween size="m">
            <Box variant="p">
              Use this override when the fault has disappeared from the vehicle health data
              and a repair record was not produced (for example, because the health data was
              regenerated). It closes only fault groundings — it never ends a recall grounding,
              and it is refused while the vehicle has a current stop-driving fault or an open
              safety recall.
            </Box>
            <Box variant="p">
              The reason you enter and your operator identity are recorded with the grounding
              record.
            </Box>
            <FormField
              label="Reason"
              description={`Why is a repair record not available? (${OVERRIDE_MIN}–${OVERRIDE_MAX} characters)`}
              errorText={overrideValidationError ?? undefined}
              data-testid="rts-override-validation"
            >
              <Textarea
                value={overrideReason}
                onChange={({ detail }) => {
                  setOverrideReason(detail.value);
                  setOverrideValidationError(null);
                }}
                placeholder="Describe why this vehicle can be returned to service without a repair record."
                rows={4}
              />
            </FormField>
            {overrideError && (
              <Alert type="error" data-testid="rts-override-error">{overrideError}</Alert>
            )}
          </SpaceBetween>
        </div>
      </Modal>
    </>
  );
}
