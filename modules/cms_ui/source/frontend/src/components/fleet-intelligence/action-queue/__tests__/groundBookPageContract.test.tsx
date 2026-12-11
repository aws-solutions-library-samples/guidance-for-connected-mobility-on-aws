// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec 2026-11-02-fi-ground-book-return Fix Group 6-1 F4 (review cycle 1 frontend W6): the panel's
// ground-and-book path driven by main_api's own answers. `../groundBookPageContract.json` is written
// by main_api `test_fi_ground_book_page_contract.py` (regenerate there); nothing here is hand-built.
// actionQueueApi is real (its shape checks run); only authFetch and the API base are mocked.

import { readFileSync } from "fs";
import { resolve } from "path";
import React from "react";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com" }));
vi.mock("../../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({ selectedFleetId: "FLEET-A", setSelectedFleetId: vi.fn() })),
}));
vi.mock("../../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({ isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true })),
}));
vi.mock("../../../tco/AutoApprovalRules", () => ({ default: () => <div data-testid="rules-stub" /> }));
vi.mock("../../../../hooks/useDealerOptions", () => ({
  useDealerOptions: () => ({ options: [], status: "ready" as const, error: undefined }),
  dealerPlaceholder: () => "Choose a service centre…",
}));

import { authFetch } from "../../../../utils/authFetch";
import ActionQueuePanel from "../ActionQueuePanel";
import { bookingNotMadeSentence } from "../labels";

type Answer = Record<string, unknown>;
const CONTRACT = JSON.parse(readFileSync(resolve(__dirname, "../groundBookPageContract.json"), "utf8")) as {
  page: { single: Answer; group: Answer; lone_no_dealer: Answer; bookings: Answer; paired_booking_group: Answer };
  approve: Record<string, Answer>;
  errors: Record<string, { status: number; body: Answer }>;
};

const mockFetch = vi.mocked(authFetch);
const json = (body: unknown) =>
  new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });

let posted: Record<string, unknown>;
let postCount: Record<string, number>;
/** Approves answered with the contract's `errors[failFor[id]]` (main_api's own error answer). */
let failFor: Record<string, string>;

/** Serve `page` for every queue read, and the contract's approve answer (by `answerFor[id]` or id). */
function serve(page: Answer, answerFor: Record<string, string> = {}) {
  posted = {};
  postCount = {};
  failFor = {};
  mockFetch.mockReset();
  mockFetch.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    const m = String(input).match(/\/actions\/([^/?]+)\/approve/);
    if (!m) return json(page);
    const id = decodeURIComponent(m[1]);
    posted[id] = init?.body ? JSON.parse(String(init.body)) : {};
    postCount[id] = (postCount[id] ?? 0) + 1;
    if (failFor[id]) {
      const e = CONTRACT.errors[failFor[id]];
      return new Response(JSON.stringify(e.body), { status: e.status, headers: { "Content-Type": "application/json" } });
    }
    return json(CONTRACT.approve[answerFor[id] ?? id]);
  });
}

/** G2 W4: the booking's own row reads decided once ground-and-book made it: no Approve, not waiting. */
function expectBookingRowDecided(headline: string) {
  const row = screen.getByText(headline).closest("tr") as HTMLElement;
  expect(within(row).queryByRole("button", { name: /^approve$/i })).toBeNull();
  expect(within(row).queryByRole("button", { name: /decline/i })).toBeNull();
  expect(row.textContent).not.toMatch(/Waiting for a decision/);
}

const DEALER = "DLR-WEST-01";

async function approveSingle(headline: string) {
  const cell = await screen.findByText(headline, {}, { timeout: 3000 });
  const row = cell.closest("tr") as HTMLElement;
  fireEvent.click(within(row).getByRole("button", { name: /^approve$/i }));
  return screen.findByRole("dialog", {}, { timeout: 2000 });
}

beforeEach(() => vi.clearAllMocks());

describe("panel ground-and-book over main_api's view=page and approve answers", () => {
  it("single grounding: states the dealer, sends bookService, shows the booking beside the grounding's outcome", async () => {
    serve(CONTRACT.page.single);
    render(<ActionQueuePanel features={["fleet-health"]} />);
    const dialog = await approveSingle("GND-001 headline");
    expect(dialog.textContent).toContain(`Service will be booked at ${DEALER}.`);
    fireEvent.click(within(dialog).getByRole("button", { name: /ground and book service/i }));

    const outcome = await screen.findByTestId("booking-outcome-GND-001", {}, { timeout: 3000 });
    expect(posted).toEqual({ "GND-001": { bookService: true } });
    expect(outcome.textContent).toBe(`Booked at ${DEALER}.`);
    const row = outcome.closest("tr") as HTMLElement;
    expect(row.textContent).toMatch(/Approved by you/);
    await waitFor(() => expectBookingRowDecided("BKG-001 headline"));
  });

  it("a lone grounding made but not booked: 'Grounded. No booking made', its booking stays to decide", async () => {
    serve(CONTRACT.page.lone_no_dealer);
    render(<ActionQueuePanel features={["fleet-health"]} />);
    const dialog = await approveSingle("GND-004 headline");
    expect(dialog.textContent).toContain(bookingNotMadeSentence("no_dealer"));
    fireEvent.click(within(dialog).getByRole("button", { name: /ground the vehicle/i }));

    const outcome = await screen.findByTestId("booking-outcome-GND-004", {}, { timeout: 3000 });
    expect(posted).toEqual({ "GND-004": { bookService: true } });
    expect(outcome.textContent).toBe(`Grounded. No booking made: ${bookingNotMadeSentence("no_dealer")}`);
    // Not booked: the answer carries no booking item, so the booking row is still the operator's.
    const bookingRow = screen.getByText("BKG-004 headline").closest("tr") as HTMLElement;
    expect(within(bookingRow).getByRole("button", { name: /^approve$/i })).toBeTruthy();
  });

  it("a grounding AVX didn't make: no booking, no 'Grounded.', the refusal shows", async () => {
    serve(CONTRACT.page.single, { "GND-001": "GND-001-not-made" });
    render(<ActionQueuePanel features={["fleet-health"]} />);
    const dialog = await approveSingle("GND-001 headline");
    fireEvent.click(within(dialog).getByRole("button", { name: /ground and book service/i }));

    const outcome = await screen.findByTestId("booking-outcome-GND-001", {}, { timeout: 3000 });
    expect(outcome.textContent).toBe(`No booking made: ${bookingNotMadeSentence("grounding_not_made")}`);
    expect((outcome.closest("tr") as HTMLElement).textContent).toContain("Refused");
  });

  it("the booking row approves without the flag", async () => {
    serve(CONTRACT.page.single);
    render(<ActionQueuePanel features={["fleet-health"]} />);
    const cell = await screen.findByText("BKG-001 headline", {}, { timeout: 3000 });
    fireEvent.click(within(cell.closest("tr") as HTMLElement).getByRole("button", { name: /^approve$/i }));
    await waitFor(() => expect(posted).toEqual({ "BKG-001": {} }));
  });

  it("grounding group: counts and reasons before, a body per member, outcomes and summary after", async () => {
    serve(CONTRACT.page.group);
    render(<ActionQueuePanel features={["fleet-health"]} />);
    const card = await screen.findByTestId("fh-group-card", {}, { timeout: 3000 });
    expect(within(card).getByTestId("fh-group-headline").textContent)
      .toContain("Ground 2 cars and book service for 1 of them");
    expect(within(card).getByTestId("fh-group-fault-headline").textContent).toBe("GND-002 headline");

    fireEvent.click(within(card).getByTestId("fh-group-approve-btn"));
    const dialog = await screen.findByRole("dialog", {}, { timeout: 2000 });
    expect(within(dialog).getByTestId("fh-group-dialog-fault").textContent).toBe("GND-002 headline");
    expect(within(dialog).getByTestId("fh-group-dialog-summary").textContent)
      .toBe("Ground 2 cars and book service for 1 of them");
    expect(dialog.textContent).toContain(`1 car: ${bookingNotMadeSentence("no_dealer")}`);
    fireEvent.click(within(dialog).getByTestId("fh-group-confirm-btn"));

    await waitFor(() => expect(posted).toEqual({ "GND-002": { bookService: true }, "GND-003": { bookService: true } }));
    expect((await screen.findByTestId("fh-member-booking-GND-002")).textContent).toBe(`Booked at ${DEALER}.`);
    expect(screen.getByTestId("fh-member-booking-GND-003").textContent)
      .toBe(`Grounded. No booking made: ${bookingNotMadeSentence("no_dealer")}`);
    expect(screen.getByTestId("fh-group-vin-GND-003").textContent).toContain("Carried out");
    expect(screen.getByTestId("fh-group-post-run-booked").textContent).toBe("Booked service for 1 of 2");
    // G2 W3: nothing left to send, so the first line is past tense and the count is gone.
    expect(within(card).getByTestId("fh-group-headline").textContent).toBe("Grounded 2 cars");
    expect(within(card).queryByTestId("fh-group-count")).toBeNull();
    // G2 W4: BKG-002 was booked by GND-002's approve; BKG-003 (no dealer) was not.
    expectBookingRowDecided("BKG-002 headline");
    const bkg3 = screen.getByText("BKG-003 headline").closest("tr") as HTMLElement;
    expect(within(bkg3).getByRole("button", { name: /^approve$/i })).toBeTruthy();
  });

  it("grounding group where one member's grounding isn't made: past tense counts only the grounded car", async () => {
    serve(CONTRACT.page.group, { "GND-003": "GND-003-not-made" });
    render(<ActionQueuePanel features={["fleet-health"]} />);
    const card = await screen.findByTestId("fh-group-card", {}, { timeout: 3000 });
    fireEvent.click(within(card).getByTestId("fh-group-approve-btn"));
    fireEvent.click(within(await screen.findByRole("dialog", {}, { timeout: 2000 })).getByTestId("fh-group-confirm-btn"));
    expect((await screen.findByTestId("fh-member-booking-GND-003")).textContent)
      .toBe(`No booking made: ${bookingNotMadeSentence("grounding_not_made")}`);
    expect(screen.getByTestId("fh-member-booking-GND-002").textContent).toBe(`Booked at ${DEALER}.`);
    expect(within(card).getByTestId("fh-group-headline").textContent).toBe("Grounded 1 of 2 cars");
    expect(screen.getByTestId("fh-group-vin-GND-003").textContent).toContain("Refused");
  });

  it("grounding group where one member's grounding is recorded, not made (pending_execution): counts only the grounded car", async () => {
    // Fix Group 6-3 (review cycle 3 frontend W1): main_api answers this grounding `approved` with
    // booking reason grounding_not_made, so its status reads "Approved" while it isn't grounded.
    serve(CONTRACT.page.group, { "GND-003": "GND-003-pending" });
    render(<ActionQueuePanel features={["fleet-health"]} />);
    const card = await screen.findByTestId("fh-group-card", {}, { timeout: 3000 });
    fireEvent.click(within(card).getByTestId("fh-group-approve-btn"));
    fireEvent.click(within(await screen.findByRole("dialog", {}, { timeout: 2000 })).getByTestId("fh-group-confirm-btn"));
    expect((await screen.findByTestId("fh-member-booking-GND-003")).textContent)
      .toBe(`No booking made: ${bookingNotMadeSentence("grounding_not_made")}`);
    expect(screen.getByTestId("fh-member-booking-GND-002").textContent).toBe(`Booked at ${DEALER}.`);
    expect(screen.getByTestId("fh-group-vin-GND-003").textContent).toContain("Approved");
    expect(within(card).getByTestId("fh-group-headline").textContent).toBe("Grounded 1 of 2 cars");
  });

  it("grounding group retry: after one member fails, the dialog states only that car, its fault and reason", async () => {
    serve(CONTRACT.page.group);
    failFor["GND-003"] = "GND-003-unreachable";
    render(<ActionQueuePanel features={["fleet-health"]} />);
    const card = await screen.findByTestId("fh-group-card", {}, { timeout: 3000 });
    fireEvent.click(within(card).getByTestId("fh-group-approve-btn"));
    fireEvent.click(within(await screen.findByRole("dialog", {}, { timeout: 2000 })).getByTestId("fh-group-confirm-btn"));
    await waitFor(() => expect(postCount).toEqual({ "GND-002": 1, "GND-003": 1 }));
    await screen.findByTestId("fh-member-booking-GND-002");
    expect(within(card).getByTestId("fh-group-headline").textContent)
      .toBe("Ground 1 car; its service won't be booked (1 vehicle)");

    delete failFor["GND-003"];
    fireEvent.click(await within(card).findByTestId("fh-group-approve-btn"));
    const retry = await screen.findByRole("dialog", {}, { timeout: 2000 });
    expect(within(retry).getByTestId("fh-group-dialog-fault").textContent).toBe("GND-002 headline");
    expect(within(retry).getByTestId("fh-group-dialog-summary").textContent)
      .toBe("Ground 1 car; its service won't be booked");
    expect(within(retry).getByTestId("fh-group-dialog-reason-no_dealer").textContent)
      .toBe(`1 car: ${bookingNotMadeSentence("no_dealer")}`);
    // Fix Group 6-3 (cycle 3 Suggestion): one car with nothing to book.
    expect(within(retry).getByTestId("fh-group-confirm-btn").textContent).toBe("Ground the vehicle");
    fireEvent.click(within(retry).getByTestId("fh-group-confirm-btn"));
    await waitFor(() => expect(postCount).toEqual({ "GND-002": 1, "GND-003": 2 }));
    expect((await screen.findByTestId("fh-member-booking-GND-003")).textContent)
      .toBe(`Grounded. No booking made: ${bookingNotMadeSentence("no_dealer")}`);
    expect(within(card).getByTestId("fh-group-headline").textContent).toBe("Grounded 2 cars");
  });

  it("a booking in a server group card: ground-and-book marks it done in the card", async () => {
    serve(CONTRACT.page.paired_booking_group);
    render(<ActionQueuePanel features={["fleet-health"]} />);
    const card = await screen.findByTestId("fh-group-card", {}, { timeout: 3000 });
    expect(within(card).getByTestId("fh-group-count").textContent).toBe(" (2 vehicles)");
    const dialog = await approveSingle("GND-007 headline");
    fireEvent.click(within(dialog).getByRole("button", { name: /ground and book service/i }));
    expect((await screen.findByTestId("booking-outcome-GND-007", {}, { timeout: 3000 })).textContent)
      .toBe(`Booked at ${DEALER}.`);
    await waitFor(() => expect(within(card).getByTestId("fh-group-count").textContent).toBe(" (1 vehicle)"));
    expect(within(card).getByTestId("fh-group-vin-BKG-007").textContent).toContain("Approved");
    expect(within(card).getByTestId("fh-group-vin-BKG-008").textContent).not.toContain("Approved");
    // The card now sends only BKG-008 (no second booking of BKG-007).
    fireEvent.click(within(card).getByTestId("fh-group-approve-btn"));
    await waitFor(() => expect(posted).toEqual({ "GND-007": { bookService: true }, "BKG-008": {} }));
  });

  it("booking group: a plain approve per member (no flag), against main_api's answers", async () => {
    serve(CONTRACT.page.bookings);
    render(<ActionQueuePanel features={["fleet-health"]} />);
    const card = await screen.findByTestId("fh-group-card", {}, { timeout: 3000 });
    expect(within(card).getByTestId("fh-group-headline").textContent).toBe("BKG-005 headline (2 vehicles)");
    fireEvent.click(within(card).getByTestId("fh-group-approve-btn"));
    expect(screen.queryByRole("dialog")).toBeNull();
    await waitFor(() => expect(posted).toEqual({ "BKG-005": {}, "BKG-006": {} }));
    await waitFor(() => expect(screen.queryByTestId("fh-group-card")).toBeNull());
  });
});
