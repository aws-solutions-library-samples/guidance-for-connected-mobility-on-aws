// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// "Routine results" rows in words, with the real renderer registry
// (issue 2026-11-12-fleet-console-raw-labels). The scan row read
// "read_dtcs → SUCCEEDED (11/12/2026, 9:11:34 AM)" over a "raw response payload"
// toggle; it now reads "Fault scan: succeeded, 9:11:34 AM" with no toggle.

import React from 'react';
import { render, screen } from '@testing-library/react';
import { describe, it, expect } from 'vitest';

import SessionDetailView from '../SessionDetailView';
import type { SessionCommandEntry } from '../../VehicleDiagnosticsPanel';

const TODAY_AT_0911 = (() => {
  const d = new Date();
  d.setHours(9, 11, 34, 0);
  return d;
})();

const SCAN_ROW: SessionCommandEntry = {
  commandId: 'cmd-scan-1',
  commandType: 'read_dtcs',
  status: 'SUCCEEDED',
  submittedAt: TODAY_AT_0911.toISOString(),
  response: { status: 'SUCCEEDED', components: { ECU_BRAKE: { dtcs: [{ code: 'C0035' }] } } },
};

function renderRows(rows: SessionCommandEntry[]) {
  return render(<SessionDetailView sessionId="s-1" sessionCommands={rows} />);
}

describe('scan row in words', () => {
  it('reads "Fault scan: succeeded, <local time>"', () => {
    renderRows([SCAN_ROW]);
    const line = screen.getByTestId('routine-result-line-cmd-scan-1');
    expect(line.textContent).toBe(`Fault scan: succeeded, ${TODAY_AT_0911.toLocaleTimeString()}`);
  });

  it('shows no command type, enum status, arrow or payload toggle', () => {
    const { container } = renderRows([SCAN_ROW]);
    const text = container.textContent ?? '';
    expect(text).not.toContain('read_dtcs');
    expect(text).not.toContain('SUCCEEDED');
    expect(text).not.toContain('→');
    expect(text).not.toContain('raw response payload');
    expect(text).not.toContain('Technical details');
    expect(screen.queryByTestId('session-log-response-drawer-cmd-scan-1')).toBeNull();
  });
});

describe('other rows', () => {
  it('a routine with no custom renderer keeps its JSON under "Technical details"', () => {
    const row: SessionCommandEntry = {
      commandId: 'cmd-r-1',
      commandType: 'run_routine',
      routineId: 'brake_bleed_sequence',
      status: 'SUCCEEDED',
      submittedAt: TODAY_AT_0911.toISOString(),
      response: { status: 'SUCCEEDED', steps: 4 },
    };
    const { container } = renderRows([row]);
    expect(screen.getByTestId('routine-result-line-cmd-r-1').textContent).toBe(
      `Brake bleed sequence: succeeded, ${TODAY_AT_0911.toLocaleTimeString()}`,
    );
    expect(screen.getByTestId('session-log-response-drawer-cmd-r-1')).toBeInTheDocument();
    expect(container.textContent).toContain('Technical details');
    expect(container.textContent).not.toContain('raw response payload');
  });

  it('a failure with no reason names the status in words in its warning', () => {
    const row: SessionCommandEntry = {
      commandId: 'cmd-f-1',
      commandType: 'read_dtcs',
      status: 'FAILED',
      submittedAt: TODAY_AT_0911.toISOString(),
    };
    renderRows([row]);
    const line = screen.getByTestId('routine-result-line-cmd-f-1');
    expect(line.textContent).toBe(`Fault scan: failed, ${TODAY_AT_0911.toLocaleTimeString()}`);
    const alert = screen.getByTestId('routine-result-silent-failure-cmd-f-1');
    expect(alert.textContent).toContain('"failed"');
    expect(alert.textContent).not.toContain('FAILED');
  });

  it('a rate-limited attempt says it did not run and why', () => {
    const row: SessionCommandEntry = {
      commandId: 'cmd-rl-1',
      commandType: 'run_routine',
      routineId: 'lamp_self_check',
      status: 'RATE_LIMITED',
      submittedAt: TODAY_AT_0911.toISOString(),
    };
    renderRows([row]);
    expect(screen.getByTestId('routine-result-line-cmd-rl-1').textContent).toBe(
      `Lamp self-check: not run, ${TODAY_AT_0911.toLocaleTimeString()}: the vehicle was busy and asked to retry later`,
    );
    expect(screen.queryByTestId('routine-result-silent-failure-cmd-rl-1')).toBeNull();
  });
});

describe('each scan row says what it found (review cycle 1 W1)', () => {
  it('names the codes and their ECUs in words', () => {
    renderRows([SCAN_ROW]);
    expect(screen.getByTestId('routine-result-scan-cmd-scan-1').textContent).toBe(
      'Codes found: C0035 (Brake). 1 ECU answered.',
    );
  });

  it('keeps an earlier scan of the same session in view (scan, clear, rescan)', () => {
    const earlier: SessionCommandEntry = {
      ...SCAN_ROW,
      commandId: 'cmd-scan-0',
      submittedAt: new Date(TODAY_AT_0911.getTime() - 10 * 60_000).toISOString(),
      response: {
        status: 'SUCCEEDED',
        components: { ECU_BRAKE: { dtcs: [{ code: 'C0035' }] }, ECU_ENGINE: { dtcs: [{ code: 'P0420' }] } },
      },
    };
    const clear: SessionCommandEntry = {
      commandId: 'cmd-clear-1', commandType: 'clear_dtcs', status: 'SUCCEEDED',
      submittedAt: new Date(TODAY_AT_0911.getTime() - 5 * 60_000).toISOString(),
    };
    const rescan: SessionCommandEntry = {
      ...SCAN_ROW,
      commandId: 'cmd-scan-2',
      response: { status: 'SUCCEEDED', components: { ECU_BRAKE: { dtcs: [] }, ECU_ENGINE: { dtcs: [] } } },
    };
    renderRows([earlier, clear, rescan]);
    expect(screen.getByTestId('routine-result-scan-cmd-scan-0').textContent).toBe(
      'Codes found: C0035 (Brake), P0420 (Engine). 2 ECUs answered.',
    );
    expect(screen.getByTestId('routine-result-scan-cmd-scan-2').textContent).toBe(
      'No codes found. 2 ECUs answered.',
    );
    expect(screen.getByTestId('routine-result-line-cmd-clear-1').textContent).toContain('Fault clear: succeeded');
    expect(screen.queryByTestId('routine-result-scan-cmd-clear-1')).toBeNull();
  });

  it('says when a scan is incomplete or nobody answered', () => {
    const partial: SessionCommandEntry = {
      ...SCAN_ROW, commandId: 'cmd-scan-p', status: 'PARTIAL',
      response: { status: 'PARTIAL', components: { ECU_BRAKE: { dtcs: [{ code: 'C0035' }] }, ECU_BODY: {} } },
    };
    const none: SessionCommandEntry = {
      ...SCAN_ROW, commandId: 'cmd-scan-n', response: { status: 'SUCCEEDED', components: {} },
    };
    renderRows([partial, none]);
    expect(screen.getByTestId('routine-result-scan-cmd-scan-p').textContent).toBe(
      'Codes found: C0035 (Brake). 1 ECU answered. The scan is incomplete.',
    );
    expect(screen.getByTestId('routine-result-scan-cmd-scan-n').textContent).toBe('No ECU answered.');
  });
});

describe('in-flight rows (review cycle 1)', () => {
  it.each(['SENT', 'PROGRESS', 'IN_PROGRESS', 'PENDING'])('%s gets no "no explanation" warning', (status) => {
    const row: SessionCommandEntry = {
      commandId: `cmd-if-${status}`, commandType: 'read_dtcs', status,
      submittedAt: TODAY_AT_0911.toISOString(),
    };
    renderRows([row]);
    expect(screen.queryByTestId(`routine-result-silent-failure-cmd-if-${status}`)).toBeNull();
    expect(screen.queryByTestId(`routine-result-scan-cmd-if-${status}`)).toBeNull();
  });
});

describe('scan rows without stored results (review cycle 2 W1)', () => {
  it.each(['SUCCEEDED', 'PARTIAL'])('a %s scan row with no response gets no findings line', (status) => {
    const row: SessionCommandEntry = {
      commandId: `cmd-nr-${status}`, commandType: 'read_dtcs', status,
      submittedAt: TODAY_AT_0911.toISOString(),
    };
    const { container } = renderRows([row]);
    expect(screen.queryByTestId(`routine-result-scan-cmd-nr-${status}`)).toBeNull();
    expect(container.textContent).not.toContain('No ECU answered');
  });

  it('an offloaded scan says where its results are', () => {
    const row = {
      commandId: 'cmd-off-1', commandType: 'read_dtcs', status: 'SUCCEEDED',
      submittedAt: TODAY_AT_0911.toISOString(), s3Key: 'sovd/results/cmd-off-1.json',
    } as SessionCommandEntry;
    renderRows([row]);
    expect(screen.getByTestId('routine-result-scan-cmd-off-1').textContent).toBe(
      'The results are stored outside this view.',
    );
  });

  it('a partial scan with its findings line gets no "no explanation" warning', () => {
    const partial: SessionCommandEntry = {
      ...SCAN_ROW, commandId: 'cmd-scan-pw', status: 'PARTIAL',
      response: { status: 'PARTIAL', components: { ECU_BRAKE: { dtcs: [{ code: 'C0035' }] }, ECU_BODY: {} } },
    };
    renderRows([partial]);
    expect(screen.getByTestId('routine-result-scan-cmd-scan-pw')).toBeInTheDocument();
    expect(screen.queryByTestId('routine-result-silent-failure-cmd-scan-pw')).toBeNull();
  });
});
