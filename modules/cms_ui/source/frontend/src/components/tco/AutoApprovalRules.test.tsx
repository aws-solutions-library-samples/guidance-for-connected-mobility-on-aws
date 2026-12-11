// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// The auto-approval rules screen (AVX spec 2026-10-02-fi-action-queue-stage-a, Group 5 T5.3):
// rules are created switched off, the kinds that can never be auto-approved are listed with
// their guardrails, read-only callers get no controls, an unreadable rules table is never shown
// as "no rules", and "All my fleets" asks for one fleet.

import React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { beforeEach, describe, expect, it, vi, type Mock } from "vitest";

vi.mock("../fleet-intelligence/action-queue/actionQueueApi", () => ({
  fetchRules: vi.fn(),
  putRule: vi.fn(),
  deleteRule: vi.fn(),
  QueueApiError: class QueueApiError extends Error {
    constructor(readonly status: number, readonly code: string, readonly body: Record<string, unknown> = {}) {
      super(code);
    }
  },
}));
vi.mock("../fleet-filter/FleetFilter", () => ({ useFleetFilter: vi.fn(() => ({ selectedFleetId: "FLEET-MRD-A" })) }));
vi.mock("../../auth/useUserRole", () => ({ useUserRole: vi.fn() }));

import { deleteRule, fetchRules, putRule, QueueApiError, type RulesResponse } from "../fleet-intelligence/action-queue/actionQueueApi";
import { useFleetFilter } from "../fleet-filter/FleetFilter";
import { useUserRole } from "../../auth/useUserRole";
import { ALL_FLEETS_ID } from "../fleet-picker/useFleetSelection";
import AutoApprovalRules from "./AutoApprovalRules";

const OPERATOR = { isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true };
const VIEWER = { isAdmin: false, isOperator: false, isViewer: true, isGuest: false, canWrite: false };

const rules = (over: Partial<RulesResponse> = {}): RulesResponse => ({
  fleetId: "FLEET-MRD-A",
  checkedAt: "2026-10-03T15:00:00Z",
  rulesState: "empty",
  rules: [],
  ruleableKinds: ["acknowledge_only"],
  neverAutoApproved: [
    { actionKind: "exempt_recall", guardrail: "G1", reason: "A safety recall is never auto-exempted." },
    { actionKind: "ground_vehicle", guardrail: "G2", reason: "Grounding a vehicle needs a fleet operator." },
    { actionKind: "book_recall_service", guardrail: null, reason: "Booking recall service needs a fleet operator." },
  ],
  evaluator: { agentId: "agent-fi-evaluator", label: "Auto-approval evaluator", state: "ran",
    lastRanAt: "2026-10-03T14:03:25Z", stale: false, components: [] },
  ...over,
});

const ONE_RULE = { fleetId: "FLEET-MRD-A", ruleId: "rule-acknowledge_only", actionKind: "acknowledge_only",
  enabled: false, limit: null, updatedAt: "2026-10-03T14:00:00Z" };

beforeEach(() => {
  vi.clearAllMocks();
  (useUserRole as Mock).mockReturnValue(OPERATOR);
  (useFleetFilter as Mock).mockReturnValue({ selectedFleetId: "FLEET-MRD-A" });
});

describe("AutoApprovalRules", () => {
  it("creates a rule with the kind only, never switched on", async () => {
    (fetchRules as Mock).mockResolvedValue(rules());
    (putRule as Mock).mockResolvedValueOnce(ONE_RULE);
    render(<AutoApprovalRules />);
    await screen.findByText(/Can never be auto-approved/);
    const select = createWrapper(document.body).findSelect()!;
    await act(async () => select.openDropdown());
    expect((select.findDropdown().findOptions() ?? []).map((o) => o.getElement().textContent)).toEqual(["Acknowledge"]);
    await act(async () => select.selectOption(1));
    fireEvent.click(screen.getByRole("button", { name: /Add rule \(starts disabled\)/ }));
    await waitFor(() => expect(putRule).toHaveBeenCalledTimes(1));
    const [fleet, ruleId, change] = (putRule as Mock).mock.calls[0];
    expect(fleet).toBe("FLEET-MRD-A");
    expect(ruleId).toMatch(/^[A-Za-z0-9._:-]+$/);
    expect(change).toEqual({ actionKind: "acknowledge_only" });
  });

  it("lists the kinds that can never be auto-approved, with their guardrails", async () => {
    (fetchRules as Mock).mockResolvedValue(rules());
    const { container } = render(<AutoApprovalRules />);
    await screen.findByText(/Can never be auto-approved/);
    expect(container.textContent).toContain("Exempt from a recall (G1)");
    expect(container.textContent).toContain("Ground the vehicle (G2)");
    expect(container.textContent).toContain("Book recall service — Booking recall service needs a fleet operator.");
  });

  it("switching a rule on is its own request", async () => {
    (fetchRules as Mock).mockResolvedValue(rules({ rulesState: "data", rules: [ONE_RULE] }));
    (putRule as Mock).mockResolvedValueOnce({ ...ONE_RULE, enabled: true });
    render(<AutoApprovalRules />);
    await screen.findByText("Disabled");
    await act(async () => createWrapper(document.body).findToggle()!.findNativeInput().click());
    await waitFor(() => expect(putRule).toHaveBeenCalledWith("FLEET-MRD-A", "rule-acknowledge_only", { enabled: true }));
  });

  it("read-only callers see the rules but no controls", async () => {
    (useUserRole as Mock).mockReturnValue(VIEWER);
    (fetchRules as Mock).mockResolvedValue(rules({ rulesState: "data", rules: [ONE_RULE] }));
    render(<AutoApprovalRules />);
    await screen.findByText("Acknowledge");
    expect(screen.queryByRole("button", { name: /Add rule/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Delete rule" })).toBeNull();
    expect(createWrapper(document.body).findToggle()).toBeNull();
    expect(screen.getByText("Disabled")).toBeTruthy();
  });

  it.each([
    ["a platform-admin who is also a fleet-viewer (server: read-only)", { isAdmin: true, isOperator: false, isViewer: true, isGuest: false, canWrite: true }],
    ["a product-engineer with no operator group", { isAdmin: false, isOperator: false, isViewer: false, isGuest: false, canWrite: true }],
  ])("%s sees no rule controls", async (_label, role) => {
    (useUserRole as Mock).mockReturnValue(role);
    (fetchRules as Mock).mockResolvedValue(rules({ rulesState: "data", rules: [ONE_RULE] }));
    render(<AutoApprovalRules />);
    await screen.findByText("Acknowledge");
    expect(screen.queryByRole("button", { name: /Add rule/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Delete rule" })).toBeNull();
    expect(createWrapper(document.body).findToggle()).toBeNull();
  });

  it("an unreadable rules table is never shown as 'no rules'", async () => {
    (fetchRules as Mock).mockResolvedValue(rules({ rulesState: "unavailable", reason: "rules_unreadable" }));
    render(<AutoApprovalRules />);
    const el = await screen.findByTestId("rules-unavailable");
    expect(el.textContent).toBe("The rules couldn't be read.");
    expect(screen.queryByText(/No rules yet/)).toBeNull();
  });

  it("'All my fleets' asks for one fleet and reads nothing", async () => {
    (useFleetFilter as Mock).mockReturnValue({ selectedFleetId: ALL_FLEETS_ID });
    render(<AutoApprovalRules />);
    expect(screen.getByTestId("rules-select-fleet")).toBeTruthy();
    expect(fetchRules).not.toHaveBeenCalled();
  });

  it("book_fleet_service rule shows the rebook label and one-line description", async () => {
    const bfsRule = {
      fleetId: "FLEET-MRD-A", ruleId: "rule-book_fleet_service", actionKind: "book_fleet_service",
      enabled: false, limit: null, updatedAt: "2026-10-03T14:00:00Z",
    };
    (fetchRules as Mock).mockResolvedValue(rules({ rulesState: "data", rules: [bfsRule], ruleableKinds: [] }));
    const { container } = render(<AutoApprovalRules />);
    await screen.findByText("Rebook service after a dealer cancels (grounded cars only)");
    expect(container.textContent).toContain(
      "Approves the new booking only when the fleet's previous booking for the same work was cancelled by the dealer and the car is still grounded. A first booking always needs a fleet operator.",
    );
  });

  it("book_fleet_service appears in the 'add rule' dropdown with its rebook label", async () => {
    (fetchRules as Mock).mockResolvedValue(
      rules({ ruleableKinds: ["acknowledge_only", "book_fleet_service"] }),
    );
    render(<AutoApprovalRules />);
    await screen.findByText(/Can never be auto-approved/);
    const select = createWrapper(document.body).findSelect()!;
    await act(async () => select.openDropdown());
    const opts = (select.findDropdown().findOptions() ?? []).map((o) => o.getElement().textContent);
    expect(opts).toContain("Acknowledge");
    expect(opts).toContain("Rebook service after a dealer cancels (grounded cars only)");
  });

  it("says when the evaluator last ran, and that an old time is not a fault", async () => {
    (fetchRules as Mock).mockResolvedValue(rules());
    render(<AutoApprovalRules />);
    const el = await screen.findByTestId("rules-evaluator");
    expect(el.textContent).toMatch(/Auto-approval evaluator last ran .* an old time is not a fault/);
  });

  it("a refused change shows a sentence, not the raw code", async () => {
    (fetchRules as Mock).mockResolvedValue(rules({ rulesState: "data", rules: [ONE_RULE] }));
    (deleteRule as Mock).mockRejectedValueOnce(new QueueApiError(403, "insufficient_scope"));
    const { container } = render(<AutoApprovalRules />);
    fireEvent.click(await screen.findByRole("button", { name: "Delete rule" }));
    await screen.findByText(/can't change this fleet's rules/);
    expect(container.textContent).not.toContain("insufficient_scope");
  });
});

// ─── T2.6: toggle disabled while in flight ───────────────────────────────────
// The toggle carries `disabled={toggling !== null}`, so while a putRule request
// is unresolved the toggle must be disabled; it re-enables after the request settles.

function getToggleInput(): HTMLInputElement {
  return createWrapper(document.body).findToggle()!.findNativeInput().getElement() as HTMLInputElement;
}

describe("AutoApprovalRules — T2.6: toggle disabled while in flight", () => {
  it("toggle is disabled while its request is unresolved and enabled after it settles", async () => {
    (fetchRules as Mock).mockResolvedValue(rules({ rulesState: "data", rules: [ONE_RULE] }));

    // putRule returns a promise we control so the request never resolves during the check.
    let doReject!: (e: Error) => void;
    const pendingToggle = new Promise<typeof ONE_RULE>((_res, rej) => {
      doReject = rej;
    });
    (putRule as Mock).mockReturnValueOnce(pendingToggle);

    render(<AutoApprovalRules />);
    await screen.findByText("Disabled");

    // Before clicking: toggle is not disabled.
    expect(getToggleInput().disabled).toBe(false);

    // Click via the DOM `.click()` method (as the other tests in this file do) wrapped
    // in `act` so React flushes the synchronous setToggling(rule.ruleId) state update.
    await act(async () => {
      createWrapper(document.body).findToggle()!.findNativeInput().click();
    });

    // setToggling(rule.ruleId) has been committed; putRule is still pending.
    // With disabled={toggling !== null} this must be true now.
    expect(getToggleInput().disabled).toBe(true);

    // Settle with an error: setToggling(null) is called in `finally`.
    (fetchRules as Mock).mockResolvedValueOnce(rules({ rulesState: "data", rules: [ONE_RULE] }));
    await act(async () => {
      doReject(new Error("network error"));
    });

    await waitFor(() => expect(getToggleInput().disabled).toBe(false));
  });
});
