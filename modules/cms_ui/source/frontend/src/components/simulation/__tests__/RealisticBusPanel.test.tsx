// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
/**
 * RealisticBusPanel — vitest + Testing Library.
 * Mutant guards:
 *   M20a: panel renders for a non-admin → must render nothing
 *   M20b: Save omits expectedVersion → test fails
 * Spec: .kiro/specs/2026-12-07-fwe-realistic-bus-switch/ § D10, C M20.
 */

import React from 'react';
import { render, screen, waitFor, act, within, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterAll } from 'vitest';

// ── API module mock ───────────────────────────────────────────────────────────
vi.mock('../../../api/realisticBus', () => ({
  getRealisticBus: vi.fn(),
  putRealisticBus: vi.fn(),
}));

// ── auth mock ─────────────────────────────────────────────────────────────────
const role = { isAdmin: true, isOperator: false, isViewer: false, isGuest: false, canWrite: true };
vi.mock('../../../auth/useUserRole', () => ({ useUserRole: () => role }));

// ── Cloudscape mock ───────────────────────────────────────────────────────────
vi.mock('@cloudscape-design/components', async () => {
  const actual = await vi.importActual<any>('@cloudscape-design/components');
  return {
    ...actual,
    Modal: ({ children, visible, header, footer, onDismiss }: any) =>
      visible ? (
        <div data-testid="modal">
          <div data-testid="modal-header">{header}</div>
          <div data-testid="modal-body">{children}</div>
          <div data-testid="modal-footer">{footer}</div>
        </div>
      ) : null,
    Container: ({ children, header }: any) => (
      <div data-testid="container">
        <div data-testid="container-header">{header}</div>
        {children}
      </div>
    ),
    Header: ({ children, actions, description, counter }: any) => (
      <div data-testid="cs-header">
        <span data-testid="cs-header-title">{children}{counter && <span data-testid="cs-header-counter"> {counter}</span>}</span>
        {description && <span data-testid="cs-header-desc">{description}</span>}
        {actions && <div data-testid="cs-header-actions">{actions}</div>}
      </div>
    ),
    Button: ({ children, onClick, loading, disabled, variant, 'data-testid': tid }: any) => (
      <button
        data-testid={tid || `btn-${children?.toString?.().replace(/\s+/g, '-').toLowerCase()}`}
        onClick={onClick}
        disabled={disabled || loading}
        data-variant={variant}
      >
        {children}
      </button>
    ),
    SpaceBetween: ({ children, ...rest }: any) => <div {...rest}>{children}</div>,
    Box: ({ children, ...rest }: any) => <div {...rest}>{children}</div>,
    StatusIndicator: ({ children, type }: any) => (
      <span data-testid="status-indicator" data-type={type}>{children}</span>
    ),
    Pagination: ({ currentPageIndex, pagesCount, onChange }: any) => (
      <div data-testid="pager" data-page={currentPageIndex} data-pages={pagesCount}>
        <button data-testid="pager-next" onClick={() => onChange({ detail: { currentPageIndex: currentPageIndex + 1 } })}>next</button>
      </div>
    ),
    Flashbar: ({ items }: any) => (
      <div data-testid="flashbar">
        {(items || []).map((item: any, i: number) => (
          <div key={i} data-testid={`flash-${item.type}`}>
            {item.content}
            {/* render action so Reload button is accessible */}
            {item.action && <div data-testid={`flash-action-${i}`}>{item.action}</div>}
          </div>
        ))}
      </div>
    ),
    Table: ({ items, columnDefinitions, header, pagination, 'data-testid': testId }: any) => (
      <div data-testid={testId}>
        {header}
        {pagination && <div data-testid={`${testId}-pagination`}>{pagination}</div>}
        <table data-testid={testId ? `${testId}-table` : 'cs-table'}>
          <tbody>
            {(items || []).map((item: any, i: number) => (
              <tr key={i} data-testid="cs-table-row">
                {(columnDefinitions || []).map((col: any, j: number) => (
                  <td key={j} data-col={col.id}>{col.cell(item)}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    ),
    Toggle: ({ checked, onChange, children, disabled }: any) => (
      <label data-testid={`toggle-${children?.toString?.()?.trim()}`}>
        <input
          type="checkbox"
          checked={checked}
          onChange={(e) => onChange?.({ detail: { checked: e.target.checked } })}
          disabled={disabled}
        />
        {children}
      </label>
    ),
    Input: ({ value, onChange, placeholder, type, 'data-testid': testId }: any) => (
      <input
        data-testid={testId}
        type={type || 'text'}
        value={value}
        onChange={(e) => onChange?.({ detail: { value: e.target.value } })}
        placeholder={placeholder}
      />
    ),
    Textarea: ({ value, onChange, placeholder, 'data-testid': testId }: any) => (
      <textarea
        data-testid={testId}
        value={value}
        onChange={(e) => onChange?.({ detail: { value: e.target.value } })}
        placeholder={placeholder}
      />
    ),
    FormField: ({ label, children, errorText, constraintText }: any) => (
      <div data-testid={`field-${label?.toString?.()?.trim()?.slice(0, 20)}`}>
        <label>{label}</label>
        {errorText && <span data-testid="field-error">{errorText}</span>}
        {constraintText && <span data-testid="field-constraint">{constraintText}</span>}
        {children}
      </div>
    ),
    ColumnLayout: ({ children }: any) => <div>{children}</div>,
    // W5: Multiselect mock
    Multiselect: ({ selectedOptions, options, onChange, 'data-testid': testId, placeholder }: any) => (
      <div data-testid={testId} data-placeholder={placeholder}>
        {(options || []).map((o: any) => (
          <label key={o.value} data-testid={`ms-opt-${o.value}`}>
            <input
              type="checkbox"
              value={o.value}
              checked={(selectedOptions || []).some((s: any) => s.value === o.value)}
              onChange={(e) => {
                const newSel = e.target.checked
                  ? [...(selectedOptions || []), o]
                  : (selectedOptions || []).filter((s: any) => s.value !== o.value);
                onChange?.({ detail: { selectedOptions: newSel } });
              }}
            />
            {o.label}
          </label>
        ))}
      </div>
    ),
  };
});

import { getRealisticBus, putRealisticBus } from '../../../api/realisticBus';
import { validateSettings, canonicalBytes } from '../realisticBusRules';
import RealisticBusPanel, { orderCarRows } from '../RealisticBusPanel';

const mockGet = vi.mocked(getRealisticBus);
const mockPut = vi.mocked(putRealisticBus);

// ---------------------------------------------------------------------------
// Fixture — 2 of 3 (hard max 5), 2 recent changes, some car rows
// Clock pinned to 2026-12-10T00:00:00Z (W7):
//   fleet expiry 2026-12-20 = 10 days ahead (valid)
//   car-003 expiry 2026-12-15 = 5 days ahead (valid)
// ---------------------------------------------------------------------------
const STATE_FIXTURE = {
  settings: {
    schemaVersion: 1,
    fleetWide: { enabled: true, expiresAt: '2026-12-20T00:00:00Z', windows: [] },
    cars: {
      MRDN0000000000003: { enabled: true, expiresAt: '2026-12-15T12:00:00Z', windows: [] },
      MRDN0000000000015: { enabled: false },
    },
    maxConcurrentCars: 3,
    note: 'nightly soak',
  },
  version: 7,
  updatedAt: '2026-12-08T10:00:00Z',
  updatedBy: { name: 'alice@example.com', source: 'ui' },
  now: '2026-12-08T11:00:00Z',
  resolved: {
    fleetWide: { on: true, source: 'fleet', reason: 'fleet_on', untilMs: 1766217600000, nextChange: null },
    cars: {
      MRDN0000000000003: { on: true, source: 'car', reason: 'car_on', untilMs: 1765800000000, nextChange: null },
      MRDN0000000000015: { on: false, source: null, reason: 'car_excluded', untilMs: 0, nextChange: null },
    },
  },
  nextChange: null,
  running: {
    count: 2,
    cap: 3,
    hardMax: 5,
    runs: [
      { vin: 'MRDN0000000000001', simulationId: 'sim-001', kind: 'realistic', requestedAt: '2026-12-08T10:30:00Z', untilMs: 1765800000000 },
      { vin: 'MRDN0000000000002', simulationId: 'sim-002', kind: 'realistic', requestedAt: '2026-12-08T10:35:00Z', untilMs: 1765800000000 },
    ],
  },
  recentChanges: [
    {
      version: 7,
      when: '2026-12-08T10:00:00Z',
      who: { name: 'alice@example.com', source: 'ui' },
      oldVersion: 6,
      summary: 'fleet-wide on → on; cap 2 → 3',
      expiries: { fleetWide: '2026-12-20T00:00:00Z' },
      note: 'nightly soak',
    },
    {
      version: 6,
      when: '2026-12-07T18:00:00Z',
      who: { name: 'bob', source: 'script' },
      oldVersion: 5,
      summary: 'fleet-wide on added',
      expiries: { fleetWide: '2026-12-20T00:00:00Z' },
      note: null,
    },
  ],
};

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe('RealisticBusPanel', () => {
  // W7: pin the clock to a fixed instant so fixture expiry dates are always valid.
  // 2026-12-10T00:00:00Z → fleet expiry (+10d) and car-003 expiry (+5.5d) are both in-window.
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-12-10T00:00:00Z'));
    vi.clearAllMocks();
    Object.assign(role, { isAdmin: true, isOperator: false });
  });

  afterAll(() => {
    vi.useRealTimers();
  });

  // ── M20a: non-admin → render nothing, no API call ─────────────────────────
  it('M20a: renders nothing and makes no API call for a non-admin', async () => {
    Object.assign(role, { isAdmin: false });
    const { container } = render(<RealisticBusPanel />);
    expect(container.firstChild).toBeNull();
    expect(mockGet).not.toHaveBeenCalled();
    expect(mockPut).not.toHaveBeenCalled();
  });

  // ── Renders state fixture correctly ───────────────────────────────────────
  it('renders status line, running count, car rows, and recent changes', async () => {
    mockGet.mockResolvedValue(STATE_FIXTURE as any);
    render(<RealisticBusPanel />);

    await waitFor(() => expect(mockGet).toHaveBeenCalled());

    expect(screen.getByTestId('status-indicator')).toBeTruthy();

    const runningCount = screen.getByTestId('running-count');
    expect(runningCount.textContent).toContain('2 of 3');
    expect(runningCount.textContent).toContain('hard max 5');

    const rows = screen.getAllByTestId('cs-table-row');
    const rowTexts = rows.map(r => r.textContent || '');
    expect(rowTexts.some(t => t.includes('MRDN0000000000003'))).toBe(true);
    expect(rowTexts.some(t => t.includes('MRDN0000000000015'))).toBe(true);

    expect(screen.getByText(/nightly soak/)).toBeTruthy();

    expect(screen.getByTestId('version-section').textContent).toContain('Version 7');
    expect(screen.getByTestId('version-section').textContent).toContain('alice@example.com');
  });

  // Prompt 346 S1: the GET resolves every car (4,282 on staging); the view pages them.
  it('Car entries: on and per-car cars first, 10 rows per page, total in the header', async () => {
    const cars: Record<string, any> = {};
    for (let i = 0; i < 25; i++) {
      cars[`MRDN00000000001${String(i).padStart(2, '0')}`] = { on: false, source: null, reason: 'off', untilMs: 0, nextChange: null };
    }
    Object.assign(cars, STATE_FIXTURE.resolved.cars);
    mockGet.mockResolvedValue({ ...STATE_FIXTURE, resolved: { ...STATE_FIXTURE.resolved, cars } } as any);
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalled());

    const table = screen.getByTestId('car-entries-table');
    const rows = within(table).getAllByTestId('cs-table-row');
    expect(rows).toHaveLength(10);
    expect(rows[0].textContent).toContain('MRDN0000000000003'); // on
    expect(rows[1].textContent).toContain('MRDN0000000000015'); // excluded, own setting
    expect(table.textContent).toContain('(27)');
  });

  it('Car entries: next page shows the later rows; a reload with fewer cars clamps to the last page', async () => {
    const many: Record<string, any> = {};
    for (let i = 0; i < 27; i++) {
      many[`MRDN00000000002${String(i).padStart(2, '0')}`] = { on: false, source: null, reason: 'off', untilMs: 0, nextChange: null };
    }
    mockGet.mockResolvedValue({ ...STATE_FIXTURE, resolved: { ...STATE_FIXTURE.resolved, cars: many } } as any);
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalled());
    const table = () => screen.getByTestId('car-entries-table');
    const vins = () => within(table()).getAllByTestId('cs-table-row').map(r => (r.textContent || '').slice(0, 17));

    expect(within(table()).getByTestId('pager').getAttribute('data-pages')).toBe('3');
    fireEvent.click(within(table()).getByTestId('pager-next'));
    fireEvent.click(within(table()).getByTestId('pager-next'));
    await waitFor(() => expect(vins()).toHaveLength(7));
    expect(vins()[0]).toBe('MRDN0000000000220'); // rows 21-27

    const few: Record<string, any> = {};
    for (let i = 0; i < 12; i++) {
      few[`MRDN00000000003${String(i).padStart(2, '0')}`] = { on: false, source: null, reason: 'off', untilMs: 0, nextChange: null };
    }
    mockGet.mockResolvedValue({ ...STATE_FIXTURE, resolved: { ...STATE_FIXTURE.resolved, cars: few } } as any);
    fireEvent.click(screen.getByTestId('btn-refresh'));
    await waitFor(() => expect(vins()[0]).toBe('MRDN0000000000310'));
    expect(vins()).toHaveLength(2); // page 2 of 2, not an empty page 3
  });

  it('orderCarRows: on, then own setting, then the rest, each by VIN', () => {
    const r = (vin: string, on: boolean, hasSetting: boolean) => ({ vin, on, hasSetting });
    const out = orderCarRows([r('C', false, false), r('B', false, true), r('D', true, false), r('A', false, false)]);
    expect(out.map(x => x.vin)).toEqual(['D', 'B', 'A', 'C']);
  });

  // W5: recent changes table shows expiry column from change.expiries
  it('W5: recent changes table shows expiry column', async () => {
    mockGet.mockResolvedValue(STATE_FIXTURE as any);
    render(<RealisticBusPanel />);
    // Wait for the table to appear after load
    await waitFor(() => expect(screen.getByTestId('recent-changes-table')).toBeTruthy());

    // The recent-changes table should include expiry info for version 7
    const rcTable = screen.getByTestId('recent-changes-table');
    expect(rcTable.textContent).toContain('2026-12-20');
  });

  // ── M20b: Save sends expectedVersion ─────────────────────────────────────
  it('M20b: Save calls putRealisticBus with the loaded expectedVersion', async () => {
    mockGet.mockResolvedValue(STATE_FIXTURE as any);
    mockPut.mockResolvedValue({ ...STATE_FIXTURE, version: 8 } as any);
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalled());

    act(() => { screen.getByTestId('btn-edit').click(); });
    act(() => { screen.getByTestId('btn-save').click(); });

    await waitFor(() => expect(mockPut).toHaveBeenCalled());

    const [putArg] = mockPut.mock.calls[0];
    expect(putArg.expectedVersion).toBe(7);
    expect(putArg).toHaveProperty('expectedVersion', 7);
  });

  it('M20b mutant-guard: putRealisticBus arg must include expectedVersion equal to loaded version', async () => {
    mockGet.mockResolvedValue(STATE_FIXTURE as any);
    mockPut.mockResolvedValue({ ...STATE_FIXTURE, version: 8 } as any);
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalled());
    act(() => { screen.getByTestId('btn-edit').click(); });
    act(() => { screen.getByTestId('btn-save').click(); });
    await waitFor(() => expect(mockPut).toHaveBeenCalled());
    const arg = mockPut.mock.calls[0][0];
    expect(typeof arg.expectedVersion).toBe('number');
    expect(arg.expectedVersion).toBe(STATE_FIXTURE.version);
  });

  // ── W6: 409 keeps version; second Save sends original expectedVersion ──────
  it('W6: 409 keeps state.version; second Save sends the original expectedVersion (not reloaded)', async () => {
    mockGet.mockResolvedValue(STATE_FIXTURE as any);
    const conflict = { status: 409, reason: 'settings_version_conflict' };
    mockPut.mockRejectedValue(conflict);
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalled());

    // Enter edit mode and save
    act(() => { screen.getByTestId('btn-edit').click(); });
    act(() => { screen.getByTestId('btn-save').click(); });

    // Flash shows the 409 message
    await waitFor(() => {
      expect(screen.getByTestId('flashbar').textContent).toMatch(/Changed by someone else/);
    });

    // Edit form is still open
    expect(screen.getByTestId('edit-form')).toBeTruthy();

    // getRealisticBus was NOT called again (we did not reload into state)
    expect(mockGet).toHaveBeenCalledTimes(1);

    // Second Save without Reload still sends the ORIGINAL expectedVersion (7)
    act(() => { screen.getByTestId('btn-save').click(); });
    await waitFor(() => expect(mockPut).toHaveBeenCalledTimes(2));
    expect(mockPut.mock.calls[1][0].expectedVersion).toBe(7);
  });

  // ── W6: Reload button in flash calls load() and cancels edits ─────────────
  it('W6: Reload button discards edits and loads fresh state', async () => {
    mockGet.mockResolvedValueOnce(STATE_FIXTURE as any)
           .mockResolvedValueOnce({ ...STATE_FIXTURE, version: 8 } as any);
    const conflict = { status: 409, reason: 'settings_version_conflict' };
    mockPut.mockRejectedValue(conflict);
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(1));

    act(() => { screen.getByTestId('btn-edit').click(); });
    act(() => { screen.getByTestId('btn-save').click(); });
    await waitFor(() => {
      expect(screen.getByTestId('flashbar').textContent).toMatch(/Changed by someone else/);
    });

    // Click the Reload button
    act(() => { screen.getByTestId('flash-reload-btn').click(); });

    // load() is called; getRealisticBus called a second time
    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(2));

    // Edit mode was cancelled
    expect(screen.queryByTestId('edit-form')).toBeNull();
  });

  // ── 400: code shown as field error ───────────────────────────────────────
  it('400 with a known code shows its message as a field error', async () => {
    mockGet.mockResolvedValue(STATE_FIXTURE as any);
    mockPut.mockRejectedValue({ status: 400, reason: 'expires_too_far' });
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalled());
    act(() => { screen.getByTestId('btn-edit').click(); });
    act(() => { screen.getByTestId('btn-save').click(); });
    await waitFor(() => {
      // Look for the error flash/message specifically (not the constraint text)
      const fb = screen.getByTestId('flashbar');
      expect(fb.textContent).toMatch(/at most 14 days/i);
    });
  });

  // ── Expiry > 14 days is refused client-side ───────────────────────────────
  it('expiry more than 14 days ahead is refused client-side before calling the API', async () => {
    mockGet.mockResolvedValue(STATE_FIXTURE as any);
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalled());

    act(() => { screen.getByTestId('btn-edit').click(); });

    // With clock at 2026-12-10, +20 days = 2026-12-30
    const tooFar = new Date();
    tooFar.setUTCDate(tooFar.getUTCDate() + 20);
    tooFar.setUTCHours(0, 0, 0, 0);
    const tooFarStr = tooFar.toISOString().replace('.000Z', 'Z');

    const expiryInput = screen.getByTestId('fleet-wide-expiry');
    fireEvent.change(expiryInput, { target: { value: tooFarStr } });

    act(() => { screen.getByTestId('btn-save').click(); });

    await new Promise(r => setTimeout(r, 50));
    expect(mockPut).not.toHaveBeenCalled();
  });

  // ── Fix 4: untouched expired car entry does not block Save ────────────────
  it('Fix4: an untouched expired car entry does not block Save', async () => {
    // Fixture has car-003 expiry at 2026-12-15T12:00:00Z; clock at 2026-12-10, so it's future.
    // Use a fixture where car-003 expiry is in the past relative to clock.
    const pastExpiry = '2026-12-05T00:00:00Z'; // 5 days before our pinned clock
    const fixtureWithPast = {
      ...STATE_FIXTURE,
      settings: {
        ...STATE_FIXTURE.settings,
        cars: {
          MRDN0000000000003: { enabled: true, expiresAt: pastExpiry, windows: [] },
          MRDN0000000000015: { enabled: false },
        },
      },
    };
    mockGet.mockResolvedValue(fixtureWithPast as any);
    mockPut.mockResolvedValue({ ...fixtureWithPast, version: 8 } as any);
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalled());

    act(() => { screen.getByTestId('btn-edit').click(); });
    // Save without touching the expired car entry
    act(() => { screen.getByTestId('btn-save').click(); });

    // Should call putRealisticBus (not blocked by client validation)
    await waitFor(() => expect(mockPut).toHaveBeenCalled());
    // The car entry with past expiry is included unchanged
    const sentSettings = mockPut.mock.calls[0][0].settings;
    expect(sentSettings?.cars?.['MRDN0000000000003']?.expiresAt).toBe(pastExpiry);
  });

  // ── S8: form note → PUT body note (not settings.note) ─────────────────────
  it('S8: form note goes to PUT body note; settings.note is preserved as loaded', async () => {
    mockGet.mockResolvedValue(STATE_FIXTURE as any);
    mockPut.mockResolvedValue({ ...STATE_FIXTURE, version: 8 } as any);
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalled());

    act(() => { screen.getByTestId('btn-edit').click(); });

    // Type an audit note in the form
    const noteInput = screen.getByTestId('note-input');
    fireEvent.change(noteInput, { target: { value: 're-enabling for tonight' } });

    act(() => { screen.getByTestId('btn-save').click(); });
    await waitFor(() => expect(mockPut).toHaveBeenCalled());

    const arg = mockPut.mock.calls[0][0];
    // The audit note goes to PUT body note
    expect(arg.note).toBe('re-enabling for tonight');
    // settings.note stays as the loaded value ('nightly soak')
    expect(arg.settings?.note).toBe('nightly soak');
    // The form note is NOT embedded in settings.note
    expect(arg.settings?.note).not.toBe('re-enabling for tonight');
  });

  // ── S9: empty days is rejected by client validator ────────────────────────
  it('S9: validateSettings rejects empty days array', () => {
    const doc = {
      schemaVersion: 1,
      fleetWide: {
        enabled: true,
        expiresAt: '2026-12-20T00:00:00Z',
        windows: [{ start: '02:00', end: '04:00', days: [] }],
      },
      maxConcurrentCars: 3,
    };
    expect(validateSettings(doc)).toBe('window_days_invalid');
  });

  // ── S9: duplicate days is rejected ────────────────────────────────────────
  it('S9: validateSettings rejects duplicate days', () => {
    const doc = {
      schemaVersion: 1,
      fleetWide: {
        enabled: true,
        expiresAt: '2026-12-20T00:00:00Z',
        windows: [{ start: '02:00', end: '04:00', days: ['mon', 'mon'] }],
      },
      maxConcurrentCars: 3,
    };
    expect(validateSettings(doc)).toBe('window_days_invalid');
  });

  // ── S9: canonicalBytes uses Python ensure_ascii counting ──────────────────
  it('S9: canonicalBytes counts non-ASCII chars as 6 bytes each (Python ensure_ascii)', () => {
    // 'naive' (ASCII) vs 'na\u00efve' (ï = non-ASCII, +5 bytes in ensure_ascii vs ASCII 'i')
    const asciiDoc = { schemaVersion: 1, maxConcurrentCars: 3, note: 'naive' } as any;
    const unicodeDoc = { schemaVersion: 1, maxConcurrentCars: 3, note: 'na\u00efve' } as any;
    const diff = canonicalBytes(unicodeDoc) - canonicalBytes(asciiDoc);
    // ï → \u00ef (6 bytes) vs i (1 byte) = +5 bytes; ensure_ascii
    expect(diff).toBe(5);
    // ensure_ascii bytes must be greater than raw UTF-8 bytes for non-ASCII content
    const utf8Bytes = new TextEncoder().encode(
      JSON.stringify({ maxConcurrentCars: 3, note: 'na\u00efve', schemaVersion: 1 })
    ).length;
    expect(canonicalBytes(unicodeDoc)).toBeGreaterThan(utf8Bytes);
  });

  // ── W5: fleet-wide window editor → window in PUT body ─────────────────────
  it('W5: adding a fleet-wide window sends it in the PUT body', async () => {
    mockGet.mockResolvedValue(STATE_FIXTURE as any);
    mockPut.mockResolvedValue({ ...STATE_FIXTURE, version: 8 } as any);
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalled());

    act(() => { screen.getByTestId('btn-edit').click(); });

    // Enter window start/end
    const startInput = screen.getByTestId('fw-win-start');
    const endInput = screen.getByTestId('fw-win-end');
    fireEvent.change(startInput, { target: { value: '02:00' } });
    fireEvent.change(endInput, { target: { value: '04:00' } });

    // Click Add window
    act(() => { screen.getByTestId('fw-win-add').click(); });

    // Save
    act(() => { screen.getByTestId('btn-save').click(); });
    await waitFor(() => expect(mockPut).toHaveBeenCalled());

    const sentSettings = mockPut.mock.calls[0][0].settings;
    expect(sentSettings?.fleetWide?.windows).toHaveLength(1);
    expect(sentSettings?.fleetWide?.windows?.[0].start).toBe('02:00');
    expect(sentSettings?.fleetWide?.windows?.[0].end).toBe('04:00');
  });

  // ── W5: per-car expiry input → expiry in PUT body ─────────────────────────
  it('W5: editing a car expiry sends the new value in the PUT body', async () => {
    mockGet.mockResolvedValue(STATE_FIXTURE as any);
    mockPut.mockResolvedValue({ ...STATE_FIXTURE, version: 8 } as any);
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalled());

    act(() => { screen.getByTestId('btn-edit').click(); });

    // Find the car expiry input for car-003
    const carExpiryInput = screen.getByTestId('car-expiry-MRDN0000000000003');
    fireEvent.change(carExpiryInput, { target: { value: '2026-12-18T00:00:00Z' } });

    act(() => { screen.getByTestId('btn-save').click(); });
    await waitFor(() => expect(mockPut).toHaveBeenCalled());

    const sentSettings = mockPut.mock.calls[0][0].settings;
    expect(sentSettings?.cars?.['MRDN0000000000003']?.expiresAt).toBe('2026-12-18T00:00:00Z');
  });

  // ── "Turn everything off" sends settings: null after confirm ─────────────
  it('"Turn everything off" sends settings: null after confirm', async () => {
    mockGet.mockResolvedValue(STATE_FIXTURE as any);
    mockPut.mockResolvedValue({ ...STATE_FIXTURE, settings: null, version: 8 } as any);
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalled());

    act(() => { screen.getByTestId('btn-edit').click(); });
    act(() => { screen.getByTestId('btn-turn-everything-off').click(); });

    await waitFor(() => expect(screen.getByTestId('modal')).toBeTruthy());

    act(() => {
      const modal = screen.getByTestId('modal');
      const turnOffBtn = within(modal).getByTestId('btn-turn-off');
      turnOffBtn.click();
    });

    await waitFor(() => expect(mockPut).toHaveBeenCalled());
    const arg = mockPut.mock.calls[0][0];
    expect(arg.settings).toBeNull();
    expect(arg.expectedVersion).toBe(STATE_FIXTURE.version);
  });

  // ── stateUnavailable: close edit, show banner, reload ─────────────────────
  it('stateUnavailable: no crash, banner shows version, GET called again', async () => {
    mockGet
      .mockResolvedValueOnce(STATE_FIXTURE as any)
      .mockResolvedValueOnce(STATE_FIXTURE as any);
    mockPut.mockResolvedValue({ version: 8, stateUnavailable: true } as any);
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(1));

    act(() => { screen.getByTestId('btn-edit').click(); });
    act(() => { screen.getByTestId('btn-save').click(); });

    // Banner must mention the version and "reload to see the state"
    await waitFor(() => {
      const fb = screen.getByTestId('flashbar');
      expect(fb.textContent).toMatch(/Saved as version 8/);
      expect(fb.textContent).toMatch(/reload to see the state/i);
    });

    // GET was called a second time (the reload)
    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(2));

    // Edit form is closed
    expect(screen.queryByTestId('edit-form')).toBeNull();
  });

  // ── P4: adding a car window → PUT body carries it ─────────────────────────
  it('P4: adding a car window → PUT body carries it', async () => {
    mockGet.mockResolvedValue(STATE_FIXTURE as any);
    mockPut.mockResolvedValue({ ...STATE_FIXTURE, version: 8 } as any);
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalled());

    act(() => { screen.getByTestId('btn-edit').click(); });

    // Add a window to car-003
    const carStartInput = screen.getByTestId('car-MRDN0000000000003-win-start');
    const carEndInput   = screen.getByTestId('car-MRDN0000000000003-win-end');
    fireEvent.change(carStartInput, { target: { value: '06:00' } });
    fireEvent.change(carEndInput,   { target: { value: '08:00' } });
    act(() => { screen.getByTestId('car-MRDN0000000000003-win-add').click(); });

    act(() => { screen.getByTestId('btn-save').click(); });
    await waitFor(() => expect(mockPut).toHaveBeenCalled());

    const sentSettings = mockPut.mock.calls[0][0].settings;
    expect(sentSettings?.cars?.['MRDN0000000000003']?.windows).toHaveLength(1);
    expect(sentSettings?.cars?.['MRDN0000000000003']?.windows?.[0]?.start).toBe('06:00');
    expect(sentSettings?.cars?.['MRDN0000000000003']?.windows?.[0]?.end).toBe('08:00');
  });

  // ── P4: untouched car with windows → PUT body keeps them exactly ──────────
  it('P4: saving untouched car with windows → PUT body keeps them exactly', async () => {
    const fixtureWithCarWindows = {
      ...STATE_FIXTURE,
      settings: {
        ...STATE_FIXTURE.settings,
        cars: {
          MRDN0000000000003: {
            enabled: true,
            expiresAt: '2026-12-15T12:00:00Z',
            windows: [{ start: '06:00', end: '08:00' }],
          },
          MRDN0000000000015: { enabled: false },
        },
      },
    };
    mockGet.mockResolvedValue(fixtureWithCarWindows as any);
    mockPut.mockResolvedValue({ ...fixtureWithCarWindows, version: 8 } as any);
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalled());

    // Enter edit and save without touching car-003's windows
    act(() => { screen.getByTestId('btn-edit').click(); });
    act(() => { screen.getByTestId('btn-save').click(); });
    await waitFor(() => expect(mockPut).toHaveBeenCalled());

    const sentSettings = mockPut.mock.calls[0][0].settings;
    expect(sentSettings?.cars?.['MRDN0000000000003']?.windows).toHaveLength(1);
    expect(sentSettings?.cars?.['MRDN0000000000003']?.windows?.[0]?.start).toBe('06:00');
    expect(sentSettings?.cars?.['MRDN0000000000003']?.windows?.[0]?.end).toBe('08:00');
  });

  // ── Untouched fleet-wide window → PUT body keeps it ───────────────────────
  it('P4: saving untouched fleet-wide window → PUT body keeps it', async () => {
    const fixtureWithFwWindow = {
      ...STATE_FIXTURE,
      settings: {
        ...STATE_FIXTURE.settings,
        fleetWide: {
          enabled: true,
          expiresAt: '2026-12-20T00:00:00Z',
          windows: [{ start: '02:00', end: '04:00' }],
        },
      },
    };
    mockGet.mockResolvedValue(fixtureWithFwWindow as any);
    mockPut.mockResolvedValue({ ...fixtureWithFwWindow, version: 8 } as any);
    render(<RealisticBusPanel />);
    await waitFor(() => expect(mockGet).toHaveBeenCalled());

    act(() => { screen.getByTestId('btn-edit').click(); });
    act(() => { screen.getByTestId('btn-save').click(); });
    await waitFor(() => expect(mockPut).toHaveBeenCalled());

    const sentSettings = mockPut.mock.calls[0][0].settings;
    expect(sentSettings?.fleetWide?.windows).toHaveLength(1);
    expect(sentSettings?.fleetWide?.windows?.[0]?.start).toBe('02:00');
    expect(sentSettings?.fleetWide?.windows?.[0]?.end).toBe('04:00');
  });
});
