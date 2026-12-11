// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// The four KPI cards across the top of the Service page (AVX spec 2026-10-05
// fi-fleet-health-stage-d, D17). The page renders this band FIRST so it overlaps the
// page header, as on every FI page; nothing goes above it.
//
//  1. Vehicles with open faults, by worst severity (`openVehiclesByBand`), plus grounded
//     vehicles (`groundedVehicles`).
//  2. Overdue service tasks (`/pm/compliance` summary.byStatus.overdue).
//  3. Health findings at `attention` or above (`/health-findings` summary p0 + attention).
//  4. Items awaiting a decision (the action queue, feature `fleet-health`).
//
// A card whose source is unavailable, unreadable, not computed, or doesn't cover the
// fleet says so in words. It never shows 0 for a figure it doesn't have.

import React, { useEffect, useState } from "react";
import { Box, Container, SpaceBetween, StatusIndicator } from "@cloudscape-design/components";
import {
  fetchFaultSummary, fetchHealthFindings, fetchPmCompliance,
  NOT_IN_FLEET_HISTORY, unavailableSentence,
} from "./fleetHealthApi";
import type { ReadError, ReadUnavailable } from "./fleetHealthApi";
import { fetchQueue, QueueApiError } from "../fleet-intelligence/action-queue/actionQueueApi";
import {
  errorSentence, namesHave, unavailableSentence as queueUnavailableSentence,
} from "../fleet-intelligence/action-queue/labels";

type KpiState =
  | { phase: "loading" }
  | { phase: "ok"; value: string; sub: string; dateAsOf?: string | null }
  | { phase: "unavailable"; reason: string };

const LOADING: KpiState = { phase: "loading" };
const ok = (value: number, sub: string, dateAsOf?: string | null): KpiState => ({ phase: "ok", value: String(value), sub, dateAsOf });
const unavail = (reason: string): KpiState => ({ phase: "unavailable", reason });

const BANDS = ["p0", "attention", "soon", "routine"] as const;
const BAND_LABEL: Record<(typeof BANDS)[number], string> = {
  p0: "P0", attention: "attention", soon: "soon", routine: "routine",
};

const isCount = (v: unknown): v is number => typeof v === "number" && Number.isInteger(v) && v >= 0;

/** The words for a failed or unavailable fleet-health read. */
function readFailure(r: ReadUnavailable | ReadError): string {
  if (r.kind === "unavailable") return unavailableSentence(r.reason, r.lastComputedAt);
  if (r.status === 403) return "Your account can't see this fleet's data.";
  return "This figure couldn't be loaded.";
}

const KpiCard: React.FC<{ label: string; testId: string; state: KpiState }> = ({ label, testId, state }) => (
  <div data-testid={testId} style={{ height: "100%" }}>
    <Container fitHeight>
      <SpaceBetween size="xxs">
        <span style={{ fontSize: "12px", fontWeight: 700, textTransform: "uppercase", color: "#656871", letterSpacing: "0.5px" }}>
          {label}
        </span>
        {state.phase === "loading" && <StatusIndicator type="loading">Loading</StatusIndicator>}
        {state.phase === "unavailable" && (
          <>
            <span data-testid={`${testId}-unavailable`}>
              <StatusIndicator type="stopped">Unavailable</StatusIndicator>
            </span>
            <Box color="text-body-secondary" fontSize="body-s">{state.reason}</Box>
          </>
        )}
        {state.phase === "ok" && (
          <>
            <span data-testid={`${testId}-value`}
              style={{ fontSize: "32px", fontWeight: 700, display: "block", lineHeight: 1.2 }}>
              {state.value}
            </span>
            <Box color="text-body-secondary" fontSize="body-s">{state.sub}</Box>
            {state.dateAsOf && (
              <Box color="text-body-secondary" fontSize="body-s" data-testid={`${testId}-data-as-of`}>
                ADP data as of {state.dateAsOf}
              </Box>
            )}
          </>
        )}
      </SpaceBetween>
    </Container>
  </div>
);

export interface ServiceKpiBandProps {
  /** The selected fleet, or "" for every fleet the caller can see. */
  fleetId: string;
}

const ServiceKpiBand: React.FC<ServiceKpiBandProps> = ({ fleetId }) => {
  const [faults, setFaults] = useState<KpiState>(LOADING);
  const [overdue, setOverdue] = useState<KpiState>(LOADING);
  const [findings, setFindings] = useState<KpiState>(LOADING);
  const [queue, setQueue] = useState<KpiState>(LOADING);

  useEffect(() => {
    let live = true;
    setFaults(LOADING);
    void (async () => {
      const r = await fetchFaultSummary(fleetId);
      if (!live) return;
      if (r.kind !== "ok") { setFaults(unavail(readFailure(r))); return; }
      if (r.fleetCovered === false) { setFaults(unavail(NOT_IN_FLEET_HISTORY)); return; }
      const b = r.openVehiclesByBand;
      if (!b || !BANDS.every((k) => isCount(b[k]))) {
        setFaults(unavail("The open-fault count isn't in this data."));
        return;
      }
      const total = BANDS.reduce((n, k) => n + b[k], 0);
      const parts = BANDS.filter((k) => b[k] > 0).map((k) => `${b[k]} ${BAND_LABEL[k]}`);
      const grounded = isCount(r.groundedVehicles) ? r.groundedVehicles : null;
      const groundedText = grounded === null ? "grounded count unavailable" : `${grounded} grounded`;
      const dateAsOf = typeof r.dataAsOf === "string" ? r.dataAsOf : null;
      setFaults(ok(total, [parts.length ? parts.join(" · ") : "No open faults", groundedText].join(" · "), dateAsOf));
    })();
    return () => { live = false; };
  }, [fleetId]);

  useEffect(() => {
    let live = true;
    setOverdue(LOADING);
    void (async () => {
      const r = await fetchPmCompliance({ fleetId });
      if (!live) return;
      if (r.kind !== "ok") { setOverdue(unavail(readFailure(r))); return; }
      if (r.fleetCovered === false) { setOverdue(unavail(NOT_IN_FLEET_HISTORY)); return; }
      if (r.summary === null) { setOverdue(unavail("This fleet's service status isn't known yet.")); return; }
      // The route always sends all four PM_STATUSES keys (health_source.py builds by_status
      // from all statuses). A missing key means a malformed body; fetchPmCompliance rejects it.
      const n = r.summary.byStatus.overdue;
      if (!isCount(n)) { setOverdue(unavail("The overdue count isn't in this data.")); return; }
      setOverdue(ok(n, n === 1 ? "service task overdue" : "service tasks overdue"));
    })();
    return () => { live = false; };
  }, [fleetId]);

  useEffect(() => {
    let live = true;
    setFindings(LOADING);
    void (async () => {
      const r = await fetchHealthFindings({ fleetId });
      if (!live) return;
      if (r.kind !== "ok") { setFindings(unavail(readFailure(r))); return; }
      const { p0, attention } = r.summary;
      if (!isCount(p0) || !isCount(attention)) {
        setFindings(unavail("The findings count isn't in this data."));
        return;
      }
      setFindings(ok(p0 + attention, `${p0} P0 · ${attention} attention`));
    })();
    return () => { live = false; };
  }, [fleetId]);

  useEffect(() => {
    let live = true;
    setQueue(LOADING);
    void (async () => {
      try {
        // view=summary: counts only. view=full sends every item, and for fleet health that answer
        // outgrew the Lambda response limit (queue_incomplete), so this card read Unavailable
        // while the same page listed 647 waiting (issue 2026-11-07-fi-booking-groups-mix-severities).
        const r = await fetchQueue({ features: ["fleet-health"], view: "summary", ...(fleetId ? { fleetId } : {}) });
        if (!live) return;
        if (r.queueState === "unavailable") { setQueue(unavail(queueUnavailableSentence(r.reason))); return; }
        if (r.queueState === "no_fleets") { setQueue(unavail("Your account has no fleets.")); return; }
        const n = r.summary.byFeature["fleet-health"]?.awaitingDecision ?? 0;
        if (!isCount(n)) { setQueue(unavail("The queue count isn't in this data.")); return; }
        // "Nothing waiting" is only true once the agent has run.
        const notRun = r.agents.filter((a) => r.neverRan.includes(a.agentId)).map((a) => a.label);
        if (n === 0 && (r.queueState === "agent_never_ran" || r.neverRan.length > 0)) {
          setQueue(unavail(`${namesHave(notRun.length ? notRun : ["The fleet-health agent"])} not run yet.`));
          return;
        }
        setQueue(ok(n, n === 1 ? "item awaiting a decision" : "items awaiting a decision"));
      } catch (e: unknown) {
        if (!live) return;
        setQueue(unavail(e instanceof QueueApiError ? errorSentence(e.code, e.status) : "This figure couldn't be loaded."));
      }
    })();
    return () => { live = false; };
  }, [fleetId]);

  return (
    <div
      data-testid="service-kpi-band"
      style={{ display: "grid", gridTemplateColumns: "repeat(4, minmax(0, 1fr))", gap: "20px" }}
    >
      <KpiCard label="Vehicles with open faults" testId="kpi-open-faults" state={faults} />
      <KpiCard label="Overdue service tasks" testId="kpi-overdue-service" state={overdue} />
      <KpiCard label="Health findings, attention or above" testId="kpi-health-findings" state={findings} />
      <KpiCard label="Awaiting a decision" testId="kpi-awaiting-decision" state={queue} />
    </div>
  );
};

export default ServiceKpiBand;
