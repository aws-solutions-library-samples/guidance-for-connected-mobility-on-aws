// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Simulation tab: Start/Stop Agent, Trip Simulator, simulator log and FWE agent
// log (spec 2026-09-30-cms-vehicle-detail-ia D12). These used to sit in the page
// header and a "Logs" tab.
//
// The container offers this tab only for an onboard vehicle and a caller who may
// write to it (platform-admin, or fleet-operator on its fleet). Simulation stays
// in CMS per spec 2026-09-15-cms-cs-campaign-ownership Decision 8; see
// __tests__/VehicleDetailView.decision8-affordances.test.tsx before removing any
// of this.

import React, { useEffect, useState } from 'react';
import { Alert, Button, ColumnLayout, Container, Header, SpaceBetween } from '@cloudscape-design/components';
import { getSimulationApiBase } from '../../../../utils/simulation-config';
import { simulationStartErrorMessage } from '../../../../utils/simulationStartError';
import { getRuntimeConfig } from '../../../../config/api';
import { useAuth } from '../../../../auth/useAuth';
import { ModelPicker } from '../../create-vehicle/components/model-picker';
import TripSimulatorModal from '../TripSimulatorModal';
import SimLogViewer from '../SimLogViewer';
import FWELogViewer from '../FWELogViewer';
import type { VehicleMetadata } from '../vehicleDetailTypes';
import { useSimulationAgent, type SimulationAgent } from '../useSimulationAgent';
import {
  AGENT_NO_CERTIFICATE_REASON,
  SIMULATOR_CHECKING_REASON,
  SIMULATOR_OFFLINE_REASON,
  type AgentCapability,
} from '../vehicleCapabilities';

// Shown on the tab, not only as a hover title, when the vehicle has no IoT certificate
// (issues/2026-10-07-start-agent-disabled-without-visible-reason). Both the agent and every
// Trip Simulator mode connect with the vehicle's certificate, so neither can run without one.
export const NO_CERTIFICATE_REASON =
  "This vehicle has no IoT certificate, so its onboard agent and the Trip Simulator can't connect " +
  "to AWS IoT Core.";

// The newest running simulation on this vehicle in a /simulation/list reply, whoever started it
// (this browser, another CMS session or the Connected Services portal; both write the same table).
// The tab used to know only a run its own Trip Simulator started
// (issues/2026-10-08-cms-sim-tab-misses-outside-sims).
const LIVE_SIM_STATUSES = new Set(['running', 'intent_pending']);

export function findRunningSimulation(
  sims: unknown,
  vehicleId: string,
  vin?: string,
): string | null {
  const ids = new Set([vehicleId, vin].filter((x): x is string => !!x));
  let best: { id: string; start: string } | null = null;
  for (const s of Array.isArray(sims) ? sims : []) {
    if (!s || !LIVE_SIM_STATUSES.has(s.status) || typeof s.id !== 'string') continue;
    const vehicles = Array.isArray(s.config?.vehicles) ? s.config.vehicles : [];
    const onThisVehicle = vehicles.some((v: any) =>
      typeof v === 'string' ? ids.has(v) : [v?.vehicleId, v?.vin].some((x) => typeof x === 'string' && ids.has(x)));
    if (!onThisVehicle) continue;
    const start = typeof s.start_time === 'string' ? s.start_time : '';
    if (!best || start > best.start) best = { id: s.id, start };
  }
  return best ? best.id : null;
}

export interface SimulationTabProps {
  vehicleId: string;
  vehicle: VehicleMetadata;
  // Called after a certificate is provisioned, so the page can re-fetch the vehicle.
  onCertificateProvisioned?: () => void;
  /**
   * The page's one agent (useSimulationAgent), shared with the Actions menu. Absent (tests, other
   * callers): the tab runs its own.
   */
  agent?: SimulationAgent;
  /** The capability function's Start/Stop agent answer; when given, the tab's button follows it. */
  agentCapability?: AgentCapability;
}

// POST /api/v1/vehicles/{id}/certificate (spec 2026-10-09-provision-vehicle-certificate). The
// tab is shown only to callers who may provision (platform-admin, or a fleet operator on the
// vehicle's fleet); the route checks again.
export const PROVISION_FAILED_MESSAGE = 'Could not provision a certificate. Try again.';

const SimulationTab: React.FC<SimulationTabProps> = ({ vehicleId, vehicle, onCertificateProvisioned, agent: sharedAgent, agentCapability }) => {
  const { getAuthHeaders } = useAuth();
  const vin = vehicle.vin;
  const [provisioned, setProvisioned] = useState(false);
  const [provisioning, setProvisioning] = useState(false);
  const [provisionError, setProvisionError] = useState<string | null>(null);
  const [chosenManifest, setChosenManifest] = useState('');
  const noCertificate = vehicle.hasCertificate === false && !provisioned;
  const needsManifest = !vehicle.modelManifestName;
  // One agent per page: the container's when it passes one, else this tab's own.
  const ownAgent = useSimulationAgent({ vin, vehicleId, enabled: !sharedAgent });
  const agent = sharedAgent ?? ownAgent;
  const agentRunning = agent.running;
  const agentLoading = agent.loading;
  const simReachable = agent.simulator === 'reachable';
  // When the page passes the capability answer, the agent button follows it alone (roster, live
  // tier, certificate, simulator), so the tab and the Actions menu can't disagree: Stop on a car
  // whose certificate was removed while its agent runs stays offered. Without one (tests, other
  // callers), the tab's own certificate and simulator checks apply.
  const agentDisabled = agentCapability != null ? !agentCapability.enabled : !simReachable || noCertificate;
  // Why the agent button is greyed out, as visible text, unless the tab already says it: the
  // no-certificate box, or "Simulator Offline" on the Trip Simulator button. Covers the roster and
  // live-tier reasons, and any other reason the page sends (issues/2026-10-07: never only a tooltip).
  const agentReason =
    agentCapability != null && !agentCapability.enabled && agentCapability.reason != null &&
    !(agentCapability.reason === AGENT_NO_CERTIFICATE_REASON && noCertificate) &&
    !(!simReachable && (agentCapability.reason === SIMULATOR_OFFLINE_REASON || agentCapability.reason === SIMULATOR_CHECKING_REASON))
      ? agentCapability.reason
      : null;
  const [showSimulator, setShowSimulator] = useState(false);
  const [activeSimId, setActiveSimId] = useState<string | null>(null);
  const [runningSimId, setRunningSimId] = useState<string | null>(null);
  const [simStopping, setSimStopping] = useState(false);
  const [simError, setSimError] = useState<string | null>(null);

  // This vehicle's running simulation, if any, polled while the tab is open. A failed read keeps
  // what we had, so one bad poll doesn't hide the Stop button of a run that is still going. The
  // agent's own status is polled by useSimulationAgent.
  useEffect(() => {
    if (!vin) return;
    const checkSims = () => {
      fetch(`${getSimulationApiBase()}/api/simulation/list`, { headers: { ...getAuthHeaders() } })
        .then((r) => (r.ok ? r.json() : null))
        .then((d) => {
          if (d) setRunningSimId(findRunningSimulation(d.simulations, vehicleId, vin));
        })
        .catch(() => {});
    };
    checkSims();
    const id = setInterval(checkSims, 10000);
    return () => clearInterval(id);
    // getAuthHeaders is a fresh closure every render; re-running on it would
    // restart the poll on every render. Only the VIN matters here.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [vin]);

  const provisionCertificate = async () => {
    setProvisioning(true);
    setProvisionError(null);
    try {
      const resp = await fetch(
        `${getRuntimeConfig().apiEndpoint}api/v1/vehicles/${encodeURIComponent(vehicleId)}/certificate`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
          body: JSON.stringify(needsManifest ? { modelManifestName: chosenManifest } : {}),
        },
      );
      if (resp.status === 201) {
        setProvisioned(true);
        onCertificateProvisioned?.();
      } else {
        let data: { error?: unknown } | null = null;
        try { data = await resp.json(); } catch { /* not JSON */ }
        setProvisionError(typeof data?.error === 'string' ? data.error : PROVISION_FAILED_MESSAGE);
      }
    } catch (e) {
      console.error('Certificate provisioning failed:', e);
      setProvisionError(PROVISION_FAILED_MESSAGE);
    }
    setProvisioning(false);
  };

  const stopSimulation = async () => {
    if (!runningSimId) return;
    setSimStopping(true);
    setSimError(null);
    try {
      const base = getSimulationApiBase();
      const resp = await fetch(`${base}/api/simulation/stop/${encodeURIComponent(runningSimId)}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
        body: JSON.stringify({}),
      });
      if (resp.ok) setRunningSimId(null);
      else {
        const text = await resp.text().catch(() => '');
        let data: unknown = null;
        try { data = JSON.parse(text); } catch { /* not JSON */ }
        console.error('Simulation stop failed:', resp.status, text);
        setSimError(simulationStartErrorMessage(data, 'Could not stop the simulation.'));
      }
    } catch (e) {
      console.error('Simulation stop failed:', e);
      setSimError('Cannot reach the simulation service.');
    }
    setSimStopping(false);
  };

  return (
    <SpaceBetween size="l">
      {simError && (
        <Alert type="error" dismissible onDismiss={() => setSimError(null)} data-testid="sim-stop-error">
          {simError}
        </Alert>
      )}
      {/* With a shared agent the page shows its error under the header, once. */}
      {!sharedAgent && agent.error && (
        <Alert type="error" dismissible onDismiss={agent.clearError} data-testid="agent-error">
          {agent.error}
        </Alert>
      )}
      <Container
        header={
          <Header
            variant="h2"
            actions={
              <SpaceBetween direction="horizontal" size="xs">
                <span
                  title={
                    agentCapability != null
                      ? agentCapability.reason ?? ''
                      : !simReachable
                        ? 'Simulator is offline'
                        : noCertificate
                          ? 'No certificate provisioned for this vehicle'
                          : ''
                  }
                >
                  <Button
                    loading={agentLoading}
                    disabled={agentDisabled}
                    iconName={agentRunning ? 'close' : 'caret-right-filled'}
                    onClick={() => void agent.toggle()}
                  >
                    {agentRunning ? 'Stop Agent' : 'Start Agent'}
                  </Button>
                </span>
                <Button disabled={!simReachable || noCertificate} iconName="caret-right-filled" onClick={() => setShowSimulator(true)}>
                  {simReachable ? 'Trip Simulator' : 'Simulator Offline'}
                </Button>
                {runningSimId && (
                  <Button loading={simStopping} iconName="close" onClick={stopSimulation} data-testid="stop-simulation">
                    {`Stop Simulation ${runningSimId}`}
                  </Button>
                )}
              </SpaceBetween>
            }
          >
            Simulation
          </Header>
        }
      >
        <SpaceBetween size="s">
          <span>Start this vehicle's onboard agent or run a simulated trip. Logs for the run appear below.</span>
          {noCertificate && (
            <Alert type="info" data-testid="no-certificate-reason">{NO_CERTIFICATE_REASON}</Alert>
          )}
          {agentReason && (
            <Alert type="info" data-testid="agent-capability-reason">{agentReason}</Alert>
          )}
          {noCertificate && needsManifest && (
            <ModelPicker
              selectedModelManifestName={chosenManifest}
              onChange={setChosenManifest}
              disabled={provisioning}
              showCertificateNote={false}
            />
          )}
          {noCertificate && (
            <Button
              data-testid="provision-certificate"
              loading={provisioning}
              disabled={needsManifest && !chosenManifest}
              onClick={provisionCertificate}
            >
              Provision certificate
            </Button>
          )}
          {provisionError && (
            <Alert type="error" dismissible onDismiss={() => setProvisionError(null)} data-testid="provision-error">
              {provisionError}
            </Alert>
          )}
          {provisioned && (
            <Alert type="success" data-testid="provision-success">
              Certificate provisioned. The agent and the Trip Simulator can connect now.
            </Alert>
          )}
        </SpaceBetween>
      </Container>
      <TripSimulatorModal
        visible={showSimulator}
        vehicleId={vehicleId}
        vin={vin}
        onDismiss={() => setShowSimulator(false)}
        onStarted={(simId) => setActiveSimId(simId)}
      />
      <ColumnLayout columns={2}>
        <SimLogViewer
          vehicleId={vehicleId}
          vin={vin}
          simReachable={simReachable}
          // The running run the poll found wins, so the log shows the run Stop stops. A run this
          // tab just started shows until the next poll lists it (review cycle 1 W).
          simulationId={runningSimId ?? activeSimId}
          discoverSims={false}
        />
        <FWELogViewer vin={vin || vehicleId} simReachable={simReachable} agentRunning={agentRunning} />
      </ColumnLayout>
    </SpaceBetween>
  );
};

export default SimulationTab;
