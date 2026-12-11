// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Group 4.2 tests — spec 2026-09-01-cms-remote-diagnostics-sovd, Task 4.2
// Replaces the 3 it.todo skeletons from Task 1.3 with 8 required test bodies.
//
// HARD GATE H: Clear button enabled only when connectionStatus === 'connected'.
// HARD GATE I: Clear button enabled only after attestation checkbox is checked.
//              Checkbox resets to unchecked on every new modal open.
// user_email is sourced from Cognito claim (useAuth().user.email), NEVER from
// a user-editable field.

import React from 'react';
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';

// ── Module mocks (must be at top level before any imports) ──────────────────

vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({
    getAuthHeaders: () => ({ Authorization: 'Bearer test-token' }),
    user: {
      username: 'operator@example.com',
      email: 'operator@example.com',
      groups: ['fleet-operator'],
      roles: ['fleet-operator'],
    },
  }),
}));

vi.mock('@/config/api', () => ({
  getApiEndpoint: () => 'http://localhost/',
  getRuntimeConfig: () => ({ apiEndpoint: 'http://localhost/' }),
}));

// Mock authFetch so we can control every HTTP interaction
vi.mock('@/utils/authFetch', () => ({
  authFetch: vi.fn(),
}));

// The modal polls for the command's TERMINAL status after the POST is accepted,
// because HTTP 200 carries `status: 'SENT'` (published to MQTT), not "cleared".
// Mocked here so component tests assert the modal's reaction to each outcome
// without waiting on the real 1.5 s poll interval / 30 s ceiling. The helper's own
// polling behaviour is unit-tested in utils/__tests__/awaitCommandTerminalStatus.test.ts.
vi.mock('@/utils/sovdScanClient', () => ({
  awaitCommandTerminalStatus: vi.fn(),
  // FG6.4: the clearPending re-poll uses awaitClearSettled, NOT a second
  // awaitCommandTerminalStatus call — the latter returns on the first terminal
  // status, which is already SUCCEEDED here, so it cannot wait for the flag.
  // Its polling mechanism is tested against the real function in
  // utils/__tests__/sovdScanClient.test.ts § awaitClearSettled.
  awaitClearSettled: vi.fn(),
  componentClearOutcome: vi.fn(),
}));

import * as authFetchModule from '@/utils/authFetch';
import * as sovdScanClient from '@/utils/sovdScanClient';
import ClearDTCModal from '../ClearDTCModal';

const mockAuthFetch = vi.mocked(authFetchModule.authFetch);
const mockAwaitTerminal = vi.mocked(sovdScanClient.awaitCommandTerminalStatus);
const mockAwaitClearSettled = vi.mocked(sovdScanClient.awaitClearSettled);
const mockComponentOutcome = vi.mocked(sovdScanClient.componentClearOutcome);

/** The POST accept response: 200 with a commandId and the non-terminal SENT status. */
const acceptedResponse = () =>
  ({
    ok: true,
    json: () => Promise.resolve({ commandId: 'cmd-001', status: 'SENT' }),
    text: () => Promise.resolve(''),
  }) as Response;

// ── Shared fixture ────────────────────────────────────────────────────────────

const DTC_FIXTURE = {
  code: 'P0420',
  description: 'Catalyst System Efficiency Below Threshold',
  firstSeenAt: 1_700_000_000_000,
  occurrenceCount: 5,
  ecu: 'ECU_ENGINE',
};

const VEHICLE_ID = 'VEH-TEST-001';
const ATTESTATION_LABEL = 'I have verified the underlying repair is complete';

/** Helper: render the modal. connectionStatus defaults to 'connected' unless explicitly set. */
function renderConnected(opts: { onSuccess?: () => void; onDismiss?: () => void } = {}) {
  const onSuccess = opts.onSuccess ?? vi.fn();
  const onDismiss = opts.onDismiss ?? vi.fn();
  const utils = render(
    <ClearDTCModal
      visible={true}
      onDismiss={onDismiss}
      onSuccess={onSuccess}
      dtc={DTC_FIXTURE}
      vehicleId={VEHICLE_ID}
      connectionStatus="connected"
    />,
  );
  return { ...utils, onSuccess, onDismiss };
}

/** Helper: render with an explicit non-connected status (or no status at all). */
function renderWithStatus(
  connectionStatus: string | null | undefined,
  opts: { onSuccess?: () => void; onDismiss?: () => void } = {},
) {
  const onSuccess = opts.onSuccess ?? vi.fn();
  const onDismiss = opts.onDismiss ?? vi.fn();
  const props: Record<string, unknown> = {
    visible: true,
    onDismiss,
    onSuccess,
    dtc: DTC_FIXTURE,
    vehicleId: VEHICLE_ID,
  };
  // Only set connectionStatus if not undefined — lets us test the "prop absent" case
  // without the ?? operator converting undefined to 'connected'.
  if (connectionStatus !== undefined) {
    props.connectionStatus = connectionStatus;
  }
  const utils = render(<ClearDTCModal {...(props as React.ComponentProps<typeof ClearDTCModal>)} />);
  return { ...utils, onSuccess, onDismiss };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

// ── 1. renders locked until attestation checked (HARD GATE I) ─────────────────

describe('ClearDTCModal', () => {
  it('renders locked until attestation checked', () => {
    renderConnected();

    // DTC summary fields must be visible
    expect(screen.getByText('P0420')).toBeInTheDocument();
    expect(screen.getByText('Catalyst System Efficiency Below Threshold')).toBeInTheDocument();
    expect(screen.getByText('ECU_ENGINE')).toBeInTheDocument();
    expect(screen.getByText('5')).toBeInTheDocument();

    // Checkbox must be UNCHECKED by default
    const checkbox = screen.getByRole('checkbox', { name: ATTESTATION_LABEL });
    expect(checkbox).not.toBeChecked();

    // Clear button must be DISABLED until checkbox is ticked (even when connected)
    const clearBtn = screen.getByTestId('clear-dtc-confirm-btn');
    expect(clearBtn).toBeDisabled();
  });

  // ── 2. Clear button disabled when disconnected (parametrized on 3 values) ──
  //
  // HARD GATE H: allow-list gate. Only 'connected' enables; fail-closed on
  // undefined, null, 'disconnected', or any other value.

  it.each([
    ['undefined (prop absent)', undefined    as unknown as string | null],
    ['null',                    null                                     ],
    ['disconnected',            'disconnected'                           ],
  ])(
    'Clear button disabled when connectionStatus is %s (even with checkbox checked)',
    (_label, status) => {
      renderWithStatus(status);

      // Tick the attestation checkbox to isolate the connection gate
      const checkbox = screen.getByRole('checkbox', { name: ATTESTATION_LABEL });
      fireEvent.click(checkbox);
      expect(checkbox).toBeChecked();

      // Clear button must still be DISABLED because connectionStatus is not 'connected'
      const clearBtn = screen.getByTestId('clear-dtc-confirm-btn');
      expect(clearBtn).toBeDisabled();
    },
  );

  // ── 3. Clear button disabled when checkbox unchecked ─────────────────────

  it('Clear button disabled when checkbox unchecked (even when connected)', () => {
    renderConnected();

    // Attestation checkbox starts unchecked
    const checkbox = screen.getByRole('checkbox', { name: ATTESTATION_LABEL });
    expect(checkbox).not.toBeChecked();

    const clearBtn = screen.getByTestId('clear-dtc-confirm-btn');
    expect(clearBtn).toBeDisabled();
  });

  // ── 4. Clear button enabled when BOTH conditions are met ─────────────────

  it('Clear button enabled when checkbox is checked AND connectionStatus is connected', () => {
    renderConnected();

    const clearBtn = screen.getByTestId('clear-dtc-confirm-btn');
    expect(clearBtn).toBeDisabled(); // starts disabled

    const checkbox = screen.getByRole('checkbox', { name: ATTESTATION_LABEL });
    fireEvent.click(checkbox);

    expect(clearBtn).not.toBeDisabled(); // now enabled
  });

  // ── 5. emits attestation payload on confirm ──────────────────────────────

  it('emits attestation payload on confirm with correct body and user_email from cognito', async () => {
    mockAuthFetch.mockResolvedValueOnce(acceptedResponse());
    // Vehicle confirms the clear — only then may the modal report success.
    mockAwaitTerminal.mockResolvedValueOnce({ commandId: 'cmd-001', status: 'SUCCEEDED' });

    const { onSuccess, onDismiss } = renderConnected();

    // Check the attestation checkbox
    const checkbox = screen.getByRole('checkbox', { name: ATTESTATION_LABEL });
    fireEvent.click(checkbox);

    // Click Clear
    const clearBtn = screen.getByTestId('clear-dtc-confirm-btn');
    await act(async () => {
      fireEvent.click(clearBtn);
    });

    await waitFor(() => {
      expect(mockAuthFetch).toHaveBeenCalledTimes(1);
    });

    // Verify the POST URL
    const [url, init] = mockAuthFetch.mock.calls[0];
    expect(String(url)).toContain(`/api/commands/${VEHICLE_ID}`);
    expect(init?.method).toBe('POST');

    // Parse and assert the request body
    const body = JSON.parse(String(init?.body));
    expect(body.command_type).toBe('clear_dtcs');
    expect(body.components).toEqual(['ECU_ENGINE']);

    // Attestation must carry the exact label text
    expect(body.attestation.text).toBe(ATTESTATION_LABEL);

    // user_email MUST come from the Cognito claim (mocked as operator@example.com)
    // It must NEVER be a user-editable value — sourced from useAuth().user.email
    expect(body.attestation.user_email).toBe('operator@example.com');

    // timestamp_ms must be a number
    expect(typeof body.attestation.timestamp_ms).toBe('number');

    // onSuccess and onDismiss should be called after successful POST
    await waitFor(() => {
      expect(onSuccess).toHaveBeenCalledTimes(1);
      expect(onDismiss).toHaveBeenCalledTimes(1);
    });
  });

  // ── 6. displays server 403 verbatim ──────────────────────────────────────

  it('displays server 403 response body verbatim in Alert', async () => {
    const errorPayload = { error: 'not allowed' };
    mockAuthFetch.mockResolvedValueOnce({
      ok: false,
      status: 403,
      json: () => Promise.resolve(errorPayload),
      text: () => Promise.resolve(JSON.stringify(errorPayload)),
    } as Response);

    const { onSuccess } = renderConnected();

    // Tick checkbox to enable the button
    const checkbox = screen.getByRole('checkbox', { name: ATTESTATION_LABEL });
    fireEvent.click(checkbox);

    const clearBtn = screen.getByTestId('clear-dtc-confirm-btn');
    await act(async () => {
      fireEvent.click(clearBtn);
    });

    // An error message with the 403 body should appear
    await waitFor(() => {
      expect(screen.getByText(/not allowed/i)).toBeInTheDocument();
    });

    // onSuccess must NOT be called on an error
    expect(onSuccess).not.toHaveBeenCalled();
  });

  // ── 7. displays server 400 verbatim ──────────────────────────────────────

  it('displays server 400 response body verbatim in Alert', async () => {
    const errorPayload = { error: 'invalid request body' };
    mockAuthFetch.mockResolvedValueOnce({
      ok: false,
      status: 400,
      json: () => Promise.resolve(errorPayload),
      text: () => Promise.resolve(JSON.stringify(errorPayload)),
    } as Response);

    const { onSuccess } = renderConnected();

    const checkbox = screen.getByRole('checkbox', { name: ATTESTATION_LABEL });
    fireEvent.click(checkbox);

    const clearBtn = screen.getByTestId('clear-dtc-confirm-btn');
    await act(async () => {
      fireEvent.click(clearBtn);
    });

    await waitFor(() => {
      expect(screen.getByText(/invalid request body/i)).toBeInTheDocument();
    });

    expect(onSuccess).not.toHaveBeenCalled();
  });

  // ── 8. retries once on network error ─────────────────────────────────────
  //
  // First authFetch throws (network error); second returns 200.
  // Uses fake timers to fast-forward the 500 ms backoff.

  it('retries once on network error then succeeds', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });

    // First call: network failure
    mockAuthFetch.mockRejectedValueOnce(new Error('NetworkError: Failed to fetch'));

    // Second call (retry): accepted
    mockAuthFetch.mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve({ commandId: 'cmd-retry-001', status: 'SENT' }),
      text: () => Promise.resolve(''),
    } as Response);
    // …and the vehicle then confirms it.
    mockAwaitTerminal.mockResolvedValueOnce({
      commandId: 'cmd-retry-001',
      status: 'SUCCEEDED',
    });

    const { onSuccess } = renderConnected();

    const checkbox = screen.getByRole('checkbox', { name: ATTESTATION_LABEL });
    fireEvent.click(checkbox);

    const clearBtn = screen.getByTestId('clear-dtc-confirm-btn');

    // Click (do NOT await fully yet — we need to control the timer)
    act(() => {
      fireEvent.click(clearBtn);
    });

    // Advance past the 500ms backoff delay
    await act(async () => {
      vi.advanceTimersByTime(600);
    });

    // Wait for the retry to complete
    await waitFor(() => {
      expect(mockAuthFetch).toHaveBeenCalledTimes(2);
    });

    // Both calls go to the same URL
    const urls = mockAuthFetch.mock.calls.map(([url]) => String(url));
    expect(urls[0]).toContain(`/api/commands/${VEHICLE_ID}`);
    expect(urls[1]).toContain(`/api/commands/${VEHICLE_ID}`);

    // After retry succeeds, onSuccess should be called
    await waitFor(() => {
      expect(onSuccess).toHaveBeenCalledTimes(1);
    });

    vi.useRealTimers();
  });

  // ── Bonus: checkbox resets to unchecked when modal re-opens ─────────────

  it('checkbox resets to unchecked when modal re-opens (visible false → true)', async () => {
    const { rerender } = renderConnected();

    // Tick the checkbox in first open
    const checkbox = screen.getByRole('checkbox', { name: ATTESTATION_LABEL });
    fireEvent.click(checkbox);
    expect(checkbox).toBeChecked();

    // Close the modal
    rerender(
      <ClearDTCModal
        visible={false}
        onDismiss={vi.fn()}
        onSuccess={vi.fn()}
        dtc={DTC_FIXTURE}
        vehicleId={VEHICLE_ID}
        connectionStatus="connected"
      />,
    );

    // Re-open the modal
    rerender(
      <ClearDTCModal
        visible={true}
        onDismiss={vi.fn()}
        onSuccess={vi.fn()}
        dtc={DTC_FIXTURE}
        vehicleId={VEHICLE_ID}
        connectionStatus="connected"
      />,
    );

    // Checkbox must be unchecked again on re-open
    const reopenedCheckbox = screen.getByRole('checkbox', { name: ATTESTATION_LABEL });
    expect(reopenedCheckbox).not.toBeChecked();
  });
});


// ─────────────────────────────────────────────────────────────────────────────
// Terminal-status reporting and the ECU precondition.
//
// issues/2026-09-29-dtc-clear-fails-for-ecu-less-dtc-and-ui-reports-success/.
// Both defects shipped past this very suite, because every pre-existing test
// asserted the modal's reaction to the *HTTP* response and none asserted its
// reaction to the *vehicle's* outcome. A 200 means `SENT` — published to MQTT.
// The observed failure: a CRITICAL fire-risk DTC reported as cleared while the
// command's terminal status was FAILED and the DTC stayed ACTIVE, with an
// operator attestation on record asserting a verified repair.
// ─────────────────────────────────────────────────────────────────────────────

describe('ClearDTCModal — reports the vehicle outcome, not the HTTP accept', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('does NOT report success when the vehicle terminal status is FAILED', async () => {
    mockAuthFetch.mockResolvedValueOnce(acceptedResponse());
    mockAwaitTerminal.mockResolvedValueOnce({
      commandId: 'cmd-001',
      status: 'FAILED',
      response: { error: "Unknown components: ['UNKNOWN']" },
    });

    const { onSuccess, onDismiss } = renderConnected();
    fireEvent.click(screen.getByRole('checkbox', { name: ATTESTATION_LABEL }));
    fireEvent.click(screen.getByTestId('clear-dtc-confirm-btn'));

    // The vehicle's own reason must reach the operator verbatim — it is the
    // actionable part, and a generic failure message would hide it.
    await waitFor(() => {
      expect(screen.getByText(/Unknown components/)).toBeTruthy();
    });

    // The whole point: a failed clear must not look like a successful one.
    expect(onSuccess).not.toHaveBeenCalled();
    expect(onDismiss).not.toHaveBeenCalled();
  });

  it('does NOT report success when the poll never reaches a terminal status', async () => {
    mockAuthFetch.mockResolvedValueOnce(acceptedResponse());
    // undefined == poll ceiling reached. Outcome unknown, which is not success.
    mockAwaitTerminal.mockResolvedValueOnce(undefined);

    const { onSuccess, onDismiss } = renderConnected();
    fireEvent.click(screen.getByRole('checkbox', { name: ATTESTATION_LABEL }));
    fireEvent.click(screen.getByTestId('clear-dtc-confirm-btn'));

    await waitFor(() => {
      expect(screen.getByText(/Timed out waiting for the vehicle/)).toBeTruthy();
    });
    expect(onSuccess).not.toHaveBeenCalled();
    expect(onDismiss).not.toHaveBeenCalled();
  });

  it('does NOT report success when the accept carries no command id', async () => {
    // Without an id the outcome cannot be correlated, so it cannot be confirmed.
    mockAuthFetch.mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve({ status: 'SENT' }),
      text: () => Promise.resolve(''),
    } as Response);

    const { onSuccess } = renderConnected();
    fireEvent.click(screen.getByRole('checkbox', { name: ATTESTATION_LABEL }));
    fireEvent.click(screen.getByTestId('clear-dtc-confirm-btn'));

    await waitFor(() => {
      expect(screen.getByText(/no command id/)).toBeTruthy();
    });
    expect(onSuccess).not.toHaveBeenCalled();
    expect(mockAwaitTerminal).not.toHaveBeenCalled();
  });

  it('reports success only once the vehicle confirms SUCCEEDED', async () => {
    mockAuthFetch.mockResolvedValueOnce(acceptedResponse());
    mockAwaitTerminal.mockResolvedValueOnce({ commandId: 'cmd-001', status: 'SUCCEEDED' });

    const { onSuccess, onDismiss } = renderConnected();
    fireEvent.click(screen.getByRole('checkbox', { name: ATTESTATION_LABEL }));
    fireEvent.click(screen.getByTestId('clear-dtc-confirm-btn'));

    await waitFor(() => {
      expect(onSuccess).toHaveBeenCalledTimes(1);
      expect(onDismiss).toHaveBeenCalledTimes(1);
    });
  });

  it('derives the ECU from the code prefix when the DTC record has none', async () => {
    // 179 of 179 ACTIVE staging rows carry no `ecu`, so refusing here would block
    // every clear in the platform. Derive instead — B-code → ECU_BODY — and never
    // send the old 'UNKNOWN', which no vehicle can resolve.
    const { ecu: _omitted, ...dtcWithoutEcu } = DTC_FIXTURE;
    const bodyCodeDtc = { ...dtcWithoutEcu, code: 'B0001_FIRE' };

    mockAuthFetch.mockResolvedValueOnce(acceptedResponse());
    mockAwaitTerminal.mockResolvedValueOnce({ commandId: 'cmd-001', status: 'SUCCEEDED' });

    const onSuccess = vi.fn();
    render(
      <ClearDTCModal
        visible={true}
        onDismiss={vi.fn()}
        onSuccess={onSuccess}
        dtc={bodyCodeDtc as typeof DTC_FIXTURE}
        vehicleId={VEHICLE_ID}
        connectionStatus="connected"
      />,
    );

    fireEvent.click(screen.getByRole('checkbox', { name: ATTESTATION_LABEL }));
    fireEvent.click(screen.getByTestId('clear-dtc-confirm-btn'));

    await waitFor(() => expect(mockAuthFetch).toHaveBeenCalledTimes(1));
    const [, init] = mockAuthFetch.mock.calls[0];
    const sent = JSON.parse(String(init?.body));
    expect(sent.components).toEqual(['ECU_BODY']);
    expect(sent.components).not.toContain('UNKNOWN');
  });

  it('never sends the literal UNKNOWN as a component', async () => {
    // Pins the property rather than the absence of one line: whatever the ECU
    // handling becomes, 'UNKNOWN' must never reach the wire.
    mockAuthFetch.mockResolvedValueOnce(acceptedResponse());
    mockAwaitTerminal.mockResolvedValueOnce({ commandId: 'cmd-001', status: 'SUCCEEDED' });

    renderConnected();
    fireEvent.click(screen.getByRole('checkbox', { name: ATTESTATION_LABEL }));
    fireEvent.click(screen.getByTestId('clear-dtc-confirm-btn'));

    await waitFor(() => expect(mockAuthFetch).toHaveBeenCalledTimes(1));
    const [, init] = mockAuthFetch.mock.calls[0];
    const body = JSON.parse(String(init?.body));
    expect(body.components).not.toContain('UNKNOWN');
    expect(body.components).toEqual(['ECU_ENGINE']);
  });
});


// ─────────────────────────────────────────────────────────────────────────────
// D4: the command-level status is not the outcome.
//
// The sidecar rolls every write command up to SUCCEEDED unconditionally, so a
// clear whose only ECU reported CLEAR_FAILED still arrives as SUCCEEDED. Observed
// live 2026-09-29 on MRDN0000000000015: command SUCCEEDED, ECU_BODY CLEAR_FAILED, DTC
// still ACTIVE, and the modal reported success — the same lie as the HTTP-200
// check, one layer down, which is why polling the terminal status alone was not
// enough.
// ─────────────────────────────────────────────────────────────────────────────

describe('ClearDTCModal — per-component outcome overrides a SUCCEEDED rollup', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  /** Drive the modal to the point of reporting an outcome. */
  const clearWith = (
    terminal: Parameters<typeof mockAwaitTerminal.mockResolvedValueOnce>[0],
    outcome: ReturnType<typeof sovdScanClient.componentClearOutcome>,
  ) => {
    mockAuthFetch.mockResolvedValueOnce(acceptedResponse());
    mockAwaitTerminal.mockResolvedValueOnce(terminal);
    mockComponentOutcome.mockReturnValueOnce(outcome);
    const rendered = renderConnected();
    fireEvent.click(screen.getByRole('checkbox', { name: ATTESTATION_LABEL }));
    fireEvent.click(screen.getByTestId('clear-dtc-confirm-btn'));
    return rendered;
  };

  it('reports failure when the command says SUCCEEDED but no ECU cleared', async () => {
    // The exact live payload shape that fooled the previous fix.
    const { onSuccess, onDismiss } = clearWith(
      { commandId: 'cmd-001', status: 'SUCCEEDED' },
      { cleared: [], failed: ['ECU_BODY: CLEAR_FAILED'] },
    );

    await waitFor(() => {
      expect(screen.getByText(/did not clear this DTC/)).toBeTruthy();
    });
    expect(screen.getByText(/ECU_BODY: CLEAR_FAILED/)).toBeTruthy();
    expect(onSuccess).not.toHaveBeenCalled();
    expect(onDismiss).not.toHaveBeenCalled();
  });

  it('reports a partial clear rather than rounding up to success', async () => {
    const { onSuccess } = clearWith(
      { commandId: 'cmd-001', status: 'SUCCEEDED' },
      { cleared: ['ECU_ENGINE'], failed: ['ECU_BODY: CLEAR_FAILED'] },
    );

    await waitFor(() => {
      expect(screen.getByText(/Partially cleared/)).toBeTruthy();
    });
    expect(onSuccess).not.toHaveBeenCalled();
  });

  it('reports success when every reporting ECU cleared', async () => {
    const { onSuccess, onDismiss } = clearWith(
      { commandId: 'cmd-001', status: 'SUCCEEDED' },
      { cleared: ['ECU_BODY'], failed: [] },
    );

    await waitFor(() => {
      expect(onSuccess).toHaveBeenCalledTimes(1);
      expect(onDismiss).toHaveBeenCalledTimes(1);
    });
  });

  it('falls back to the command status when the row carries no component detail', async () => {
    // Absence must not read as failure — older rows and other command types
    // legitimately have no components map.
    const { onSuccess } = clearWith(
      { commandId: 'cmd-001', status: 'SUCCEEDED' },
      undefined,
    );

    await waitFor(() => expect(onSuccess).toHaveBeenCalledTimes(1));
  });
});



// ─────────────────────────────────────────────────────────────────────────────
// FG3.4: clearError on a polled command row must not read as success.
//
// Background (review Cycle 1, Warning 3): the response handler writes
// `clearError` onto the command row when the backend-side revocation fails —
// the vehicle said CLEARED but the platform could not update faultState or
// the dtc-history row. Nothing in the frontend read that field, so a row with
// `status: SUCCEEDED` and `clearError` set still triggered onSuccess and the
// modal closed, leaving the operator with a false "cleared" report and a fault
// that will reappear on the next idle tick.
//
// FG3.4 wires up the consumer: the modal checks clearError before calling
// onSuccess, and if it is set the operator sees a failure message naming what
// did not happen.
// ─────────────────────────────────────────────────────────────────────────────

describe('ClearDTCModal — clearError on command row overrides SUCCEEDED', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('reports failure and does NOT call onSuccess when SUCCEEDED row carries clearError', async () => {
    mockAuthFetch.mockResolvedValueOnce(acceptedResponse());
    // The vehicle side reported SUCCEEDED, but the backend could not revoke
    // the fault record — it wrote clearError on the command row.
    mockAwaitTerminal.mockResolvedValueOnce({
      commandId: 'cmd-001',
      status: 'SUCCEEDED',
      clearError: 'DDB UpdateItem failed: ValidationException — empty key',
    } as Parameters<typeof mockAwaitTerminal.mockResolvedValueOnce>[0]);

    const { onSuccess, onDismiss } = renderConnected();
    fireEvent.click(screen.getByRole('checkbox', { name: ATTESTATION_LABEL }));
    fireEvent.click(screen.getByTestId('clear-dtc-confirm-btn'));

    // Copy must name what did not happen — fault was not revoked — not echo
    // a raw DDB message.
    await waitFor(() => {
      expect(screen.getByText(/fault was not revoked/i)).toBeInTheDocument();
    });

    // The whole point: a clear that cleared the vehicle side but failed the
    // platform side must not close the modal or log success.
    expect(onSuccess).not.toHaveBeenCalled();
    expect(onDismiss).not.toHaveBeenCalled();
  });

  it('calls onSuccess normally when SUCCEEDED row has NO clearError', async () => {
    // Baseline: absence of clearError must not be treated as failure.
    mockAuthFetch.mockResolvedValueOnce(acceptedResponse());
    mockAwaitTerminal.mockResolvedValueOnce({
      commandId: 'cmd-002',
      status: 'SUCCEEDED',
      // clearError deliberately absent
    });

    const { onSuccess, onDismiss } = renderConnected();
    fireEvent.click(screen.getByRole('checkbox', { name: ATTESTATION_LABEL }));
    fireEvent.click(screen.getByTestId('clear-dtc-confirm-btn'));

    await waitFor(() => {
      expect(onSuccess).toHaveBeenCalledTimes(1);
      expect(onDismiss).toHaveBeenCalledTimes(1);
    });
  });
});


// ─────────────────────────────────────────────────────────────────────────────
// FG6.4: clearPending on a polled command row must trigger a re-poll.
//
// Background (review Cycle 4, Warning 4): after FG5.1's atomic terminal write,
// _apply_revocations runs AFTER status=SUCCEEDED.  A reader polling for SUCCEEDED
// and seeing clearPending=true must NOT call onSuccess() — the revocations are
// still in flight.  The handler removes clearPending once revocations succeed
// (or replaces it with clearError on failure), so the next poll will see the
// settled state.
//
// The mechanism: when the first poll returns SUCCEEDED+clearPending, the modal
// re-polls once.  If the re-poll returns without clearPending (or with clearError),
// the existing outcome checks run on the settled row.  If the re-poll times out,
// the modal surfaces an error rather than calling onSuccess().
// ─────────────────────────────────────────────────────────────────────────────

describe('ClearDTCModal — FG6.4: clearPending must trigger a re-poll', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockAuthFetch.mockResolvedValue(acceptedResponse());
  });

  // Mutation-catch: removing the clearPending re-poll check from the modal
  // causes onSuccess() to fire immediately when clearPending is set.
  // Test asserts onSuccess is NOT called AND that awaitClearSettled ran.
  // Without the re-poll branch, awaitClearSettled is never called → test fails.
  it('mutation-catch: SUCCEEDED+clearPending must NOT immediately call onSuccess — re-polls instead', async () => {
    // First poll: SUCCEEDED with clearPending set (revocations in flight)
    mockAwaitTerminal.mockResolvedValueOnce({
      commandId: 'cmd-001',
      status: 'SUCCEEDED',
      clearPending: true,
    } as Parameters<typeof mockAwaitTerminal.mockResolvedValueOnce>[0]);
    // Re-poll waits on the flag via awaitClearSettled; undefined = never settled.
    mockAwaitClearSettled.mockResolvedValueOnce(undefined);

    const { onSuccess } = renderConnected();
    fireEvent.click(screen.getByRole('checkbox', { name: ATTESTATION_LABEL }));

    await act(async () => {
      fireEvent.click(screen.getByTestId('clear-dtc-confirm-btn'));
    });

    // Must have re-polled via awaitClearSettled — the flag-aware poll.
    await waitFor(() => {
      expect(mockAwaitClearSettled).toHaveBeenCalledTimes(1);
    });

    // Timed out on re-poll → error, NOT success
    expect(onSuccess).not.toHaveBeenCalled();
    await waitFor(() => {
      expect(screen.getByText(/re-check the DTC/i)).toBeInTheDocument();
    });
  });

  it('calls onSuccess when re-poll after clearPending returns SUCCEEDED with no clearPending', async () => {
    // First poll: SUCCEEDED + clearPending (revocations in flight)
    mockAwaitTerminal.mockResolvedValueOnce({
      commandId: 'cmd-001',
      status: 'SUCCEEDED',
      clearPending: true,
    } as Parameters<typeof mockAwaitTerminal.mockResolvedValueOnce>[0]);
    // Re-poll settles: SUCCEEDED, no clearPending (revocations done)
    mockAwaitClearSettled.mockResolvedValueOnce({
      commandId: 'cmd-001',
      status: 'SUCCEEDED',
    });
    mockComponentOutcome.mockReturnValue(undefined);

    const { onSuccess, onDismiss } = renderConnected();
    fireEvent.click(screen.getByRole('checkbox', { name: ATTESTATION_LABEL }));

    await act(async () => {
      fireEvent.click(screen.getByTestId('clear-dtc-confirm-btn'));
    });

    await waitFor(() => {
      expect(onSuccess).toHaveBeenCalledTimes(1);
      expect(onDismiss).toHaveBeenCalledTimes(1);
    });
    expect(mockAwaitClearSettled).toHaveBeenCalledTimes(1);
  });

  it('surfaces clearError from the settled row when revocations failed after re-poll', async () => {
    // First poll: SUCCEEDED + clearPending
    mockAwaitTerminal.mockResolvedValueOnce({
      commandId: 'cmd-001',
      status: 'SUCCEEDED',
      clearPending: true,
    } as Parameters<typeof mockAwaitTerminal.mockResolvedValueOnce>[0]);
    // Re-poll settles with clearError (revocations failed; handler wrote it)
    mockAwaitClearSettled.mockResolvedValueOnce({
      commandId: 'cmd-001',
      status: 'SUCCEEDED',
      clearError: 'DDB update failed: ProvisionedThroughputExceededException',
    } as Parameters<typeof mockAwaitClearSettled.mockResolvedValueOnce>[0]);

    const { onSuccess } = renderConnected();
    fireEvent.click(screen.getByRole('checkbox', { name: ATTESTATION_LABEL }));

    await act(async () => {
      fireEvent.click(screen.getByTestId('clear-dtc-confirm-btn'));
    });

    await waitFor(() => {
      expect(screen.getByText(/fault was not revoked/i)).toBeInTheDocument();
    });
    expect(onSuccess).not.toHaveBeenCalled();
    expect(mockAwaitClearSettled).toHaveBeenCalledTimes(1);
  });
});




// ─────────────────────────────────────────────────────────────────────────────
// Task 5.0 — platform-clear path (spec § D-3, § D-5 corollary)
//
// When onPlatformClear is provided the modal:
//   - disables HARD GATE H (connection not required — no vehicle command)
//   - still requires the attestation checkbox (HARD GATE I always applies)
//   - calls onPlatformClear, not authFetch, on confirmation
//   - shows the platform-mode info note
//
// Mutation catch for M1: if the canClear logic is changed to still require
// isConnected when onPlatformClear is present, test "enabled while disconnected"
// would fail (button would stay disabled).
// ─────────────────────────────────────────────────────────────────────────────

describe('ClearDTCModal — platform-clear path (onPlatformClear provided)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  const PLATFORM_DTC = {
    code: 'P0420',
    description: 'Catalyst System Efficiency Below Threshold',
    firstSeenAt: 1_700_000_000_000,
    occurrenceCount: 2,
    ecu: 'ECU_ENGINE',
  };
  const PLATFORM_VEHICLE_ID = 'VEH-PLAT-001';

  /** Render with a connected platform-clear modal. */
  function renderPlatformModal(opts: {
    onPlatformClear?: () => Promise<void>;
    onSuccess?: () => void;
    connectionStatus?: string;
  } = {}) {
    const onPlatformClear = opts.onPlatformClear ?? vi.fn().mockResolvedValue(undefined);
    const onSuccess = opts.onSuccess ?? vi.fn();
    const connectionStatus = opts.connectionStatus ?? 'disconnected'; // default = disconnected

    render(
      <ClearDTCModal
        visible={true}
        onDismiss={vi.fn()}
        onSuccess={onSuccess}
        dtc={PLATFORM_DTC}
        vehicleId={PLATFORM_VEHICLE_ID}
        connectionStatus={connectionStatus}
        onPlatformClear={onPlatformClear}
      />,
    );
    return { onPlatformClear, onSuccess };
  }

  // M1 mutation catch: if isConnected is still required when onPlatformClear
  // is present, the button stays disabled even with the checkbox checked.
  it('Clear button enabled when disconnected if onPlatformClear is provided (HARD GATE H bypassed)', () => {
    renderPlatformModal({ connectionStatus: 'disconnected' });

    // Attestation still required (HARD GATE I)
    const checkbox = screen.getByRole('checkbox', { name: ATTESTATION_LABEL });
    expect(checkbox).not.toBeChecked();
    const clearBtn = screen.getByTestId('clear-dtc-confirm-btn');
    expect(clearBtn).toBeDisabled(); // still locked until checkbox ticked

    fireEvent.click(checkbox);
    expect(clearBtn).not.toBeDisabled(); // enabled once attestation is checked
  });

  it('calls onPlatformClear on confirm, NOT authFetch (no SOVD command)', async () => {
    const onPlatformClear = vi.fn().mockResolvedValue(undefined);
    const onSuccess = vi.fn();
    renderPlatformModal({ onPlatformClear, onSuccess, connectionStatus: 'disconnected' });

    const checkbox = screen.getByRole('checkbox', { name: ATTESTATION_LABEL });
    fireEvent.click(checkbox);
    const clearBtn = screen.getByTestId('clear-dtc-confirm-btn');

    await act(async () => {
      fireEvent.click(clearBtn);
    });

    await waitFor(() => {
      expect(onPlatformClear).toHaveBeenCalledTimes(1);
    });
    // SOVD command path must NOT be used
    expect(mockAuthFetch).not.toHaveBeenCalled();
    await waitFor(() => {
      expect(onSuccess).toHaveBeenCalledTimes(1);
    });
  });

  // ── Task 15.6 M3 (modal side): attestation is passed to onPlatformClear ───
  //
  // Critical 3: the modal must pass { text, user_email, timestamp_ms } so the
  // caller can write clearedAttestation and distinguish an operator-attested
  // clear from an unattested annotation (spec § D-3).
  //
  // Mutation catch: removing the attestation argument from the onPlatformClear
  // call makes this test fail because onPlatformClear is called with undefined
  // rather than the expected attestation shape.
  it('passes attestation dict to onPlatformClear (text, user_email, timestamp_ms)', async () => {
    const onPlatformClear = vi.fn().mockResolvedValue(undefined);
    renderPlatformModal({ onPlatformClear });

    fireEvent.click(screen.getByRole('checkbox', { name: ATTESTATION_LABEL }));

    await act(async () => {
      fireEvent.click(screen.getByTestId('clear-dtc-confirm-btn'));
    });

    await waitFor(() => expect(onPlatformClear).toHaveBeenCalledTimes(1));

    // Must be called with the attestation dict — shape matches command_response_handler.py:541
    const [att] = onPlatformClear.mock.calls[0];
    expect(att).toBeDefined();
    expect(att.text).toBe(ATTESTATION_LABEL);
    // user_email comes from the Cognito claim (mocked as 'operator@example.com')
    expect(att.user_email).toBe('operator@example.com');
    expect(typeof att.timestamp_ms).toBe('number');
  });

  it('shows the platform-mode info note (no live vehicle fault backing this DTC)', () => {
    renderPlatformModal({ connectionStatus: 'disconnected' });
    // The info Alert content
    expect(
      screen.getByText(/no active vehicle fault is recorded/i),
    ).toBeInTheDocument();
  });

  it('surfaces error from onPlatformClear and does NOT call onSuccess', async () => {
    const onPlatformClear = vi.fn().mockRejectedValue(new Error('HTTP 404: DTC not found'));
    const onSuccess = vi.fn();
    renderPlatformModal({ onPlatformClear, onSuccess, connectionStatus: 'disconnected' });

    const checkbox = screen.getByRole('checkbox', { name: ATTESTATION_LABEL });
    fireEvent.click(checkbox);

    await act(async () => {
      fireEvent.click(screen.getByTestId('clear-dtc-confirm-btn'));
    });

    await waitFor(() => {
      expect(screen.getByText(/HTTP 404: DTC not found/i)).toBeInTheDocument();
    });
    expect(onSuccess).not.toHaveBeenCalled();
  });
});
