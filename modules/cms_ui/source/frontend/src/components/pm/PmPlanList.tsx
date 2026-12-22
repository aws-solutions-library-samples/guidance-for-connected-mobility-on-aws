// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * A fleet's PM plans (`GET /pm/plans?fleetId=`; AVX spec 2026-10-05
 * fi-fleet-health-stage-d, D6/D17). Plans need one fleet: with "All fleets" selected the
 * panel asks for a fleet rather than reading every fleet's plans.
 */

import React, { useCallback, useEffect, useState } from "react";
import {
  Box, Button, Header, Pagination, SpaceBetween, StatusIndicator, Table,
} from "@cloudscape-design/components";
import type { TableProps } from "@cloudscape-design/components";
import { fetchPmPlans } from "../fleet-health/fleetHealthApi";
import { formatMiles } from "../../utils/units";
import { describeAppliesTo, taskLabel, PM_BASIS_LABELS, type PmBasis, type PmPlanRow } from "./types";

const PAGE_SIZE = 20;

type State =
  | { phase: "loading" }
  | { phase: "ok"; plans: PmPlanRow[] }
  | { phase: "unavailable"; reason: string };

export interface PmPlanListProps {
  /** One fleet; "" means none is selected. */
  fleetId: string;
  canEdit: boolean;
  /** Bumped by the page after a save so the list reloads. */
  reloadKey: number;
  onCreate: () => void;
  onEdit: (plan: PmPlanRow) => void;
}

function fmtInterval(p: PmPlanRow): string {
  // Mileage plans are authored and stored in miles.
  return p.basis === "mileage" ? `Every ${formatMiles(p.intervalValue)}` : `Every ${p.intervalValue} days`;
}

export const PmPlanList: React.FC<PmPlanListProps> = ({ fleetId, canEdit, reloadKey, onCreate, onEdit }) => {
  const [state, setState] = useState<State>({ phase: "loading" });
  const [page, setPage] = useState(1);

  const load = useCallback(async () => {
    if (!fleetId) return;
    setState({ phase: "loading" });
    const r = await fetchPmPlans(fleetId);
    if (r.kind === "ok") { setState({ phase: "ok", plans: r.data }); return; }
    setState({
      phase: "unavailable",
      reason: r.kind === "error" && r.status === 403 ? "Your account can't see this fleet's plans." : "Plans couldn't be loaded.",
    });
  }, [fleetId]);

  useEffect(() => { setPage(1); void load(); }, [load, reloadKey]);

  if (!fleetId) {
    return (
      <Box data-testid="pm-plans-choose-fleet" color="text-body-secondary">
        Choose a fleet in the fleet picker to see and edit its maintenance plans.
      </Box>
    );
  }

  const plans = state.phase === "ok" ? state.plans : [];
  const pages = Math.max(1, Math.ceil(plans.length / PAGE_SIZE));
  const shown = plans.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE);

  const columns: TableProps.ColumnDefinition<PmPlanRow>[] = [
    { id: "task", header: "Task", cell: (p) => taskLabel(p.taskCode), minWidth: 150 },
    { id: "basis", header: "Basis", cell: (p) => PM_BASIS_LABELS[p.basis as PmBasis] ?? p.basis, minWidth: 90 },
    { id: "interval", header: "Interval", cell: fmtInterval, minWidth: 130 },
    { id: "appliesTo", header: "Applies to", cell: (p) => describeAppliesTo(p.appliesTo), minWidth: 200 },
    { id: "start", header: "Starts", cell: (p) => p.startDate || "—", minWidth: 100 },
    { id: "done", header: "Recorded completions", cell: (p) => p.completions.length, minWidth: 110 },
    ...(canEdit ? [{
      id: "edit", header: "", minWidth: 80,
      cell: (p: PmPlanRow) => (
        <Button variant="inline-link" onClick={() => onEdit(p)} data-testid={`pm-plan-edit-${p.planId}`}>Edit</Button>
      ),
    }] : []),
  ];

  return (
    <Table
      loading={state.phase === "loading"}
      loadingText="Loading plans…"
      items={shown}
      columnDefinitions={columns}
      trackBy="planId"
      wrapLines
      header={
        <Header
          counter={state.phase === "ok" ? `(${plans.length})` : undefined}
          description="What each task's interval is and which vehicles it covers"
          actions={canEdit ? <Button onClick={onCreate} data-testid="pm-plan-create">New plan</Button> : undefined}
        >
          Maintenance plans
        </Header>
      }
      empty={
        state.phase === "unavailable"
          ? <Box data-testid="pm-plans-unavailable"><StatusIndicator type="stopped">Unavailable</StatusIndicator> {state.reason}</Box>
          : <SpaceBetween size="xs"><Box>This fleet has no maintenance plans yet.</Box></SpaceBetween>
      }
      pagination={<Pagination currentPageIndex={page} pagesCount={pages} onChange={({ detail }) => setPage(detail.currentPageIndex)} />}
    />
  );
};

export default PmPlanList;
