// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Per-vehicle PM status (AVX spec 2026-10-05 fi-fleet-health-stage-d, D6/D17): one row per
 * vehicle and task from `GET /pm/compliance`, filtered and paged by the route.
 * `no_history` reads "No service history" with its reason, never as overdue.
 * "Mark done" records an operator completion on the plan for that task
 * (`POST /pm/plans/{planId}/complete`); the completion reaches the status once the health
 * cache next refreshes, which the confirmation says.
 */

import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  Alert, Box, Button, DatePicker, FormField, Header, Link, Modal, Pagination, Select,
  SpaceBetween, StatusIndicator, Table,
} from "@cloudscape-design/components";
import type { TableProps } from "@cloudscape-design/components";
import {
  completePmPlan, fetchPmCompliance, fetchPmPlans, NOT_IN_FLEET_HISTORY, unavailableSentence,
} from "../fleet-health/fleetHealthApi";
import { formatMiles } from "../../utils/units";
import {
  DONE_SOURCE_LABELS, NO_HISTORY_REASON, PM_STATUS_LABELS, PM_STATUSES, PM_TASK_CODES,
  planForCompletion, taskLabel, todayUtc, type PmComplianceRow, type PmStatus,
} from "./types";

const PAGE_SIZE = 25;

type LoadState =
  | { phase: "loading" }
  | { phase: "ok"; rows: PmComplianceRow[]; nextToken: string | null; total: number; notInHistory: boolean }
  | { phase: "unavailable"; reason: string };

const STATUS_TYPE: Record<PmStatus, "error" | "warning" | "success" | "info"> = {
  overdue: "error", due: "warning", current: "success", no_history: "info",
};

const STATUS_OPTIONS = [{ value: "", label: "All statuses" }, ...PM_STATUSES.map((s) => ({ value: s, label: PM_STATUS_LABELS[s] }))];
const TASK_OPTIONS = [{ value: "", label: "All tasks" }, ...PM_TASK_CODES.map((t) => ({ value: t, label: taskLabel(t) }))];

function fmtDate(d: string | null | undefined): string {
  if (!d) return "—";
  const ms = Date.parse(d);
  return Number.isFinite(ms)
    ? new Date(ms).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric", timeZone: "UTC" })
    : d;
}

export interface PmScheduleListProps {
  /** The selected fleet; "" reads every fleet the caller can see. */
  fleetId: string;
  /** Fleet operators and platform admins may record completions. */
  canRecord: boolean;
}

export const PmScheduleList: React.FC<PmScheduleListProps> = ({ fleetId, canRecord }) => {
  const [state, setState] = useState<LoadState>({ phase: "loading" });
  const [pageIndex, setPageIndex] = useState(1);
  const pageTokens = useRef<(string | null)[]>([null]);
  const [status, setStatus] = useState("");
  const [task, setTask] = useState("");
  const [marking, setMarking] = useState<PmComplianceRow | null>(null);
  const [doneOn, setDoneOn] = useState(todayUtc());
  const [saving, setSaving] = useState(false);
  const [markError, setMarkError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const load = useCallback(async (page: number, token: string | null) => {
    setState({ phase: "loading" });
    const r = await fetchPmCompliance({
      fleetId,
      ...(status ? { status } : {}),
      ...(task ? { taskCode: task } : {}),
      ...(token ? { pageToken: token } : {}),
      limit: PAGE_SIZE,
    });
    if (r.kind === "unavailable") { setState({ phase: "unavailable", reason: unavailableSentence(r.reason, r.lastComputedAt) }); return; }
    if (r.kind === "error") {
      setState({ phase: "unavailable", reason: r.status === 403 ? "Your account can't see this fleet's service status." : "Service status couldn't be loaded." });
      return;
    }
    const next = r.nextPageToken ?? null;
    pageTokens.current[page] = next;
    setState({ phase: "ok", rows: r.data, nextToken: next, total: r.total, notInHistory: r.fleetCovered === false });
  }, [fleetId, status, task]);

  useEffect(() => {
    setPageIndex(1);
    pageTokens.current = [null];
    void load(1, null);
  }, [load]);

  const handlePage = (idx: number) => {
    setPageIndex(idx);
    void load(idx, pageTokens.current[idx - 1] ?? null);
  };

  const openMark = (row: PmComplianceRow) => {
    setMarking(row);
    setDoneOn(todayUtc());
    setMarkError(null);
  };

  const recordDone = async () => {
    if (!marking) return;
    setSaving(true);
    setMarkError(null);
    const plans = await fetchPmPlans(marking.fleetId, marking.vehicleId);
    if (plans.kind !== "ok") {
      setSaving(false);
      setMarkError("This fleet's plans couldn't be read, so nothing was recorded.");
      return;
    }
    const plan = planForCompletion(plans.data, marking.vehicleId, marking.taskCode);
    if (!plan) {
      setSaving(false);
      setMarkError(`This fleet has no ${taskLabel(marking.taskCode).toLowerCase()} plan, so there is nothing to record against. Add a plan first.`);
      return;
    }
    const res = await completePmPlan(plan.planId, {
      fleetId: marking.fleetId, vehicleId: marking.vehicleId, completedDate: doneOn,
    });
    setSaving(false);
    if (!res.ok) {
      setMarkError(res.status === 403
        ? "Your account can't record work for this fleet."
        : `Nothing was recorded: ${res.message}`);
      return;
    }
    setNotice(`Recorded ${taskLabel(marking.taskCode).toLowerCase()} on ${marking.vin} for ${fmtDate(doneOn)}. `
      + "The status changes once the service data next refreshes.");
    setMarking(null);
  };

  const columns: TableProps.ColumnDefinition<PmComplianceRow>[] = [
    {
      id: "vin", header: "VIN", minWidth: 170,
      cell: (r) => r.vehicleId
        ? <Link href={`/vehicles/management/${encodeURIComponent(r.vehicleId)}`}>{r.vin}</Link>
        : r.vin,
    },
    { id: "task", header: "Task", cell: (r) => taskLabel(r.taskCode), minWidth: 140 },
    {
      id: "status", header: "Status", minWidth: 150,
      cell: (r) => {
        const s = r.status as PmStatus;
        const label = PM_STATUS_LABELS[s] ?? r.status;
        return (
          <span title={s === "no_history" ? NO_HISTORY_REASON : undefined}>
            <StatusIndicator type={STATUS_TYPE[s] ?? "info"}>{label}</StatusIndicator>
          </span>
        );
      },
    },
    {
      id: "lastDone", header: "Last done", minWidth: 150,
      cell: (r) => r.lastDoneDate
        ? `${fmtDate(r.lastDoneDate)}${r.lastDoneSource ? ` · ${DONE_SOURCE_LABELS[r.lastDoneSource] ?? r.lastDoneSource}` : ""}`
        : "—",
    },
    {
      id: "nextDue", header: "Next due", minWidth: 130,
      cell: (r) => {
        if (r.status === "no_history") return "Not known";
        if (r.nextDueDate) return fmtDate(r.nextDueDate);
        // nextDueMiles is the odometer reading the task is due at, in miles (ADP
        // pm_vehicle_status: last completion odometer + interval).
        if (r.nextDueMiles != null) return `At ${formatMiles(r.nextDueMiles)}`;
        return "—";
      },
    },
    ...(canRecord ? [{
      id: "actions", header: "", minWidth: 110,
      cell: (r: PmComplianceRow) => (
        <Button variant="inline-link" onClick={() => openMark(r)} data-testid={`pm-mark-done-${r.vin}-${r.taskCode}`}>
          Mark done
        </Button>
      ),
    }] : []),
  ];

  const hasNext = state.phase === "ok" && state.nextToken !== null;
  const knownPages = pageTokens.current.length;
  const rows = state.phase === "ok" ? state.rows : [];

  return (
    <SpaceBetween size="m">
      {notice && (
        <Alert type="success" dismissible onDismiss={() => setNotice(null)} data-testid="pm-mark-notice">{notice}</Alert>
      )}
      {state.phase === "ok" && state.notInHistory && (
        <Alert type="info" data-testid="pm-not-in-history">{NOT_IN_FLEET_HISTORY}</Alert>
      )}
      <Table
        loading={state.phase === "loading"}
        loadingText="Loading service status…"
        items={rows}
        columnDefinitions={columns}
        trackBy={(r) => `${r.vin}|${r.taskCode}`}
        wrapLines
        header={
          <Header counter={state.phase === "ok" ? `(${state.total})` : undefined}
            description="Each vehicle's preventive maintenance tasks and when they come due">
            Service status
          </Header>
        }
        filter={
          <SpaceBetween direction="horizontal" size="s">
            <Select
              selectedOption={STATUS_OPTIONS.find((o) => o.value === status) ?? STATUS_OPTIONS[0]}
              onChange={({ detail }) => setStatus(detail.selectedOption.value ?? "")}
              options={STATUS_OPTIONS}
            />
            <Select
              selectedOption={TASK_OPTIONS.find((o) => o.value === task) ?? TASK_OPTIONS[0]}
              onChange={({ detail }) => setTask(detail.selectedOption.value ?? "")}
              options={TASK_OPTIONS}
            />
          </SpaceBetween>
        }
        empty={
          state.phase === "unavailable" ? (
            <Box data-testid="pm-list-unavailable"><StatusIndicator type="stopped">Unavailable</StatusIndicator> {state.reason}</Box>
          ) : state.phase === "ok" && state.notInHistory ? (
            <Box>No service history for this fleet yet.</Box>
          ) : (
            <Box>No vehicles match your filters.</Box>
          )
        }
        pagination={
          <Pagination
            currentPageIndex={pageIndex}
            pagesCount={hasNext ? Math.max(knownPages, pageIndex + 1) : Math.max(pageIndex, knownPages - 1)}
            openEnd={hasNext}
            onChange={({ detail }) => handlePage(detail.currentPageIndex)}
          />
        }
      />
      <Modal
        visible={marking !== null}
        onDismiss={() => setMarking(null)}
        header={marking ? `Mark ${taskLabel(marking.taskCode).toLowerCase()} done` : ""}
        footer={
          <Box float="right">
            <SpaceBetween direction="horizontal" size="xs">
              <Button variant="link" onClick={() => setMarking(null)}>Cancel</Button>
              <Button variant="primary" loading={saving} disabled={!doneOn}
                onClick={() => void recordDone()} data-testid="pm-mark-confirm">
                Record
              </Button>
            </SpaceBetween>
          </Box>
        }
      >
        {marking && (
          <SpaceBetween size="s">
            <Box>{marking.vin}</Box>
            <FormField label="Date done (UTC)">
              <DatePicker
                value={doneOn}
                onChange={({ detail }) => setDoneOn(detail.value)}
                isDateEnabled={(d) => d.toISOString().slice(0, 10) <= todayUtc()}
                placeholder="YYYY/MM/DD"
              />
            </FormField>
            {markError && <Alert type="error" data-testid="pm-mark-error">{markError}</Alert>}
          </SpaceBetween>
        )}
      </Modal>
    </SpaceBetween>
  );
};

export default PmScheduleList;
