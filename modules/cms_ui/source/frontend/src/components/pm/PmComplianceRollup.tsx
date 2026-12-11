// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * PM Compliance KPI band: the page's first element, so it overlaps the page header as on
 * every FI page (AVX spec 2026-10-05 fi-fleet-health-stage-d, D6/D17).
 *
 * One card per status from `GET /pm/compliance` `summary.byStatus` (ADP's
 * `pm_vehicle_status` through the health cache): Overdue, Due, Current, No service
 * history. `no_history` is its own card with its reason and is never counted as overdue.
 * An unavailable, unreadable or uncovered source says so in words, never as zeros.
 */

import React, { useEffect, useState } from "react";
import { Box, Container, Header, SpaceBetween, StatusIndicator } from "@cloudscape-design/components";
import {
  fetchPmCompliance, NOT_IN_FLEET_HISTORY, unavailableSentence,
  type PmComplianceOkBody,
} from "../fleet-health/fleetHealthApi";
import { NO_HISTORY_REASON, PM_STATUS_LABELS, PM_STATUSES, type PmStatus } from "./types";

type State =
  | { phase: "loading" }
  | { phase: "ok"; body: PmComplianceOkBody }
  | { phase: "unavailable"; reason: string };

const isCount = (v: unknown): v is number => typeof v === "number" && Number.isInteger(v) && v >= 0;

const CARD_SUB: Record<PmStatus, string> = {
  overdue: "Past the due date or mileage",
  due: "Coming due soon",
  current: "Done within the interval",
  no_history: NO_HISTORY_REASON,
};

export interface PmComplianceRollupProps {
  /** The selected fleet; undefined or "" reads every fleet the caller can see. */
  fleetId?: string;
}

function fmtAsOf(iso: string | undefined): string | null {
  if (!iso) return null;
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? new Date(ms).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : null;
}

export const PmComplianceRollup: React.FC<PmComplianceRollupProps> = ({ fleetId }) => {
  const [state, setState] = useState<State>({ phase: "loading" });

  useEffect(() => {
    let live = true;
    setState({ phase: "loading" });
    void (async () => {
      const r = await fetchPmCompliance({ fleetId: fleetId ?? "", limit: 1 });
      if (!live) return;
      if (r.kind === "unavailable") { setState({ phase: "unavailable", reason: unavailableSentence(r.reason, r.lastComputedAt) }); return; }
      if (r.kind === "error") {
        setState({ phase: "unavailable", reason: r.status === 403 ? "Your account can't see this fleet's service status." : "Compliance couldn't be loaded." });
        return;
      }
      if (r.fleetCovered === false) { setState({ phase: "unavailable", reason: NOT_IN_FLEET_HISTORY }); return; }
      if (r.summary === null) { setState({ phase: "unavailable", reason: "This fleet's service status isn't known yet." }); return; }
      if (!PM_STATUSES.every((s) => isCount(r.summary!.byStatus[s]))) {
        setState({ phase: "unavailable", reason: "The compliance counts aren't in this data." });
        return;
      }
      setState({ phase: "ok", body: r });
    })();
    return () => { live = false; };
  }, [fleetId]);

  const asOf = state.phase === "ok" ? fmtAsOf(state.body.computedAt) : null;

  return (
    <Container
      data-testid="pm-compliance-rollup"
      header={
        <Header variant="h2" description={asOf ? `Service status as of ${asOf}` : "Service status by vehicle and task"}>
          Compliance summary
        </Header>
      }
    >
      {state.phase === "loading" && <StatusIndicator type="loading">Loading compliance</StatusIndicator>}
      {state.phase === "unavailable" && (
        <Box data-testid="pm-rollup-unavailable">
          <StatusIndicator type="stopped">Unavailable</StatusIndicator> {state.reason}
        </Box>
      )}
      {state.phase === "ok" && (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(4, minmax(0, 1fr))", gap: "20px" }}>
          {PM_STATUSES.map((s) => (
            <div key={s} data-testid={`pm-kpi-${s}`}>
              <SpaceBetween size="xxs">
                <Box variant="awsui-key-label">{PM_STATUS_LABELS[s]}</Box>
                <span data-testid={`pm-kpi-${s}-value`} style={{ fontSize: "32px", fontWeight: 700, display: "block", lineHeight: 1.2 }}>
                  {state.body.summary!.byStatus[s]}
                </span>
                <Box color="text-body-secondary" fontSize="body-s">{CARD_SUB[s]}</Box>
              </SpaceBetween>
            </div>
          ))}
        </div>
      )}
    </Container>
  );
};

export default PmComplianceRollup;
