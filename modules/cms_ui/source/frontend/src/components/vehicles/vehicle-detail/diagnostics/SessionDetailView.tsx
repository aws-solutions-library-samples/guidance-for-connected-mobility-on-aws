// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// SessionDetailView — Session drill-in for the Diagnostics tab IA redesign.
//
// Spec: `.kiro/specs/2026-09-24-cms-diagnostics-tab-ia-redesign`
//       § Design 4 — "The poll is owned by the panel, not the view"
//       Task 3.3
//
// CRITICAL OWNERSHIP RULE:
//   This component accepts poll data as PROPS.  It does NOT own the poll.
//   Zero interval-based or timeout-based polling.  The panel (VehicleDiagnosticsPanel)
//   owns the poll and passes session-scoped data down; navigating away from this
//   view must not abort a running routine (spec § Design 4).
//
// Structure (spec § Design 4, Q7):
//   - Header: ← Back to sessions (onBack callback)
//   - <Container> "Routine results"      — expanded; uses the renderer registry, unchanged
//   - <ExpandableSection> "ECU & freeze frames"   — collapsed by default (technician)
//   - <ExpandableSection> "Live data & identity drift" — collapsed by default (technician)
//   - <Container> "Evidence & notes"    — what dispatch consumes
//
// No inner tab-set: the vehicle detail page is already a tab surface (spec Q7).
// Renderers are IMPORTED, never edited (standing rule 1 — renderer parity guard).

import React, { useState } from 'react';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import Cards from '@cloudscape-design/components/cards';
import Badge from '@cloudscape-design/components/badge';
import Alert from '@cloudscape-design/components/alert';
import Textarea from '@cloudscape-design/components/textarea';

import { rendererFor } from '../routine-renderers';
import type { RoutineResponse } from '../routine-renderers';
import { MANIFEST_ECU_LABELS, ECU_OPTIONS } from '../ecu_names';
import {
  commandDisplayName,
  commandStatusWord,
  commandTimeLabel,
  isScanCommand,
  IN_FLIGHT_STATUSES,
} from './commandLabels';
import { normalizeSovdRow, summarizeScanRow } from '@/utils/sovdRow';
import type {
  SessionCommandEntry,
  EcuDiagnosticResult,
  LiveDataResult,
  IdentityResult,
  EcuInventoryItem,
  CatalogEntry,
} from '../VehicleDiagnosticsPanel';
import type { SovdResultComponents } from '@/utils/sovdRow';
import { FREEZE_FRAME_LABELS, formatFreezeFrameValue, sortFreezeFrameSignals } from './freezeFrameLabels';

// ── Helpers ──────────────────────────────────────────────────────────────────

/** Resolve a human-readable label for an ECU name — mirrors the helper in the panel. */
function resolveEcuLabel(ecuName: string): string {
  if (ecuName in MANIFEST_ECU_LABELS) {
    return MANIFEST_ECU_LABELS[ecuName];
  }
  const sidecarEntry = ECU_OPTIONS.find(e => e.value === ecuName);
  if (sidecarEntry) {
    return sidecarEntry.label;
  }
  return ecuName;
}

/**
 * What one scan row found, in words: "Codes found: C0035 (Brake). 7 ECUs answered."
 * Every scan row gets this line instead of the raw JSON drawer; "ECU & freeze
 * frames" below shows only the newest full scan, so the line keeps each earlier
 * scan's codes in view (issue 2026-11-12-fleet-console-raw-labels, review cycle 1 W1).
 */
function scanFindingsText(input: object): string | null {
  const row = normalizeSovdRow(input);
  const summary = summarizeScanRow(row);
  if (summary.results === 'unavailable') {
    if (summary.offloaded) return 'The results are stored outside this view.';
    // No results map at all: an older row, or an oversize answer that wasn't
    // stored. Nothing is known about what the ECUs said, so say nothing
    // (review cycle 2 W1).
    if (row.resultComponents === undefined) return null;
    return 'No ECU answered.';
  }
  const codes: string[] = [];
  for (const d of summary.dtcs) {
    const label = d.ecu ? `${d.code} (${resolveEcuLabel(d.ecu)})` : d.code;
    if (!codes.includes(label)) codes.push(label);
  }
  const n = summary.ecusAnswered;
  const answered = `${n} ECU${n === 1 ? '' : 's'} answered.`;
  const found = codes.length > 0 ? `Codes found: ${codes.join(', ')}.` : 'No codes found.';
  const incomplete = summary.results === 'partial' ? ' The scan is incomplete.' : '';
  return `${found} ${answered}${incomplete}`;
}

// ── Props ─────────────────────────────────────────────────────────────────────

export interface SessionDetailViewProps {
  /** The session being displayed. */
  sessionId: string;

  /** Commands for this specific session (already filtered by caller). */
  sessionCommands: SessionCommandEntry[];

  /**
   * Called when the operator clicks "← Back to sessions". When absent the back
   * button is not rendered (the Diagnostics tab shows this view in a modal,
   * whose Close does the same job). The parent controls visibility; this
   * component never mutates it.
   */
  onBack?: () => void;

  // ── Technician data (collapsed by default, spec § Design 4) ───────────────

  /** T7.1a: per-ECU diagnostic state with unreachable reasons. Optional. */
  ecuDiagnosticResult?: EcuDiagnosticResult;

  /**
   * T7.1a: SOVD scan ECU cards from the scan response components map.
   * Each entry carries dtcCount and hasFreezeFrame (pre-computed by caller).
   */
  ecuCards?: Array<{ id: string; dtcCount: number; hasFreezeFrame: boolean }>;

  /**
   * Full answered map from the session's stored scan row (summarizeScanRow.answered).
   * Used to render per-ECU DTC codes and freeze-frame values below the card grid.
   * Present when ECU data was derived from a stored row; absent when falling back
   * to the in-page ecuAnsweredFromPoll state (current session, scan not yet stored).
   */
  ecuAnswered?: SovdResultComponents;

  /**
   * W1: timestamp of the stored scan row (respondedAt ?? submittedAt).
   * Displayed as "Scan read <date>" in the ECU & freeze frames section so the
   * operator knows when the data was taken. Absent when falling back to the
   * in-page poll state.
   */
  scanReadAt?: string;

  /** The stored scan is partial: some ECUs didn't answer, so a code can be missing. */
  scanPartial?: boolean;

  /**
   * DTC catalog — used to look up human-readable descriptions for DTC codes.
   * Entry whose dtc_code matches a DTC code on the scan row supplies the description.
   * Optional; when absent, only the code is shown.
   */
  catalog?: CatalogEntry[];

  /** T7.1a: ECU inventory list. Optional. */
  ecuInventory?: EcuInventoryItem[];

  /** T7.1a: live data readings per ECU. Optional. */
  liveDataResult?: LiveDataResult;

  /** T7.1a: identity/drift result. Optional. */
  identityResult?: IdentityResult;

  // ── Evidence & notes ──────────────────────────────────────────────────────

  /** Any notes the operator has entered. */
  notes?: string;
  /** Called when the operator edits the notes textarea. */
  onNotesChange?: (value: string) => void;
  /**
   * Whether notes can be added here. Notes go out with this visit's dispatch,
   * so only the current session is editable; an older session says so
   * instead of showing a text box that saves nothing. Defaults to true.
   */
  notesEditable?: boolean;

  /**
   * Whether this session is terminal (dispatched).
   * If true, notes are read-only and the evidence section shows the dispatched state.
   */
  dispatched?: boolean;
  /** RO id when dispatched — shown in evidence section. */
  dispatchedRoId?: string;
}

// ── Sub-components ────────────────────────────────────────────────────────────

/**
 * Routine results — expanded by default.
 * Uses the renderer registry exactly as the existing SessionLog does.
 * Standing rule 1: renderers are imported, never edited.
 */
function RoutineResultsSection({ sessionCommands }: { sessionCommands: SessionCommandEntry[] }) {
  if (sessionCommands.length === 0) {
    return (
      <Box data-testid="routine-results-empty">
        <Box variant="p" color="text-status-inactive">
          No routine results for this session yet.
        </Box>
      </Box>
    );
  }

  return (
    <Box data-testid="routine-results-list">
      {sessionCommands.map((cmd, index) => {
        const id = cmd.commandId ?? `cmd-${index}`;
        // In words: "Fault scan: succeeded, 9:11:34 AM", not
        // "read_dtcs → SUCCEEDED (11/12/2026, 9:11:34 AM)"
        // (issue 2026-11-12-fleet-console-raw-labels).
        const routineLabel = commandDisplayName(cmd);
        const status = cmd.status ?? 'UNKNOWN';
        const statusWord = commandStatusWord(status);
        const submittedAt = cmd.submittedAt ?? '';
        const hasReason = cmd.reason !== undefined && cmd.reason !== null && cmd.reason.trim() !== '';
        // A RATE_LIMITED attempt is explained by its status: the vehicle was
        // busy and asked for a retry. Live rows carry `response.retry_after_ms`,
        // not `reason`, so without this every retried attempt showed the
        // "no explanation" warning next to a session the table calls Complete
        // (issue 2026-09-25-diagnostics-ia-uat-defects, review S8).
        const rateLimitedNote =
          status === 'RATE_LIMITED' && !hasReason
            ? 'the vehicle was busy and asked to retry later'
            : undefined;
        const scanLine =
          isScanCommand(cmd) && (status === 'SUCCEEDED' || status === 'PARTIAL')
            ? scanFindingsText(cmd)
            : null;
        // A scan's findings line is its explanation (a PARTIAL scan says it is
        // incomplete), so it gets no "no explanation" warning.
        const showSilentFailureBanner =
          status !== 'SUCCEEDED' &&
          !IN_FLIGHT_STATUSES.has(status) &&
          !hasReason &&
          rateLimitedNote === undefined &&
          scanLine === null;
        const submittedLabel = commandTimeLabel(submittedAt);

        // Renderer registry — same discipline as the existing SessionLog in the panel.
        // Only render for SUCCEEDED entries with a response payload. A fault scan gets
        // none: its codes are in its scanLine and, for the newest full scan, under
        // "ECU & freeze frames"; the fallback would be the raw JSON drawer.
        let responseDrawer: React.ReactNode = null;
        if (
          status === 'SUCCEEDED' &&
          cmd.response !== undefined &&
          cmd.response !== null &&
          !isScanCommand(cmd)
        ) {
          const routineId = cmd.routineId ?? cmd.type ?? '';
          const Renderer = rendererFor(routineId);
          const responseAsRoutine = cmd.response as RoutineResponse;
          responseDrawer = (
            <Renderer response={responseAsRoutine} routineId={routineId} commandId={id} />
          );
        }

        return (
          <Box key={id} margin={{ bottom: 'xs' }} data-testid={`routine-result-entry-${id}`}>
            <Box variant="p" data-testid={`routine-result-line-${id}`}>
              <strong>{routineLabel}</strong>
              {`: ${statusWord}`}
              {submittedLabel ? `, ${submittedLabel}` : ''}
              {hasReason ? `: ${cmd.reason}` : ''}
              {rateLimitedNote ? `: ${rateLimitedNote}` : ''}
            </Box>
            {scanLine && (
              <Box variant="p" color="text-body-secondary" data-testid={`routine-result-scan-${id}`}>
                {scanLine}
              </Box>
            )}
            {showSilentFailureBanner && (
              <Alert
                type="warning"
                data-testid={`routine-result-silent-failure-${id}`}
              >
                {`The vehicle's answer was "${statusWord}", with no explanation. Retry, or check the command history for details.`}
              </Alert>
            )}
            {responseDrawer}
          </Box>
        );
      })}
    </Box>
  );
}

/**
 * ECU & freeze frames — collapsed by default (technician content).
 * Contains: ECU cards, freeze-frame badges, ECU inventory disclosure.
 */
function EcuAndFreezeFramesContent({
  ecuCards,
  ecuDiagnosticResult,
  ecuInventory,
  ecuAnswered,
  catalog,
  scanReadAt,
  scanPartial,
}: {
  ecuCards?: Array<{ id: string; dtcCount: number; hasFreezeFrame: boolean }>;
  ecuDiagnosticResult?: EcuDiagnosticResult;
  ecuInventory?: EcuInventoryItem[];
  ecuAnswered?: SovdResultComponents;
  catalog?: CatalogEntry[];
  scanReadAt?: string;
  scanPartial?: boolean;
}) {
  const [ecuInventoryExpanded, setEcuInventoryExpanded] = useState(false);

  const hasEcuCards = ecuCards && ecuCards.length > 0;
  const hasUnreachableReasons =
    ecuDiagnosticResult &&
    Object.values(ecuDiagnosticResult.components ?? {}).some(e => !!e.unreachableReason);
  const hasEcuAnswered =
    ecuAnswered && Object.values(ecuAnswered).some(e => (e.dtcs?.length ?? 0) > 0);

  if (!hasEcuCards && !hasUnreachableReasons && !hasEcuAnswered && (!ecuInventory || ecuInventory.length === 0)) {
    return (
      <Box variant="p" color="text-status-inactive" data-testid="ecu-section-empty">
        No ECU data available for this session.
      </Box>
    );
  }

  // Applicable inventory items only (C15: items with applicable === false are excluded)
  const applicableInventory = (ecuInventory ?? []).filter(item => item.applicable !== false);

  return (
    <Box>
      {/* W1: show when the scan data was taken */}
      {scanReadAt && (() => {
        const d = new Date(scanReadAt);
        const label = isNaN(d.getTime()) ? scanReadAt : d.toLocaleString();
        return (
          <Box variant="p" color="text-status-inactive" data-testid="scan-read-at">
            {`Scan read ${label}`}
            {scanPartial ? " — some ECUs didn't answer, so a fault code can be missing" : ''}
          </Box>
        );
      })()}
      {/* ECU cards + freeze-frame badges */}
      {hasEcuCards && (
        <Box margin={{ bottom: 's' }}>
          <Cards
            data-testid="ecu-cards"
            items={ecuCards!}
            cardDefinition={{
              header: item => (
                <Box>
                  {resolveEcuLabel(item.id)}
                  {item.hasFreezeFrame && (
                    <Badge color="blue" data-testid={`freeze-frame-badge-${item.id}`}>
                      Freeze Frame
                    </Badge>
                  )}
                </Box>
              ),
              sections: [
                {
                  id: 'dtcCount',
                  content: item => `${item.dtcCount} DTC${item.dtcCount !== 1 ? 's' : ''}`,
                },
              ],
            }}
          />
        </Box>
      )}

      {/* Per-ECU DTC codes with catalog descriptions and freeze-frame values.
          Rendered when ecuAnswered is present (derived from a stored scan row).
          For each ECU that has DTCs: code + description + one line per freeze-frame
          signal ("<label>: <value> <unit>"). Non-numeric values are skipped. */}
      {ecuAnswered && Object.entries(ecuAnswered).map(([ecuName, ecuResult]) => {
        const dtcs = ecuResult.dtcs ?? [];
        if (dtcs.length === 0) return null;
        return (
          <Box key={ecuName} margin={{ bottom: 's' }} data-testid={`ecu-dtc-detail-${ecuName}`}>
            <Box variant="p"><strong>{resolveEcuLabel(ecuName)}</strong></Box>
            {dtcs.map(dtc => {
              const catalogEntry = catalog?.find(e => e.dtc_code === dtc.code);
              const ff = dtc.freeze_frame as Record<string, { value: unknown; unit: string }> | null | undefined;
              const ffEntries = ff ? sortFreezeFrameSignals(Object.entries(ff)) : [];
              return (
                <Box key={dtc.code} margin={{ left: 's', bottom: 'xs' }} data-testid={`dtc-detail-${ecuName}-${dtc.code}`}>
                  <Box variant="p">
                    <strong>{dtc.code}</strong>
                    {catalogEntry?.description ? `: ${catalogEntry.description}` : ''}
                  </Box>
                  {ffEntries.map(([signal, sigData]) => {
                    const rawValue = sigData?.value;
                    // Non-numeric values are skipped.
                    const numValue = typeof rawValue === 'number'
                      ? rawValue
                      : (typeof rawValue === 'string' && rawValue.trim() !== '' && !isNaN(Number(rawValue))
                        ? Number(rawValue)
                        : null);
                    if (numValue === null) return null;
                    const label = FREEZE_FRAME_LABELS[signal] ?? signal;
                    const unit = typeof sigData?.unit === 'string' ? sigData.unit : '';
                    return (
                      <Box
                        key={signal}
                        variant="p"
                        data-testid={`freeze-frame-value-${ecuName}-${dtc.code}-${signal}`}
                      >
                        {`${label}: ${formatFreezeFrameValue(numValue, unit)}`}
                      </Box>
                    );
                  })}
                </Box>
              );
            })}
          </Box>
        );
      })}

      {/* ECU unreachable reasons (verbatim from server, F22 Decision 2) */}
      {hasUnreachableReasons && (
        <Box margin={{ bottom: 's' }}>
          {Object.entries(ecuDiagnosticResult!.components ?? {})
            .filter(([, entry]) => !!entry.unreachableReason)
            .map(([ecuName, entry]) => (
              <Box key={ecuName} margin={{ bottom: 'xs' }} data-testid={`ecu-unreachable-${ecuName}`}>
                <Box variant="p">
                  {`${resolveEcuLabel(ecuName)}: ${entry.unreachableReason}`}
                </Box>
              </Box>
            ))}
        </Box>
      )}

      {/* ECU inventory disclosure — lazy-mounted per DX8/F22 Decision 1 */}
      {applicableInventory.length > 0 && (
        <ExpandableSection
          headerText="ECU inventory"
          data-testid="ecu-inventory-disclosure"
          expanded={ecuInventoryExpanded}
          onChange={({ detail }) => setEcuInventoryExpanded(detail.expanded)}
        >
          {ecuInventoryExpanded && (
            <Box data-testid="ecu-inventory-content">
              {applicableInventory.map(item => (
                <Box key={item.ecuName} margin={{ bottom: 'xs' }}>
                  <Box variant="p">
                    {`${item.label ?? resolveEcuLabel(item.ecuName)}: ${item.reachable ? 'Reachable' : `Not reachable${item.unreachableReason ? ` — ${item.unreachableReason}` : ''}`}`}
                  </Box>
                </Box>
              ))}
            </Box>
          )}
        </ExpandableSection>
      )}
    </Box>
  );
}

/**
 * Live data & identity drift — collapsed by default (technician content).
 */
function LiveDataAndDriftContent({
  liveDataResult,
  identityResult,
}: {
  liveDataResult?: LiveDataResult;
  identityResult?: IdentityResult;
}) {
  const liveDataEntries = Object.entries(liveDataResult?.components ?? {});
  const driftEntries = Object.entries(identityResult?.components ?? {});

  if (liveDataEntries.length === 0 && driftEntries.length === 0) {
    return (
      <Box variant="p" color="text-status-inactive" data-testid="live-data-section-empty">
        No live data or identity drift data available for this session.
      </Box>
    );
  }

  return (
    <Box>
      {/* Live data readings */}
      {liveDataEntries.length > 0 && (
        <Box margin={{ bottom: 's' }} data-testid="live-data-section">
          <Header variant="h3">Live data</Header>
          {liveDataEntries.map(([ecuName, entry]) => (
            <Box key={ecuName} margin={{ bottom: 'xs' }}>
              <Box variant="p">
                {`${resolveEcuLabel(ecuName)}: DID ${entry.did ?? '—'} = ${entry.value ?? '—'}${entry.unit ? ` ${entry.unit}` : ''}`}
              </Box>
            </Box>
          ))}
        </Box>
      )}

      {/* Identity / drift */}
      {driftEntries.length > 0 && (
        <Box data-testid="identity-drift-section">
          <Header variant="h3">Identity and version drift</Header>
          {driftEntries.map(([ecuName, entry]) => {
            const actual = entry.actual;
            const expected = entry.expected;
            const delta = entry.delta;
            const swDrift = delta?.sw;
            const hwDrift = delta?.hw;
            const cannotVerifySw = expected === null || swDrift === 'unknown';
            const cannotVerifyHw = expected === null || hwDrift === 'unknown';

            return (
              <Box key={ecuName} margin={{ bottom: 's' }}>
                <Box variant="p"><strong>{resolveEcuLabel(ecuName)}</strong></Box>
                {actual && (
                  <>
                    <Box variant="p">{`SW actual: ${actual.sw_version ?? '—'}`}</Box>
                    <Box variant="p">
                      {cannotVerifySw
                        ? 'SW expected: cannot verify'
                        : `SW expected: ${expected?.sw_version ?? '—'}`}
                    </Box>
                    {swDrift && !cannotVerifySw
                      ? <Box variant="p">{`SW delta: ${swDrift}`}</Box>
                      : cannotVerifySw
                        ? <Box variant="p">SW delta: unknown</Box>
                        : <Box variant="p">SW delta: none</Box>
                    }
                    <Box variant="p">{`HW actual: ${actual.hw_version ?? '—'}`}</Box>
                    <Box variant="p">
                      {cannotVerifyHw
                        ? 'HW expected: cannot verify'
                        : `HW expected: ${expected?.hw_version ?? '—'}`}
                    </Box>
                    {hwDrift && !cannotVerifyHw
                      ? <Box variant="p">{`HW delta: ${hwDrift}`}</Box>
                      : cannotVerifyHw
                        ? <Box variant="p">HW delta: unknown</Box>
                        : <Box variant="p">HW delta: none</Box>
                    }
                  </>
                )}
              </Box>
            );
          })}
        </Box>
      )}
    </Box>
  );
}

// ── Main component ─────────────────────────────────────────────────────────────

/**
 * SessionDetailView — detail surface for one diagnostic session.
 *
 * POLL OWNERSHIP: this component does NOT own any poll.  It receives all
 * session data as props.  The poll lives in VehicleDiagnosticsPanel and
 * must continue running while this view is mounted (spec § Design 4).
 */
const SessionDetailView: React.FC<SessionDetailViewProps> = ({
  sessionId,
  sessionCommands,
  onBack,
  ecuDiagnosticResult,
  ecuCards,
  ecuAnswered,
  scanReadAt,
  scanPartial,
  catalog,
  ecuInventory,
  liveDataResult,
  identityResult,
  notes = '',
  onNotesChange,
  notesEditable = true,
  dispatched = false,
  dispatchedRoId,
}) => {
  return (
    <Box data-testid={`session-detail-view-${sessionId}`}>
      {/* Header: ← Back to sessions. Rendered only when the parent supplies
          onBack; inside the session-detail modal the modal's Close does this. */}
      {onBack && (
        <Box margin={{ bottom: 'm' }}>
          <Button
            variant="link"
            iconName="arrow-left"
            onClick={onBack}
            data-testid="session-detail-back-button"
          >
            ← Back to sessions
          </Button>
        </Box>
      )}

      {/* ── Routine results — EXPANDED (not in an ExpandableSection) ── */}
      <Container
        header={<Header variant="h2">Routine results</Header>}
        data-testid="routine-results-container"
      >
        <RoutineResultsSection sessionCommands={sessionCommands} />
      </Container>

      {/* ── ECU & freeze frames — COLLAPSED (technician content) ── */}
      <Box margin={{ top: 'm' }}>
        <ExpandableSection
          headerText="ECU & freeze frames"
          data-testid="ecu-freeze-frames-section"
          // collapsed by default — defaultExpanded is NOT set
        >
          <EcuAndFreezeFramesContent
            ecuCards={ecuCards}
            ecuDiagnosticResult={ecuDiagnosticResult}
            ecuInventory={ecuInventory}
            ecuAnswered={ecuAnswered}
            catalog={catalog}
            scanReadAt={scanReadAt}
            scanPartial={scanPartial}
          />
        </ExpandableSection>
      </Box>

      {/* ── Live data & identity drift — COLLAPSED (technician content) ── */}
      <Box margin={{ top: 'm' }}>
        <ExpandableSection
          headerText="Live data & identity drift"
          data-testid="live-data-drift-section"
          // collapsed by default — defaultExpanded is NOT set
        >
          <LiveDataAndDriftContent
            liveDataResult={liveDataResult}
            identityResult={identityResult}
          />
        </ExpandableSection>
      </Box>

      {/* ── Evidence & notes — what dispatch consumes ── */}
      <Box margin={{ top: 'm' }}>
        <Container
          header={<Header variant="h2">Evidence & notes</Header>}
          data-testid="evidence-notes-container"
        >
          {dispatched && dispatchedRoId && (
            <Box margin={{ bottom: 's' }}>
              <Box variant="p" color="text-status-success" data-testid="dispatched-ro-link">
                {`Dispatched — Service order: ${dispatchedRoId}`}
              </Box>
              <Box variant="p" color="text-status-inactive">
                This session is complete. Further diagnostics require a new session.
              </Box>
            </Box>
          )}
          {dispatched && !dispatchedRoId && (
            <Box margin={{ bottom: 's' }}>
              <Box variant="p" color="text-status-inactive" data-testid="dispatched-no-ro">
                This session has been dispatched.
              </Box>
            </Box>
          )}
          {!dispatched && !notesEditable && (
            <Box variant="p" color="text-status-inactive" data-testid="evidence-notes-not-current">
              Notes and dispatch apply to the current session only. This is an earlier session.
            </Box>
          )}
          {!dispatched && notesEditable && (
            <Box>
              <Box variant="p" color="text-label" margin={{ bottom: 'xs' }}>
                Session notes
              </Box>
              <Textarea
                value={notes}
                onChange={({ detail }) => onNotesChange?.(detail.value)}
                placeholder="Add notes for the service order (optional)"
                rows={4}
                data-testid="evidence-notes-textarea"
                disabled={dispatched}
              />
            </Box>
          )}
        </Container>
      </Box>
    </Box>
  );
};

export default SessionDetailView;
