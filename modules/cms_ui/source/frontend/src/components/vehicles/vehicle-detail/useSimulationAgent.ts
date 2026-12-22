// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// This vehicle's onboard (FleetWise) agent on the simulator: whether the simulator answers,
// whether an agent runs for the car, and Start/Stop. Shared by the Simulation tab and the page's
// Actions menu (user go 2026-10-22), so both use the same calls and show the same state.
//
// Start and stop both send `{vin, vehicleId}`. A stop without `vehicleId` is the simulation API's
// cluster-wide form: it stops every task in the simulation cluster, the live tier's drives included
// (issues/2026-10-22-stop-agent-stops-every-agent).

import { useCallback, useEffect, useRef, useState } from 'react';
import { getSimulationApiBase, getSimulationMode } from '../../../utils/simulation-config';
import { simulationStartErrorMessage } from '../../../utils/simulationStartError';
import { useAuth } from '../../../auth/useAuth';
import type { SimulatorState } from './vehicleCapabilities';

export const AGENT_STATUS_POLL_MS = 10_000;
const RUNNING_STATUSES = new Set(['RUNNING', 'PENDING', 'PROVISIONING']);

export interface SimulationAgent {
  simulator: SimulatorState;
  running: boolean;
  loading: boolean;
  error: string | null;
  clearError: () => void;
  toggle: () => Promise<void>;
}

export function useSimulationAgent(opts: {
  vin: string | undefined | null;
  vehicleId: string;
  enabled: boolean;
}): SimulationAgent {
  const { vin, vehicleId, enabled } = opts;
  const { getAuthHeaders } = useAuth();
  const [simulator, setSimulator] = useState<SimulatorState>('checking');
  const [running, setRunning] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The page component is reused across vehicles (the route has no key), so this state would
  // otherwise carry car A's agent, error and simulator answer onto car B. A new VIN, vehicle id or
  // enabled flag starts clean, and a start or stop still in flight for the old car is dropped.
  const generation = useRef(0);
  useEffect(() => {
    generation.current += 1;
    setSimulator('checking');
    setRunning(false);
    setLoading(false);
    setError(null);
  }, [vin, vehicleId, enabled]);

  // Poll the agent status while enabled and the page is visible. The call must carry auth headers:
  // the deployed endpoint 401s without them, and a 401 never throws
  // (issues/2026-09-19-simulation-agent-fetch-missing-auth-headers/). Each poll costs the simulation
  // Lambda four cluster-wide ECS reads, so a hidden page doesn't poll; it reads again when shown.
  useEffect(() => {
    if (!enabled || !vin) return;
    let cancelled = false;
    const check = () => {
      if (typeof document !== 'undefined' && document.hidden) return;
      fetch(`${getSimulationApiBase()}/api/simulation/agent/status`, { headers: { ...getAuthHeaders() } })
        .then((r) => (r.ok ? r.json() : null))
        .then((d) => {
          if (cancelled) return;
          if (!d) {
            // A non-OK reply before any answer means offline. After the simulator has answered, non-OK
            // replies keep what we had, as the tab did before: a lasting 401 or 5xx leaves the last state
            // up until a start or stop fails and says so. A network error still reads as offline.
            setSimulator((s) => (s === 'checking' ? 'offline' : s));
            return;
          }
          setSimulator('reachable');
          setRunning(
            (d.agents || []).some(
              (a: any) => RUNNING_STATUSES.has(a.status) && (a.vin === vin || a.vehicleName === vin),
            ),
          );
        })
        .catch(() => {
          if (!cancelled) setSimulator(getSimulationMode() === 'cloud' ? 'reachable' : 'offline');
        });
    };
    check();
    const id = setInterval(check, AGENT_STATUS_POLL_MS);
    const onVisible = () => {
      if (!document.hidden) check();
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      cancelled = true;
      clearInterval(id);
      document.removeEventListener('visibilitychange', onVisible);
    };
    // getAuthHeaders is a fresh closure every render; depending on it would restart the poll on
    // every render. The vehicle and the enabled flag matter here: a new vehicle id restarts the
    // poll, so the reset above is followed by a fresh read rather than ten seconds of "checking".
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [vin, vehicleId, enabled]);

  const toggle = useCallback(async () => {
    // Both ids or no request: a stop without `vehicleId` is the cluster-wide stop
    // (issues/2026-10-22-stop-agent-stops-every-agent).
    if (!vin || !vehicleId) {
      setError('This vehicle has no VIN or id, so its agent can\'t be started or stopped here.');
      return;
    }
    const gen = generation.current;
    const current = () => gen === generation.current;
    setLoading(true);
    setError(null);
    const path = running ? 'stop' : 'start';
    try {
      const resp = await fetch(`${getSimulationApiBase()}/api/simulation/agent/${path}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
        body: JSON.stringify({ vin, vehicleId }),
      });
      if (!current()) return;
      if (resp.ok) setRunning(!running);
      else {
        // A refusal is shown, not only logged (issues/2026-10-05-iot-key-delivery-follow-ons).
        const text = await resp.text().catch(() => '');
        let data: unknown = null;
        try { data = JSON.parse(text); } catch { /* not JSON */ }
        console.error(`Agent ${path} failed:`, resp.status, text);
        if (!current()) return;
        setError(simulationStartErrorMessage(data, running ? 'Could not stop the agent.' : 'Could not start the agent.'));
      }
    } catch (e) {
      console.error('Agent toggle failed:', e);
      if (!current()) return;
      setError('Cannot reach the simulation service.');
    }
    setLoading(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [running, vin, vehicleId]);

  const clearError = useCallback(() => setError(null), []);

  return { simulator, running, loading, error, clearError, toggle };
}
