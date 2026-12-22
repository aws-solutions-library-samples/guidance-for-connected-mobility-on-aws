// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Spec 2026-09-30-cms-vehicle-detail-ia, Task 5.3.alt (D11): health findings on
// Overview, read through CMS's own route. Pins the empty, stale and error states:
//   * "No health findings" only on findingsStatus "ok", naming the source and time;
//   * a finding computed 48 h ago reads "As of 2 days ago"; one without
//     computedAt reads "As of unknown", never the current time;
//   * a failed or unavailable read says the service was unreachable.

import React from 'react';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';

const authFetch = vi.fn();
vi.mock('@/utils/authFetch', () => ({ authFetch: (...a: unknown[]) => authFetch(...a) }));
vi.mock('../../../../../utils/authFetch', () => ({ authFetch: (...a: unknown[]) => authFetch(...a) }));
vi.mock('../../../../../config/api', () => ({ getApiEndpoint: () => 'https://api.example.com/' }));

import { VehicleFindingsSection, asOfText, formatRelativeAge } from '../VehicleFindings';

const NOW = new Date('2026-10-01T12:00:00Z').getTime();
const CHECKED = '2026-10-01T11:59:30Z';

function respond(body: unknown, ok = true) {
  authFetch.mockResolvedValue({ ok, json: () => Promise.resolve(body) });
}

function finding(extra: Record<string, unknown> = {}) {
  return {
    findingId: 'FIND-1',
    kind: 'health.battery',
    headline: 'Battery state of health is 99%, degrading normally.',
    detail: 'Battery state of health is 99%, degrading normally.',
    severity: 'routine',
    confidence: 'high',
    computedAt: '2026-09-29T12:00:00Z',
    evidence: [{ kind: 'adp.battery.health_pct', sourceRef: 'agent-2-health-run', value: '98.9' }],
    evidenceTotal: 1,
    ...extra,
  };
}

async function renderSection() {
  render(<VehicleFindingsSection vehicleId="MRDN0000000000015" />);
  await waitFor(() => expect(screen.getByTestId('findings-status').textContent).not.toMatch(/Checking/));
  return screen.getByTestId('findings-status');
}

beforeEach(() => {
  authFetch.mockReset();
  vi.useFakeTimers({ shouldAdvanceTime: true, toFake: ['Date'] });
  vi.setSystemTime(NOW);
});
afterEach(() => {
  vi.useRealTimers();
});

test('reads CMS route for this vehicle, not the AVX endpoint', async () => {
  respond({ findingsStatus: 'ok', findings: [], checkedAt: CHECKED });
  await renderSection();
  expect(authFetch).toHaveBeenCalledWith('https://api.example.com/api/v1/vehicles/MRDN0000000000015/findings');
});

describe('empty', () => {
  test('says when it checked, and is not a success indicator', async () => {
    respond({ findingsStatus: 'ok', findings: [], checkedAt: CHECKED });
    const el = await renderSection();
    expect(el.textContent).toBe(
      `No health findings for this vehicle. Checked at ${new Date(CHECKED).toLocaleString()}.`,
    );
    expect(el.querySelector('[class*="status-success"]')).toBeNull();
  });
});

describe('stale', () => {
  test('a finding computed 48 h ago reads "As of 2 days ago" with its own timestamp', async () => {
    const computed = '2026-09-29T12:00:00Z';
    respond({ findingsStatus: 'ok', findings: [finding({ computedAt: computed })], checkedAt: CHECKED });
    await renderSection();
    expect(screen.getByTestId('finding-as-of').textContent).toBe(
      `As of 2 days ago, ${new Date(computed).toLocaleString()}`,
    );
  });

  test('a finding without computedAt reads "As of unknown", never the current time', async () => {
    respond({ findingsStatus: 'ok', findings: [finding({ computedAt: null })], checkedAt: CHECKED });
    await renderSection();
    const asOf = screen.getByTestId('finding-as-of').textContent;
    expect(asOf).toBe('As of unknown');
    expect(asOf).not.toContain(new Date(NOW).toLocaleString());
  });

  test('asOfText and formatRelativeAge', () => {
    expect(formatRelativeAge(NOW - 30_000, NOW)).toBe('less than a minute ago');
    expect(formatRelativeAge(NOW - 5 * 60_000, NOW)).toBe('5 minutes ago');
    expect(formatRelativeAge(NOW - 3 * 3_600_000, NOW)).toBe('3 hours ago');
    expect(formatRelativeAge(NOW - 26 * 3_600_000, NOW)).toBe('1 day ago');
    expect(asOfText(undefined, NOW)).toBe('As of unknown');
    expect(asOfText('not a date', NOW)).toBe('As of unknown');
  });
});

describe('error', () => {
  test('a 500 reads as unreachable, with the attempt time', async () => {
    respond({ error: 'boom' }, false);
    const el = await renderSection();
    expect(el.textContent).toBe(`Findings service unreachable. Last check ${new Date(NOW).toLocaleString()}.`);
    expect(el.textContent).not.toMatch(/no health findings/i);
  });

  test('findingsStatus "unavailable" is unreachable, never "no findings"', async () => {
    respond({ findingsStatus: 'unavailable', reason: 'findings_unreadable', findings: [], checkedAt: CHECKED });
    const el = await renderSection();
    expect(el.textContent).toBe(`Findings service unreachable. Last check ${new Date(CHECKED).toLocaleString()}.`);
  });

  test('a body without findingsStatus is unreachable', async () => {
    respond({ findings: [] });
    const el = await renderSection();
    expect(el.textContent).toMatch(/^Findings service unreachable\./);
  });

  test('a network failure is unreachable', async () => {
    authFetch.mockRejectedValue(new Error('offline'));
    const el = await renderSection();
    expect(el.textContent).toMatch(/^Findings service unreachable\./);
  });

  test('a finding that cannot be shown makes the answer unreachable, not shorter', async () => {
    respond({ findingsStatus: 'ok', findings: [finding(), { findingId: 'X' }], checkedAt: CHECKED });
    const el = await renderSection();
    expect(el.textContent).toMatch(/^Findings service unreachable\./);
  });

  test('a vehicle with no VIN says so', async () => {
    respond({ findingsStatus: 'unavailable', reason: 'vehicle_has_no_vin', findings: [], checkedAt: CHECKED });
    const el = await renderSection();
    expect(el.textContent).toBe("Health findings can't be looked up: this vehicle has no VIN.");
  });
});

describe('a finding', () => {
  test('narrates headline, detail and evidence as written', async () => {
    respond({
      findingsStatus: 'ok',
      checkedAt: CHECKED,
      findings: [
        finding({
          headline: 'Vehicle diagnostics: 2 fault codes are active',
          detail: '2 fault codes are active on this vehicle (P0300, P0420).',
          severity: 'soon',
          evidence: [{ kind: 'cms.dtc.active', sourceRef: 'dtc:P0300', value: { code: 'P0300', status: 'ACTIVE' } }],
          evidenceTotal: 9,
        }),
      ],
    });
    await renderSection();
    expect(screen.getByText('Vehicle diagnostics: 2 fault codes are active')).toBeInTheDocument();
    expect(screen.getByText('2 fault codes are active on this vehicle (P0300, P0420).')).toBeInTheDocument();
    expect(screen.getByText('Soon')).toBeInTheDocument();
    fireEvent.click(screen.getByText('Evidence (9)'));
    expect(screen.getByText('dtc:P0300: code: P0300, status: ACTIVE')).toBeInTheDocument();
    expect(screen.getByText('Showing 1 of 9 evidence items.')).toBeInTheDocument();
  });
});


test('a capped read says it could not read every finding', async () => {
  respond({ findingsStatus: 'unavailable', reason: 'findings_incomplete', findings: [], checkedAt: CHECKED });
  const el = await renderSection();
  expect(el.textContent).toBe(`Findings could not be read in full. Last check ${new Date(CHECKED).toLocaleString()}.`);
});

test('every AVX schema severity has a label', async () => {
  respond({
    findingsStatus: 'ok',
    checkedAt: CHECKED,
    findings: ['p0', 'attention', 'soon', 'routine', 'informational'].map((sev, i) => finding({ findingId: `F${i}`, severity: sev })),
  });
  await renderSection();
  for (const label of ['Urgent', 'Attention', 'Soon', 'Routine', 'Info']) expect(screen.getByText(label)).toBeInTheDocument();
});

test("a vehicle change never shows the previous vehicle's findings", async () => {
  respond({ findingsStatus: 'ok', checkedAt: CHECKED, findings: [finding({ headline: 'Vehicle A finding' })] });
  const { rerender } = render(<VehicleFindingsSection vehicleId="VEH-A" />);
  await screen.findByText('Vehicle A finding');
  authFetch.mockReturnValue(new Promise(() => {}));
  rerender(<VehicleFindingsSection vehicleId="VEH-B" />);
  expect(screen.getByTestId('findings-status').textContent).toBe('Checking for health findings…');
  expect(screen.queryByText('Vehicle A finding')).toBeNull();
});

// Issue 2026-11-12-fleet-console-raw-labels: the card read "Conclusions from AVX's
// vehicle health agent" and "Checked the AVX findings service"; it names no internal
// system in any state.
describe('reader-facing names', () => {
  test('the card names the vehicle health agent, not AVX, with findings and without', async () => {
    respond({ findingsStatus: 'ok', findings: [finding()], checkedAt: CHECKED });
    const { container, unmount } = render(<VehicleFindingsSection vehicleId="MRDN0000000000015" />);
    await waitFor(() => expect(screen.getByTestId('findings-status').textContent).not.toMatch(/Checking/));
    expect(container.textContent).toContain('Conclusions from the vehicle health agent, with the evidence behind each.');
    expect(container.textContent).not.toMatch(/AVX/);
    unmount();

    respond({ findingsStatus: 'ok', findings: [], checkedAt: CHECKED });
    const second = render(<VehicleFindingsSection vehicleId="MRDN0000000000015" />);
    await waitFor(() => expect(screen.getByTestId('findings-status').textContent).not.toMatch(/Checking/));
    expect(second.container.textContent).not.toMatch(/AVX/);
  });
});
