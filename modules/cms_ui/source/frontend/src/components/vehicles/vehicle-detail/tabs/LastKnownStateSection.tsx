// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Last Known State section — mounted inside the Remote Commands tab (spec
// 2026-12-01-fwe-last-known-state § D11).
//
// Template picker: select a template the car holds; Get once / Watch 1, 5, 15 min / Stop
// through the existing commands API (command_type "state_template"), buttons behind the
// write gate. Values table: Signal · Value and unit · Reported by the car at · Age ·
// Template (all signals, picker only drives commands and status — B-W5).
// "Templates on this car" with D6 deployment labels.
//
// Polling (B-C2, B-S1):
//   - Get once: once per second for 10 s after the command.
//   - Watch: state-driven effect keyed on watchUntil (session deactivateAt).
//     While watchUntil != null && now < watchUntil + period + 10 s, polls every
//     max(1 s, min(periodMs, 5 s)). Decides whether to continue AFTER each fetch
//     from the data just received. Pauses while page is hidden; fires one fetch on
//     visibilitychange → visible. Runs for readers too (not gated on canWrite).
//     Stops on template change, vehicle change, and unmount.
//     The Watch click only triggers one immediate fetch; the effect handles the rest.
//
// Generation ref (B-S1, W2): every change to vehicleId or effectiveTemplate increments
// a generation counter. Keyed on effectiveTemplate (not selectedTemplate) so re-picking
// the same template as the current default does not stop a running Watch (P9 fix).
// Bumped on unmount to cancel any in-flight sendCmd. sendCmd reads the generation at
// the start and returns after each await if it has changed.
//
// Effect declaration order matters: the generation effect is declared before the mount
// fetch effect so fetchData always captures the already-bumped generation.

import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  ButtonDropdown,
  Container,
  Header,
  Select,
  SpaceBetween,
  StatusIndicator,
  Table,
} from '@cloudscape-design/components';

import { getLastKnownState, sendStateTemplateCommand } from '../../../../api/lastKnownStateClient';
import type { LksResponse } from '../../../../api/lastKnownStateClient';
import type { StateTemplateCommandBody } from '../../../../api/lastKnownStateClient';
import type { LksSession, LksTemplate } from './lastKnownStateStatus';
import { lastKnownStateStatus, formatLksTime } from './lastKnownStateStatus';

// ── Constants ────────────────────────────────────────────────────────────────

/** Seconds of polling after "Get once" (D11). */
export const GET_ONCE_POLL_SECS = 10;

/** How often (ms) we poll during the Get Once window. */
const GET_ONCE_POLL_MS = 1_000;

/** Minimum Watch poll interval (ms). */
const WATCH_POLL_MIN_MS = 1_000;

/** Maximum Watch poll interval (ms). */
const WATCH_POLL_MAX_MS = 5_000;

export interface LastKnownStateSectionProps {
  vehicleId: string;
  /** platform-admin, or fleet-operator on this vehicle's fleet. */
  canWrite: boolean;
}

// ── Helpers ──────────────────────────────────────────────────────────────────

function ageLabel(carTimeMs: number | null, now: number): string {
  if (carTimeMs == null) return '—';
  const diff = now - carTimeMs;
  if (diff < 0) return '< 1 s';
  const s = Math.floor(diff / 1_000);
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} min`;
  return `${Math.floor(m / 60)} h`;
}

/** Returns the D11 deployment label for a template row (B-W7: N of M for any status). */
export function deploymentLabel(t: LksTemplate, nowMs: number = Date.now()): string {
  const status = t.syncStatus;
  const since = t.carSyncSince;
  // null or 0: no known time (Flink removes carSyncSince when it has none; 0 is guarded too).
  const sinceStr = since ? formatLksTime(since, nowMs, false) : null;
  const undecodable = t.undecodableSignals?.length ?? 0;
  const totalSignals = t.signalCount;

  if (status === 'NOT_SENT' && t.syncReason) {
    return `Not sent: ${t.syncReason}`;
  }
  if (status === 'NOT_SENT') {
    return 'Not sent';
  }

  // Undecodable suffix applies to any status that has undecodable signals (B-W7).
  function undecodableSuffix(): string {
    if (undecodable === 0) return '';
    const ofStr = totalSignals != null ? ` of ${totalSignals}` : '';
    return ` — the car can't decode ${undecodable}${ofStr} signals`;
  }

  if (status === 'HEALTHY') {
    const base = sinceStr ? `On the car since ${sinceStr}` : 'On the car';
    return `${base}${undecodableSuffix()}`;
  }
  if (status === 'PENDING') {
    // "sent HH:MM" uses the cloud-to-car send time (SYNC.lastSentAt), not carSyncSince.
    const sentAt = t.sentAt;
    const sentStr = sentAt != null
      ? `Waiting for the car (sent ${formatLksTime(sentAt, nowMs, false)})`
      : 'Waiting for the car';
    return `${sentStr}${undecodableSuffix()}`;
  }
  if (status === 'MISSING') {
    return `Not confirmed after 3 check-ins${undecodableSuffix()}`;
  }
  if (status === 'OUTDATED') {
    return `Template version mismatch — waiting for car to update${undecodableSuffix()}`;
  }
  return status ?? 'Unknown';
}

/** Compute the Watch poll interval from the template strategy. */
function watchPollMs(template: LksTemplate | null): number {
  const periodMs = template?.strategy?.periodic?.periodMs ?? null;
  if (periodMs == null) return WATCH_POLL_MIN_MS;
  return Math.max(WATCH_POLL_MIN_MS, Math.min(periodMs, WATCH_POLL_MAX_MS));
}

/** True if we should be polling during a Watch for this session at time `now`.
 * W2 fix: drop the operation check — a fetch_snapshot leaves deactivateAt unchanged
 * (FWE keeps the template active), so Get once during a Watch no longer stops the poll.
 * A deactivate sets deactivateAt to now, so polling ends after period + 10 s.
 */
function shouldWatchPoll(session: LksSession | null, template: LksTemplate | null, now: number): boolean {
  if (!session) return false;
  if (!session.deactivateAt) return false;
  const periodMs = template?.strategy?.periodic?.periodMs ?? WATCH_POLL_MAX_MS;
  const pollUntil = session.deactivateAt + periodMs + 10_000;
  return now < pollUntil;
}

// ── Component ────────────────────────────────────────────────────────────────

export default function LastKnownStateSection({ vehicleId, canWrite }: LastKnownStateSectionProps) {
  const [data, setData] = useState<LksResponse | null>(null);
  const [fetchError, setFetchError] = useState<string | null>(null);
  const [selectedTemplate, setSelectedTemplate] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const [commandError, setCommandError] = useState<string | null>(null);
  const [now, setNow] = useState(() => Date.now());

  // Generation ref (B-S1, W2): incremented on vehicleId / effectiveTemplate change and
  // on unmount; sendCmd reads it at start and returns after each await if changed.
  const generationRef = useRef(0);

  // Track Get Once polling state
  const getOncePollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const getOncePollCountRef = useRef(0);

  // Track Watch polling state (cleared by stopWatchPoll and by the Watch poll effect cleanup)
  const watchPollRef = useRef<ReturnType<typeof setInterval> | null>(null);

  // Latest fetched data, for the Watch poll's post-fetch continue check
  const latestDataRef = useRef<LksResponse | null>(null);

  // Tracks current vehicleId for the confirmation poll (keyed only on vehicleId, not template).
  // Updated on every render so the interval callback can detect vehicle changes.
  const vehicleIdRef = useRef<string>(vehicleId);
  vehicleIdRef.current = vehicleId;

  // Post-POST confirmation poll (W1): chained setTimeout that fires every 1 s for up to
  // 10 s after an activate or deactivate until the session's lastCommandId matches the
  // POST response's commandId. Keyed only on vehicleId so it survives template changes.
  const confirmPollRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const confirmActiveRef = useRef(false);

  // ── Clock tick — update `now` once per second for age/status freshness ───
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), 1_000);
    return () => clearInterval(id);
  }, []);

  // ── Fetch ─────────────────────────────────────────────────────────────────
  // Captures current generation; discards result if stale.
  const fetchData = useCallback(async () => {
    const myGen = generationRef.current;
    try {
      const r = await getLastKnownState(vehicleId);
      if (generationRef.current !== myGen) return; // stale — discard
      setData(r);
      latestDataRef.current = r;
      setFetchError(null);
    } catch (e) {
      if (generationRef.current !== myGen) return;
      setFetchError(e instanceof Error ? e.message : 'Could not load last known state.');
    }
  }, [vehicleId]);

  // ── Stop Get Once poll ────────────────────────────────────────────────────
  const stopGetOncePoll = useCallback(() => {
    if (getOncePollRef.current != null) {
      clearInterval(getOncePollRef.current);
      getOncePollRef.current = null;
      getOncePollCountRef.current = 0;
    }
  }, []);

  // ── Stop Watch poll ───────────────────────────────────────────────────────
  const stopWatchPoll = useCallback(() => {
    if (watchPollRef.current != null) {
      clearInterval(watchPollRef.current);
      watchPollRef.current = null;
    }
  }, []);

  // ── Stop confirmation poll ────────────────────────────────────────────────
  const stopConfirmPoll = useCallback(() => {
    confirmActiveRef.current = false;
    if (confirmPollRef.current != null) {
      clearTimeout(confirmPollRef.current);
      confirmPollRef.current = null;
    }
  }, []);

  // ── Cleanup on unmount — bump generation to cancel any in-flight sendCmd ─
  useEffect(() => () => {
    generationRef.current += 1;
    stopGetOncePoll();
    stopWatchPoll();
    stopConfirmPoll();
  }, [stopGetOncePoll, stopWatchPoll, stopConfirmPoll]);

  // ── Send command ──────────────────────────────────────────────────────────
  // Reads generation at start; returns after each await if it changed (W2).
  // Watch click only triggers one immediate fetch; the state-driven effect handles polling.
  const sendCmd = useCallback(async (body: StateTemplateCommandBody, currentTemplate: LksTemplate | null) => {
    const myGen = generationRef.current; // read at the very start
    setCommandError(null);
    setSending(true);
    try {
      const cmdResp = await sendStateTemplateCommand(vehicleId, body);
      const commandId = cmdResp.commandId ?? null;

      // W1: Confirmation poll — for activate/deactivate, poll every 1 s for up to 10 s
      // until the session's lastCommandId === commandId. Starts BEFORE the generation
      // check so it runs even when the picker changed during the POST (P12). Runs
      // across template changes; stops only on vehicleId change or unmount (not on Stop).
      // Uses chained setTimeout so only one tick fires per second (no in-flight overlap).
      if (body.operation === 'activate' || body.operation === 'deactivate') {
        stopConfirmPoll();
        const cv = vehicleId;
        const ct = body.stateTemplate;
        confirmActiveRef.current = true;

        function scheduleConfirmTick(n: number): void {
          if (!confirmActiveRef.current || vehicleIdRef.current !== cv || n > 10) {
            confirmActiveRef.current = false;
            confirmPollRef.current = null;
            return;
          }
          const tid = setTimeout(async () => {
            if (!confirmActiveRef.current || vehicleIdRef.current !== cv) {
              confirmActiveRef.current = false;
              confirmPollRef.current = null;
              return;
            }
            try {
              const r = await getLastKnownState(cv);
              if (!confirmActiveRef.current || vehicleIdRef.current !== cv) {
                confirmActiveRef.current = false;
                confirmPollRef.current = null;
                return;
              }
              setData(r);
              latestDataRef.current = r;
              setFetchError(null);
              const sess = r.sessions
                .filter(s => s.template === ct)
                .sort((a, b) => b.sentAt - a.sentAt)[0] ?? null;
              if (sess?.lastCommandId !== commandId || sess?.operation !== body.operation) {
                scheduleConfirmTick(n + 1);
              } else {
                confirmActiveRef.current = false;
                confirmPollRef.current = null; // confirmed
              }
            } catch {
              scheduleConfirmTick(n + 1); // keep retrying on error
            }
          }, 1_000);
          confirmPollRef.current = tid;
        }
        scheduleConfirmTick(1);
      }

      if (generationRef.current !== myGen) return; // vehicle/template changed while POST was in-flight
      await fetchData();
      if (generationRef.current !== myGen) return; // changed while fetch was in-flight

      // If the immediate fetch already confirms the command, cancel the confirmation poll
      if (body.operation === 'activate' || body.operation === 'deactivate') {
        const confirmedSess = latestDataRef.current?.sessions
          .filter(s => s.template === body.stateTemplate)
          .sort((a, b) => b.sentAt - a.sentAt)[0] ?? null;
        if (commandId != null && confirmedSess?.lastCommandId === commandId && confirmedSess?.operation === body.operation) {
          stopConfirmPoll();
        }
      }

      if (body.operation === 'fetch_snapshot') {
        // Get once: poll every second for GET_ONCE_POLL_SECS.
        // W2: don't call stopWatchPoll() — a Get once leaves watchUntil unchanged so
        // the Watch effect continues polling (FWE keeps the template active).
        stopGetOncePoll();
        getOncePollCountRef.current = 0;
        const goGen = generationRef.current;
        getOncePollRef.current = setInterval(async () => {
          if (generationRef.current !== goGen) {
            stopGetOncePoll();
            return;
          }
          getOncePollCountRef.current += 1;
          await fetchData();
          if (getOncePollCountRef.current >= GET_ONCE_POLL_SECS) {
            stopGetOncePoll();
          }
        }, GET_ONCE_POLL_MS);
      } else if (body.operation === 'activate') {
        // Watch: state-driven effect starts polling once fetchData updates watchUntil.
        // The click only provides the one immediate fetch above.
        stopGetOncePoll();
      }
      // W1: deactivate — don't call stopWatchPoll(). The Watch effect cleans itself up
      // when shouldWatchPoll becomes false (after deactivateAt + period + 10 s).
    } catch (e) {
      if (generationRef.current !== myGen) return;
      setCommandError(e instanceof Error ? e.message : 'Command failed.');
    } finally {
      setSending(false);
    }
  }, [vehicleId, fetchData, stopGetOncePoll, stopConfirmPoll]);

  // ── Derived values ────────────────────────────────────────────────────────
  //
  // NOTE: Derived values are declared here, before the generation and Watch poll
  // effects, so those effects can use them in their dependency arrays while still
  // running in declaration order BEFORE the mount fetch effect below. This ensures
  // fetchData always captures the already-bumped generation (see ordering comment
  // at the top of the file).

  // onboardAgent: false → show the "needs agent" line
  const onboardAgent = data?.onboardAgent ?? null;

  // Template options for picker: only templates the car holds (HEALTHY sync status).
  const templateOptions = (data?.templates ?? [])
    .filter(t => t.syncStatus === 'HEALTHY')
    .map(t => ({
      value: t.name,
      label: t.name,
    }));

  // Effective selected template (for commands and status).
  // Keyed on this for generation (not selectedTemplate) so re-picking the same
  // template doesn't bump the generation and stop a running Watch (P9 fix).
  const effectiveTemplate = selectedTemplate ?? templateOptions[0]?.value ?? null;

  const sessions = data?.sessions ?? [];
  const allSignals = data?.signals ?? [];
  const templates = data?.templates ?? [];
  const agent = data?.agent ?? null;

  const currentSession: LksSession | null =
    effectiveTemplate != null
      ? (sessions.filter(s => s.template === effectiveTemplate).sort((a, b) => b.sentAt - a.sentAt)[0] ?? null)
      : null;

  const currentTemplate: LksTemplate | null =
    effectiveTemplate != null
      ? (templates.find(t => t.name === effectiveTemplate) ?? null)
      : null;

  // watchUntil: the session's deactivateAt for any operation (W2 fix).
  // A fetch_snapshot leaves deactivateAt unchanged (FWE keeps the template active),
  // so Get once during a Watch no longer stops the Watch poll effect.
  // A deactivate sets deactivateAt to now, so the effect polls for period+10 s then stops.
  const watchUntil = currentSession?.deactivateAt ?? null;

  const reportingStatus = lastKnownStateStatus(currentSession, allSignals, agent, currentTemplate, now);

  // ── Generation effect ─────────────────────────────────────────────────────
  // Keyed on effectiveTemplate (not selectedTemplate) — P9 fix.
  // MUST be declared before the mount fetch effect so the generation is bumped
  // before fetchData captures it on the initial render.
  useEffect(() => {
    generationRef.current += 1;
    stopGetOncePoll();
    // The Watch poll effect cleans up its own interval when effectiveTemplate changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [vehicleId, effectiveTemplate, stopGetOncePoll]);

  // ── State-driven Watch poll ───────────────────────────────────────────────
  // Runs for readers and writers alike. Starts when watchUntil becomes non-null
  // (Watch command sent or component mounts while a Watch is already active).
  // Polls every watchPollMs while now < deactivateAt + period + 10 s, deciding
  // whether to continue AFTER each fetch from the data just received.
  // Pauses while page is hidden; fires one immediate fetch when page becomes visible.
  //
  // MUST be declared before the mount fetch effect for the same ordering reason.
  useEffect(() => {
    if (!watchUntil || !effectiveTemplate) return;

    // Compute interval from the template data available when the effect runs.
    // latestDataRef is non-null here because watchUntil is derived from data.
    const tplData = latestDataRef.current?.templates?.find(t => t.name === effectiveTemplate) ?? null;
    const intervalMs = watchPollMs(tplData);
    const myGen = generationRef.current;
    let inFlight = false;

    const id = setInterval(async () => {
      // Stop if the template or vehicle changed
      if (generationRef.current !== myGen) {
        clearInterval(id);
        watchPollRef.current = null;
        return;
      }
      // Pause while hidden
      if (document.visibilityState !== 'visible') return;
      // In-flight guard: skip tick if previous fetch hasn't finished
      if (inFlight) return;
      inFlight = true;

      await fetchData();
      inFlight = false;

      if (generationRef.current !== myGen) return;

      // Decide whether to continue from the data we JUST received (not from before)
      const sess = latestDataRef.current?.sessions
        ?.filter(s => s.template === effectiveTemplate)
        ?.sort((a: LksSession, b: LksSession) => b.sentAt - a.sentAt)[0] ?? null;
      const tpl = latestDataRef.current?.templates?.find(t => t.name === effectiveTemplate) ?? null;
      if (!shouldWatchPoll(sess, tpl, Date.now())) {
        clearInterval(id);
        watchPollRef.current = null;
      }
    }, intervalMs);

    watchPollRef.current = id;

    // Fetch once immediately when the page comes back into view
    const onVisible = () => {
      if (document.visibilityState === 'visible' && generationRef.current === myGen) {
        void fetchData();
      }
    };
    document.addEventListener('visibilitychange', onVisible);

    return () => {
      clearInterval(id);
      watchPollRef.current = null;
      document.removeEventListener('visibilitychange', onVisible);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [watchUntil, effectiveTemplate, fetchData]);

  // ── Mount fetch ───────────────────────────────────────────────────────────
  // Declared AFTER the generation effect so fetchData captures the already-bumped
  // generation rather than the initial 0 value.
  useEffect(() => {
    fetchData();
  }, [fetchData]);

  // ── Render ────────────────────────────────────────────────────────────────

  return (
    <Container
      header={<Header variant="h2">Last known state</Header>}
      data-testid="lks-section"
    >
      <SpaceBetween size="m">
        {/* Gate: not an onboard car */}
        {onboardAgent === false && (
          <StatusIndicator type="info" data-testid="lks-no-agent">
            State templates need the FleetWise Edge Agent.
          </StatusIndicator>
        )}

        {/* Gate: onboard car but no check-in since LKS went live */}
        {onboardAgent === true && templates.length === 0 && sessions.length === 0 && allSignals.length === 0 && (
          <StatusIndicator type="info" data-testid="lks-no-checkin">
            The car's FleetWise Edge Agent hasn't checked in since state templates were turned on.
          </StatusIndicator>
        )}

        {fetchError && (
          <Alert type="error" data-testid="lks-fetch-error">
            {fetchError}
          </Alert>
        )}

        {commandError && (
          <Alert type="error" dismissible onDismiss={() => setCommandError(null)} data-testid="lks-command-error">
            {commandError}
          </Alert>
        )}

        {/* Template picker + action buttons */}
        {onboardAgent !== false && templateOptions.length > 0 && (
          <SpaceBetween size="s" direction="horizontal">
            <Select
              selectedOption={effectiveTemplate ? { value: effectiveTemplate, label: effectiveTemplate } : null}
              onChange={({ detail }) => setSelectedTemplate(detail.selectedOption.value ?? null)}
              options={templateOptions}
              placeholder="Select a template"
              data-testid="lks-template-picker"
            />
            {canWrite && (
              <SpaceBetween size="xs" direction="horizontal" data-testid="lks-action-buttons">
                <Button
                  disabled={sending || effectiveTemplate == null}
                  onClick={() => {
                    if (!effectiveTemplate) return;
                    sendCmd(
                      { command_type: 'state_template', stateTemplate: effectiveTemplate, operation: 'fetch_snapshot' },
                      currentTemplate,
                    );
                  }}
                  data-testid="lks-btn-get-once"
                >
                  Get once
                </Button>
                <ButtonDropdown
                  data-testid="lks-watch-dropdown"
                  disabled={sending || effectiveTemplate == null}
                  onItemClick={({ detail }) => {
                    if (!effectiveTemplate) return;
                    const watchMap: Record<string, number> = {
                      'watch-1': 60,
                      'watch-5': 300,
                      'watch-15': 900,
                    };
                    const secs = watchMap[detail.id];
                    if (secs != null) {
                      sendCmd(
                        { command_type: 'state_template', stateTemplate: effectiveTemplate, operation: 'activate', deactivateAfterSeconds: secs },
                        currentTemplate,
                      );
                    }
                  }}
                  items={[
                    { id: 'watch-1', text: 'Watch 1 min' },
                    { id: 'watch-5', text: 'Watch 5 min' },
                    { id: 'watch-15', text: 'Watch 15 min' },
                  ]}
                >
                  Watch
                </ButtonDropdown>
                <Button
                  disabled={sending || effectiveTemplate == null}
                  onClick={() => {
                    if (!effectiveTemplate) return;
                    sendCmd(
                      { command_type: 'state_template', stateTemplate: effectiveTemplate, operation: 'deactivate' },
                      currentTemplate,
                    );
                  }}
                  data-testid="lks-btn-stop"
                >
                  Stop
                </Button>
              </SpaceBetween>
            )}
          </SpaceBetween>
        )}

        {/* Reporting status */}
        {reportingStatus && (
          <Box data-testid="lks-reporting-status" color="text-body-secondary">
            {reportingStatus}
          </Box>
        )}

        {/* Values table — ALL signals (B-W5); value cell shows unit (B-W6) */}
        {allSignals.length > 0 && (
          <Table
            data-testid="lks-values-table"
            variant="embedded"
            columnDefinitions={[
              { id: 'signal', header: 'Signal', cell: item => item.name },
              {
                id: 'value',
                header: 'Value and unit',
                cell: item => {
                  const val = String(item.value ?? '—');
                  const unit = (item as { unit?: string | null }).unit;
                  return unit ? `${val} ${unit}` : val;
                },
              },
              {
                id: 'car-time',
                header: 'Reported by the car at',
                cell: item => formatLksTime(item.carTimeMs, now, true),
              },
              {
                id: 'age',
                header: 'Age',
                cell: item => ageLabel(item.carTimeMs, now),
              },
              { id: 'template', header: 'Template', cell: item => item.template },
            ]}
            items={allSignals}
            empty={<Box textAlign="center" padding="s">No values received</Box>}
          />
        )}

        {/* Templates on this car */}
        {templates.length > 0 && (
          <Container header={<Header variant="h3">Templates on this car</Header>}>
            <Table
              data-testid="lks-templates-table"
              variant="embedded"
              columnDefinitions={[
                { id: 'name', header: 'Name', cell: t => t.name },
                { id: 'status', header: 'Status', cell: t => deploymentLabel(t, now) },
              ]}
              items={templates}
              empty={<Box textAlign="center">No templates</Box>}
            />
          </Container>
        )}
      </SpaceBetween>
    </Container>
  );
}
