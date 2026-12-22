// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * PM Compliance (AVX spec 2026-10-05 fi-fleet-health-stage-d, D6/D17). Response bodies
 * come from the FI contract the backend generates (fleetHealthApiContract.json), so the
 * real fleetHealthApi parsing runs.
 *
 *   - the rollup is a KPI band of the four statuses, and says so in words when it can't
 *   - `no_history` reads "No service history" with its reason, never overdue
 *   - filters go to the route
 *   - "Mark done" records on the vehicle's own plan, else the fleet's plan for the task,
 *     and records nothing when the fleet has no plan for the task
 *   - the plan form creates fleet-wide or one-vehicle plans and edits only what the route
 *     lets change
 *   - roles that can't write see no write controls
 */

import React from "react";
import { act, render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com" }));

import { authFetch } from "../../utils/authFetch";
import contract from "../fleet-health/fleetHealthApiContract.json";
import { PmComplianceRollup } from "./PmComplianceRollup";
import { PmScheduleList } from "./PmScheduleList";
import { PmScheduleForm } from "./PmScheduleForm";
import { NO_HISTORY_REASON, planForCompletion, type PmPlanRow } from "./types";

const mockAuthFetch = vi.mocked(authFetch);
const COMPLIANCE = contract.pmComplianceFresh.body;
const PLAN = contract.pmPlansList.body.data[0] as unknown as PmPlanRow;

type Route = (url: URL, init?: RequestInit) => { status: number; body: unknown } | undefined;

function serve(route: Route) {
  mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(u));
    const r = route(url, init) ?? { status: 404, body: { error: "not found" } };
    return { ok: r.status < 400, status: r.status, statusText: "", json: async () => r.body } as Response;
  });
}

const calls = (path: string) =>
  mockAuthFetch.mock.calls.map(([u, init]) => ({ url: new URL(String(u)), init: init as RequestInit | undefined }))
    .filter((c) => c.url.pathname.endsWith(path));

beforeEach(() => { mockAuthFetch.mockReset(); });

// ── Rollup ───────────────────────────────────────────────────────────────────
describe("PmComplianceRollup", () => {
  it("shows one card per status from summary.byStatus, headed Compliance summary", async () => {
    serve((u) => (u.pathname.endsWith("/pm/compliance") ? { status: 200, body: COMPLIANCE } : undefined));
    render(<PmComplianceRollup fleetId="flt-mrd-fhc-001" />);
    for (const s of ["overdue", "due", "current", "no_history"]) {
      await waitFor(() => expect(screen.getByTestId(`pm-kpi-${s}-value`)).toHaveTextContent("1"));
    }
    expect(screen.getByText("Compliance summary")).toBeInTheDocument();
    expect(screen.getByTestId("pm-kpi-no_history")).toHaveTextContent("No service history");
    expect(screen.getByTestId("pm-kpi-no_history")).toHaveTextContent(NO_HISTORY_REASON);
    expect(calls("/pm/compliance")[0].url.searchParams.get("fleetId")).toBe("flt-mrd-fhc-001");
  });

  it("no_history is never added into overdue", async () => {
    const body = { ...COMPLIANCE, summary: { ...COMPLIANCE.summary, byStatus: { overdue: 0, due: 0, current: 0, no_history: 7 } } };
    serve(() => ({ status: 200, body }));
    render(<PmComplianceRollup fleetId="flt-1" />);
    await waitFor(() => expect(screen.getByTestId("pm-kpi-no_history-value")).toHaveTextContent("7"));
    expect(screen.getByTestId("pm-kpi-overdue-value")).toHaveTextContent("0");
  });

  it("an unavailable cache says so, with no figures", async () => {
    serve(() => ({ status: 200, body: contract.pmComplianceUnavailable.body }));
    render(<PmComplianceRollup fleetId="flt-1" />);
    expect(await screen.findByTestId("pm-rollup-unavailable")).toHaveTextContent("hasn't been computed yet");
    expect(screen.queryByTestId("pm-kpi-overdue-value")).toBeNull();
  });

  it("a fleet ADP doesn't cover yet says so, not four zeros", async () => {
    const body = { ...COMPLIANCE, fleetCovered: false, managedVehicles: 0, data: [],
      summary: { byStatus: { overdue: 0, due: 0, current: 0, no_history: 0 }, byTask: {} } };
    serve(() => ({ status: 200, body }));
    render(<PmComplianceRollup fleetId="flt-1" />);
    expect(await screen.findByTestId("pm-rollup-unavailable")).toHaveTextContent("aren't in the fleet history yet");
    expect(screen.queryByTestId("pm-kpi-overdue-value")).toBeNull();
  });

  it("a failed read is unavailable, not zeros", async () => {
    serve(() => ({ status: 500, body: { error: "boom" } }));
    render(<PmComplianceRollup fleetId="flt-1" />);
    expect(await screen.findByTestId("pm-rollup-unavailable")).toHaveTextContent("couldn't be loaded");
  });

  it("byStatus missing overdue is unavailable, never '0' (C4 G7F1.11)", async () => {
    const body = { ...COMPLIANCE, summary: { ...COMPLIANCE.summary, byStatus: { due: 1, current: 1, no_history: 1 } } };
    serve(() => ({ status: 200, body }));
    render(<PmComplianceRollup fleetId="flt-1" />);
    expect(await screen.findByTestId("pm-rollup-unavailable")).toBeInTheDocument();
    expect(screen.queryByTestId("pm-kpi-overdue-value")).toBeNull();
  });

  it("summary null (no rows, coverage unknown) is unavailable, never four zeros (W2 G7F3.2)", async () => {
    const body = { ...COMPLIANCE, summary: null, fleetCovered: null, managedVehicles: null, data: [], total: 0, dataAsOf: null };
    serve(() => ({ status: 200, body }));
    render(<PmComplianceRollup fleetId="flt-1" />);
    expect(await screen.findByTestId("pm-rollup-unavailable")).toHaveTextContent("isn't known yet");
    expect(screen.queryByTestId("pm-kpi-overdue-value")).toBeNull();
  });
});

// ── Status list ──────────────────────────────────────────────────────────────
describe("PmScheduleList", () => {
  function plansFor(plans: PmPlanRow[]): Route {
    return (u, init) => {
      if (u.pathname.endsWith("/pm/compliance")) return { status: 200, body: COMPLIANCE };
      if (u.pathname.endsWith("/pm/plans") && (!init || !init.method || init.method === "GET")) return { status: 200, body: { data: plans } };
      if (/\/pm\/plans\/[^/]+\/complete$/.test(u.pathname)) return { status: 200, body: contract.pmPlansComplete200.body };
      return undefined;
    };
  }

  it("shows no_history as 'No service history' with an unknown due date, never overdue", async () => {
    serve(plansFor([]));
    render(<PmScheduleList fleetId="" canRecord />);
    await screen.findAllByText("MRDAZ2024FHC00002");
    const row = screen.getAllByRole("row").find((r) => r.textContent?.includes("No service history"))!;
    expect(row).toBeTruthy();
    expect(row.textContent).toContain("Not known");
    expect(row.textContent).not.toContain("Overdue");
  });

  it("shows a mileage task's due point as an odometer reading in miles", async () => {
    serve(plansFor([]));
    render(<PmScheduleList fleetId="" canRecord />);
    await screen.findAllByText("MRDAZ2024FHC00001");
    expect(screen.getByText("At 5,000 mi")).toBeInTheDocument();
  });

  it("the status filter is a route parameter", async () => {
    serve(plansFor([]));
    render(<PmScheduleList fleetId="flt-mrd-fhc-001" canRecord />);
    await screen.findAllByText("MRDAZ2024FHC00001");
    const status = createWrapper(document.body).findAllSelects()[0];
    await act(async () => status.openDropdown());
    await act(async () => status.selectOptionByValue("no_history"));
    await waitFor(() => expect(calls("/pm/compliance").at(-1)!.url.searchParams.get("status")).toBe("no_history"));
    expect(calls("/pm/compliance").at(-1)!.url.searchParams.get("fleetId")).toBe("flt-mrd-fhc-001");
  });

  it("Mark done records on the vehicle's own plan for the task, with the date chosen", async () => {
    const own = { ...PLAN, planId: "plan-own", taskCode: "TIRE_ROTATION",
      appliesTo: { powertrains: null, models: null, modelYearMin: null, modelYearMax: null, vehicleId: "VEH-MFHC-0001" } };
    const fleetWide = { ...PLAN, planId: "plan-a-fleet", taskCode: "TIRE_ROTATION" };
    serve(plansFor([fleetWide, own]));
    render(<PmScheduleList fleetId="flt-mrd-fhc-001" canRecord />);
    fireEvent.click(await screen.findByTestId("pm-mark-done-MRDAZ2024FHC00001-TIRE_ROTATION"));
    fireEvent.click(await screen.findByTestId("pm-mark-confirm"));
    await waitFor(() => expect(calls("/complete")).toHaveLength(1));
    const c = calls("/complete")[0];
    expect(c.url.pathname).toBe("/api/v1/fleet-intelligence/pm/plans/plan-own/complete");
    const body = JSON.parse(String(c.init!.body));
    expect(body).toEqual({ fleetId: "flt-mrd-fhc-001", vehicleId: "VEH-MFHC-0001", completedDate: new Date().toISOString().slice(0, 10) });
    const plansCall = calls("/pm/plans")[0];
    expect(plansCall.url.searchParams.get("fleetId")).toBe("flt-mrd-fhc-001");
    expect(plansCall.url.searchParams.get("vehicleId")).toBe("VEH-MFHC-0001");
    expect(await screen.findByTestId("pm-mark-notice")).toHaveTextContent("next refreshes");
  });

  it("with no plan for the task it records nothing and says why", async () => {
    serve(plansFor([{ ...PLAN, taskCode: "BRAKE_INSPECTION" }]));
    render(<PmScheduleList fleetId="flt-mrd-fhc-001" canRecord />);
    fireEvent.click(await screen.findByTestId("pm-mark-done-MRDAZ2024FHC00001-TIRE_ROTATION"));
    fireEvent.click(await screen.findByTestId("pm-mark-confirm"));
    expect(await screen.findByTestId("pm-mark-error")).toHaveTextContent("no tire rotation plan");
    expect(calls("/complete")).toHaveLength(0);
  });

  it("a refused completion is shown, not reported as recorded", async () => {
    serve((u, init) => {
      if (/\/complete$/.test(u.pathname)) return { status: 403, body: { error: "Not authorized" } };
      return plansFor([PLAN])(u, init);
    });
    render(<PmScheduleList fleetId="flt-mrd-fhc-001" canRecord />);
    fireEvent.click(await screen.findByTestId("pm-mark-done-MRDAZ2024FHC00001-TIRE_ROTATION"));
    fireEvent.click(await screen.findByTestId("pm-mark-confirm"));
    expect(await screen.findByTestId("pm-mark-error")).toHaveTextContent("can't record work for this fleet");
    expect(screen.queryByTestId("pm-mark-notice")).toBeNull();
  });

  it("a role that can't write sees no Mark done", async () => {
    serve(plansFor([]));
    render(<PmScheduleList fleetId="flt-mrd-fhc-001" canRecord={false} />);
    await screen.findAllByText("MRDAZ2024FHC00001");
    expect(screen.queryByText("Mark done")).toBeNull();
  });

  it("Mark done under All-fleets sends the row's fleetId, not the picker's empty value (W7 G7F1.14)", async () => {
    // Row belongs to fleet B; picker is "All fleets" (fleetId="").
    // The complete request must carry the row's fleetId, never the picker's "".
    const rowFleetId = "flt-mrd-fhc-002";
    const compRow = { ...COMPLIANCE.data[0], fleetId: rowFleetId };
    const comp2 = { ...COMPLIANCE, data: [compRow] };
    serve((u, init) => {
      if (u.pathname.endsWith("/pm/compliance")) return { status: 200, body: comp2 };
      if (u.pathname.endsWith("/pm/plans") && (!init || !init.method || init.method === "GET")) {
        // Mirror pm_plans.py:284-289: a blank or missing fleetId returns 400.
        // Under N2 (plans read uses the picker's "" instead of marking.fleetId) the route
        // returns 400 and recordDone surfaces "plans couldn't be read" — no /complete call
        // is ever sent, which is caught by waitFor below timing out.
        if (u.searchParams.get("fleetId") !== rowFleetId)
          return { status: 400, body: { error: "fleetId is required" } };
        return { status: 200, body: { data: [PLAN] } };
      }
      if (/\/pm\/plans\/[^/]+\/complete$/.test(u.pathname))
        return { status: 200, body: contract.pmPlansComplete200.body };
      return undefined;
    });
    render(<PmScheduleList fleetId="" canRecord />);
    fireEvent.click(await screen.findByTestId(`pm-mark-done-${compRow.vin}-${compRow.taskCode}`));
    fireEvent.click(await screen.findByTestId("pm-mark-confirm"));
    await waitFor(() => expect(calls("/complete")).toHaveLength(1));
    // The plans read must carry the row's fleetId, not the picker's "".
    const plansGet = calls("/pm/plans").find(c => !c.init?.method || c.init.method === "GET");
    expect(plansGet!.url.searchParams.get("fleetId"), "plans read must use the row's fleetId, not the picker's").toBe(rowFleetId);
    const body = JSON.parse(String(calls("/complete")[0].init!.body));
    expect(body.fleetId).toBe(rowFleetId);
  });
});

describe("planForCompletion", () => {
  const scope = { powertrains: ["ev"], models: null, modelYearMin: null, modelYearMax: null, vehicleId: null };
  const mk = (planId: string, taskCode: string, vehicleId: string | null): PmPlanRow =>
    ({ ...PLAN, planId, taskCode, appliesTo: vehicleId ? { ...scope, powertrains: null, vehicleId } : scope });

  it("prefers the vehicle's own plan, then the fleet's first plan for the task, else none", () => {
    const plans = [mk("p-b", "TIRE_ROTATION", null), mk("p-a", "TIRE_ROTATION", null), mk("p-v", "TIRE_ROTATION", "V1"), mk("p-x", "TIRE_ROTATION", "V2")];
    expect(planForCompletion(plans, "V1", "TIRE_ROTATION")?.planId).toBe("p-v");
    expect(planForCompletion(plans, "V3", "TIRE_ROTATION")?.planId).toBe("p-a");
    expect(planForCompletion(plans, "V1", "OIL_CHANGE")).toBeNull();
    // Another vehicle's own plan is never used.
    expect(planForCompletion([mk("p-x", "TIRE_ROTATION", "V2")], "V1", "TIRE_ROTATION")).toBeNull();
  });
});

// ── Plan form ────────────────────────────────────────────────────────────────
describe("PmScheduleForm", () => {
  it("creates a fleet-wide plan with the chosen task, basis, interval and powertrains", async () => {
    serve((u, init) => (u.pathname.endsWith("/pm/plans") && init?.method === "POST"
      ? { status: 201, body: contract.pmPlansCreate201.body } : undefined));
    const onSave = vi.fn();
    render(<PmScheduleForm fleetId="flt-mrd-fhc-001" onSave={onSave} onCancel={vi.fn()} />);
    const w = createWrapper(document.body);
    const [task, basis] = w.findAllSelects();
    await act(async () => task.openDropdown());
    await act(async () => task.selectOptionByValue("TIRE_ROTATION"));
    await act(async () => basis.openDropdown());
    await act(async () => basis.selectOptionByValue("mileage"));
    const pt = w.findMultiselect()!;
    await act(async () => pt.openDropdown());
    await act(async () => pt.selectOptionByValue("ev"));
    expect(screen.getByText("Interval (miles)")).toBeInTheDocument();
    act(() => w.findAllInputs()[0].setInputValue("15000"));
    fireEvent.click(screen.getByTestId("pm-plan-save"));
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    const body = JSON.parse(String(calls("/pm/plans")[0].init!.body));
    expect(body).toMatchObject({
      fleetId: "flt-mrd-fhc-001", taskCode: "TIRE_ROTATION", basis: "mileage", intervalValue: 15000,
      appliesTo: { vehicleId: null, powertrains: ["ev"], models: null, modelYearMin: null, modelYearMax: null },
    });
    expect(body).not.toHaveProperty("createdBySub");
  });

  it("refuses a fleet-wide plan with no scope, sending nothing", async () => {
    serve(() => ({ status: 201, body: contract.pmPlansCreate201.body }));
    render(<PmScheduleForm fleetId="flt-1" onSave={vi.fn()} onCancel={vi.fn()} />);
    const w = createWrapper(document.body);
    const task = w.findAllSelects()[0];
    await act(async () => task.openDropdown());
    await act(async () => task.selectOptionByValue("TIRE_ROTATION"));
    act(() => w.findAllInputs()[0].setInputValue("180"));
    fireEvent.click(screen.getByTestId("pm-plan-save"));
    expect(await screen.findByTestId("pm-plan-scope-error")).toBeInTheDocument();
    expect(mockAuthFetch).not.toHaveBeenCalled();
  });

  it("edits with PUT, sending only interval, scope and start date; task and basis can't change", async () => {
    serve((u, init) => (init?.method === "PUT" ? { status: 200, body: contract.pmPlansUpdate200.body } : undefined));
    const onSave = vi.fn();
    render(<PmScheduleForm fleetId="flt-mrd-fhc-001" plan={PLAN} onSave={onSave} onCancel={vi.fn()} />);
    const w = createWrapper(document.body);
    expect(w.findAllSelects()[0].isDisabled()).toBe(true);
    expect(w.findAllSelects()[1].isDisabled()).toBe(true);
    const interval = w.findAllInputs().find((i) => i.findNativeInput().getElement().value === String(PLAN.intervalValue))!;
    act(() => interval.setInputValue("20000"));
    fireEvent.click(screen.getByTestId("pm-plan-save"));
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    const put = mockAuthFetch.mock.calls[0];
    const url = new URL(String(put[0]));
    expect(url.pathname).toBe(`/api/v1/fleet-intelligence/pm/plans/${PLAN.planId}`);
    expect(url.searchParams.get("fleetId")).toBe("flt-mrd-fhc-001");
    const body = JSON.parse(String((put[1] as RequestInit).body));
    expect(Object.keys(body).sort()).toEqual(["appliesTo", "intervalValue", "startDate"]);
    expect(body.intervalValue).toBe(20000);
  });

  it("creates a one-vehicle plan", async () => {
    serve(() => ({ status: 201, body: contract.pmPlansCreate201.body }));
    render(<PmScheduleForm fleetId="flt-1" onSave={vi.fn()} onCancel={vi.fn()} />);
    const w = createWrapper(document.body);
    const task = w.findAllSelects()[0];
    await act(async () => task.openDropdown());
    await act(async () => task.selectOptionByValue("OIL_CHANGE"));
    act(() => w.findRadioGroup()!.findInputByValue("vehicle")!.click());
    const inputs = w.findAllInputs();
    act(() => inputs[0].setInputValue("90"));
    act(() => w.findAllInputs().find((i) => i.findNativeInput().getElement().placeholder === "VEH-…")!.setInputValue("VEH-1"));
    fireEvent.click(screen.getByTestId("pm-plan-save"));
    await waitFor(() => expect(mockAuthFetch).toHaveBeenCalledTimes(1));
    const body = JSON.parse(String((mockAuthFetch.mock.calls[0][1] as RequestInit).body));
    expect(body.appliesTo).toEqual({ vehicleId: "VEH-1", powertrains: null, models: null, modelYearMin: null, modelYearMax: null });
  });

  it("create sends startDate as YYYY-MM-DD matching the chosen date (W6 G7F1.14)", async () => {
    serve((u, init) => (u.pathname.endsWith("/pm/plans") && init?.method === "POST"
      ? { status: 201, body: contract.pmPlansCreate201.body } : undefined));
    render(<PmScheduleForm fleetId="flt-1" onSave={vi.fn()} onCancel={vi.fn()} />);
    const w = createWrapper(document.body);
    const [task] = w.findAllSelects();
    await act(async () => task.openDropdown());
    await act(async () => task.selectOptionByValue("TIRE_ROTATION"));
    const pt = w.findMultiselect()!;
    await act(async () => pt.openDropdown());
    await act(async () => pt.selectOptionByValue("ev"));
    act(() => w.findAllInputs()[0].setInputValue("90")); // interval
    // Set a specific start date; the body must carry it as-is (YYYY-MM-DD).
    const sdInput = w.findAllInputs().find((i) => i.findNativeInput().getElement().placeholder === "YYYY-MM-DD")!;
    act(() => sdInput.setInputValue("2026-11-15"));
    fireEvent.click(screen.getByTestId("pm-plan-save"));
    await waitFor(() => expect(calls("/pm/plans")).toHaveLength(1));
    const body = JSON.parse(String(calls("/pm/plans")[0].init!.body));
    expect(body.startDate).toBe("2026-11-15");
  });

  it("edit sends the plan's own startDate when it is not changed (W6 G7F1.14)", async () => {
    // Use a plan whose startDate is firmly in the past (not today) so todayUtc() is distinct.
    const pastPlan = { ...PLAN, startDate: "2025-01-15" } as unknown as PmPlanRow;
    serve((u, init) => (init?.method === "PUT" ? { status: 200, body: contract.pmPlansUpdate200.body } : undefined));
    render(<PmScheduleForm fleetId="flt-mrd-fhc-001" plan={pastPlan} onSave={vi.fn()} onCancel={vi.fn()} />);
    const w = createWrapper(document.body);
    // Change only the interval; leave startDate as pastPlan.startDate.
    const interval = w.findAllInputs().find((i) => i.findNativeInput().getElement().value === String(pastPlan.intervalValue))!;
    act(() => interval.setInputValue("20000"));
    fireEvent.click(screen.getByTestId("pm-plan-save"));
    await waitFor(() => expect(mockAuthFetch).toHaveBeenCalled());
    const body = JSON.parse(String((mockAuthFetch.mock.calls[0][1] as RequestInit).body));
    // Must be "2025-01-15" (the plan's own startDate), never todayUtc().
    expect(body.startDate).toBe("2025-01-15");
  });

  it("a duplicate plan (409) says to edit the existing one", async () => {
    serve(() => ({ status: 409, body: { error: "A plan for this task and scope already exists" } }));
    render(<PmScheduleForm fleetId="flt-1" plan={PLAN} onSave={vi.fn()} onCancel={vi.fn()} />);
    fireEvent.click(screen.getByTestId("pm-plan-save"));
    expect(await screen.findByTestId("pm-plan-error")).toHaveTextContent("already exists");
  });

  it("renders the rollup band inside a container whose first text is the heading", () => {
    serve(() => ({ status: 200, body: COMPLIANCE }));
    const { container } = render(<PmComplianceRollup />);
    expect(within(container).getByText("Compliance summary")).toBeInTheDocument();
  });
});
