// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * ClearDTCModal — confirmation modal for the remote SOVD Clear DTC operation.
 *
 * HARD GATE H: The Clear button is only enabled when connectionStatus === 'connected'
 * (allow-list gate, fail-closed on undefined/null/any other value).
 *
 * HARD GATE I: The operator MUST check "I have verified the underlying repair is
 * complete" before the Clear button becomes enabled. The checkbox state is included
 * in the attestation payload sent to the API and the checkbox is reset to unchecked
 * on every new modal open.
 *
 * user_email for the attestation is sourced exclusively from the Cognito id-token
 * claim via useAuth().user.email — it is NEVER read from a user-editable field.
 */

import React, { useState, useEffect } from 'react';
import {
  Alert,
  Box,
  Button,
  Checkbox,
  KeyValuePairs,
  Modal,
  SpaceBetween,
} from '@cloudscape-design/components';
import { getCommandsApiBase } from '../../../utils/api-config';
import { awaitClearSettled, awaitCommandTerminalStatus, componentClearOutcome } from '../../../utils/sovdScanClient';
import { resolveClearComponent } from '../../../utils/dtcEcu';
import { useAuth } from '../../../auth/useAuth';
import { authFetch } from '../../../utils/authFetch';

// The attestation text is a hard-coded constant because it is also logged
// verbatim in the backend audit trail and must be byte-identical on both sides.
const ATTESTATION_TEXT = 'I have verified the underlying repair is complete';

interface DtcInfo {
  code: string;
  description?: string;
  firstSeenAt?: number;
  occurrenceCount?: number;
  ecu?: string;
}

interface ClearDTCModalProps {
  visible: boolean;
  onDismiss: () => void;
  onSuccess: () => void;
  dtc: DtcInfo;
  vehicleId: string;
  connectionStatus?: string | null;
  /**
   * Task 5.0 — data-source routing.
   *
   * When provided, the modal calls this instead of issuing a SOVD vehicle command.
   * Used for vehicle-telemetry rows that have no live ``faultState`` backing —
   * the clear is a database annotation (PATCH /api/v1/vehicles/{id}/dtcs/{dtcId})
   * rather than a vehicle interaction.
   *
   * The attestation dict (text, user_email, timestamp_ms) is passed as the sole
   * argument so the PATCH can write ``clearedAttestation`` and distinguish an
   * operator-attested clear from an unattested annotation (spec § D-3, Critical 3).
   *
   * HARD GATE H (connectionStatus === 'connected') is bypassed when this is present:
   * a platform clear does not require the vehicle to be connected.
   *
   * Spec § D-5 corollary: never call this for OEM1/cloud-telemetry vehicles — the
   * caller (VehicleDTCsTable) suppresses the Clear button entirely for those rows.
   */
  onPlatformClear?: (attestation: { text: string; user_email: string; timestamp_ms: number }) => Promise<void>;
}

/** Format epoch-ms (or epoch-s) as a locale string, returning 'N/A' on bad input. */
function formatEpochMs(ms?: number): string {
  if (typeof ms !== 'number' || ms <= 0) return 'N/A';
  const normalized = ms > 9_999_999_999 ? ms : ms * 1000;
  const d = new Date(normalized);
  return isNaN(d.getTime()) ? 'N/A' : d.toLocaleString();
}

const ClearDTCModal: React.FC<ClearDTCModalProps> = ({
  visible,
  onDismiss,
  onSuccess,
  dtc,
  vehicleId,
  connectionStatus,
  onPlatformClear,
}) => {
  // Checkbox state — MUST reset to false on every new modal open (HARD GATE I).
  const [attested, setAttested] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const { user } = useAuth();
  // Commands live on the CMS *commands* API (cms-{stage}-commands stack), NOT the
  // UI API. Using getApiEndpoint() here sent every clear to the UI API's
  // /{proxy+} and came back 404 "Endpoint not found" — see
  // issues/2026-09-29-dtc-commands-posted-to-ui-api-host/.
  const commandsApiBase = getCommandsApiBase();

  // Reset attestation checkbox whenever modal becomes visible (false → true).
  // This satisfies the "do NOT persist checkbox state across modal opens" constraint.
  useEffect(() => {
    if (visible) {
      setAttested(false);
      setError(null);
    }
  }, [visible]);

  // HARD GATE H: allow-list — only === 'connected' enables the button.
  // Fail-closed on undefined, null, 'disconnected', or any other value.
  const isConnected = connectionStatus === 'connected';

  // Clear button is enabled only when:
  //   - Platform-clear path (onPlatformClear provided): only the attestation checkbox
  //     matters — connection status is irrelevant because no vehicle command is sent.
  //   - Vehicle-clear path: BOTH conditions must be met:
  //       1. connectionStatus === 'connected'   (HARD GATE H)
  //       2. attestation checkbox is checked    (HARD GATE I)
  const canClear = onPlatformClear ? attested : (isConnected && attested);

  const handleClear = async () => {
    if (!canClear || !vehicleId) return;
    setSubmitting(true);
    setError(null);

    // ── Platform-clear path (no vehicle command) ──────────────────────────
    // Used when the DTC has no live faultState backing (table-only row on an
    // FWE vehicle). Calls the existing PATCH /api/v1/vehicles/{id}/dtcs/{dtcId}
    // path directly. Attestation is passed to the caller so it can write
    // clearedAttestation and distinguish this from an unattested annotation.
    // No command row.
    if (onPlatformClear) {
      try {
        await onPlatformClear({
          text: ATTESTATION_TEXT,
          // user_email sourced from Cognito claim — NEVER from a user-editable field.
          // Declared inline here rather than via the `userEmail` const below, because
          // that const is in the vehicle-clear section (after this return) and would
          // be in the temporal dead zone if referenced here.
          user_email: user?.email ?? '',
          timestamp_ms: Date.now(),
        });
        onSuccess();
        onDismiss();
      } catch (e: any) {
        setError(e?.message || 'Failed to clear DTC.');
      } finally {
        setSubmitting(false);
      }
      return;
    }

    // ── Vehicle-clear path (SOVD command) ────────────────────────────────
    // user_email sourced from Cognito claim — NEVER from a user-editable field.
    const userEmail = user?.email ?? '';

    // The ECU is the component the vehicle is asked to clear. A dtc-history row
    // with no `ecu` used to fall back to the literal string 'UNKNOWN', which no
    // vehicle has — so SOVD answered `FAILED — Unknown components: ['UNKNOWN']`
    // every time. Measured 2026-09-29: 179 of 179 ACTIVE rows carry no `ecu`, so
    // that fallback broke every clear in the platform, not an edge case.
    // resolveClearComponent prefers the row's own ecu and otherwise derives the
    // owning ECU from the code prefix, which is the platform's own convention.
    // See issues/2026-09-29-dtc-clear-fails-for-ecu-less-dtc-and-ui-reports-success/.
    const ecu = resolveClearComponent(dtc);

    const body = {
      command_type: 'clear_dtcs',
      components: [ecu],
      attestation: {
        text: ATTESTATION_TEXT,
        user_email: userEmail,
        timestamp_ms: Date.now(),
      },
    };

    const url = `${commandsApiBase}/api/commands/${vehicleId}`;

    /**
     * Inner attempt: fire the request, return the Response or throw on network error.
     */
    const attempt = async (): Promise<Response> => {
      return authFetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
    };

    try {
      let res: Response;
      try {
        res = await attempt();
      } catch (_networkErr) {
        // Network error (no response) — retry once with 500 ms backoff.
        await new Promise(resolve => setTimeout(resolve, 500));
        try {
          res = await attempt();
        } catch (retryErr: unknown) {
          const msg = retryErr instanceof Error ? retryErr.message : 'Network error';
          setError(`Network error after retry: ${msg}`);
          return;
        }
      }

      if (res.ok) {
        // HTTP 200 carries `status: 'SENT'` — published to MQTT, NOT cleared. The
        // vehicle's real outcome arrives ~1 s later over IoT and lands on the
        // command row. Treating the 200 as success is what reported a FAILED clear
        // of a CRITICAL fire-risk DTC as successful, with an operator attestation
        // on record asserting a verified repair. Poll for the terminal status.
        let commandId: string | undefined;
        try {
          const accepted = await res.json();
          commandId = accepted?.commandId ?? accepted?.correlationId;
        } catch {
          // fall through to the missing-id branch
        }

        if (!commandId) {
          setError(
            'The clear was accepted but returned no command id, so its outcome ' +
            'cannot be confirmed. Re-check the DTC before assuming it cleared.',
          );
          return;
        }

        const rawRow = await awaitCommandTerminalStatus(vehicleId, commandId);

        if (!rawRow) {
          // Poll ceiling. Outcome genuinely unknown — must NOT read as success.
          setError(
            'Timed out waiting for the vehicle to confirm the clear. It may still ' +
            'be in progress; re-check the DTC rather than assuming it cleared.',
          );
          return;
        }

        // FG6.4 (Warning 4): clearPending means the terminal status has landed but
        // _apply_revocations is still in flight (faultState + dtc-history writes).
        //
        // This MUST wait on the flag, not on terminal status. pollForTerminalStatus
        // returns on the first poll where the status is terminal, and the status is
        // already SUCCEEDED here — so re-calling awaitCommandTerminalStatus would
        // wait exactly one poll interval and return whether or not the revocation
        // settled. That is fail-open, and a fault the platform did not revoke
        // reappears on the vehicle's next idle tick.
        let row = rawRow;
        if ((rawRow as Record<string, unknown>).clearPending) {
          const settled = await awaitClearSettled(vehicleId, commandId);
          if (!settled) {
            setError(
              'The vehicle reported the DTC cleared, but the platform could not ' +
              'confirm the fault was revoked. Re-check the DTC rather than ' +
              'assuming it cleared.',
            );
            return;
          }
          row = settled;
        }

        if (row.status === 'SUCCEEDED') {
          // Even on SUCCEEDED, the backend may have written clearError: the vehicle
          // reported the DTC cleared but the platform could not revoke the fault
          // record (e.g. a DDB update failed in the response handler). A fault the
          // platform did not revoke will keep reappearing on the next idle tick.
          // FG3.4: Warning 3 — surface this instead of calling onSuccess.
          const clearError = (row as Record<string, unknown>).clearError;
          if (typeof clearError === 'string' && clearError) {
            setError(
              'The DTC was cleared on the vehicle, but the fault was not revoked — ' +
              'it may still appear as active.',
            );
            return;
          }

          // The command-level status is not enough. The sidecar emits SUCCEEDED
          // unconditionally for write commands, so a clear whose only component
          // reported CLEAR_FAILED still arrives here as SUCCEEDED — observed live
          // 2026-09-29. Check the per-component detail when the row carries it.
          const outcome = componentClearOutcome(row);
          if (outcome && outcome.cleared.length === 0) {
            setError(
              'The vehicle did not clear this DTC. The command was accepted but no ' +
              `ECU reported a successful clear (${outcome.failed.join(', ')}). ` +
              'The DTC is still active.',
            );
            return;
          }
          if (outcome && outcome.failed.length > 0) {
            // Partial: something cleared, something did not. Report rather than
            // rounding up to success, but do not claim total failure either.
            setError(
              `Partially cleared. Succeeded on ${outcome.cleared.join(', ')}; ` +
              `did not clear on ${outcome.failed.join(', ')}. Re-check the DTC.`,
            );
            return;
          }

          // Confirmed by the vehicle — now it is safe to notify and close.
          onSuccess();
          onDismiss();
          return;
        }

        // Terminal and not SUCCEEDED. Surface the vehicle's own reason verbatim
        // rather than a generic failure, because the reason is usually actionable
        // (an unresolvable component, a rate limit, a rejected precondition).
        const detail =
          (typeof row.response?.error === 'string' && row.response.error) ||
          (typeof row.reason === 'string' && row.reason) ||
          (typeof row.response?.reason === 'string' && row.response.reason) ||
          '';
        setError(
          `The vehicle did not clear this DTC (${row.status ?? 'unknown status'})` +
          (detail ? `: ${detail}` : '. No reason was reported.'),
        );
        return;
      }

      // 4xx / 5xx — display response body verbatim.
      let errorBody: string;
      try {
        const json = await res.json();
        errorBody = typeof json === 'object' ? JSON.stringify(json) : String(json);
      } catch {
        errorBody = await res.text().catch(() => `HTTP ${res.status}`);
      }
      setError(errorBody);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      visible={visible}
      onDismiss={onDismiss}
      header="Clear Diagnostic Trouble Code"
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onDismiss} disabled={submitting}>
              Cancel
            </Button>
            <Button
              variant="primary"
              onClick={handleClear}
              disabled={!canClear || submitting}
              loading={submitting}
              data-testid="clear-dtc-confirm-btn"
            >
              Clear DTC
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        {/* DTC summary card — all 5 required fields */}
        <KeyValuePairs
          columns={2}
          items={[
            { label: 'DTC Code',          value: dtc.code ?? 'N/A' },
            { label: 'ECU',               value: dtc.ecu ?? 'N/A' },
            { label: 'Description',       value: dtc.description ?? 'N/A' },
            { label: 'First Seen',        value: formatEpochMs(dtc.firstSeenAt) },
            { label: 'Occurrence Count',  value: String(dtc.occurrenceCount ?? 'N/A') },
          ]}
        />

        {/* Platform-clear info note — shown when no live faultState backs this DTC */}
        {onPlatformClear && (
          <Alert type="info">
            No active vehicle fault is recorded for this code. Confirming will mark
            the DTC cleared in the history record only — no vehicle command will be
            sent. The attestation below is still required.
          </Alert>
        )}

        {/* Attestation checkbox — HARD GATE I */}
        <Checkbox
          checked={attested}
          onChange={({ detail }) => setAttested(detail.checked)}
          data-testid="attestation-checkbox"
        >
          {ATTESTATION_TEXT}
        </Checkbox>

        {/* Error alert — shown verbatim on 4xx or network-retry failure */}
        {error && (
          <Alert
            type="error"
            dismissible
            onDismiss={() => setError(null)}
          >
            {error}
          </Alert>
        )}
      </SpaceBetween>
    </Modal>
  );
};

export default ClearDTCModal;
