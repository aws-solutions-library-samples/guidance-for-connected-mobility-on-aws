// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Spec 2026-09-30-cms-vehicle-detail-ia D12 / Task 4.3: the Simulation tab
// carries the agent controls, their status poll and the two logs that used to
// live in the page header and the Logs tab. Which callers get the tab at all is
// pinned by VehicleDetailView.decision8-affordances.test.tsx.

import React from 'react';
import { act, render, screen, waitFor } from '@testing-library/react';
import type { VehicleMetadata } from '../../vehicleDetailTypes';

vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({ getAuthHeaders: () => ({ Authorization: 'Bearer test-token' }) }),
}));
vi.mock('@/utils/simulation-config', () => ({
  getSimulationApiBase: () => 'http://sim',
  getSimulationMode: () => 'local',
}));
vi.mock('@/components/vehicles/vehicle-detail/TripSimulatorModal', () => ({
  // Stands in for a run this browser's Trip Simulator started.
  default: (p: { onStarted: (id: string) => void }) => (
    <button data-testid="local-start" onClick={() => p.onStarted('local-run')} />
  ),
}));
vi.mock('@/components/vehicles/vehicle-detail/SimLogViewer', () => ({
  default: (p: { simulationId?: string | null; discoverSims?: boolean }) => (
    <div data-testid="sim-log" data-sim-id={p.simulationId ?? ''} data-discover={String(p.discoverSims)} />
  ),
}));
vi.mock('@/components/vehicles/vehicle-detail/FWELogViewer', () => ({ default: () => <div data-testid="fwe-log" /> }));
vi.mock('@/components/vehicles/create-vehicle/components/model-picker', () => ({
  ModelPicker: (p: { onChange: (name: string) => void; showCertificateNote?: boolean }) => (
    <button data-testid="pick-model" data-note={String(p.showCertificateNote)} onClick={() => p.onChange('MODEL-A')} />
  ),
}));

import SimulationTab, { NO_CERTIFICATE_REASON, PROVISION_FAILED_MESSAGE, findRunningSimulation } from '../SimulationTab';
import {
  AGENT_LIVE_TIER_REASON,
  AGENT_NO_CERTIFICATE_REASON,
  AGENT_ROSTER_UNKNOWN_REASON,
  SIMULATOR_OFFLINE_REASON,
} from '../../vehicleCapabilities';
import type { SimulationAgent } from '../../useSimulationAgent';

const vehicle = { vin: 'VIN-1', classification: 'onboard', hasCertificate: true } as unknown as VehicleMetadata;

let originalFetch: typeof globalThis.fetch;
beforeEach(() => {
  originalFetch = globalThis.fetch;
});
afterEach(() => {
  globalThis.fetch = originalFetch;
});

function mockSim(agents: object[]) {
  const fetchMock = vi.fn((url: string, _init?: RequestInit) =>
    Promise.resolve(
      String(url).endsWith('/agent/status')
        ? { ok: true, json: () => Promise.resolve({ agents }) }
        : { ok: true, json: () => Promise.resolve({}) },
    ),
  );
  globalThis.fetch = fetchMock as unknown as typeof fetch;
  return fetchMock;
}

test('polls this vehicle\'s agent status with auth headers and shows both logs', async () => {
  const fetchMock = mockSim([]);
  render(<SimulationTab vehicleId="V-1" vehicle={vehicle} />);

  await waitFor(() => expect(screen.getByText('Trip Simulator')).toBeInTheDocument()); // sim reachable
  const call = fetchMock.mock.calls.find((c) => String(c[0]) === 'http://sim/api/simulation/agent/status');
  expect((call?.[1] as RequestInit).headers).toMatchObject({ Authorization: 'Bearer test-token' });
  expect(screen.getByTestId('sim-log')).toBeInTheDocument();
  expect(screen.getByTestId('fwe-log')).toBeInTheDocument();
});

test('Start Agent posts this VIN and vehicle id with auth headers', async () => {
  const fetchMock = mockSim([]);
  render(<SimulationTab vehicleId="V-1" vehicle={vehicle} />);
  await waitFor(() => expect(screen.getByText('Start Agent').closest('button')).not.toBeDisabled());

  await act(async () => {
    screen.getByText('Start Agent').closest('button')!.click();
  });

  const start = fetchMock.mock.calls.find((c) => String(c[0]).endsWith('/agent/start'));
  expect(JSON.parse((start?.[1] as RequestInit).body as string)).toEqual({ vin: 'VIN-1', vehicleId: 'V-1' });
  expect((start?.[1] as RequestInit).headers).toMatchObject({ Authorization: 'Bearer test-token' });
  await waitFor(() => expect(screen.getByText('Stop Agent')).toBeInTheDocument());
});

test('an agent already running for this VIN shows Stop Agent', async () => {
  mockSim([{ status: 'RUNNING', vin: 'VIN-1' }, { status: 'RUNNING', vin: 'OTHER' }]);
  render(<SimulationTab vehicleId="V-1" vehicle={vehicle} />);
  await waitFor(() => expect(screen.getByText('Stop Agent')).toBeInTheDocument());
});

test('no certificate disables Start Agent', async () => {
  mockSim([]);
  render(<SimulationTab vehicleId="V-1" vehicle={{ ...vehicle, hasCertificate: false }} />);
  await waitFor(() => expect(screen.getByText('Trip Simulator')).toBeInTheDocument());
  expect(screen.getByText('Start Agent').closest('button')).toBeDisabled();
});

// issues/2026-10-07-start-agent-disabled-without-visible-reason: the reason was only a hover title,
// and Trip Simulator stayed enabled although every mode needs the certificate.
test('no certificate: the reason is visible text and Trip Simulator is disabled too', async () => {
  mockSim([]);
  render(<SimulationTab vehicleId="V-1" vehicle={{ ...vehicle, hasCertificate: false }} />);
  await waitFor(() => expect(screen.getByText('Trip Simulator')).toBeInTheDocument()); // sim reachable
  expect(screen.getByTestId('no-certificate-reason').textContent).toBe(NO_CERTIFICATE_REASON);
  expect(screen.getByText(/has no IoT certificate/)).toBeVisible();
  expect(screen.getByText('Trip Simulator').closest('button')).toBeDisabled();
});

test('with a certificate there is no reason box and both buttons are enabled', async () => {
  mockSim([]);
  render(<SimulationTab vehicleId="V-1" vehicle={vehicle} />);
  await waitFor(() => expect(screen.getByText('Start Agent').closest('button')).not.toBeDisabled());
  expect(screen.getByText('Trip Simulator').closest('button')).not.toBeDisabled();
  expect(screen.queryByTestId('no-certificate-reason')).toBeNull();
});


// Spec 2026-10-09-provision-vehicle-certificate D6: "Provision certificate" on the tab.
function mockProvision(status: number, body: object) {
  const fetchMock = vi.fn((url: string, _init?: RequestInit) =>
    Promise.resolve(
      String(url).endsWith('/certificate')
        ? { ok: status < 300, status, json: () => Promise.resolve(body) }
        : String(url).endsWith('/agent/status')
          ? { ok: true, json: () => Promise.resolve({ agents: [] }) }
          : { ok: true, json: () => Promise.resolve({}) },
    ),
  );
  globalThis.fetch = fetchMock as unknown as typeof fetch;
  return fetchMock;
}

const uncertified = { ...vehicle, hasCertificate: false, modelManifestName: 'MODEL-X' } as unknown as VehicleMetadata;

test('Provision certificate posts to the vehicle route with auth headers and unlocks the tab', async () => {
  const fetchMock = mockProvision(201, { vehicleId: 'V-1', hasCertificate: true });
  const onProvisioned = vi.fn();
  render(<SimulationTab vehicleId="V-1" vehicle={uncertified} onCertificateProvisioned={onProvisioned} />);
  await waitFor(() => expect(screen.getByText('Trip Simulator')).toBeInTheDocument());
  expect(screen.getByText('Start Agent').closest('button')).toBeDisabled();

  await act(async () => {
    screen.getByText('Provision certificate').closest('button')!.click();
  });

  const post = fetchMock.mock.calls.find((c) => String(c[0]).endsWith('api/v1/vehicles/V-1/certificate'));
  expect((post?.[1] as RequestInit).method).toBe('POST');
  expect((post?.[1] as RequestInit).headers).toMatchObject({ Authorization: 'Bearer test-token' });
  expect(JSON.parse((post?.[1] as RequestInit).body as string)).toEqual({}); // vehicle already has a model
  expect(onProvisioned).toHaveBeenCalledTimes(1);
  await waitFor(() => expect(screen.queryByTestId('no-certificate-reason')).toBeNull());
  expect(screen.getByTestId('provision-success')).toBeInTheDocument();
  expect(screen.getByText('Start Agent').closest('button')).not.toBeDisabled();
  expect(screen.getByText('Trip Simulator').closest('button')).not.toBeDisabled();
});

test('a refused provision shows the server message and keeps the tab locked', async () => {
  mockProvision(409, { error: 'This vehicle already has an IoT certificate.', reason: 'already_has_certificate' });
  const onProvisioned = vi.fn();
  render(<SimulationTab vehicleId="V-1" vehicle={uncertified} onCertificateProvisioned={onProvisioned} />);
  await waitFor(() => expect(screen.getByText('Trip Simulator')).toBeInTheDocument());
  await act(async () => {
    screen.getByText('Provision certificate').closest('button')!.click();
  });
  expect(screen.getByTestId('provision-error').textContent).toContain('already has an IoT certificate');
  expect(onProvisioned).not.toHaveBeenCalled();
  expect(screen.getByTestId('no-certificate-reason')).toBeInTheDocument();
  expect(screen.getByText('Start Agent').closest('button')).toBeDisabled();
});

test('a failed provision without a JSON body shows a generic message', async () => {
  const fetchMock = vi.fn((url: string) =>
    Promise.resolve(String(url).endsWith('/certificate')
      ? { ok: false, status: 502, json: () => Promise.reject(new Error('not json')) }
      : { ok: true, json: () => Promise.resolve({ agents: [] }) }));
  globalThis.fetch = fetchMock as unknown as typeof fetch;
  render(<SimulationTab vehicleId="V-1" vehicle={uncertified} />);
  await waitFor(() => expect(screen.getByText('Trip Simulator')).toBeInTheDocument());
  await act(async () => {
    screen.getByText('Provision certificate').closest('button')!.click();
  });
  expect(screen.getByTestId('provision-error').textContent).toBe(PROVISION_FAILED_MESSAGE);
});

test('a vehicle with no model manifest must pick one, which the request carries', async () => {
  const fetchMock = mockProvision(201, { vehicleId: 'V-1', hasCertificate: true });
  const noModel = { ...vehicle, hasCertificate: false } as unknown as VehicleMetadata;
  render(<SimulationTab vehicleId="V-1" vehicle={noModel} />);
  await waitFor(() => expect(screen.getByText('Trip Simulator')).toBeInTheDocument());
  expect(screen.getByTestId('pick-model').getAttribute('data-note')).toBe('false');
  expect(screen.getByText('Provision certificate').closest('button')).toBeDisabled();

  await act(async () => {
    screen.getByTestId('pick-model').click();
  });
  expect(screen.getByText('Provision certificate').closest('button')).not.toBeDisabled();
  await act(async () => {
    screen.getByText('Provision certificate').closest('button')!.click();
  });
  const post = fetchMock.mock.calls.find((c) => String(c[0]).endsWith('/certificate'));
  expect(JSON.parse((post?.[1] as RequestInit).body as string)).toEqual({ modelManifestName: 'MODEL-A' });
});

test('a vehicle with a certificate offers no Provision certificate and no model picker', async () => {
  mockSim([]);
  render(<SimulationTab vehicleId="V-1" vehicle={vehicle} />);
  await waitFor(() => expect(screen.getByText('Start Agent').closest('button')).not.toBeDisabled());
  expect(screen.queryByText('Provision certificate')).toBeNull();
  expect(screen.queryByTestId('pick-model')).toBeNull();
});

// issues/2026-10-05-iot-key-delivery-follow-ons: a refused start was only logged.
function mockSimRefusing(status: number, body: string) {
  const fetchMock = vi.fn((url: string, _init?: RequestInit) =>
    Promise.resolve(
      String(url).endsWith('/agent/status')
        ? { ok: true, json: () => Promise.resolve({ agents: [] }) }
        : { ok: false, status, text: () => Promise.resolve(body), json: () => Promise.resolve(JSON.parse(body)) },
    ),
  );
  globalThis.fetch = fetchMock as unknown as typeof fetch;
  return fetchMock;
}

async function clickStart() {
  await waitFor(() => expect(screen.getByText('Start Agent').closest('button')).not.toBeDisabled());
  await act(async () => {
    screen.getByText('Start Agent').closest('button')!.click();
  });
}

test('the 409 certificate_store_out_of_sync refusal is shown, without the operator command', async () => {
  vi.spyOn(console, 'error').mockImplementation(() => {});
  mockSimRefusing(409, JSON.stringify({
    success: false,
    reason: 'certificate_store_out_of_sync',
    error: 'Vehicle V-1 has not been migrated ... Run: python deployment/scripts/migrate_vehicle_cert_secrets.py --stage staging --phase copy --apply',
  }));
  render(<SimulationTab vehicleId="V-1" vehicle={vehicle} />);
  await clickStart();

  const alert = await screen.findByTestId('agent-error');
  expect(alert.textContent).toMatch(/isn't in the key store the simulator reads, so nothing was started/);
  expect(alert.textContent).not.toMatch(/migrate_vehicle_cert_secrets/);
  expect(screen.getByText('Start Agent')).toBeInTheDocument(); // still stopped
});

test('another refusal shows the service error, and a non-JSON one a generic sentence', async () => {
  vi.spyOn(console, 'error').mockImplementation(() => {});
  mockSimRefusing(400, JSON.stringify({ success: false, error: 'No campaign assigned to this vehicle' }));
  const { unmount } = render(<SimulationTab vehicleId="V-1" vehicle={vehicle} />);
  await clickStart();
  expect((await screen.findByTestId('agent-error')).textContent).toMatch('No campaign assigned to this vehicle');
  unmount();

  mockSimRefusing(502, '<html>Bad gateway</html>');
  render(<SimulationTab vehicleId="V-1" vehicle={vehicle} />);
  await clickStart();
  expect((await screen.findByTestId('agent-error')).textContent).toMatch('Could not start the agent.');
});

test('a retry that succeeds clears the earlier refusal', async () => {
  // Review cycle 1: without clearing it, "nothing was started" stays next to a
  // running agent.
  vi.spyOn(console, 'error').mockImplementation(() => {});
  let refuse = true;
  globalThis.fetch = vi.fn((url: string) =>
    Promise.resolve(
      String(url).endsWith('/agent/status')
        ? { ok: true, json: () => Promise.resolve({ agents: [] }) }
        : refuse
          ? { ok: false, status: 409, text: () => Promise.resolve(JSON.stringify({ reason: 'certificate_store_out_of_sync' })) }
          : { ok: true, json: () => Promise.resolve({}) },
    ),
  ) as unknown as typeof fetch;
  render(<SimulationTab vehicleId="V-1" vehicle={vehicle} />);
  await clickStart();
  await screen.findByTestId('agent-error');
  refuse = false;
  await clickStart();
  await waitFor(() => expect(screen.getByText('Stop Agent')).toBeInTheDocument());
  expect(screen.queryByTestId('agent-error')).toBeNull();
});


// issues/2026-10-08-cms-sim-tab-misses-outside-sims: a simulation started elsewhere (another CMS
// session, the Connected Services portal) on this vehicle was invisible here, so it could not be
// watched or stopped from the vehicle page.
const OUTSIDE_SIM = {
  id: 'cs-run-1',
  status: 'running',
  start_time: '2026-10-08T10:00:00+00:00',
  config: { mode: 'fwe', vehicles: [{ vehicleId: 'V-1', vin: 'VIN-1' }] },
};

function mockSimWithList(simulations: object[], stopStatus = 200) {
  const fetchMock = vi.fn((url: string, _init?: RequestInit) => {
    const u = String(url);
    if (u.endsWith('/agent/status')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ agents: [] }) });
    if (u.endsWith('/api/simulation/list')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ simulations }) });
    if (u.includes('/api/simulation/stop/')) {
      return Promise.resolve({
        ok: stopStatus === 200, status: stopStatus,
        text: () => Promise.resolve(stopStatus === 200 ? '{}' : JSON.stringify({ error: 'Access denied for this vehicle' })),
        json: () => Promise.resolve({}),
      });
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
  });
  globalThis.fetch = fetchMock as unknown as typeof fetch;
  return fetchMock;
}

test('a simulation started elsewhere on this vehicle is shown with its log and a Stop button', async () => {
  const fetchMock = mockSimWithList([OUTSIDE_SIM]);
  render(<SimulationTab vehicleId="V-1" vehicle={vehicle} />);

  const stop = await screen.findByTestId('stop-simulation');
  expect(stop.textContent).toBe('Stop Simulation cs-run-1');
  expect(screen.getByTestId('sim-log').getAttribute('data-sim-id')).toBe('cs-run-1');
  const list = fetchMock.mock.calls.find((c) => String(c[0]) === 'http://sim/api/simulation/list');
  expect(list).toBeDefined();
  expect((list?.[1] as RequestInit | undefined)?.headers).toMatchObject({ Authorization: 'Bearer test-token' });
  // The tab polls for the running sim itself, so the log viewer must not run its own 3 s list loop.
  expect(screen.getByTestId('sim-log').getAttribute('data-discover')).toBe('false');
});

test('Stop Simulation posts the stop for that run with auth headers, then hides the button', async () => {
  const fetchMock = mockSimWithList([OUTSIDE_SIM]);
  render(<SimulationTab vehicleId="V-1" vehicle={vehicle} />);
  const stop = await screen.findByTestId('stop-simulation');

  await act(async () => {
    stop.click();
  });

  const call = fetchMock.mock.calls.find((c) => String(c[0]).includes('/api/simulation/stop/'));
  expect(String(call?.[0])).toBe('http://sim/api/simulation/stop/cs-run-1');
  expect((call?.[1] as RequestInit).method).toBe('POST');
  expect((call?.[1] as RequestInit).headers).toMatchObject({ Authorization: 'Bearer test-token' });
  await waitFor(() => expect(screen.queryByTestId('stop-simulation')).toBeNull());
});

test('a refused stop is shown and the button stays', async () => {
  vi.spyOn(console, 'error').mockImplementation(() => {});
  mockSimWithList([OUTSIDE_SIM], 403);
  render(<SimulationTab vehicleId="V-1" vehicle={vehicle} />);
  const stop = await screen.findByTestId('stop-simulation');
  await act(async () => {
    stop.click();
  });
  expect((await screen.findByTestId('sim-stop-error')).textContent).toMatch('Access denied for this vehicle');
  expect(screen.getByTestId('stop-simulation')).toBeInTheDocument();
});

test('stopped runs and runs on other vehicles give no Stop button and no simulation to show', async () => {
  const fetchMock = mockSimWithList([
    { ...OUTSIDE_SIM, id: 'old', status: 'stopped' },
    { ...OUTSIDE_SIM, id: 'other', config: { vehicles: [{ vehicleId: 'V-2', vin: 'VIN-2' }] } },
  ]);
  render(<SimulationTab vehicleId="V-1" vehicle={vehicle} />);
  await waitFor(() =>
    expect(fetchMock.mock.calls.some((c) => String(c[0]) === 'http://sim/api/simulation/list')).toBe(true));
  await waitFor(() => expect(screen.getByText('Trip Simulator')).toBeInTheDocument());
  expect(screen.queryByTestId('stop-simulation')).toBeNull();
  expect(screen.getByTestId('sim-log').getAttribute('data-sim-id')).toBe('');
});

describe('findRunningSimulation', () => {
  const sim = (id: string, start: string, extra: object = {}) =>
    ({ id, status: 'running', start_time: start, config: { vehicles: [{ vehicleId: 'V-1', vin: 'VIN-1' }] }, ...extra });

  test('picks the newest live run on the vehicle, by start time', () => {
    expect(findRunningSimulation([sim('a', '2026-10-08T09:00:00'), sim('b', '2026-10-08T11:00:00'),
      sim('c', '2026-10-08T10:00:00')], 'V-1', 'VIN-1')).toBe('b');
  });

  test('a run waiting for the agent (intent_pending) counts as live', () => {
    expect(findRunningSimulation([sim('a', 't', { status: 'intent_pending' })], 'V-1')).toBe('a');
  });

  test('matches the vehicle by vehicleId, by VIN, or as a bare string entry', () => {
    const byVin = { id: 'v', status: 'running', start_time: 't', config: { vehicles: [{ vin: 'VIN-1' }] } };
    const bare = { id: 's', status: 'running', start_time: 't', config: { vehicles: ['V-1'] } };
    expect(findRunningSimulation([byVin], 'V-1', 'VIN-1')).toBe('v');
    expect(findRunningSimulation([bare], 'V-1', 'VIN-1')).toBe('s');
  });

  test('ignores finished, failed and other vehicles\' runs, and a reply without a list', () => {
    for (const status of ['stopped', 'completed', 'failed']) {
      expect(findRunningSimulation([sim('x', 't', { status })], 'V-1', 'VIN-1')).toBeNull();
    }
    expect(findRunningSimulation([sim('x', 't', { config: { vehicles: [{ vehicleId: 'V-2', vin: 'VIN-2' }] } })],
      'V-1', 'VIN-1')).toBeNull();
    expect(findRunningSimulation(undefined, 'V-1')).toBeNull();
    expect(findRunningSimulation({ simulations: [] }, 'V-1')).toBeNull();
  });
});


test('one failed list read keeps the Stop button of a run that is still going', async () => {
  vi.useFakeTimers();
  try {
    let listOk = true;
    let listRejects = false;
    globalThis.fetch = vi.fn((url: string) => {
      const u = String(url);
      if (u.endsWith('/agent/status')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ agents: [] }) });
      if (u.endsWith('/api/simulation/list')) {
        if (listRejects) return Promise.reject(new TypeError('Failed to fetch'));
        return Promise.resolve(listOk
          ? { ok: true, json: () => Promise.resolve({ simulations: [OUTSIDE_SIM] }) }
          : { ok: false, status: 503, json: () => Promise.resolve({}) });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
    }) as unknown as typeof fetch;
    render(<SimulationTab vehicleId="V-1" vehicle={vehicle} />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByTestId('stop-simulation')).toBeInTheDocument();

    listOk = false;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10000); // next poll: the list read fails
    });
    expect(screen.getByTestId('stop-simulation')).toBeInTheDocument();
    expect(screen.getByTestId('sim-log').getAttribute('data-sim-id')).toBe('cs-run-1');

    listRejects = true; // and a poll whose request never completes (network error)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10000);
    });
    expect(screen.getByTestId('stop-simulation')).toBeInTheDocument();
  } finally {
    vi.useRealTimers();
  }
});

test('after a local run, an outside run on the vehicle takes the log pane, so it shows the run Stop stops', async () => {
  vi.useFakeTimers();
  try {
    let simulations: object[] = [];
    globalThis.fetch = vi.fn((url: string) => {
      const u = String(url);
      if (u.endsWith('/agent/status')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ agents: [] }) });
      if (u.endsWith('/api/simulation/list')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ simulations }) });
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
    }) as unknown as typeof fetch;
    render(<SimulationTab vehicleId="V-1" vehicle={vehicle} />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    await act(async () => {
      screen.getByTestId('local-start').click();
    });
    expect(screen.getByTestId('sim-log').getAttribute('data-sim-id')).toBe('local-run');

    // The local run has finished; another portal starts a run on this vehicle.
    simulations = [{ ...OUTSIDE_SIM, id: 'local-run', status: 'stopped', start_time: '2026-10-08T09:00:00+00:00' },
      OUTSIDE_SIM];
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10000);
    });
    expect(screen.getByTestId('sim-log').getAttribute('data-sim-id')).toBe('cs-run-1');
    expect(screen.getByTestId('stop-simulation').textContent).toBe('Stop Simulation cs-run-1');
  } finally {
    vi.useRealTimers();
  }
});

// issues/2026-10-22-stop-agent-stops-every-agent: a stop without `vehicleId` is the simulation API's
// cluster-wide stop (every agent, the live tier's drives included). The tab's stop names the vehicle.
test('Stop Agent posts this VIN and vehicle id, not the cluster-wide stop', async () => {
  const fetchMock = mockSim([{ status: 'RUNNING', vin: 'VIN-1' }]);
  render(<SimulationTab vehicleId="V-1" vehicle={vehicle} />);
  await waitFor(() => expect(screen.getByText('Stop Agent').closest('button')).not.toBeDisabled());

  await act(async () => {
    screen.getByText('Stop Agent').closest('button')!.click();
  });

  const stop = fetchMock.mock.calls.find((c) => String(c[0]).endsWith('/agent/stop'));
  expect(stop).toBeDefined();
  expect(JSON.parse((stop?.[1] as RequestInit).body as string)).toEqual({ vin: 'VIN-1', vehicleId: 'V-1' });
});

// User go 2026-10-22: the page passes the capability answer, and the tab's Start Agent follows it.
describe('Start Agent follows the page\'s capability answer', () => {
  function sharedAgent(over: Partial<SimulationAgent> = {}): SimulationAgent {
    return {
      simulator: 'reachable',
      running: false,
      loading: false,
      error: null,
      clearError: vi.fn(),
      toggle: vi.fn(() => Promise.resolve()),
      ...over,
    };
  }

  test.each([
    ['on the live tier', AGENT_LIVE_TIER_REASON],
    ['the roster is unknown', AGENT_ROSTER_UNKNOWN_REASON],
  ])('%s: Start Agent is greyed out and the reason is shown; Trip Simulator is unchanged', async (_name, reason) => {
    mockSim([]);
    const agent = sharedAgent();
    render(
      <SimulationTab
        vehicleId="V-1"
        vehicle={vehicle}
        agent={agent}
        agentCapability={{ action: 'start', enabled: false, reason }}
      />,
    );
    expect(screen.getByText('Start Agent').closest('button')).toBeDisabled();
    expect(screen.getByTestId('agent-capability-reason').textContent).toBe(reason);
    expect(screen.getByText('Trip Simulator').closest('button')).not.toBeDisabled();
    await act(async () => {
      screen.getByText('Start Agent').closest('button')!.click();
    });
    expect(agent.toggle).not.toHaveBeenCalled();
  });

  test('an allowed start uses the shared agent, and the tab polls no agent status of its own', async () => {
    const fetchMock = mockSim([]);
    const agent = sharedAgent();
    render(
      <SimulationTab
        vehicleId="V-1"
        vehicle={vehicle}
        agent={agent}
        agentCapability={{ action: 'start', enabled: true, reason: null }}
      />,
    );
    expect(screen.queryByTestId('agent-capability-reason')).toBeNull();
    await act(async () => {
      screen.getByText('Start Agent').closest('button')!.click();
    });
    expect(agent.toggle).toHaveBeenCalledTimes(1);
    // Its own list poll still runs, so the fetch mock was exercised.
    await waitFor(() =>
      expect(fetchMock.mock.calls.some((c) => String(c[0]).endsWith('/api/simulation/list'))).toBe(true),
    );
    expect(fetchMock.mock.calls.some((c) => String(c[0]).endsWith('/agent/status'))).toBe(false);
  });

  // Review cycle 1 (Start/Stop agent) W1: with the capability given, the button follows it alone.
  test('Stop stays offered on a car whose certificate is gone while its agent runs, as in the menu', async () => {
    mockSim([]);
    const agent = sharedAgent({ running: true });
    render(
      <SimulationTab
        vehicleId="V-1"
        vehicle={{ ...vehicle, hasCertificate: false }}
        agent={agent}
        agentCapability={{ action: 'stop', enabled: true, reason: null }}
      />,
    );
    expect(screen.getByText('Stop Agent').closest('button')).not.toBeDisabled();
    await act(async () => {
      screen.getByText('Stop Agent').closest('button')!.click();
    });
    expect(agent.toggle).toHaveBeenCalledTimes(1);
  });

  // Review cycle 2 W1: a greyed-out agent button always says why as text, unless the tab already does.
  test('a reason nothing else on the tab explains is shown as text (no-certificate answer on a car the tab thinks is certified)', () => {
    mockSim([]);
    render(
      <SimulationTab
        vehicleId="V-1"
        vehicle={vehicle}
        agent={sharedAgent()}
        agentCapability={{ action: 'start', enabled: false, reason: AGENT_NO_CERTIFICATE_REASON }}
      />,
    );
    expect(screen.getByText('Start Agent').closest('button')).toBeDisabled();
    expect(screen.getByTestId('agent-capability-reason').textContent).toBe(AGENT_NO_CERTIFICATE_REASON);
  });

  test('no second reason box when the tab already explains it (no-certificate box, or Simulator Offline)', () => {
    mockSim([]);
    const { unmount } = render(
      <SimulationTab
        vehicleId="V-1"
        vehicle={{ ...vehicle, hasCertificate: false }}
        agent={sharedAgent()}
        agentCapability={{ action: 'start', enabled: false, reason: AGENT_NO_CERTIFICATE_REASON }}
      />,
    );
    expect(screen.getByTestId('no-certificate-reason')).toBeInTheDocument();
    expect(screen.queryByTestId('agent-capability-reason')).toBeNull();
    unmount();
    render(
      <SimulationTab
        vehicleId="V-1"
        vehicle={vehicle}
        agent={sharedAgent({ simulator: 'offline' })}
        agentCapability={{ action: 'start', enabled: false, reason: SIMULATOR_OFFLINE_REASON }}
      />,
    );
    expect(screen.getByText('Simulator Offline')).toBeInTheDocument();
    expect(screen.queryByTestId('agent-capability-reason')).toBeNull();
  });
});
