// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * sovdScanClient — bounded auto-retry on rate-limited routine invocations.
 *
 * Spec: `.kiro/specs/2026-09-24-cms-diagnostics-tab-ia-redesign` Group 2, Task 2.3.
 *
 * Q5 invariant: refusal is INVISIBLE for transient cases (caller sees `Running`),
 * VISIBLE on exhaustion (resolves to `RateLimited` outcome with attempt count).
 *
 * ── Test cases ────────────────────────────────────────────────────────────────
 *
 * RS1 — succeeds on attempt 2 after one RATE_LIMITED response.
 * RS2 — exhausts after exactly 3 attempts; returns {kind:'RateLimited', attempts:3}.
 * RS3 — honours the returned `retry_after_ms` (fake timers assert the delay used).
 * RS4 — a non-rate-limit failure (FAILED status) is NOT retried; returns error outcome.
 * RS5 — a synchronous HTTP error (400) is NOT retried.
 *
 * ── Architecture note ─────────────────────────────────────────────────────────
 *
 * RATE_LIMITED arrives asynchronously: POST → sidecar → MQTT → IoT rule →
 * Lambda → DynamoDB → client poll. `runRoutineInSession` therefore accepts
 * injectable `pollFn` and `delayFn` parameters so these tests can control timing
 * deterministically without real timers or network calls.
 *
 * `authFetch` is mocked via vi.mock so the POST calls are intercepted.
 * `pollFn` is an explicit parameter, making it transparent to the test.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { runRoutineInSession, awaitCommandTerminalStatus, awaitClearSettled, componentClearOutcome } from '@/utils/sovdScanClient';

// ── Mock authFetch ─────────────────────────────────────────────────────────────

vi.mock('@/utils/authFetch', () => ({
  authFetch: vi.fn(),
}));

// Must be after vi.mock so the mocked version is imported
import * as authFetchModule from '@/utils/authFetch';
const mockAuthFetch = vi.mocked(authFetchModule.authFetch);

// ── Helpers ────────────────────────────────────────────────────────────────────

const VEHICLE_ID = 'VEH-001';
const ROUTINE_ID = 'lamp_self_check';
const SESSION_ID = 'session-abc-123';
const ATTESTATION = {
  text: 'I confirm this is safe.',
  user_email: 'operator@example.com',
  timestamp_ms: 1_700_000_000_000,
};
const COMMAND_ID = 'cmd-xyz-42';

/** Build a fake 200 POST response with a given commandId. */
function makePostOk(commandId = COMMAND_ID): Response {
  return {
    ok: true,
    status: 200,
    clone: () => makePostOk(commandId),
    json: async () => ({ success: true, commandId, status: 'SENT' }),
  } as unknown as Response;
}

/** Build a fake HTTP error response (e.g. 400). */
function makeHttpError(status = 400): Response {
  return {
    ok: false,
    status,
    clone: () => makeHttpError(status),
    json: async () => ({ error: 'bad request' }),
  } as unknown as Response;
}

/**
 * Build a `pollFn` stub that returns a given sequence of statuses.
 * Each call pops the next status from the queue; the last status is held.
 *
 * `retry_after_ms` is included in RATE_LIMITED rows to exercise RS3.
 */
function makePollFn(
  statusSequence: Array<'RATE_LIMITED' | 'SUCCEEDED' | 'FAILED' | 'IN_PROGRESS'>,
  retryAfterMs = 400,
): (_vid: string, _sid: string) => Promise<Response | undefined> {
  let callIndex = 0;
  return async (_vid: string, _sid: string): Promise<Response | undefined> => {
    const status = statusSequence[Math.min(callIndex++, statusSequence.length - 1)];
    const rows = [
      {
        commandId: COMMAND_ID,
        status,
        retry_after_ms: status === 'RATE_LIMITED' ? retryAfterMs : undefined,
        reason: status === 'FAILED' ? 'Sidecar reported failure.' : undefined,
      },
    ];
    return {
      ok: true,
      json: async () => rows,
    } as unknown as Response;
  };
}

/** An instant delay that resolves immediately (no real timer consumption). */
const instantDelay = (_ms: number): Promise<void> => Promise.resolve();

// ── Tests ──────────────────────────────────────────────────────────────────────

describe('runRoutineInSession — rate-limit auto-retry', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    mockAuthFetch.mockResolvedValue(makePostOk());
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  // ── RS1 ────────────────────────────────────────────────────────────────────
  it('RS1 — succeeds on attempt 2 after one RATE_LIMITED poll response', async () => {
    // First poll call returns RATE_LIMITED; second returns SUCCEEDED.
    const pollFn = makePollFn(['RATE_LIMITED', 'SUCCEEDED']);

    const result = await runRoutineInSession(
      VEHICLE_ID, ROUTINE_ID, SESSION_ID, ATTESTATION,
      pollFn, instantDelay,
    );

    expect(result.kind).toBe('ok');
    // authFetch (POST) should have been called exactly twice (one per attempt).
    expect(mockAuthFetch).toHaveBeenCalledTimes(2);
  });

  // ── RS2 ────────────────────────────────────────────────────────────────────
  it('RS2 — exhausts after exactly 3 attempts and returns RateLimited outcome', async () => {
    // All three poll calls return RATE_LIMITED.
    const pollFn = makePollFn(['RATE_LIMITED', 'RATE_LIMITED', 'RATE_LIMITED']);

    const result = await runRoutineInSession(
      VEHICLE_ID, ROUTINE_ID, SESSION_ID, ATTESTATION,
      pollFn, instantDelay,
    );

    expect(result.kind).toBe('RateLimited');
    if (result.kind === 'RateLimited') {
      expect(result.attempts).toBe(3);
    }
    // POST issued exactly 3 times — one per attempt.
    expect(mockAuthFetch).toHaveBeenCalledTimes(3);
    // Does NOT resolve as success (RS2's companion assertion).
    expect(result.kind).not.toBe('ok');
  });

  // ── RS3 ────────────────────────────────────────────────────────────────────
  it('RS3 — honours retry_after_ms from the RATE_LIMITED row', async () => {
    vi.useFakeTimers();

    const RETRY_AFTER = 680;
    // Two RATE_LIMITED then SUCCEEDED; only two retry delays observed.
    const pollFn = makePollFn(['RATE_LIMITED', 'RATE_LIMITED', 'SUCCEEDED'], RETRY_AFTER);

    const delays: number[] = [];
    const capturingDelay = async (ms: number): Promise<void> => {
      delays.push(ms);
      // Must actually advance fake timers for awaits in the function under test.
      await Promise.resolve();
    };

    const promise = runRoutineInSession(
      VEHICLE_ID, ROUTINE_ID, SESSION_ID, ATTESTATION,
      pollFn, capturingDelay,
    );

    // Flush all microtasks and timers.
    await vi.runAllTimersAsync();
    const result = await promise;

    expect(result.kind).toBe('ok');
    // The first two RATE_LIMITED responses should each trigger a delay of RETRY_AFTER.
    // Additionally there are ROUTINE_POLL_INTERVAL_MS delays inside the poll loop.
    // We specifically want to see RETRY_AFTER appear in the captured delays.
    expect(delays).toContain(RETRY_AFTER);
  });

  // ── RS4 ────────────────────────────────────────────────────────────────────
  it('RS4 — non-rate-limit failure (FAILED status) is not retried', async () => {
    const pollFn = makePollFn(['FAILED']);

    const result = await runRoutineInSession(
      VEHICLE_ID, ROUTINE_ID, SESSION_ID, ATTESTATION,
      pollFn, instantDelay,
    );

    expect(result.kind).toBe('error');
    // POST issued exactly ONCE — FAILED does not trigger retry.
    expect(mockAuthFetch).toHaveBeenCalledTimes(1);
  });

  // ── RS5 ────────────────────────────────────────────────────────────────────
  it('RS5 — synchronous HTTP error (400) is not retried', async () => {
    // Override the POST mock to return a 400.
    mockAuthFetch.mockResolvedValue(makeHttpError(400));

    const pollFn = vi.fn(); // should never be called
    const result = await runRoutineInSession(
      VEHICLE_ID, ROUTINE_ID, SESSION_ID, ATTESTATION,
      pollFn as any, instantDelay,
    );

    expect(result.kind).toBe('error');
    expect(result.kind).not.toBe('RateLimited');
    expect(mockAuthFetch).toHaveBeenCalledTimes(1);
    // Poll was never invoked.
    expect(pollFn).not.toHaveBeenCalled();
  });
});


// ── Live response shape (issue 2026-09-25-diagnostics-ia-uat-defects, review W4) ─
//
// The stubs above return a bare array. The live API returns
// `{commands: [...], count}` and nests `retry_after_ms` under `response`
// (commands_lambda.py `_get_history`, command_response_handler). Against that
// shape the poll threw on every call, so auto-retry never ran and every routine
// waited out the full poll ceiling.

function makeLivePollFn(
  statusSequence: Array<'RATE_LIMITED' | 'SUCCEEDED' | 'FAILED' | 'PRECONDITION_FAILED_MOVING'>,
  retryAfterMs = 400,
): (_vid: string, _sid: string) => Promise<Response | undefined> {
  let callIndex = 0;
  return async () => {
    const status = statusSequence[Math.min(callIndex++, statusSequence.length - 1)];
    const row = {
      commandId: COMMAND_ID,
      correlationId: COMMAND_ID,
      commandType: 'run_routine',
      type: 'sovd',
      status,
      session_id: SESSION_ID,
      issuedAt: '2026-09-24T19:54:14.132733+00:00',
      response: status === 'RATE_LIMITED'
        ? { status, retry_after_ms: retryAfterMs, correlation_id: COMMAND_ID }
        : status === 'FAILED' || status === 'PRECONDITION_FAILED_MOVING'
          ? { status, reason: 'Sidecar reported failure.' }
          : { status, verdict: 'in_spec' },
    };
    return { ok: true, json: async () => ({ commands: [row], count: 1 }) } as unknown as Response;
  };
}

describe('runRoutineInSession — live {commands: [...]} response shape', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    mockAuthFetch.mockResolvedValue(makePostOk());
  });

  it('finds the terminal row in {commands: [...]} and resolves ok on the first poll', async () => {
    let polls = 0;
    const live = makeLivePollFn(['SUCCEEDED']);
    const pollFn = async (v: string, s: string) => { polls += 1; return live(v, s); };
    const result = await runRoutineInSession(VEHICLE_ID, ROUTINE_ID, SESSION_ID, ATTESTATION, pollFn, instantDelay);
    expect(result.kind).toBe('ok');
    expect(polls).toBe(1);
  });

  it('retries on RATE_LIMITED from the live shape, then succeeds', async () => {
    const result = await runRoutineInSession(
      VEHICLE_ID, ROUTINE_ID, SESSION_ID, ATTESTATION,
      makeLivePollFn(['RATE_LIMITED', 'SUCCEEDED']), instantDelay,
    );
    expect(result.kind).toBe('ok');
    expect(mockAuthFetch).toHaveBeenCalledTimes(2);
  });

  it('honours retry_after_ms nested under response', async () => {
    const waits: number[] = [];
    const delay = async (ms: number) => { waits.push(ms); };
    await runRoutineInSession(
      VEHICLE_ID, ROUTINE_ID, SESSION_ID, ATTESTATION,
      makeLivePollFn(['RATE_LIMITED', 'SUCCEEDED'], 2500), delay,
    );
    expect(waits).toContain(2500);
  });

  it('carries the nested failure reason on a FAILED row', async () => {
    const result = await runRoutineInSession(
      VEHICLE_ID, ROUTINE_ID, SESSION_ID, ATTESTATION,
      makeLivePollFn(['FAILED']), instantDelay,
    );
    expect(result.kind).toBe('error');
    if (result.kind === 'error') expect(result.reason).toBe('Sidecar reported failure.');
  });
});

describe('runRoutineInSession — sidecar refusal statuses are terminal (review FG2 cycle 2, S5)', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    mockAuthFetch.mockResolvedValue(makePostOk());
  });

  it('resolves on the first poll with the refusal status and nested reason', async () => {
    let polls = 0;
    const live = makeLivePollFn(['PRECONDITION_FAILED_MOVING']);
    const pollFn = async (v: string, s: string) => { polls += 1; return live(v, s); };
    const result = await runRoutineInSession(VEHICLE_ID, ROUTINE_ID, SESSION_ID, ATTESTATION, pollFn, instantDelay);
    expect(polls).toBe(1);
    expect(result.kind).toBe('error');
    if (result.kind === 'error') {
      expect(result.status).toBe('PRECONDITION_FAILED_MOVING');
      expect(result.reason).toBe('Sidecar reported failure.');
    }
  });
});


// ─────────────────────────────────────────────────────────────────────────────
// awaitCommandTerminalStatus — the session-less terminal-status poll.
//
// issues/2026-09-29-dtc-clear-fails-for-ecu-less-dtc-and-ui-reports-success/.
// `POST /api/commands/{id}` answers 200 with `status: 'SENT'` — published to MQTT,
// not executed. Callers that read the 200 as success misreport every outcome.
// `clear_dtcs` carries no sessionId, so it needs a poll that correlates on
// commandId alone.
//
// Timing is injected (pollFn / delayFn) rather than faked with timers, matching
// the pattern the RS1-RS5 cases above already use.
// ─────────────────────────────────────────────────────────────────────────────

describe('awaitCommandTerminalStatus', () => {
  // The poll's ceiling is measured with real `Date.now()`. A delayFn that resolves
  // instantly therefore spins the loop for 30 s of wall-clock, which OOMs the
  // worker on the no-match case. Drive a virtual clock instead: each delay
  // advances it, so the ceiling is reached in ~20 iterations.
  let now = 0;

  beforeEach(() => {
    now = 1_000_000;
    vi.spyOn(Date, 'now').mockImplementation(() => now);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  const noDelay = (ms: number) => {
    now += ms;
    return Promise.resolve();
  };

  /** A commands-API body in the live shape: `{commands: [...], count}`. */
  const body = (rows: unknown[]) =>
    ({ json: () => Promise.resolve({ commands: rows, count: rows.length }) }) as Response;

  it('resolves the row whose commandId matches, ignoring other commands', async () => {
    // A concurrent operator's command on the same vehicle must not be mistaken
    // for ours — the original `?limit=1` "latest row" approach could do exactly
    // that, and a security review had already flagged it as low-confidence.
    const pollFn = vi.fn().mockResolvedValue(
      body([
        { commandId: 'someone-elses', status: 'SUCCEEDED' },
        { commandId: 'mine', status: 'FAILED', response: { error: 'nope' } },
      ]),
    );

    const row = await awaitCommandTerminalStatus('VEH-1', 'mine', pollFn, noDelay);

    expect(row?.commandId).toBe('mine');
    expect(row?.status).toBe('FAILED');
  });

  it('keeps polling through non-terminal statuses, then returns the terminal row', async () => {
    const pollFn = vi
      .fn()
      .mockResolvedValueOnce(body([{ commandId: 'c1', status: 'SENT' }]))
      .mockResolvedValueOnce(body([{ commandId: 'c1', status: 'PROGRESS' }]))
      .mockResolvedValueOnce(body([{ commandId: 'c1', status: 'SUCCEEDED' }]));

    const row = await awaitCommandTerminalStatus('VEH-1', 'c1', pollFn, noDelay);

    expect(row?.status).toBe('SUCCEEDED');
    expect(pollFn).toHaveBeenCalledTimes(3);
  });

  it('matches on correlationId when commandId is absent on the row', async () => {
    const pollFn = vi
      .fn()
      .mockResolvedValue(body([{ correlationId: 'corr-9', status: 'SUCCEEDED' }]));

    const row = await awaitCommandTerminalStatus('VEH-1', 'corr-9', pollFn, noDelay);

    expect(row?.status).toBe('SUCCEEDED');
  });

  it('returns undefined — not a synthesised success — when the row never appears', async () => {
    // The caller must be able to distinguish "unknown" from "cleared". Returning
    // anything truthy here would reintroduce the reported defect one layer down.
    const pollFn = vi.fn().mockResolvedValue(body([{ commandId: 'other', status: 'SUCCEEDED' }]));

    const row = await awaitCommandTerminalStatus('VEH-1', 'absent', pollFn, noDelay);

    expect(row).toBeUndefined();
  });

  it('survives a poll that throws and keeps going', async () => {
    const pollFn = vi
      .fn()
      .mockRejectedValueOnce(new Error('network blip'))
      .mockResolvedValueOnce(body([{ commandId: 'c1', status: 'SUCCEEDED' }]));

    const row = await awaitCommandTerminalStatus('VEH-1', 'c1', pollFn, noDelay);

    expect(row?.status).toBe('SUCCEEDED');
  });

  it('treats FAILED as terminal and returns it rather than polling on', async () => {
    const pollFn = vi
      .fn()
      .mockResolvedValue(body([{ commandId: 'c1', status: 'FAILED', response: { error: 'x' } }]));

    const row = await awaitCommandTerminalStatus('VEH-1', 'c1', pollFn, noDelay);

    expect(row?.status).toBe('FAILED');
    expect(pollFn).toHaveBeenCalledTimes(1);
  });
});


// ─────────────────────────────────────────────────────────────────────────────
// componentClearOutcome — reading the per-ECU truth out of a SUCCEEDED command.
//
// The sidecar emits SUCCEEDED for every write command regardless of whether the
// UDS clear worked. Payloads below are the real shape, taken from the live
// command row on MRDN0000000000015 at 2026-09-29T14:19:49Z.
// ─────────────────────────────────────────────────────────────────────────────

describe('componentClearOutcome', () => {
  it('reads the live CLEAR_FAILED payload as zero cleared', () => {
    // Verbatim shape: {id, status, attestation} — note there is no `dtcs` key.
    const row = {
      commandId: 'cmd-1',
      status: 'SUCCEEDED',
      response: {
        components: {
          ECU_BODY: {
            id: 'ECU_BODY',
            status: 'CLEAR_FAILED',
            attestation: { text: 'x', user_email: 'a@b.c', timestamp_ms: 1 },
          },
        },
      },
    };

    expect(componentClearOutcome(row)).toEqual({
      cleared: [],
      failed: ['ECU_BODY: CLEAR_FAILED'],
    });
  });

  it('reads CLEARED as cleared', () => {
    const row = {
      status: 'SUCCEEDED',
      response: { components: { ECU_BODY: { id: 'ECU_BODY', status: 'CLEARED' } } },
    };
    expect(componentClearOutcome(row)).toEqual({ cleared: ['ECU_BODY'], failed: [] });
  });

  it('separates a partial clear across ECUs', () => {
    const row = {
      status: 'SUCCEEDED',
      response: {
        components: {
          ECU_ENGINE: { status: 'CLEARED' },
          ECU_BODY: { status: 'CLEAR_FAILED' },
        },
      },
    };
    const out = componentClearOutcome(row)!;
    expect(out.cleared).toEqual(['ECU_ENGINE']);
    expect(out.failed).toEqual(['ECU_BODY: CLEAR_FAILED']);
  });

  it('treats any non-CLEARED token as not-cleared (allow-list, not denylist)', () => {
    // A status added later must not accidentally count as success.
    for (const status of ['CLEAR_FAILED', 'TIMEOUT', 'PENDING', 'cleared', 'OK', '']) {
      const out = componentClearOutcome({
        response: { components: { ECU_BODY: { status } } },
      });
      expect(out?.cleared ?? [], `${status} must not count as cleared`).toEqual([]);
    }
  });

  it('returns undefined when there is no component detail, so callers can fall back', () => {
    // Absence must be distinguishable from failure.
    expect(componentClearOutcome({ status: 'SUCCEEDED' })).toBeUndefined();
    expect(componentClearOutcome({ status: 'SUCCEEDED', response: {} })).toBeUndefined();
    expect(
      componentClearOutcome({ status: 'SUCCEEDED', response: { components: {} } }),
    ).toBeUndefined();
    // A components value that is not an object shape, and entries with no status.
    expect(
      componentClearOutcome({ response: { components: [] as unknown as object } }),
    ).toBeUndefined();
    expect(
      componentClearOutcome({ response: { components: { ECU_BODY: { id: 'x' } } } }),
    ).toBeUndefined();
  });
});



// ---------------------------------------------------------------------------
// awaitClearSettled — FG6.4 (review Cycle 4, Warning 4).
//
// WHY THIS SUITE EXISTS, and why it is here rather than in the modal's tests.
//
// A `clear_dtcs` row reads `status: 'SUCCEEDED'` from the moment the handler's
// atomic terminal write lands, but the faultState/dtc-history revocation runs
// afterwards in `_apply_revocations`. `clearPending` marks that window.
//
// The first attempt at this fix had the modal re-call `awaitCommandTerminalStatus`
// when it saw `clearPending`. That does NOT work, and the reason is the whole
// point of these tests: `pollForTerminalStatus` returns on the first poll where
// `isTerminalStatus(row.status)` holds — and the status is ALREADY terminal here.
// So the re-poll waited exactly one interval and returned whatever it found,
// `clearPending` set or not. Fail-open: a revocation slower than one interval, or
// one that died with the Lambda, reported a successful clear on a fault that was
// never revoked, which then reappears on the vehicle's next idle tick.
//
// Its three modal tests passed anyway, because they stubbed the second call to
// return an already-settled row. That asserted the modal's branching (fair) while
// leaving the polling mechanism unasserted (the defect). The mechanism is tested
// here, against the real function, with the module's established virtual clock.
// ---------------------------------------------------------------------------
describe('awaitClearSettled', () => {
  // Same virtual-clock discipline as the awaitCommandTerminalStatus suite above:
  // the ceiling is measured with real Date.now(), so a zero-delay delayFn would
  // spin the 30 s ceiling as fast as it can and OOM the vitest worker.
  let now = 0;

  beforeEach(() => {
    now = 1_000_000;
    vi.spyOn(Date, 'now').mockImplementation(() => now);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  const noDelay = (ms: number) => {
    now += ms;
    return Promise.resolve();
  };

  const body = (rows: unknown[]) =>
    ({ json: () => Promise.resolve({ commands: rows, count: rows.length }) }) as Response;

  it('does NOT return while clearPending is set, even though the status is terminal', async () => {
    // THE mechanism assertion. Every poll returns SUCCEEDED + clearPending, i.e.
    // the revocation never settles. The correct answer is undefined ("unknown"),
    // never the row — the caller must not be able to read this as success.
    const pollFn = vi
      .fn()
      .mockResolvedValue(body([{ commandId: 'c1', status: 'SUCCEEDED', clearPending: true }]));

    const row = await awaitClearSettled('VEH-1', 'c1', pollFn, noDelay);

    expect(
      row,
      'a permanently-pending revocation must time out as unknown, not resolve as a settled row',
    ).toBeUndefined();
    // It must genuinely keep polling rather than give up after one interval —
    // that single-interval behaviour is exactly the bug this replaced.
    expect(pollFn.mock.calls.length).toBeGreaterThan(1);
  });

  it('returns the row once clearPending disappears', async () => {
    const pollFn = vi
      .fn()
      .mockResolvedValueOnce(body([{ commandId: 'c1', status: 'SUCCEEDED', clearPending: true }]))
      .mockResolvedValueOnce(body([{ commandId: 'c1', status: 'SUCCEEDED', clearPending: true }]))
      .mockResolvedValue(body([{ commandId: 'c1', status: 'SUCCEEDED' }]));

    const row = await awaitClearSettled('VEH-1', 'c1', pollFn, noDelay);

    expect(row?.status).toBe('SUCCEEDED');
    expect(row?.clearPending).toBeUndefined();
    expect(pollFn).toHaveBeenCalledTimes(3);
  });

  it('returns a row carrying clearError — a settled failure is settled', async () => {
    // The handler replaces clearPending with clearError when the revocation
    // fails. That IS settled; the caller renders the failure. Blocking here
    // would turn a known failure into an unknown one.
    const pollFn = vi.fn().mockResolvedValue(
      body([{ commandId: 'c1', status: 'SUCCEEDED', clearError: 'faultState update failed' }]),
    );

    const row = await awaitClearSettled('VEH-1', 'c1', pollFn, noDelay);

    expect(row?.status).toBe('SUCCEEDED');
    expect((row as Record<string, unknown>)?.clearError).toBe('faultState update failed');
  });

  it('matches on correlationId as well as commandId', async () => {
    const pollFn = vi
      .fn()
      .mockResolvedValue(body([{ correlationId: 'corr-9', status: 'SUCCEEDED' }]));

    const row = await awaitClearSettled('VEH-1', 'corr-9', pollFn, noDelay);

    expect(row?.correlationId).toBe('corr-9');
  });

  it('keeps polling through a network blip rather than resolving', async () => {
    const pollFn = vi
      .fn()
      .mockRejectedValueOnce(new Error('network'))
      .mockResolvedValueOnce(undefined)
      .mockResolvedValue(body([{ commandId: 'c1', status: 'SUCCEEDED' }]));

    const row = await awaitClearSettled('VEH-1', 'c1', pollFn, noDelay);

    expect(row?.status).toBe('SUCCEEDED');
    expect(pollFn).toHaveBeenCalledTimes(3);
  });

  it('does not treat a non-terminal status as settled just because clearPending is absent', async () => {
    // Settled is terminal AND not pending. A SENT row has no clearPending yet,
    // and must not satisfy the check.
    const pollFn = vi.fn().mockResolvedValue(body([{ commandId: 'c1', status: 'SENT' }]));

    const row = await awaitClearSettled('VEH-1', 'c1', pollFn, noDelay);

    expect(row).toBeUndefined();
  });
});
