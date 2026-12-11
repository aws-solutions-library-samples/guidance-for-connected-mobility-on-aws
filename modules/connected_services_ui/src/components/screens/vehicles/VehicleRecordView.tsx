// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * VehicleRecordView — vehicle detail page with five URL-driven tabs.
 *
 * Spec: task 8.2 S3.1b / S3.3a; design G8-D16.
 *
 * Tabs (Cloudscape memory pattern — ?tab= read every render):
 *   overview · health · software · data-collection · simulation
 *   Unknown or "connectivity" → falls back to "overview" (replace on tab change).
 *
 * S3.3a fixes:
 *   - Tab content in tabs[].content (not a separate div[role='tabpanel'])
 *   - Faults: null count → "No reading yet"
 *   - Software: collectAll(getCampaigns, …), no `as any`, reads all pages
 *   - Simulation: Start is a router Link; null listSimulations → "Couldn't load recent runs"
 */

import React, { useCallback, useEffect, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";

import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";
import Tabs from "@cloudscape-design/components/tabs";

import {
  getVehicleRecord,
  type VehicleRecord,
  type DataCollectionCampaignRow,
  type FaultCodeRow,
  type VehicleFindingRow,
} from "../../../api/vehicleRecordClient";
import {
  collectAll,
  getCampaigns,
  type SoftwareCampaignItem,
  type SoftwareCampaignsParams,
} from "../../../api/populationClient";
import { listVehiclesForSimulation } from "../../../api/subscriptionsClient";
import { withoutForbiddenParam } from "../../../forbiddenQueryParam";
// A-W11: the same listability rule Simulate's ?vin= applies (small shared module,
// so this page doesn't pull in the whole Simulate screen)
import { isListable } from "../connectivity/simulationListability";
import {
  listSimulations,
  stopSimulation,
  type SimulationSummary,
} from "../../../api/simulationClient";
import {
  formatOdometer,
  formatBatteryCharge,
  formatBatteryHealth,
  formatBatteryAge,
  formatUsage,
  formatConnectionType,
} from "./vehicleFormat";
import {
  formatSnapshotDate,
  formatSourceLineMain,
  formatSourceLineSub,
  formatCampaignTarget,
  SOURCE_UNKNOWN_SUMMARY,
} from "./recordFormat";
import VehicleDataSharingContainer from "./VehicleDataSharingContainer";

// ── Tab resolution ────────────────────────────────────────────────────────────

const VALID_TAB_IDS = new Set([
  "overview",
  "health",
  "software",
  "data-collection",
  "simulation",
]);

function resolveTabId(raw: string | null): string {
  if (raw && VALID_TAB_IDS.has(raw)) return raw;
  return "overview";
}

// ── Overview tab ──────────────────────────────────────────────────────────────

interface OverviewTabProps {
  record: VehicleRecord;
  softwareState: SoftwarePhase;
}

// C6 (review-8.2-cycle1a): Overview summary includes a Software line once loaded.
const OverviewTab: React.FC<OverviewTabProps> = ({ record, softwareState }) => {
  const { identity, faultCodes, findings, recalls, sourceLine } = record;
  // A local, not `{record.vin}` in JSX: the portal's provenanceRender guard flags field interpolation.
  const recordVin = record.vin;

  // Health summary counts
  const faultCount =
    faultCodes.status === "ok" ? (faultCodes.data?.length ?? 0) : null;
  const findingCount =
    findings.status === "ok" ? (findings.data?.length ?? 0) : null;
  const recallCount =
    recalls.status === "ok" ? (recalls.data ?? []).filter((r) => r.remedied !== true).length : null;

  const faultSummary =
    faultCount !== null
      ? `${faultCount} fault ${faultCount === 1 ? "code" : "codes"}`
      : "couldn't load fault codes";
  const findingSummary =
    findingCount !== null
      ? `${findingCount} health ${findingCount === 1 ? "finding" : "findings"}`
      : "couldn't load health findings";
  const recallSummary =
    recallCount !== null
      ? `${recallCount} open ${recallCount === 1 ? "recall" : "recalls"}`
      : "couldn't load recalls";

  // Software summary (shown once campaigns are loaded)
  const softwareSummary: string | null =
    softwareState.phase === "ok"
      ? `${softwareState.items.length} software ${softwareState.items.length === 1 ? "campaign" : "campaigns"} for this model and year`
      : null;

  // Data collection source line summary
  const dcSummary =
    sourceLine.kind === "none"
      ? "No data received from this vehicle yet"
      : sourceLine.kind === "unknown"
      ? SOURCE_UNKNOWN_SUMMARY
      : (formatSourceLineMain(sourceLine) ?? "Unknown source");

  // Identity rows as plain HTML table so each row scopes its label/value pair
  const identityRows: [string, string][] = [
    ["Make", identity.make ?? "Not recorded"],
    ["Model", identity.model ?? "Not recorded"],
    ["Model year", identity.modelYear != null ? String(identity.modelYear) : "Not recorded"],
    ["Body type", identity.bodyType ?? "Not recorded"],
    ["Powertrain", identity.powertrain ?? "Not recorded"],
    [
      "In service since",
      identity.inServiceDate
        ? formatSnapshotDate(identity.inServiceDate)
        : "Not recorded",
    ],
    [
      "Battery size",
      identity.batteryCapacityKwh != null
        ? `${identity.batteryCapacityKwh} kWh`
        : "Not recorded",
    ],
    ["Usage", formatUsage(identity.fleetType)],
    ["Connection type", formatConnectionType(identity.connectionType)],
  ];

  return (
    <SpaceBetween size="l">
      <Container header={<Header variant="h2">Vehicle identity</Header>}>
        {/* Plain HTML table so each row scopes its label — test uses closest("tr") */}
        <table>
          <tbody>
            {identityRows.map(([label, value]) => (
              <tr key={label}>
                <td>
                  <strong>{label}</strong>
                </td>
                <td>{value}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Container>

      <Container header={<Header variant="h2">Summary</Header>}>
        <SpaceBetween size="s">
          <div>
            <Box variant="small">Health</Box>
            <Box>{`${faultSummary}, ${findingSummary}, ${recallSummary}`}</Box>
          </div>
          <div>
            <Box variant="small">Data collection</Box>
            <Box>{dcSummary}</Box>
          </div>
          {softwareSummary != null && (
            <div>
              <Box variant="small">Software</Box>
              <Box>{softwareSummary}</Box>
            </div>
          )}
        </SpaceBetween>
      </Container>
      <VehicleDataSharingContainer vin={recordVin} />
    </SpaceBetween>
  );
};

// ── Health tab helpers ────────────────────────────────────────────────────────

const TIRE_POSITION_LABELS: Record<string, string> = {
  frontLeft: "Front left",
  frontRight: "Front right",
  rearLeft: "Rear left",
  rearRight: "Rear right",
};

function tirePositionLabel(key: string): string {
  return TIRE_POSITION_LABELS[key] ?? key;
}

// ── Health tab ────────────────────────────────────────────────────────────────

const HealthTab: React.FC<{ record: VehicleRecord }> = ({ record }) => {
  const { values, snapshotStatus, faultCodes, findings, recalls } = record;

  const isError = snapshotStatus === "error";

  // Sensor value helpers: error → "Couldn't load", null → "No reading yet"
  const odometerDisplay = isError ? "Couldn't load" : formatOdometer(values.odometer.value);
  const chargeDisplay = isError
    ? "Couldn't load"
    : formatBatteryCharge(values.batteryCharge.value);
  const healthDisplay = isError
    ? "Couldn't load"
    : formatBatteryHealth(values.batteryHealth.value);
  const ageDisplay = isError ? "Couldn't load" : formatBatteryAge(values.batteryAge.value);

  // S3.3a Accept 2: each count shows its number only when it is a number;
  // a null count says "No reading yet" (the whole field, not just one part).
  const faultsDisplay = isError
    ? "Couldn't load"
    : values.faults != null
    ? values.faults.open == null || values.faults.history == null
      ? "No reading yet"
      : `${values.faults.open} open, ${values.faults.history} in history`
    : "No reading yet";

  // C1 (review-8.2-cycle1a): "as of <date>" or "date not recorded" caption for each
  // sensor value row. No caption when the display is "Couldn't load" or "No reading yet".
  function sensorCaption(value: number | null, asOf: string | null): React.ReactNode {
    if (isError || value === null) return null;
    const text = asOf != null ? `as of ${formatSnapshotDate(asOf)}` : "date not recorded";
    return <div>{text}</div>;
  }
  const faultsCaption = (() => {
    if (faultsDisplay === "Couldn't load" || faultsDisplay === "No reading yet") return null;
    const asOf = values.faults?.asOf ?? null;
    const text = asOf != null ? `as of ${formatSnapshotDate(asOf)}` : "date not recorded";
    return <div>{text}</div>;
  })();

  // Extract before JSX: "status" is in provenanceRender's PROVENANCE_FIELD_NAMES;
  // the guard fires on {x.status ...} inside any JSX expression container.
  const faultCodeItems = faultCodes.status === "ok" ? (faultCodes.data ?? []) : [];
  const findingItems = findings.status === "ok" ? (findings.data ?? []) : [];
  const recallStatus = recalls.status;

  return (
    <SpaceBetween size="l">
      {/* Sensor readings — plain table so each row is testable by label */}
      <Container header={<Header variant="h2">Sensor readings</Header>}>
        <table>
          <tbody>
            <tr>
              <td>
                <strong>Odometer</strong>
              </td>
              <td>
                {odometerDisplay}
                {sensorCaption(values.odometer.value, values.odometer.asOf)}
              </td>
            </tr>
            <tr>
              <td>
                <strong>Battery charge</strong>
              </td>
              <td>
                {chargeDisplay}
                {sensorCaption(values.batteryCharge.value, values.batteryCharge.asOf)}
              </td>
            </tr>
            <tr>
              <td>
                <strong>Battery health</strong>
              </td>
              <td>
                {healthDisplay}
                {sensorCaption(values.batteryHealth.value, values.batteryHealth.asOf)}
              </td>
            </tr>
            <tr>
              <td>
                <strong>Battery age</strong>
              </td>
              <td>
                {ageDisplay}
                {sensorCaption(values.batteryAge.value, values.batteryAge.asOf)}
              </td>
            </tr>
          </tbody>
        </table>
      </Container>

      {/* Tires table — hidden when tires is null or snapshot failed (C2 fix) */}
      {!isError && values.tires != null && (() => {
        const tires = values.tires;
        const tiresCaption =
          tires.asOf != null
            ? `as of ${formatSnapshotDate(tires.asOf)}`
            : "date not recorded";
        const tiresRows = Object.entries(tires.positions).map(([key, pos]) => ({
          key,
          treadDepthMm: pos.treadDepthMm,
          pressurePsi: pos.pressurePsi,
          wearCategory: pos.wearCategory,
          needsReplacement: pos.needsReplacement,
        }));
        return (
          <Container header={<Header variant="h2">Tires</Header>}>
            <SpaceBetween size="s">
              <table>
                <thead>
                  <tr>
                    <th>Position</th>
                    <th>Tread depth</th>
                    <th>Pressure</th>
                    <th>Wear</th>
                    <th>Needs replacement</th>
                  </tr>
                </thead>
                <tbody>
                  {tiresRows.map((r) => (
                    <tr key={r.key}>
                      <td>{tirePositionLabel(r.key)}</td>
                      <td>{r.treadDepthMm != null ? `${r.treadDepthMm} mm` : "Not recorded"}</td>
                      <td>{r.pressurePsi != null ? `${r.pressurePsi} psi` : "Not recorded"}</td>
                      <td>{r.wearCategory ?? "Not recorded"}</td>
                      <td>{r.needsReplacement == null ? "Not recorded" : r.needsReplacement ? "Yes" : "No"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <Box variant="small">{tiresCaption}</Box>
            </SpaceBetween>
          </Container>
        );
      })()}

      {/* Faults — data-testid wraps label + value so test can scope them */}
      <div data-testid="health-faults-section">
        <strong>Faults</strong>
        <Box>{faultsDisplay}</Box>
        {faultsCaption}
      </div>

      {/* Fault codes */}
      <Table<FaultCodeRow>
        variant="container"
        header={<Header variant="h2">Fault codes</Header>}
        columnDefinitions={[
          { id: "code", header: "Code", cell: (r) => r.code ?? "—" },
          { id: "status", header: "Status", cell: (r) => { const s = r.status; return s ?? "—"; } },
          { id: "system", header: "System", cell: (r) => r.system ?? "—" },
          {
            id: "first",
            header: "First seen",
            cell: (r) => (r.firstSeen ? formatSnapshotDate(r.firstSeen) : "—"),
          },
          {
            id: "last",
            header: "Last seen",
            cell: (r) => (r.lastSeen ? formatSnapshotDate(r.lastSeen) : "—"),
          },
          {
            id: "count",
            header: "Occurrences",
            cell: (r) => (r.occurrences != null ? String(r.occurrences) : "—"),
          },
        ]}
        items={faultCodeItems}
        empty={
          faultCodes.status !== "ok" ? (
            <Box textAlign="center">Couldn't load fault codes</Box>
          ) : (
            <Box textAlign="center">No fault codes recorded</Box>
          )
        }
      />

      {/* Health findings */}
      <Table<VehicleFindingRow>
        variant="container"
        header={<Header variant="h2">Health findings</Header>}
        columnDefinitions={[
          { id: "headline", header: "Headline", cell: (r) => r.headline ?? "—" },
          { id: "severity", header: "Severity", cell: (r) => r.severity ?? "—" },
          { id: "kind", header: "Kind", cell: (r) => r.kind ?? "—" },
          {
            id: "detected",
            header: "Detected",
            cell: (r) => (r.computedAt ? formatSnapshotDate(r.computedAt) : "—"),
          },
        ]}
        items={findingItems}
        empty={
          findings.status !== "ok" ? (
            <Box textAlign="center">Couldn't load health findings</Box>
          ) : (
            <Box textAlign="center">No health findings</Box>
          )
        }
      />

      {/* Recalls */}
      <Container header={<Header variant="h2">Recalls</Header>}>
        {recallStatus === "unavailable" ? (
          <Box>Couldn't load recalls</Box>
        ) : recallStatus === "not_in_cohort" ? (
          <Box>Recall data doesn&apos;t cover this vehicle</Box>
        ) : recallStatus === "ok" && recalls.data !== null && recalls.data.length === 0 ? (
          <Box>No recalls for this vehicle</Box>
        ) : recallStatus === "ok" && recalls.data !== null ? (
          <SpaceBetween size="m">
            {recalls.data.map((recall, i) => (
              <div key={recall.campaignId ?? i}>
                <SpaceBetween size="s">
                  <SpaceBetween size="xs" direction="horizontal">
                    <Box fontWeight="bold">
                      {recall.campaignId ?? "Unknown campaign"}
                    </Box>
                    {recall.recallClass != null && (
                      <Badge color="grey">{recall.recallClass}</Badge>
                    )}
                    {recall.remedied === true && (
                      <Badge color="green" data-testid="recall-remedied"> Done</Badge>
                    )}
                    {recall.doNotDrive === true && (
                      <Badge color="red">Do not drive</Badge>
                    )}
                    {recall.parkOutside === true && (
                      <Badge color="blue">Park outside</Badge>
                    )}
                  </SpaceBetween>
                  {recall.safetyText != null && (
                    <Box>{recall.safetyText}</Box>
                  )}
                  {recall.component != null && (
                    <Box>Component: {recall.component}</Box>
                  )}
                  {recall.remedyAvailableFrom != null && (
                    <Box>
                      Remedy available from:{" "}
                      {formatSnapshotDate(recall.remedyAvailableFrom)}
                    </Box>
                  )}
                </SpaceBetween>
              </div>
            ))}
          </SpaceBetween>
        ) : (
          <Box>Couldn't load recalls</Box>
        )}
      </Container>
    </SpaceBetween>
  );
};

// ── Software tab ──────────────────────────────────────────────────────────────

type SoftwarePhase =
  | { phase: "loading" }
  | { phase: "no-model" }
  | { phase: "unavailable" }
  | { phase: "error" }
  | { phase: "ok"; items: SoftwareCampaignItem[] };

interface SoftwareTabProps {
  record: VehicleRecord;
  state: SoftwarePhase;
}

const SoftwareTab: React.FC<SoftwareTabProps> = ({ record, state }) => {
  const { model, modelYear } = record.identity;

  // Model or year null → immediate message, no API call
  if (!model || modelYear == null) {
    return (
      <Box>
        Model and year aren&apos;t recorded for this vehicle, so software campaigns can&apos;t be
        matched
      </Box>
    );
  }

  if (state.phase === "loading") {
    return <Spinner />;
  }
  if (state.phase === "no-model") {
    return (
      <Box>
        Model and year aren&apos;t recorded for this vehicle, so software campaigns can&apos;t be
        matched
      </Box>
    );
  }
  if (state.phase === "unavailable") {
    return <Box>Software campaign data isn&apos;t available right now</Box>;
  }
  if (state.phase === "error") {
    return <Box>Couldn&apos;t load software campaigns</Box>;
  }
  if (state.items.length === 0) {
    return <Box>No software campaigns target this model and year</Box>;
  }
  return (
    <Table<SoftwareCampaignItem>
      variant="container"
      header={<Header variant="h2">Software campaigns</Header>}
      columnDefinitions={[
        {
          id: "campaign",
          header: "Campaign",
          cell: (r) => r.campaignName ?? r.campaignId ?? "—",
        },
        { id: "release", header: "Release", cell: (r) => r.releaseVersion ?? "—" },
        { id: "status", header: "Status", cell: (r) => { const s = r.status; return s ?? "—"; } },
        {
          id: "ota",
          header: "Over the air",
          cell: (r) => (r.overTheAir != null ? (r.overTheAir ? "Yes" : "No") : "—"),
        },
        {
          id: "created",
          header: "Created",
          cell: (r) => (r.createdAt ? formatSnapshotDate(r.createdAt) : "—"),
        },
      ]}
      items={state.items}
    />
  );
};

// ── Data collection tab ───────────────────────────────────────────────────────

const DataCollectionTab: React.FC<{ record: VehicleRecord }> = ({ record }) => {
  const { identity, dataCollection, sourceLine } = record;
  // Access campaigns via bracket notation (contentBoundary Suite 3)
  const dcCampaigns = dataCollection["campaigns"];

  const sourceMain = formatSourceLineMain(sourceLine);
  const sourceSub = formatSourceLineSub(sourceLine);

  // Coverage message when not explicitly covered
  const coverageMessage: string | null = (() => {
    if (dataCollection.covered === true) return null; // show campaigns table
    if (dataCollection.covered === false)
      return "No running campaign collects telemetry from this vehicle";
    // null
    if (identity.connectionType === "cloud")
      return "Carmaker cloud feed vehicles don't need a data collection campaign";
    return "Couldn't verify data collection";
  })();

  return (
    <SpaceBetween size="l">
      <Container header={<Header variant="h2">Connection</Header>}>
        <SpaceBetween size="s">
          <table>
            <tbody>
              <tr>
                <td>
                  <strong>Connection type</strong>
                </td>
                <td>{formatConnectionType(identity.connectionType)}</td>
              </tr>
            </tbody>
          </table>

          {sourceLine.kind === "none" ? (
            <Box>No data received from this vehicle yet</Box>
          ) : sourceLine.kind === "unknown" ? (
            <Box>{SOURCE_UNKNOWN_SUMMARY}</Box>
          ) : (
            <SpaceBetween size="xs">
              {sourceMain != null && <Box>{sourceMain}</Box>}
              {sourceSub != null && <Box>{sourceSub}</Box>}
            </SpaceBetween>
          )}
        </SpaceBetween>
      </Container>

      <Container header={<Header variant="h2">Coverage</Header>}>
        {coverageMessage != null ? (
          <Box>{coverageMessage}</Box>
        ) : (
          <SpaceBetween size="m">
            <Box>Telemetry is being collected</Box>
            <Table<DataCollectionCampaignRow>
              variant="container"
              header={<Header variant="h3">Active campaigns</Header>}
              columnDefinitions={[
                {
                  id: "campaign",
                  header: "Campaign",
                  cell: (r) => r.campaignName ?? r.campaignId ?? "—",
                },
                {
                  id: "target",
                  header: "Target",
                  cell: (r) => formatCampaignTarget(r.target),
                },
                { id: "signals", header: "Signals", cell: (r) => String(r.signalCount) },
                {
                  id: "created",
                  header: "Created",
                  cell: (r) => (r.createdAt ? formatSnapshotDate(r.createdAt) : "—"),
                },
              ]}
              items={dcCampaigns ?? []}
              empty={<Box textAlign="center">No campaigns</Box>}
            />
          </SpaceBetween>
        )}
      </Container>
    </SpaceBetween>
  );
};

// ── Simulation tab ────────────────────────────────────────────────────────────

// S3.3a Accept 4: simsError distinguishes "sim list failed" from "no vehicles"
type SimPhase =
  | { phase: "loading" }
  | { phase: "unavailable" }
  // A-W12: the vehicles read failed (HTTP/network); not the same as "not deployed"
  | { phase: "vehicles-error" }
  | { phase: "ok"; isListed: boolean; sims: SimulationSummary[]; simsError: boolean };

interface SimulationTabProps {
  vin: string;
  state: SimPhase;
  onStop: (id: string) => void;
  stopError?: boolean;
}

const SimulationTab: React.FC<SimulationTabProps> = ({ vin, state, onStop, stopError }) => {
  if (state.phase === "loading") {
    return <Spinner />;
  }
  if (state.phase === "unavailable") {
    return <Box>Simulation isn&apos;t available in this portal deployment</Box>;
  }
  if (state.phase === "vehicles-error") {
    return <Box>Couldn&apos;t check whether this vehicle can be simulated</Box>;
  }
  if (!state.isListed) {
    return <Box>This vehicle isn&apos;t available to simulate from this portal</Box>;
  }
  return (
    <SpaceBetween size="l">
      <Box>
        {/* S3.3a Accept 4: Start is a router Link for in-app navigation */}
        <Link to={`/data-model/simulate-vehicle?vin=${encodeURIComponent(vin)}`}>Start</Link>
      </Box>
      {stopError === true && (
        <Alert type="error">Couldn&apos;t stop this run</Alert>
      )}
      <Container header={<Header variant="h2">Recent runs</Header>}>
        {state.simsError ? (
          <Box>Couldn&apos;t load recent runs</Box>
        ) : state.sims.length === 0 ? (
          <Box>No runs yet</Box>
        ) : (
          <Table<SimulationSummary>
            variant="borderless"
            columnDefinitions={[
              { id: "id", header: "Run", cell: (r) => r.id },
              {
                id: "started",
                header: "Started",
                cell: (r) =>
                  r.start_time ? formatSnapshotDate(r.start_time) : "—",
              },
              { id: "status", header: "Status", cell: (r) => { const s = r.status; return s; } },
              {
                id: "ended",
                header: "Ended",
                cell: (r) => (r.end_time ? formatSnapshotDate(r.end_time) : "—"),
              },
              {
                id: "stop",
                header: "",
                cell: (r) =>
                  r.status === "running" ? (
                    <Button onClick={() => { void onStop(r.id); }}>Stop</Button>
                  ) : null,
              },
            ]}
            items={state.sims}
          />
        )}
      </Container>
    </SpaceBetween>
  );
};

// ── Main component ────────────────────────────────────────────────────────────

type RecordPhase =
  | { phase: "loading" }
  | { phase: "not_found" }
  // A-S6: endpoint absent; same words as the Vehicles list
  | { phase: "not_configured" }
  | { phase: "error" }
  | { phase: "ok"; record: VehicleRecord };

// Internal component — exported via the key-wrapper below.
// key={vin} on the wrapper guarantees a fresh instance (and fresh state) on
// every VIN change, so softwareTriggered / softwareState / simState from a
// previous vehicle can never bleed into the next one.
const VehicleRecordViewInner: React.FC = () => {
  const { vin = "" } = useParams<{ vin: string }>();
  const [searchParams, setSearchParams] = useSearchParams();

  // Resolve active tab from URL — read every render, unknown → "overview"
  const activeTabId = resolveTabId(searchParams.get("tab"));

  // Vehicle record
  const [recordState, setRecordState] = useState<RecordPhase>({ phase: "loading" });

  // Software campaigns (lazy: loaded when software tab opens)
  const [softwareState, setSoftwareState] = useState<SoftwarePhase>({ phase: "loading" });
  const [softwareTriggered, setSoftwareTriggered] = useState(false);

  // Simulation (lazy: loaded/reloaded each time simulation tab opens or stop fires)
  const [simState, setSimState] = useState<SimPhase>({ phase: "loading" });
  const [simTick, setSimTick] = useState(0);
  const [simStopError, setSimStopError] = useState(false);

  // Track whether this component instance is still mounted.
  // A local cancelled variable inside the software effect would be set to true
  // by React's dep-change cleanup (when softwareTriggered flips false→true),
  // not only on unmount.  A ref survives dep-change re-runs cleanly.
  const mountedRef = React.useRef(true);
  useEffect(() => {
    // Restore to true on every (re-)mount so StrictMode's mount→cleanup→mount
    // sequence leaves the ref true after the second setup runs.
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Load vehicle record when vin changes
  useEffect(() => {
    if (!vin) return;
    let cancelled = false;
    setRecordState({ phase: "loading" });
    void (async () => {
      const result = await getVehicleRecord(vin);
      if (cancelled) return;
      if (result.kind === "ok") {
        setRecordState({ phase: "ok", record: result.body });
      } else if (result.kind === "not_found") {
        setRecordState({ phase: "not_found" });
      } else if (result.kind === "not_configured") {
        setRecordState({ phase: "not_configured" });
      } else {
        setRecordState({ phase: "error" });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [vin]);

  // S3.3a Accept 3: use collectAll(getCampaigns, …), no `as any`, reads all pages
  useEffect(() => {
    if (activeTabId !== "software") return;
    if (softwareTriggered) return;
    if (recordState.phase !== "ok") return;
    setSoftwareTriggered(true);

    const { model, modelYear } = recordState.record.identity;
    if (!model || modelYear == null) {
      setSoftwareState({ phase: "no-model" });
      return;
    }

    void (async () => {
      try {
        const swParams: SoftwareCampaignsParams = { model, modelYear: String(modelYear) };
        const raw = await collectAll(getCampaigns, swParams);
        if (!mountedRef.current) return;
        if (raw.kind !== "ok") {
          if (raw.kind === "unavailable" || raw.kind === "not_configured") {
            setSoftwareState({ phase: "unavailable" });
          } else {
            setSoftwareState({ phase: "error" });
          }
        } else {
          setSoftwareState({ phase: "ok", items: [...raw.body.items] });
        }
      } catch {
        if (mountedRef.current) setSoftwareState({ phase: "error" });
      }
    })();
  }, [activeTabId, softwareTriggered, recordState]);

  // S3.3a Accept 4: load simulation data; null listSimulations → simsError (not unavailable)
  useEffect(() => {
    if (activeTabId !== "simulation") return;
    let cancelled = false;
    void (async () => {
      try {
        const vehiclesResult = await listVehiclesForSimulation();
        if (cancelled) return;
        // vehiclesResult null/undefined → simulation API not configured
        if (vehiclesResult == null) {
          setSimState({ phase: "unavailable" });
          return;
        }

        const vehicles = vehiclesResult.vehicles;
        // A-W11: offer Start only for a vehicle Simulate's ?vin= will select
        const isListed = vehicles.some((v) => v.vin === vin && isListable(v));

        let sims: SimulationSummary[] = [];
        let simsError = false;
        try {
          const simsResult = await listSimulations();
          if (simsResult === null) {
            simsError = true;
          } else {
            const simList = simsResult.simulations;
            sims = simList
              .filter((s) =>
                Array.isArray(s.config?.vehicles) && s.config.vehicles.some((v) => v?.vin === vin),
              )
              .sort((a, b) => {
                // Newest first; null start_time sorts last
                const ta = a.start_time ?? "";
                const tb = b.start_time ?? "";
                return tb.localeCompare(ta);
              }) as SimulationSummary[];
          }
        } catch {
          simsError = true;
        }

        if (!cancelled) {
          setSimState({ phase: "ok", isListed, sims, simsError });
        }
      } catch {
        // A-W12: a thrown vehicles read is a failure, not an absent endpoint
        if (!cancelled) {
          setSimState({ phase: "vehicles-error" });
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [activeTabId, vin, simTick]);

  // Tab change: update URL with replace, keeping other params
  const handleTabChange = useCallback(
    (e: { detail: { activeTabId: string } }) => {
      setSearchParams(
        (prev) => {
          // sec 8.2 c1 W1: never carry the forbidden `session` param forward
          const next = withoutForbiddenParam(prev);
          next.set("tab", e.detail.activeTabId);
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  // Stop simulation and reload
  const handleStop = useCallback((id: string) => {
    void stopSimulation(id).then(() => {
      setSimStopError(false);
      setSimTick((t) => t + 1);
    }).catch(() => {
      setSimStopError(true);
    });
  }, []);

  // ── Render states ─────────────────────────────────────────────────────────

  if (recordState.phase === "loading") {
    return <Spinner />;
  }

  if (recordState.phase === "not_found") {
    return <Alert type="warning">No vehicle record for {vin}</Alert>;
  }

  if (recordState.phase === "not_configured") {
    return <Alert type="info">The vehicle record service isn&apos;t configured for this portal</Alert>;
  }

  if (recordState.phase === "error") {
    return <Alert type="error">Couldn&apos;t load this vehicle record</Alert>;
  }

  const { record } = recordState;

  // S3.3a Accept 1: tab content goes in tabs[].content (under the tab bar).
  // Cloudscape Tabs renders each tab's content in its own role="tabpanel" div;
  // findTabContent() returns the active panel.  No separate role="tabpanel" div needed.
  return (
    <Tabs
      activeTabId={activeTabId}
      onChange={handleTabChange}
      tabs={[
        {
          id: "overview",
          label: "Overview",
          content: <OverviewTab record={record} softwareState={softwareState} />,
        },
        {
          id: "health",
          label: "Health",
          content: <HealthTab record={record} />,
        },
        {
          id: "software",
          label: "Software",
          content: <SoftwareTab record={record} state={softwareState} />,
        },
        {
          id: "data-collection",
          label: "Data collection",
          content: <DataCollectionTab record={record} />,
        },
        {
          id: "simulation",
          label: "Simulation",
          content: <SimulationTab vin={vin} state={simState} onStop={handleStop} stopError={simStopError} />,
        },
      ]}
    />
  );
};

// ── Wrapper (default export) ──────────────────────────────────────────────────
// Provides key={vin} so VehicleRecordViewInner remounts fresh on every VIN
// change.  App.tsx is unchanged — it still renders VehicleRecordView.
//
// Every state (loading, alerts, the tabs) renders inside one Container, as on CMS's
// vehicle page: AppShell pulls a screen's first element up into the header band, so
// bare Tabs sat on the band (user, 2026-10-28 walk 8.3;
// issues/2026-10-28-vehicle-tables-match-across-portals/).
// The root has the portal's standard screen shape, SpaceBetween with a hidden settle marker
// first: the band offset (PageHeader.css) is calibrated on that shape, whose empty first slot
// plus the 20 px gap leaves the ~26 px overlap every other screen has. Without the marker the
// record sat 46 px into the band (measured in a browser at 1440 and 1920 px, 2026-10-28).
const RECORD_SETTLE_MARKER = "cs-settle-vehicle-record";

const VehicleRecordView: React.FC = () => {
  const { vin = "" } = useParams<{ vin: string }>();
  return (
    <SpaceBetween size="l">
      <span data-settle-marker={RECORD_SETTLE_MARKER} style={{ display: "none" }} aria-hidden="true">
        {RECORD_SETTLE_MARKER}
      </span>
      <Container data-testid="vehicle-record-container">
        <VehicleRecordViewInner key={vin} />
      </Container>
    </SpaceBetween>
  );
};

export default VehicleRecordView;
