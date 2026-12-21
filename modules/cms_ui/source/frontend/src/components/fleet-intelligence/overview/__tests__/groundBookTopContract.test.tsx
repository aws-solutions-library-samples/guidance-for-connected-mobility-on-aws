// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec 2026-11-02-fi-ground-book-return task 4.1 (architect): the tile's ground-and-book path
// driven by main_api's own view=top answer, not hand-built rows. `groundBookTopContract.json` is
// written by main_api `test_fi_ground_book_top.py::TestTileContract` (regenerate there).
//
// Corpus: GND-001 (lone grounding, will book at DLR-WEST-01); GND-002 + GND-003 (grounding group:
// GND-002 will book, GND-003 has no dealer); BKG-001 (lone booking); BKG-002 + BKG-004 (booking
// group); BKG-003 (booking with no dealer: not tile-approvable).

import { readFileSync } from "fs";
import { resolve } from "path";
import React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com" }));

import { authFetch } from "../../../../utils/authFetch";
import { bookingNotMadeSentence } from "../../action-queue/labels";
import { readActionQueue } from "../fiApiSources";
import type { QueueItem } from "../overviewTypes";
import { TileApproveModal } from "../TileApproveModal";

const CONTRACT = JSON.parse(
  readFileSync(resolve(__dirname, "../groundBookTopContract.json"), "utf8"),
) as Record<string, unknown> & { items: Array<Record<string, unknown>> };

const mockFetch = vi.mocked(authFetch);
const json = (body: unknown) =>
  new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });

/** The route's approve answer: the item approved; for a bookService request, the booking the
 *  dialog promised (booked when the contract's pairing says willBook, else its reason). */
function approveAnswer(id: string, body: Record<string, unknown>) {
  const item = { ...(CONTRACT.items.find((i) => i.findingId === id) ?? { findingId: id, headline: id }),
    queueStatus: "approved", statusReason: null };
  const out: Record<string, unknown> = { decision: { findingId: id, status: "in_progress" }, item };
  if (body.bookService === true) {
    const pairing: Record<string, { willBook: boolean; reason: string | null }> = {
      "GND-001": { willBook: true, reason: null },
      "GND-002": { willBook: true, reason: null },
      "GND-003": { willBook: false, reason: "no_dealer" },
    };
    const p = pairing[id];
    out.booking = p?.willBook
      ? { status: "booked", reason: null, findingId: null, decision: null, item: null }
      : { status: "not_booked", reason: p?.reason ?? "no_booking_item", findingId: null, decision: null, item: null };
  }
  return json(out);
}

let posted: Record<string, Record<string, unknown>>;

beforeEach(() => {
  posted = {};
  mockFetch.mockReset();
  mockFetch.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const m = url.match(/\/actions\/([^/?]+)\/approve/);
    if (!m) return json(CONTRACT);
    const id = decodeURIComponent(m[1]);
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
    posted[id] = body;
    return approveAnswer(id, body);
  });
});

async function tileRows(): Promise<QueueItem[]> {
  const result = await readActionQueue({ fleetId: "FLEET-A", signal: new AbortController().signal });
  if (result.state !== "data") throw new Error(`expected data, got ${result.state}`);
  return result.data.items;
}

const groupWith = (rows: QueueItem[], fid: string) => rows.find((r) => r.group?.member_ids.includes(fid))!;

describe("tile ground-and-book over main_api's view=top answer", () => {
  it("maps the answer's pairings onto single rows and group members only", async () => {
    const rows = await tileRows();
    const byId = new Map(rows.map((r) => [r.id, r]));
    expect(byId.get("GND-001")?.paired_booking).toEqual(
      { findingId: "BKG-001", dealerId: "DLR-WEST-01", willBook: true, reason: null });
    expect(byId.get("BKG-001")?.paired_booking).toBeUndefined();
    const grounding = groupWith(rows, "GND-002");
    expect(grounding.paired_booking).toBeUndefined();  // the group row itself never carries one
    expect(Object.keys(grounding.group!.member_bookings ?? {}).sort()).toEqual(["GND-002", "GND-003"]);
    expect(groupWith(rows, "BKG-002").group!.member_bookings).toBeUndefined();
    expect(byId.get("BKG-003")?.tile_approvable).toBe(false);
  });

  it("states the bookings before approving, sends bookService only for groundings, and reports the outcome", async () => {
    const rows = (await tileRows()).filter((r) => r.tile_approvable);
    const groundGroup = groupWith(rows, "GND-002");
    await act(async () => {
      render(<TileApproveModal visible rows={rows} getFleetLabel={() => "Fleet A"}
        onCancel={vi.fn()} onClose={vi.fn()} onRunComplete={vi.fn()} />);
    });

    expect(screen.getByTestId("aq-approve-row-GND-001").textContent)
      .toContain("Service will be booked at DLR-WEST-01.");
    const groupEl = screen.getByTestId(`aq-approve-row-${groundGroup.id}`);
    expect(groupEl.textContent).toContain("Ground 2 cars and book service for 1 of them");
    expect(groupEl.textContent).toContain(`1 car: ${bookingNotMadeSentence("no_dealer")}`);
    expect(screen.getByTestId(`aq-approve-row-${groupWith(rows, "BKG-002").id}`).textContent)
      .not.toContain("book service for");

    fireEvent.click(screen.getByTestId("aq-approve-confirm"));
    await waitFor(() => expect(Object.keys(posted)).toHaveLength(6));
    expect(posted).toEqual({
      "GND-001": { bookService: true },
      "GND-002": { bookService: true },
      "GND-003": { bookService: true },
      "BKG-001": {},
      "BKG-002": {},
      "BKG-004": {},
    });

    await waitFor(() => expect(screen.getByTestId("aq-approve-close")).toBeTruthy());
    expect(screen.getByTestId("aq-approve-booking-outcome-GND-001").textContent).toBe("Booked at DLR-WEST-01.");
    expect(groupEl.textContent).toContain("Approved 2 of 2");
    expect(groupEl.textContent).toContain("Booked service for 1 of 2");
    expect(groupEl.textContent).toContain(`1 car not booked: ${bookingNotMadeSentence("no_dealer")}`);
    expect(screen.queryByTestId("aq-approve-booking-outcome-BKG-001")).toBeNull();
  });
});
