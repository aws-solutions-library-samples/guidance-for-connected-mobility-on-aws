// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * GrantsView tests — spec `.kiro/specs/2026-11-09-cs-data-products/` task 5.2.
 *
 * All fixtures from `src/api/__fixtures__/grants-contract.json`.
 * Client module mocked; no real network calls.
 *
 * W4: count_changed re-previews — asserts previewGrantMock called twice, second confirm
 *     uses refreshed count.
 * W5: trackBy + selection rules — fleet rows, mixed selection, selection cleared after write.
 * W6: exact request bodies; "late answer" test holds first response pending, makes a
 *     second request, then resolves late, asserts stale data never shows.
 * S5: Confirm disabled when planned === 0.
 */

import { readFileSync } from "node:fs";
import path from "node:path";

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import createWrapper from "@cloudscape-design/components/test-utils/dom";
import GrantsView, { grantTargetText } from "../GrantsView";

// ── Load fixtures ─────────────────────────────────────────────────────────────

interface ContractFixture {
  rows: Array<{
    grant_ref: string;
    target_type: string;
    vin: string | null;
    fleet_ref: string | null;
    fleet_type: string | null;
    vehicle_count: number;
    product_id: string;
    state: string;
    held_by: Array<{ subscription_id: string; subscriber_label: string }>;
    granted_at: string;
    expires_at: string | null;
    revoked_at: string | null;
    consent_state: string;
  }>;
  next_cursor: string | null;
}

interface GrantResultOk {
  planned: number;
  unchanged: number;
  effect: { enrolled_vins_changed: string[]; subscriptions: string[] };
  vehicle_count?: number;
  unresolved_vins?: string[];
  written?: number;
}

const CONTRACT_RAW = JSON.parse(
  readFileSync(
    path.join(__dirname, "../../../../api/__fixtures__/grants-contract.json"),
    "utf-8",
  ),
) as Record<string, { status: number; body: unknown }>;

const PRODUCTS_RAW = JSON.parse(
  readFileSync(
    path.join(__dirname, "../../../../api/__fixtures__/products-contract.json"),
    "utf-8",
  ),
) as { products: { status: number; body: { products: Array<{ product_id: string; name: string }> } } };

const PAGE1: ContractFixture = CONTRACT_RAW.list.body as ContractFixture;
const PRODUCTS_BODY = PRODUCTS_RAW.products.body;

const PREVIEW_VINS: GrantResultOk = CONTRACT_RAW.grant_preview_vins.body as GrantResultOk;
const PREVIEW_FLEET: GrantResultOk = CONTRACT_RAW.grant_preview_fleet.body as GrantResultOk;
const CONFIRM_OK: GrantResultOk = CONTRACT_RAW.grant_confirm.body as GrantResultOk;
const REVOKE_PREVIEW: GrantResultOk = CONTRACT_RAW.revoke_preview.body as GrantResultOk;
const REVOKE_CONFIRM: GrantResultOk = CONTRACT_RAW.revoke_confirm.body as GrantResultOk;
const PREVIEW_EFFECT: GrantResultOk = CONTRACT_RAW.grant_preview_effect.body as GrantResultOk;
const PREVIEW_UNRESOLVED: GrantResultOk = CONTRACT_RAW.grant_preview_unresolved.body as GrantResultOk;

// ── Mock the client module ────────────────────────────────────────────────────

const listGrantsMock = vi.fn();
const fetchProductsMock = vi.fn();
const previewGrantMock = vi.fn();
const confirmGrantMock = vi.fn();
const previewRevokeMock = vi.fn();
const confirmRevokeMock = vi.fn();

vi.mock("../../../../api/subscriptionsClient", () => ({
  fetchProducts: (...args: unknown[]) => fetchProductsMock(...args),
  listGrants: (...args: unknown[]) => listGrantsMock(...args),
  previewGrant: (...args: unknown[]) => previewGrantMock(...args),
  confirmGrant: (...args: unknown[]) => confirmGrantMock(...args),
  previewRevoke: (...args: unknown[]) => previewRevokeMock(...args),
  confirmRevoke: (...args: unknown[]) => confirmRevokeMock(...args),
}));

// ── Helpers ───────────────────────────────────────────────────────────────────

function setupDefaults() {
  fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
  listGrantsMock.mockResolvedValue(PAGE1);
}

function renderGrants() {
  return render(
    <MemoryRouter initialEntries={["/sales/grants"]}>
      <Routes>
        <Route path="/sales/grants" element={<GrantsView />} />
      </Routes>
    </MemoryRouter>,
  );
}

/** Returns the inner <textarea> element inside a Cloudscape Textarea wrapper. */
function getInnerTextbox(testId: string) {
  return within(screen.getByTestId(testId)).getByRole("textbox");
}

/** Open the grant/revoke actions modal. Waits for data to settle first. */
async function openActionModal(
  user: ReturnType<typeof userEvent.setup>,
  mode: "grant" | "revoke",
) {
  await waitFor(() => screen.getByTestId("grants-actions"));
  await user.click(within(screen.getByTestId("grants-actions")).getByRole("button"));
  const menuText = mode === "grant" ? /grant for a product/i : /revoke/i;
  await user.click(await screen.findByRole("menuitem", { name: menuText }));
}

/** Switch modal target to Typed VINs and type/paste the given VINs text. */
async function switchToVinsAndSet(
  user: ReturnType<typeof userEvent.setup>,
  vinsText: string,
) {
  await user.click(within(screen.getByTestId("modal-target-kind")).getByRole("button"));
  await user.click(await screen.findByRole("option", { name: "Typed VINs" }));
  // W6: target the inner <textarea>, not the Cloudscape wrapper span
  fireEvent.change(getInnerTextbox("modal-vins-input"), { target: { value: vinsText } });
}

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

// ── 1. Settle marker ──────────────────────────────────────────────────────────

describe("settle marker", () => {
  it("renders the settle marker", async () => {
    setupDefaults();
    renderGrants();
    await waitFor(() => expect(screen.getByTestId("grants-settle-marker")).toBeTruthy());
  });
});

// ── 2. Row values ─────────────────────────────────────────────────────────────

describe("row values", () => {
  it("shows what a row is granted to, not its internal grant key", async () => {
    setupDefaults();
    renderGrants();
    await waitFor(() => expect(screen.getByText("MRDN0000001000003")).toBeTruthy());
    expect(screen.queryByText("fleet#flt_c2b1310332")).toBeNull();
    expect(document.body.textContent).not.toMatch(/(fleet|vin)#/);
    // Per row: a fleet grant reads "Whole fleet", a vehicle grant its VIN.
    expect(screen.getByTestId("grant-target-fleet#flt_c2b1310332").textContent).toBe("Whole fleet");
    expect(screen.getByTestId("grant-target-vin#MRDN0000001000003").textContent).toBe("MRDN0000001000003");
  });

  it("shows Granted as the UTC date, never a raw ISO string", async () => {
    setupDefaults();
    renderGrants();
    await waitFor(() => expect(screen.getByText("MRDN0000001000003")).toBeTruthy());
    expect(document.body.textContent).not.toMatch(/\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/);
    const row = screen.getByTestId("grant-target-vin#MRDN0000001000003").closest("tr")!;
    expect(Array.from(row.querySelectorAll("td")).some((td) => /^\d{4}-\d{2}-\d{2}$/.test(td.textContent ?? ""))).toBe(true);
  });

  it("shows enrolled vin row", async () => {
    setupDefaults();
    renderGrants();
    await waitFor(() =>
      expect(screen.getByText("MRDN0000001000003")).toBeTruthy(),
    );
  });

  it("shows state label for enrolled row", async () => {
    setupDefaults();
    renderGrants();
    await waitFor(() =>
      expect(screen.getAllByText("Granted, in a subscription").length).toBeGreaterThan(0),
    );
  });

  it("shows consent state label (No consent)", async () => {
    setupDefaults();
    renderGrants();
    await waitFor(() =>
      expect(screen.getAllByText("No consent").length).toBeGreaterThan(0),
    );
  });

  it("shows held_by subscriber label", async () => {
    setupDefaults();
    renderGrants();
    await waitFor(() =>
      expect(screen.getAllByText("Acme Fleet Platform").length).toBeGreaterThan(0),
    );
  });
});

// ── 3. Paging traps ───────────────────────────────────────────────────────────

describe("paging", () => {
  it("shows pagination and Next is enabled when next_cursor is set", async () => {
    setupDefaults();
    renderGrants();
    await waitFor(() =>
      expect(screen.getByTestId("grants-pagination")).toBeTruthy(),
    );
    // Find the last button in the pagination nav = Next page
    const paginationEl = screen.getByTestId("grants-pagination");
    await waitFor(() => {
      const btns = within(paginationEl).getAllByRole("button");
      const nextBtn = btns[btns.length - 1];
      // aria-disabled should be absent or "false" (not disabled)
      expect(nextBtn.getAttribute("aria-disabled")).not.toBe("true");
    });
  });

  it("empty page with next_cursor: message shown and Next enabled", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock.mockResolvedValue({ rows: [], next_cursor: "cursor-abc" });
    renderGrants();
    await waitFor(() =>
      expect(screen.getByText("No matching grants on this page")).toBeTruthy(),
    );
    const paginationEl = screen.getByTestId("grants-pagination");
    const btns = within(paginationEl).getAllByRole("button");
    const nextBtn = btns[btns.length - 1];
    expect(nextBtn.getAttribute("aria-disabled")).not.toBe("true");
  });

  it("filter change resets cursor stack and calls listGrants without cursor", async () => {
    setupDefaults();
    const user = userEvent.setup();
    renderGrants();
    // Wait for data to render
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    // Navigate to page 2 to build up the cursor stack
    const paginationEl = screen.getByTestId("grants-pagination");
    await waitFor(() => {
      const btns = within(paginationEl).getAllByRole("button");
      expect(btns[btns.length - 1].getAttribute("aria-disabled")).not.toBe("true");
    });
    const paginationBtnsBeforeFilter = within(paginationEl).getAllByRole("button");
    await user.click(paginationBtnsBeforeFilter[paginationBtnsBeforeFilter.length - 1]);
    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(2));

    // Now change the state filter — should reset cursor stack to length 1
    const stateFilter = screen.getByTestId("state-filter");
    const btn = within(stateFilter).getByRole("button");
    await user.click(btn);
    const grantedOpt = await screen.findByRole("option", { name: "Granted" });
    await user.click(grantedOpt);

    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(3));
    // The filter-change call must use undefined cursor (reset)
    const lastCall = listGrantsMock.mock.calls[2] as [{ cursor?: string }];
    expect(lastCall[0].cursor).toBeUndefined();

    // pagesCount (cursor stack length) must be 1 after reset — no stale page-2 cursor
    // After filter change, the first page of the new query starts, so stack = [undefined]
    // We verify: navigating next from here uses nextCursor from this new page, not the old stack
    // Behavioral check: the number of pagination buttons decreases back to page-1 set
    await waitFor(() => {
      // After filter change, pagesCount should be 1 (cursorStack = [undefined])
      // Cloudscape Pagination with pagesCount=1, openEnd=? renders only page 1 button
      // The key is that there should be no "page 2" button visible
      const allBtns = within(paginationEl).getAllByRole("button");
      // With pagesCount=1 we should NOT see page "2" button (which would appear with pagesCount=2)
      const page2Btns = allBtns.filter(b => b.textContent?.trim() === "2");
      expect(page2Btns.length).toBe(0);
    });
  });

  /**
   * W6 fix: hold first response pending, make a second request (via filter change),
   * then resolve the first (now stale), and assert the late data never renders.
   * Before this fix, no second request was made so the "late" answer was the current one.
   */
  it("late answer is dropped — does not overwrite current page data", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    let resolveLate!: (v: unknown) => void;
    const latePending = new Promise<unknown>((res) => {
      resolveLate = res;
    });

    // First call hangs (will be late); second call resolves immediately
    listGrantsMock
      .mockReturnValueOnce(latePending)
      .mockResolvedValueOnce({ rows: [], next_cursor: null });

    const user = userEvent.setup({ delay: null });
    renderGrants();

    // Wait until the first (hanging) call is in-flight
    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(1));

    // Trigger a second load via filter change — increments requestCounter to 2
    const stateFilterEl = screen.getByTestId("state-filter");
    await user.click(within(stateFilterEl).getByRole("button"));
    await user.click(await screen.findByRole("option", { name: "Granted" }));

    // Wait for second call to complete
    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(2));

    // The second (current) answer has settled: the filtered page is empty.
    expect(await screen.findByText("No matches")).toBeTruthy();

    // Now resolve the FIRST (stale/late) call with detectable data, and let its
    // `.then` run inside act before asserting (a sync act + waitFor would pass on
    // its first check, before the late callback ran: review g5 cycle 1 B-W6).
    await act(async () => {
      resolveLate({
        rows: [{ ...PAGE1.rows[0], vin: "LATE-SHOULD-NOT-APPEAR" }],
        next_cursor: null,
      });
      await latePending;
      await Promise.resolve();
    });

    // The late answer must be dropped (reqId 1 !== requestCounter 2)
    expect(screen.queryByText("LATE-SHOULD-NOT-APPEAR")).toBeNull();
    expect(screen.getByText("No matches")).toBeTruthy();
  });

  it("back from last page navigates to previous page cursor", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock
      .mockResolvedValueOnce(PAGE1)
      .mockResolvedValueOnce({ rows: PAGE1.rows.slice(0, 3), next_cursor: null })
      .mockResolvedValueOnce(PAGE1); // for back navigation

    const user = userEvent.setup();
    renderGrants();
    // Wait until page 1 data is rendered (confirms response processed, nextCursor set)
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    const paginationEl = screen.getByTestId("grants-pagination");
    // Wait for Next button to be enabled (openEnd=true from page1's next_cursor)
    await waitFor(() => {
      const btns = within(paginationEl).getAllByRole("button");
      const lastBtn = btns[btns.length - 1];
      expect(lastBtn.getAttribute("aria-disabled")).not.toBe("true");
    });
    // Click next to go to page 2
    const paginationBtns = within(paginationEl).getAllByRole("button");
    await user.click(paginationBtns[paginationBtns.length - 1]);
    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(2));

    // Wait for page 2 to fully render
    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(2));
    // Wait for loading to finish before attempting prev navigation
    await waitFor(() => expect(screen.queryByText(/Loading page/)).toBeNull());
    // Click prev button (first button in pagination when pagesCount >= 2)
    const paginationBtns2 = within(paginationEl).getAllByRole("button");
    await user.click(paginationBtns2[0]);
    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(3));

    const thirdCallArgs = listGrantsMock.mock.calls[2] as [{ cursor?: string }];
    expect(thirdCallArgs[0].cursor).toBeUndefined();
  });
});

// ── 4. Modal paths ────────────────────────────────────────────────────────────

describe("grant modal", () => {
  beforeEach(() => {
    setupDefaults();
  });

  it("opens grant modal from actions dropdown", async () => {
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");
    expect(screen.getByTestId("grant-modal")).toBeTruthy();
  });

  it("preview with typed VINs shows planned count and sends exact vins body", async () => {
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_VINS });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");
    await switchToVinsAndSet(user, "MRDN0000001000003");

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("preview-planned").textContent).toBe("1"),
    );
    // W6: assert exact vins body (product_id comes from fixture's first product)
    expect(previewGrantMock).toHaveBeenCalledWith(
      expect.objectContaining({
        vins: ["MRDN0000001000003"],
      }),
    );
  });

  it("preview with fleet shows vehicle_count", async () => {
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_FLEET });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");

    const targetBtn = within(screen.getByTestId("modal-target-kind")).getByRole("button");
    await user.click(targetBtn);
    await user.click(await screen.findByRole("option", { name: "Fleet" }));
    // Type into the native textarea inside the Cloudscape Textarea wrapper
    const fleetWrapper = screen.getByTestId("modal-fleet-input");
    const fleetTextarea = within(fleetWrapper).getByRole("textbox");
    await user.type(fleetTextarea, "flt_c2b1310332");

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("preview-vehicle-count").textContent).toBe("2"),
    );
  });

  it("confirm with VINs sends exact body (vins + expected_count = planned)", async () => {
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_VINS });
    confirmGrantMock.mockResolvedValue({ kind: "ok", ...CONFIRM_OK });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");
    await switchToVinsAndSet(user, "MRDN0000001000003");

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() => screen.getByTestId("preview-planned"));

    await user.click(screen.getByTestId("modal-confirm-btn"));
    await waitFor(() =>
      expect(confirmGrantMock).toHaveBeenCalledWith(
        expect.objectContaining({
          vins: ["MRDN0000001000003"],
          expected_count: 1,
        }),
      ),
    );
  });

  it("confirm with fleet sends expected_count = vehicle_count (D10)", async () => {
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_FLEET });
    confirmGrantMock.mockResolvedValue({ kind: "ok", ...CONFIRM_OK });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");

    const targetBtn = within(screen.getByTestId("modal-target-kind")).getByRole("button");
    await user.click(targetBtn);
    await user.click(await screen.findByRole("option", { name: "Fleet" }));
    const fleetWrapper = screen.getByTestId("modal-fleet-input");
    const fleetTextarea = within(fleetWrapper).getByRole("textbox");
    await user.type(fleetTextarea, "flt_c2b1310332");

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() => screen.getByTestId("preview-vehicle-count"));

    await user.click(screen.getByTestId("modal-confirm-btn"));
    await waitFor(() =>
      expect(confirmGrantMock).toHaveBeenCalledWith(
        expect.objectContaining({ expected_count: 2 }),
      ),
    );
  });

  /**
   * W4: count_changed triggers auto re-preview; preview mock is called twice;
   * second confirm sends the refreshed planned count.
   */
  it("count_changed 409 re-previews: preview called twice, second confirm uses refreshed count", async () => {
    // First preview: planned=1; second (auto re-preview): planned=2
    previewGrantMock
      .mockResolvedValueOnce({ kind: "ok", ...PREVIEW_VINS }) // planned:1
      .mockResolvedValueOnce({ kind: "ok", ...PREVIEW_VINS, planned: 2 }); // refreshed:2
    confirmGrantMock
      .mockResolvedValueOnce({ kind: "count_changed", planned: 2 }) // 1st confirm → 409
      .mockResolvedValueOnce({ kind: "ok", ...CONFIRM_OK }); // 2nd confirm → success

    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");
    await switchToVinsAndSet(user, "MRDN0000001000003");

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() => screen.getByTestId("preview-planned"));

    await user.click(screen.getByTestId("modal-confirm-btn"));

    // W4: auto re-preview triggered — previewGrantMock called twice
    await waitFor(() => expect(previewGrantMock).toHaveBeenCalledTimes(2));

    // Message indicates count changed
    await waitFor(() =>
      expect(screen.getByTestId("modal-message").textContent).toMatch(/count changed/i),
    );

    // Modal stays open, confirm button re-enabled
    expect(screen.getByTestId("grant-modal")).toBeTruthy();
    expect(screen.getByTestId("modal-confirm-btn").getAttribute("disabled")).toBeNull();

    // Preview shows refreshed planned count (2)
    await waitFor(() =>
      expect(screen.getByTestId("preview-planned").textContent).toBe("2"),
    );

    // Second confirm uses the refreshed count
    await user.click(screen.getByTestId("modal-confirm-btn"));
    await waitFor(() => expect(confirmGrantMock).toHaveBeenCalledTimes(2));
    expect(confirmGrantMock.mock.calls[1][0]).toMatchObject({
      expected_count: 2,
      vins: ["MRDN0000001000003"],
    });
  });

  it("grant_conflict 409 shows written count message", async () => {
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_VINS });
    confirmGrantMock.mockResolvedValue({ kind: "grant_conflict", written: 0 });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");
    await switchToVinsAndSet(user, "MRDN0000001000003");

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() => screen.getByTestId("preview-planned"));

    await user.click(screen.getByTestId("modal-confirm-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("modal-message").textContent).toMatch(/concurrent change/i),
    );
  });

  it("malformed_vins shows the bad VIN list", async () => {
    previewGrantMock.mockResolvedValue({ kind: "malformed_vins", vins: ["BAD-VIN!!"] });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");
    await switchToVinsAndSet(user, "BAD-VIN!!");

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("modal-message").textContent).toMatch(/BAD-VIN!!/),
    );
  });

  it("effect with changed VINs is displayed", async () => {
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_EFFECT });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");
    await switchToVinsAndSet(user, "MRDN0000001000003");

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("preview-effect").textContent).toMatch(/MRDN0000001000003/),
    );
  });

  it("unresolved_vins shown in preview", async () => {
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_UNRESOLVED });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");
    await switchToVinsAndSet(user, "UNRESVTEST0000001");

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("preview-unresolved").textContent).toMatch(/UNRESVTEST0000001/),
    );
  });

  /** S5: Confirm must be disabled when preview planned === 0. */
  it("confirm disabled when planned is 0", async () => {
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_VINS, planned: 0 });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");
    await switchToVinsAndSet(user, "MRDN0000001000003");

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("preview-planned").textContent).toBe("0"),
    );
    // Confirm must be disabled when planned === 0 (S5)
    const confirmBtn = screen.getByTestId("modal-confirm-btn");
    expect(
      confirmBtn.hasAttribute("disabled") || confirmBtn.getAttribute("aria-disabled") === "true",
    ).toBe(true);
  });
});

describe("revoke modal", () => {
  beforeEach(() => {
    setupDefaults();
  });

  it("opens revoke modal", async () => {
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "revoke");
    expect(screen.getByTestId("grant-modal")).toBeTruthy();
  });

  it("revoke confirm sends expected_count = planned for VINs", async () => {
    previewRevokeMock.mockResolvedValue({ kind: "ok", ...REVOKE_PREVIEW });
    confirmRevokeMock.mockResolvedValue({ kind: "ok", ...REVOKE_CONFIRM });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "revoke");
    await switchToVinsAndSet(user, "MRDN0000001000003");

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() => screen.getByTestId("preview-planned"));

    await user.click(screen.getByTestId("modal-confirm-btn"));
    await waitFor(() =>
      expect(confirmRevokeMock).toHaveBeenCalledWith(
        expect.objectContaining({
          vins: ["MRDN0000001000003"],
          expected_count: 1,
        }),
      ),
    );
  });
});

// ── 5. Double-submit guard ────────────────────────────────────────────────────

describe("double submit guard", () => {
  it("confirm fires exactly once per click sequence", async () => {
    setupDefaults();
    let resolveConfirm!: (v: unknown) => void;
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_VINS });
    confirmGrantMock.mockReturnValue(
      new Promise((res) => {
        resolveConfirm = res;
      }),
    );

    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");
    await switchToVinsAndSet(user, "MRDN0000001000003");

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() => screen.getByTestId("preview-planned"));

    // Click confirm twice quickly
    await user.click(screen.getByTestId("modal-confirm-btn"));
    await user.click(screen.getByTestId("modal-confirm-btn"));

    act(() => {
      resolveConfirm({
        kind: "ok",
        planned: 1,
        unchanged: 0,
        effect: { enrolled_vins_changed: [], subscriptions: [] },
        written: 1,
      });
    });

    await waitFor(() => expect(confirmGrantMock).toHaveBeenCalledTimes(1));
  });
});

// ── 6. Loading and error states (W1) ─────────────────────────────────────────

describe("loading and error states (W1)", () => {
  it("error on page 2 clears old rows and shows error", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock
      .mockResolvedValueOnce(PAGE1)
      .mockRejectedValueOnce(new Error("Server failure"));

    const user = userEvent.setup();
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    const paginationEl = screen.getByTestId("grants-pagination");
    await waitFor(() => {
      const btns = within(paginationEl).getAllByRole("button");
      expect(btns[btns.length - 1].getAttribute("aria-disabled")).not.toBe("true");
    });
    const btns = within(paginationEl).getAllByRole("button");
    await user.click(btns[btns.length - 1]);

    await waitFor(() => screen.getByText("Server failure"));
    expect(screen.queryByTestId("grant-target-fleet#flt_c2b1310332")).toBeNull();
  });

  it("filter change failure shows error and clears old rows", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock
      .mockResolvedValueOnce(PAGE1)
      .mockRejectedValueOnce(new Error("Filter error"));

    const user = userEvent.setup();
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    const stateFilterEl = screen.getByTestId("state-filter");
    await user.click(within(stateFilterEl).getByRole("button"));
    await user.click(await screen.findByRole("option", { name: "Granted" }));

    await waitFor(() => screen.getByText("Filter error"));
    expect(screen.queryByTestId("grant-target-fleet#flt_c2b1310332")).toBeNull();
  });
});

// ── 7. Pagination correctness (W2) ───────────────────────────────────────────

describe("pagination correctness (W2)", () => {
  it("end then prev then next reuses stored cursor and pagesCount is unchanged", async () => {
    const page2Cursor = "stored-cursor-for-page2";
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock
      .mockResolvedValueOnce({ rows: PAGE1.rows, next_cursor: page2Cursor })
      .mockResolvedValueOnce({ rows: PAGE1.rows.slice(0, 2), next_cursor: null })
      .mockResolvedValueOnce({ rows: PAGE1.rows, next_cursor: page2Cursor })
      .mockResolvedValueOnce({ rows: PAGE1.rows.slice(0, 2), next_cursor: null });

    const user = userEvent.setup();
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    const paginationEl = screen.getByTestId("grants-pagination");

    // Navigate to page 2 (last page — next_cursor is null)
    await waitFor(() => {
      const btns = within(paginationEl).getAllByRole("button");
      expect(btns[btns.length - 1].getAttribute("aria-disabled")).not.toBe("true");
    });
    await user.click(within(paginationEl).getAllByRole("button").slice(-1)[0]);
    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByText(/Loading page/)).toBeNull());

    // Navigate back to page 1
    await user.click(within(paginationEl).getAllByRole("button")[0]);
    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(screen.queryByText(/Loading page/)).toBeNull());

    // Count numbered buttons (= pagesCount) before next click
    const numberedBefore = within(paginationEl)
      .getAllByRole("button")
      .filter((b) => /^\d+$/.test(b.textContent?.trim() ?? "")).length;

    // Navigate forward to page 2 again — should use stored cursor, not push again
    await waitFor(() => {
      const btns = within(paginationEl).getAllByRole("button");
      expect(btns[btns.length - 1].getAttribute("aria-disabled")).not.toBe("true");
    });
    await user.click(within(paginationEl).getAllByRole("button").slice(-1)[0]);
    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(4));

    // 4th call used the stored cursor
    const fourthCall = listGrantsMock.mock.calls[3] as [{ cursor?: string }];
    expect(fourthCall[0].cursor).toBe(page2Cursor);

    // pagesCount unchanged — cursor stack NOT grown
    await waitFor(() => {
      const numberedAfter = within(paginationEl)
        .getAllByRole("button")
        .filter((b) => /^\d+$/.test(b.textContent?.trim() ?? "")).length;
      expect(numberedAfter).toBe(numberedBefore);
    });
  });

  it("double next before first answer loads page 2 only once", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    let resolvePage2!: (v: unknown) => void;
    const page2Pending = new Promise((res) => {
      resolvePage2 = res;
    });

    listGrantsMock
      .mockResolvedValueOnce({ rows: PAGE1.rows, next_cursor: "cursor-p2" })
      .mockReturnValueOnce(page2Pending)
      .mockResolvedValue({ rows: [], next_cursor: null }); // should never be called

    const user = userEvent.setup();
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    const paginationEl = screen.getByTestId("grants-pagination");
    await waitFor(() => {
      const btns = within(paginationEl).getAllByRole("button");
      expect(btns[btns.length - 1].getAttribute("aria-disabled")).not.toBe("true");
    });

    // Click Next twice quickly — second click must be ignored
    const nextBtn = within(paginationEl).getAllByRole("button").slice(-1)[0];
    await user.click(nextBtn);
    await user.click(nextBtn);

    // Resolve page 2
    act(() => {
      resolvePage2({ rows: PAGE1.rows.slice(0, 2), next_cursor: null });
    });

    await waitFor(() => expect(screen.queryByText(/Loading page/)).toBeNull());
    // listGrants called exactly twice (page 1 + page 2 once)
    expect(listGrantsMock).toHaveBeenCalledTimes(2);
  });
});

// ── 8. Not-configured states (W3) ────────────────────────────────────────────

describe("not-configured states (W3)", () => {
  it("null catalog shows not-configured message, never 'No grants found'", async () => {
    fetchProductsMock.mockResolvedValue(null);
    renderGrants();
    await waitFor(() => screen.getByText(/not configured/i));
    expect(screen.queryByText("No grants found")).toBeNull();
  });

  it("null listGrants response shows not-configured message", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock.mockResolvedValue(null);
    renderGrants();
    await waitFor(() => screen.getByText(/not configured/i));
    expect(screen.queryByText("No grants found")).toBeNull();
  });

  it("rejected listGrants shows error in table", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock.mockRejectedValue(new Error("API unavailable"));
    renderGrants();
    await waitFor(() => screen.getByText("API unavailable"));
    expect(screen.queryByText("No grants found")).toBeNull();
  });

  it("before catalog settles the table is loading", async () => {
    let resolveCatalog!: (v: unknown) => void;
    fetchProductsMock.mockReturnValue(
      new Promise((res) => {
        resolveCatalog = res;
      }),
    );
    listGrantsMock.mockResolvedValue(PAGE1);
    renderGrants();
    // Before catalog resolves, loading state must be shown — not "No grants found"
    await waitFor(() => screen.getByText(/Loading page/));
    expect(screen.queryByText("No grants found")).toBeNull();
    // Let catalog resolve so cleanup is clean
    act(() => {
      resolveCatalog(PRODUCTS_BODY);
    });
  });
});

// ── 9. Empty state with filters (S4) ─────────────────────────────────────────

describe("empty state with filters (S4)", () => {
  it("state filter set with no results shows 'No matches' and 'Clear filters' button", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock
      .mockResolvedValueOnce(PAGE1)
      .mockResolvedValueOnce({ rows: [], next_cursor: null });

    const user = userEvent.setup();
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    const stateFilterEl = screen.getByTestId("state-filter");
    await user.click(within(stateFilterEl).getByRole("button"));
    await user.click(await screen.findByRole("option", { name: "Granted" }));

    await waitFor(() => screen.getByText("No matches"));
    expect(screen.queryByText("No grants found")).toBeNull();
    expect(screen.getByRole("button", { name: "Clear filters" })).toBeTruthy();
  });

  it("clear filters button resets filters and reloads", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock
      .mockResolvedValueOnce(PAGE1)
      .mockResolvedValueOnce({ rows: [], next_cursor: null })
      .mockResolvedValueOnce(PAGE1);

    const user = userEvent.setup();
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    const stateFilterEl = screen.getByTestId("state-filter");
    await user.click(within(stateFilterEl).getByRole("button"));
    await user.click(await screen.findByRole("option", { name: "Granted" }));
    await waitFor(() => screen.getByText("No matches"));

    await user.click(screen.getByRole("button", { name: "Clear filters" }));

    // Data returns after filters cleared
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));
    // Last call had no state filter
    const lastCall = listGrantsMock.mock.calls[2] as [{ state?: string; fleetRef?: string }];
    expect(lastCall[0].state).toBeUndefined();
    expect(lastCall[0].fleetRef).toBeUndefined();
  });
});

// ── 10. W5 Selection rules ───────────────────────────────────────────────────

describe("W5 selection rules", () => {
  beforeEach(() => {
    setupDefaults();
  });

  /**
   * When only fleet rows are selected, the modal "Selected rows" target must list the
   * fleet_ref and send fleet_ref in the preview body.
   */
  it("fleet row selected: modal shows fleet target and preview uses fleet_ref", async () => {
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_FLEET });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    // Select the first row (fleet row: vin=null, fleet_ref=flt_c2b1310332)
    const table = screen.getByTestId("grants-table");
    const checkboxes = within(table).getAllByRole("checkbox");
    // checkboxes[0] = select-all, checkboxes[1] = row 1 (fleet row)
    await user.click(checkboxes[1]);

    await openActionModal(user, "grant");

    // Should default to "Selected rows" since rows.length > 0
    expect(
      within(screen.getByTestId("modal-target-kind")).getByRole("button").textContent,
    ).toMatch(/selected rows/i);

    // Target display shows the fleet ref (W5)
    await waitFor(() =>
      expect(screen.getByTestId("modal-rows-target").textContent).toMatch(/flt_c2b1310332/),
    );

    // Preview uses fleet_ref in body
    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() =>
      expect(previewGrantMock).toHaveBeenCalledWith(
        expect.objectContaining({ fleet_ref: "flt_c2b1310332" }),
      ),
    );
  });

  /**
   * Mixed VIN + fleet selection must show an error in the modal and not call the API.
   */
  it("mixed VIN and fleet selection shows error message and blocks preview", async () => {
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    const table = screen.getByTestId("grants-table");
    const checkboxes = within(table).getAllByRole("checkbox");
    // Row 1 = fleet row (vin=null), Row 2 = VIN row (vin=EXPTEST...)
    await user.click(checkboxes[1]); // fleet row
    await user.click(checkboxes[2]); // VIN row → mixed

    await openActionModal(user, "grant");

    // Target display warns about mixed selection
    await waitFor(() =>
      expect(screen.getByTestId("modal-rows-target").textContent).toMatch(/mixed/i),
    );

    // Clicking Preview should refuse (no API call) and show message
    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("modal-message").textContent).toMatch(/mixed/i),
    );
    expect(previewGrantMock).not.toHaveBeenCalled();
  });

  /**
   * Modal lists selected VIN targets in "Selected rows" mode.
   */
  it("selected VIN rows are listed as targets in the modal", async () => {
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByText("EXPTEST0000000001"));

    const table = screen.getByTestId("grants-table");
    const checkboxes = within(table).getAllByRole("checkbox");
    // Row 2 = vin#EXPTEST0000000001
    await user.click(checkboxes[2]);

    await openActionModal(user, "grant");

    // Target summary lists the selected VIN
    await waitFor(() =>
      expect(screen.getByTestId("modal-rows-target").textContent).toMatch(/EXPTEST0000000001/),
    );
  });

  /**
   * W5: selection must be cleared after a successful write.
   * Verified by: after success, re-opening the modal defaults to "Typed VINs"
   * (not "Selected rows") because selectedRows.length === 0.
   */
  it("selection cleared after successful write", async () => {
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_VINS });
    confirmGrantMock.mockResolvedValue({ kind: "ok", ...CONFIRM_OK });
    // Third call for the reload after success
    listGrantsMock.mockResolvedValue(PAGE1);

    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByText("EXPTEST0000000001"));

    // Select a VIN row
    const table = screen.getByTestId("grants-table");
    const checkboxes = within(table).getAllByRole("checkbox");
    await user.click(checkboxes[2]); // VIN row

    // Open modal — should default to "Selected rows"
    await openActionModal(user, "grant");
    expect(
      within(screen.getByTestId("modal-target-kind")).getByRole("button").textContent,
    ).toMatch(/selected rows/i);

    // Preview and confirm
    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() => screen.getByTestId("preview-planned"));
    await user.click(screen.getByTestId("modal-confirm-btn"));

    // Modal closes after success
    await waitFor(() => expect(screen.queryByTestId("grant-modal")).toBeNull());

    // Re-open modal — should default to "Typed VINs" (no rows selected)
    await openActionModal(user, "grant");
    expect(
      within(screen.getByTestId("modal-target-kind")).getByRole("button").textContent,
    ).toMatch(/typed vins/i);
  });
});

// ── 11. W7 Column chooser (CollectionPreferences) ────────────────────────────

describe("W7 column chooser", () => {
  it("hiding Held by via preferences removes its header; granted_by absent; no emails rendered", async () => {
    setupDefaults();
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    // Held by header present before hiding
    expect(
      screen.getAllByRole("columnheader").some((h) => h.textContent?.trim() === "Held by"),
    ).toBe(true);

    // Open preferences modal
    await user.click(screen.getByRole("button", { name: /preferences/i }));
    const dialog = await screen.findByRole("dialog");

    // Uncheck the Held by toggle (it starts visible)
    const heldByToggle = within(dialog).getByRole("checkbox", { name: /^held by$/i });
    if ((heldByToggle as HTMLInputElement).checked) {
      await user.click(heldByToggle);
    }

    // Confirm
    await user.click(within(dialog).getByRole("button", { name: /^confirm$/i }));

    // Held by header should be gone
    await waitFor(() =>
      expect(
        screen.getAllByRole("columnheader").some((h) => h.textContent?.trim() === "Held by"),
      ).toBe(false),
    );

    // "Granted by" must not appear anywhere (column was removed, not hidden)
    expect(screen.queryByText("Granted by")).toBeNull();

    // No operator emails from the fixture
    expect(screen.queryByText(/admin@example\.com/)).toBeNull();
    expect(screen.queryByText(/@example\.com/)).toBeNull();
  });

  it("preferences confirm updates columnDisplay: Granted header persists after confirm without change", async () => {
    setupDefaults();
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    // Open preferences, confirm without changing anything
    await user.click(screen.getByRole("button", { name: /preferences/i }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: /^confirm$/i }));

    // "Granted" column should still be present
    await waitFor(() =>
      expect(
        screen.getAllByRole("columnheader").some((h) => h.textContent?.trim() === "Granted"),
      ).toBe(true),
    );

    // "Granted by" column option must not appear in preferences or in the table
    expect(screen.queryByText("Granted by")).toBeNull();
  });
});

// ── 12. W12 fleet_type label rendering ───────────────────────────────────────

describe("W12 fleet_type label rendering", () => {
  it("commercial fleet_type renders 'Commercial' label via labelFor", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock.mockResolvedValue({
      rows: [
        {
          ...PAGE1.rows[0],
          grant_ref: "fleet-grant-comm",
          fleet_ref: "flt_comm",
          fleet_type: "commercial",
          vin: null,
        },
      ],
      next_cursor: null,
    });
    renderGrants();
    await waitFor(() => screen.getByText("Commercial (flt_comm)"));
  });

  it("unknown fleet_type renders 'Unknown (<code>)' via labelFor", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock.mockResolvedValue({
      rows: [
        {
          ...PAGE1.rows[0],
          grant_ref: "fleet-grant-unk",
          fleet_ref: "flt_unk",
          fleet_type: "xyzcode",
          vin: null,
        },
      ],
      next_cursor: null,
    });
    renderGrants();
    await waitFor(() => screen.getByText("Unknown (xyzcode) (flt_unk)"));
  });
});

// ── 13. C1 race-condition fixes (P1, P5, P6) ─────────────────────────────────

const tick = () => new Promise((r) => setTimeout(r, 50));

describe("C1 modal race conditions", () => {
  beforeEach(() => {
    setupDefaults();
  });

  /**
   * P1: Preview is in flight. User edits the VIN textarea. The (now-stale) answer
   * must be dropped — Confirm stays disabled; confirmGrant is never called.
   */
  it("P1 stale preview answer is dropped after input changes", async () => {
    let resolveFirst!: (v: unknown) => void;
    previewGrantMock.mockReturnValueOnce(
      new Promise((res) => {
        resolveFirst = res;
      }),
    );
    confirmGrantMock.mockResolvedValue({ kind: "ok", ...CONFIRM_OK });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");
    await switchToVinsAndSet(user, "MRDN0000001000003");
    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() => expect(previewGrantMock).toHaveBeenCalledTimes(1));

    // Edit input while preview is in flight → token bumped
    fireEvent.change(getInnerTextbox("modal-vins-input"), {
      target: { value: "MRDN0000001000004" },
    });

    // Resolve the now-stale preview
    await act(async () => {
      resolveFirst({ kind: "ok", ...PREVIEW_VINS });
      await Promise.resolve();
    });

    // Stale answer dropped: preview panel must NOT appear; Confirm must be disabled
    expect(screen.queryByTestId("preview-planned")).toBeNull();
    const btn = screen.getByTestId("modal-confirm-btn");
    expect(
      btn.hasAttribute("disabled") || btn.getAttribute("aria-disabled") === "true",
    ).toBe(true);

    // Even if Confirm were somehow enabled, clicking it must not call confirmGrant
    if (!btn.hasAttribute("disabled") && btn.getAttribute("aria-disabled") !== "true") {
      await user.click(btn);
    }
    await tick();
    expect(confirmGrantMock).not.toHaveBeenCalled();
  });

  /**
   * P5: Preview button must not trigger a new preview while a confirm is in flight.
   */
  it("P5 Preview cannot start while a confirm is in flight", async () => {
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_VINS });
    let resolveConfirm!: (v: unknown) => void;
    confirmGrantMock.mockReturnValue(
      new Promise((res) => {
        resolveConfirm = res;
      }),
    );
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");
    await switchToVinsAndSet(user, "MRDN0000001000003");

    // Preview then confirm
    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() => screen.getByTestId("preview-planned"));
    await user.click(screen.getByTestId("modal-confirm-btn"));
    await waitFor(() => expect(confirmGrantMock).toHaveBeenCalledTimes(1));

    // Try to click Preview while confirm is still in flight
    await user.click(screen.getByTestId("modal-preview-btn"));
    await tick();
    const previewCallCount = previewGrantMock.mock.calls.length;

    // Resolve confirm so cleanup is clean
    await act(async () => {
      resolveConfirm({ kind: "ok", ...CONFIRM_OK });
      await Promise.resolve();
    });

    // Preview must NOT have been called a second time
    expect(previewCallCount).toBe(1);
  });

  /**
   * P6: count_changed re-preview must use the textarea's current value, not the
   * closure from the original confirm click.
   */
  it("P6 count_changed re-preview reads current input value", async () => {
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_VINS });
    let resolveConfirm!: (v: unknown) => void;
    confirmGrantMock
      .mockReturnValueOnce(
        new Promise((res) => {
          resolveConfirm = res;
        }),
      )
      .mockResolvedValue({ kind: "ok", ...CONFIRM_OK });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");
    await switchToVinsAndSet(user, "MRDN0000001000003");

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() => screen.getByTestId("preview-planned"));
    await user.click(screen.getByTestId("modal-confirm-btn"));
    await waitFor(() => expect(confirmGrantMock).toHaveBeenCalledTimes(1));

    // Edit VINs while confirm is in flight
    fireEvent.change(getInnerTextbox("modal-vins-input"), {
      target: { value: "MRDN0000001000004" },
    });

    // Confirm returns count_changed → triggers re-preview
    await act(async () => {
      resolveConfirm({ kind: "count_changed", planned: 1 });
      await Promise.resolve();
      await Promise.resolve();
    });

    // Re-preview must have been called with the NEW VIN, not the old one
    await waitFor(() => expect(previewGrantMock).toHaveBeenCalledTimes(2));
    expect(previewGrantMock.mock.calls[1][0]).toMatchObject({ vins: ["MRDN0000001000004"] });
  });
});

// ── 14. W1 clear-on-edit guard ───────────────────────────────────────────────

describe("W1 clear-on-edit: preview cleared and Confirm disabled when input changes", () => {
  beforeEach(() => {
    setupDefaults();
  });

  it("editing the VIN textarea after preview clears preview and disables Confirm", async () => {
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_VINS });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");
    await switchToVinsAndSet(user, "MRDN0000001000003");

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() => screen.getByTestId("preview-planned"));

    // Edit the VIN textarea
    fireEvent.change(getInnerTextbox("modal-vins-input"), {
      target: { value: "MRDN0000001000004" },
    });

    // Preview panel must be gone; Confirm must be disabled
    expect(screen.queryByTestId("preview-planned")).toBeNull();
    const btn = screen.getByTestId("modal-confirm-btn");
    expect(
      btn.hasAttribute("disabled") || btn.getAttribute("aria-disabled") === "true",
    ).toBe(true);
  });

  it("changing the target Select after preview clears preview and disables Confirm", async () => {
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_VINS });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");
    await switchToVinsAndSet(user, "MRDN0000001000003");

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() => screen.getByTestId("preview-planned"));

    // Switch target to Fleet
    await user.click(within(screen.getByTestId("modal-target-kind")).getByRole("button"));
    await user.click(await screen.findByRole("option", { name: "Fleet" }));

    expect(screen.queryByTestId("preview-planned")).toBeNull();
    const btn = screen.getByTestId("modal-confirm-btn");
    expect(
      btn.hasAttribute("disabled") || btn.getAttribute("aria-disabled") === "true",
    ).toBe(true);
  });

  it("editing the fleet textarea after preview clears preview and disables Confirm", async () => {
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_FLEET });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");

    // Switch to fleet mode
    await user.click(within(screen.getByTestId("modal-target-kind")).getByRole("button"));
    await user.click(await screen.findByRole("option", { name: "Fleet" }));
    fireEvent.change(getInnerTextbox("modal-fleet-input"), { target: { value: "flt_c2b1310332" } });

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() => screen.getByTestId("preview-planned"));

    // Edit the fleet textarea
    fireEvent.change(getInnerTextbox("modal-fleet-input"), { target: { value: "flt_other" } });

    expect(screen.queryByTestId("preview-planned")).toBeNull();
    const btn = screen.getByTestId("modal-confirm-btn");
    expect(
      btn.hasAttribute("disabled") || btn.getAttribute("aria-disabled") === "true",
    ).toBe(true);
  });
});

// ── 15. S6 fleet preview without vehicle_count ───────────────────────────────

describe("S6 fleet preview without vehicle_count blocks confirm", () => {
  it("shows message and disables Confirm when fleet preview has no vehicle_count", async () => {
    setupDefaults();
    // Fleet preview with no vehicle_count (omit it entirely)
    const { vehicle_count: _vc, ...previewNoCount } = PREVIEW_FLEET;
    previewGrantMock.mockResolvedValue({ kind: "ok", ...previewNoCount });

    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");

    // Switch to fleet mode
    await user.click(within(screen.getByTestId("modal-target-kind")).getByRole("button"));
    await user.click(await screen.findByRole("option", { name: "Fleet" }));
    fireEvent.change(getInnerTextbox("modal-fleet-input"), { target: { value: "flt_c2b1310332" } });

    await user.click(screen.getByTestId("modal-preview-btn"));
    // Preview panel shows (planned, unchanged)
    await waitFor(() => screen.getByTestId("preview-planned"));

    // Message must be shown
    await waitFor(() =>
      expect(screen.getByTestId("modal-message").textContent).toMatch(/vehicle count/i),
    );

    // Confirm must be disabled
    const confirmBtn = screen.getByTestId("modal-confirm-btn");
    expect(
      confirmBtn.hasAttribute("disabled") || confirmBtn.getAttribute("aria-disabled") === "true",
    ).toBe(true);
  });
});

// ── 16. C1 inputs-disabled-while-loading ─────────────────────────────────────

describe("C1 inputs disabled while a request is in flight", () => {
  it("target Select, VIN textarea, and Preview button are disabled while preview is in flight", async () => {
    setupDefaults();
    let resolvePreview!: (v: unknown) => void;
    previewGrantMock.mockReturnValueOnce(
      new Promise((res) => {
        resolvePreview = res;
      }),
    );
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");
    await switchToVinsAndSet(user, "MRDN0000001000003");

    await user.click(screen.getByTestId("modal-preview-btn"));
    // While preview is in flight, inputs must be disabled
    await waitFor(() => expect(previewGrantMock).toHaveBeenCalledTimes(1));

    const selectBtn = within(screen.getByTestId("modal-target-kind")).getByRole("button");
    expect(
      selectBtn.hasAttribute("disabled") || selectBtn.getAttribute("aria-disabled") === "true",
    ).toBe(true);

    const previewBtn = screen.getByTestId("modal-preview-btn");
    expect(
      previewBtn.hasAttribute("disabled") || previewBtn.getAttribute("aria-disabled") === "true",
    ).toBe(true);

    const vinsTextarea = getInnerTextbox("modal-vins-input");
    expect(vinsTextarea.hasAttribute("disabled")).toBe(true);

    // Cleanup: resolve preview
    await act(async () => {
      resolvePreview({ kind: "ok", ...PREVIEW_VINS });
      await Promise.resolve();
    });
  });

  it("fleet textarea is disabled while a preview is in flight", async () => {
    setupDefaults();
    let resolvePreview!: (v: unknown) => void;
    previewGrantMock.mockReturnValueOnce(
      new Promise((res) => {
        resolvePreview = res;
      }),
    );
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await openActionModal(user, "grant");

    // Switch to fleet mode
    await user.click(within(screen.getByTestId("modal-target-kind")).getByRole("button"));
    await user.click(await screen.findByRole("option", { name: "Fleet" }));
    fireEvent.change(getInnerTextbox("modal-fleet-input"), { target: { value: "flt_c2b1310332" } });

    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() => expect(previewGrantMock).toHaveBeenCalledTimes(1));

    const fleetTextarea = getInnerTextbox("modal-fleet-input");
    expect(fleetTextarea.hasAttribute("disabled")).toBe(true);

    // Cleanup
    await act(async () => {
      resolvePreview({ kind: "ok", ...PREVIEW_FLEET });
      await Promise.resolve();
    });
  });
});

// ── 17. W2 page-2 loading state ──────────────────────────────────────────────

describe("W2 page-2 loading state", () => {
  it("hold page 2 pending: Loading page 2 shown and page 1 rows absent", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    let resolvePage2!: (v: unknown) => void;
    const page2Pending = new Promise<unknown>((res) => {
      resolvePage2 = res;
    });
    listGrantsMock
      .mockResolvedValueOnce({ rows: PAGE1.rows, next_cursor: "cursor-p2" })
      .mockReturnValueOnce(page2Pending);
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    const pag = screen.getByTestId("grants-pagination");
    await waitFor(() => {
      const btns = within(pag).getAllByRole("button");
      expect(btns[btns.length - 1].getAttribute("aria-disabled")).not.toBe("true");
    });
    await user.click(within(pag).getAllByRole("button").slice(-1)[0]);

    // While page 2 is pending: loading text shows and page 1 rows are absent
    await waitFor(() => screen.getByText("Loading page 2"));
    expect(screen.queryByTestId("grant-target-fleet#flt_c2b1310332")).toBeNull();

    // Cleanup
    act(() => {
      resolvePage2({ rows: PAGE1.rows.slice(0, 2), next_cursor: null });
    });
  });
});

// ── 18. W3 / P2: nextCursor cleared on failed read ───────────────────────────

describe("W3 nextCursor cleared on failed read (P2)", () => {
  it("Next after a failed page 2 does not load page 1 cursor as page 3", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock
      .mockResolvedValueOnce({ rows: PAGE1.rows, next_cursor: "cursor-p2" })
      .mockRejectedValueOnce(new Error("Server failure"))
      .mockResolvedValue({ rows: PAGE1.rows.slice(0, 2), next_cursor: null });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    const pag = screen.getByTestId("grants-pagination");
    await waitFor(() => {
      const btns = within(pag).getAllByRole("button");
      expect(btns[btns.length - 1].getAttribute("aria-disabled")).not.toBe("true");
    });
    // Click Next → page 2 fails
    await user.click(within(pag).getAllByRole("button").slice(-1)[0]);
    await waitFor(() => screen.getByText("Server failure"));

    // Next should now be disabled (nextCursor = null after failure)
    const nextBtn = within(pag).getAllByRole("button").slice(-1)[0];
    const disabled =
      nextBtn.getAttribute("aria-disabled") === "true" || nextBtn.hasAttribute("disabled");
    expect(disabled).toBe(true);

    // No page 3 button should exist
    const numbered = within(pag)
      .getAllByRole("button")
      .map((b) => b.textContent?.trim() ?? "")
      .filter((t) => /^\d+$/.test(t));
    expect(numbered).not.toContain("3");
  });
});

// ── 19. W4 / P3: multi-fleet and null fleet_ref refused ──────────────────────

describe("W4 multi-fleet selection refused (P3)", () => {
  it("two fleet rows with distinct fleet_refs: preview is refused, not run on first fleet", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock.mockResolvedValue({
      rows: [
        { ...PAGE1.rows[0], grant_ref: "fleet#flt_a", fleet_ref: "flt_a", vin: null },
        { ...PAGE1.rows[0], grant_ref: "fleet#flt_b", fleet_ref: "flt_b", vin: null },
      ],
      next_cursor: null,
    });
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_FLEET });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_b"));

    const table = screen.getByTestId("grants-table");
    const cbs = within(table).getAllByRole("checkbox");
    await user.click(cbs[1]);
    await user.click(cbs[2]);

    await openActionModal(user, "grant");

    // Preview should be refused with a message, not sent to the API
    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("modal-message").textContent).toMatch(/multiple fleet|single fleet/i),
    );
    expect(previewGrantMock).not.toHaveBeenCalled();
  });

  it("fleet row with null fleet_ref: preview is refused", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock.mockResolvedValue({
      rows: [
        { ...PAGE1.rows[0], grant_ref: "fleet#null-ref", fleet_ref: null, vin: null },
      ],
      next_cursor: null,
    });
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_FLEET });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() =>
      expect(within(screen.getByTestId("grants-table")).getAllByRole("checkbox").length).toBeGreaterThan(1),
    );

    const table = screen.getByTestId("grants-table");
    const cbs = within(table).getAllByRole("checkbox");
    await user.click(cbs[1]);

    await openActionModal(user, "grant");
    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("modal-message").textContent).toMatch(/multiple fleet|single fleet/i),
    );
    expect(previewGrantMock).not.toHaveBeenCalled();
  });
});

// ── 20. W5 / P4: fleet filter uses labelFor, not raw code ────────────────────

describe("W5 fleet filter label (P4)", () => {
  it("fleet filter options show the fleet type label not the raw code", async () => {
    setupDefaults();
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    await user.click(within(screen.getByTestId("fleet-filter")).getByRole("button"));
    const opts = (await screen.findAllByRole("option")).map((o) => o.textContent ?? "");
    // Raw lowercase "commercial (" must NOT appear; label is "Commercial"
    expect(opts.some((t) => t.includes("commercial ("))).toBe(false);
    // The capitalised label must appear
    expect(opts.some((t) => t.includes("Commercial"))).toBe(true);
  });

  it("fleet filter trigger shows label not raw code after selection", async () => {
    setupDefaults();
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    const fleetFilterEl = screen.getByTestId("fleet-filter");
    await user.click(within(fleetFilterEl).getByRole("button"));
    const opt = await screen.findByRole("option", { name: /Commercial/i });
    await user.click(opt);

    // Trigger text should contain "Commercial", not raw "commercial"
    const trigger = within(screen.getByTestId("fleet-filter")).getByRole("button");
    expect(trigger.textContent).toMatch(/Commercial/);
    expect(trigger.textContent).not.toMatch(/^commercial\s*\(/);
  });
});

// ── 21. W6 exact fleet preview and confirm bodies ────────────────────────────

describe("W6 exact fleet request bodies", () => {
  it("fleet preview body has fleet_ref and no vins key", async () => {
    setupDefaults();
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_FLEET });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    // Select the fleet row
    const table = screen.getByTestId("grants-table");
    const cbs = within(table).getAllByRole("checkbox");
    await user.click(cbs[1]); // fleet row

    await openActionModal(user, "grant");
    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() => screen.getByTestId("preview-vehicle-count"));

    const body = previewGrantMock.mock.calls[0][0] as Record<string, unknown>;
    expect(body).toMatchObject({
      fleet_ref: "flt_c2b1310332",
    });
    // No vins key
    expect(Object.prototype.hasOwnProperty.call(body, "vins")).toBe(false);
  });

  it("fleet confirm body has fleet_ref and expected_count=vehicle_count with no vins key", async () => {
    setupDefaults();
    previewGrantMock.mockResolvedValue({ kind: "ok", ...PREVIEW_FLEET });
    confirmGrantMock.mockResolvedValue({ kind: "ok", ...CONFIRM_OK });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    // Select fleet row
    const table = screen.getByTestId("grants-table");
    const cbs = within(table).getAllByRole("checkbox");
    await user.click(cbs[1]);

    await openActionModal(user, "grant");
    await user.click(screen.getByTestId("modal-preview-btn"));
    await waitFor(() => screen.getByTestId("preview-vehicle-count"));

    await user.click(screen.getByTestId("modal-confirm-btn"));
    await waitFor(() => expect(confirmGrantMock).toHaveBeenCalledTimes(1));

    const body = confirmGrantMock.mock.calls[0][0] as Record<string, unknown>;
    // Exact shape per W6: product_id, fleet_ref, expected_count=2, no vins key
    expect(body).toMatchObject({
      fleet_ref: "flt_c2b1310332",
      expected_count: 2,
    });
    expect(Object.prototype.hasOwnProperty.call(body, "vins")).toBe(false);
    expect(typeof body["confirm"]).toBe("undefined"); // no confirm key
  });
});

// ── 22. S1 selection management ──────────────────────────────────────────────

describe("S1 selection management", () => {
  it("selection is cleared on page turn", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock
      .mockResolvedValueOnce({ rows: PAGE1.rows, next_cursor: "cursor-p2" })
      .mockResolvedValue({ rows: PAGE1.rows.slice(0, 2), next_cursor: null });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    // Select a row
    const table = screen.getByTestId("grants-table");
    const cbs = within(table).getAllByRole("checkbox");
    await user.click(cbs[1]);

    // Navigate to page 2
    const pag = screen.getByTestId("grants-pagination");
    await waitFor(() => {
      const btns = within(pag).getAllByRole("button");
      expect(btns[btns.length - 1].getAttribute("aria-disabled")).not.toBe("true");
    });
    await user.click(within(pag).getAllByRole("button").slice(-1)[0]);
    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(2));

    // Open modal — no rows selected, so target defaults to "Typed VINs"
    await openActionModal(user, "grant");
    expect(
      within(screen.getByTestId("modal-target-kind")).getByRole("button").textContent,
    ).toMatch(/typed vins/i);
  });

  it("selection is cleared on filter change", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock
      .mockResolvedValueOnce(PAGE1)
      .mockResolvedValue({ rows: [], next_cursor: null });
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    // Select a row
    const table = screen.getByTestId("grants-table");
    const cbs = within(table).getAllByRole("checkbox");
    await user.click(cbs[1]);

    // Change state filter
    await user.click(within(screen.getByTestId("state-filter")).getByRole("button"));
    await user.click(await screen.findByRole("option", { name: "Granted" }));
    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(2));

    // Open modal — selection cleared, defaults to "Typed VINs"
    await openActionModal(user, "grant");
    expect(
      within(screen.getByTestId("modal-target-kind")).getByRole("button").textContent,
    ).toMatch(/typed vins/i);
  });

  it("trackBy grant_ref keeps selection identity across a reload", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    // First load and reload return the same rows
    listGrantsMock.mockResolvedValue(PAGE1);
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    // Select a row (the fleet row)
    const table = screen.getByTestId("grants-table");
    const cbs = within(table).getAllByRole("checkbox");
    await user.click(cbs[1]);

    // Open modal — "Selected rows" target active
    await openActionModal(user, "grant");
    expect(
      within(screen.getByTestId("modal-target-kind")).getByRole("button").textContent,
    ).toMatch(/selected rows/i);
    // Target shows the fleet ref
    await waitFor(() =>
      expect(screen.getByTestId("modal-rows-target").textContent).toMatch(/flt_c2b1310332/),
    );
  });
});

// ── 23. S2 late rejection from old query doesn't wipe current rows ────────────

describe("S2 late rejection guard", () => {
  it("late rejection from an old query does not wipe current rows", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    let rejectFirst!: (e: Error) => void;
    const firstPending = new Promise<never>((_, rej) => {
      rejectFirst = rej;
    });

    // First call hangs (will reject late); second resolves immediately
    listGrantsMock
      .mockReturnValueOnce(firstPending)
      .mockResolvedValueOnce({ rows: PAGE1.rows.slice(0, 2), next_cursor: null });

    const user = userEvent.setup({ delay: null });
    renderGrants();

    // Wait for first call to start
    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(1));

    // Trigger second call via filter change
    await user.click(within(screen.getByTestId("state-filter")).getByRole("button"));
    await user.click(await screen.findByRole("option", { name: "Granted" }));
    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(2));

    // Second call settled — data visible
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    // Now reject the first (stale) call
    await act(async () => {
      rejectFirst(new Error("STALE-REJECTION-MUST-NOT-SHOW"));
      await firstPending.catch(() => {});
      await Promise.resolve();
    });

    // Stale error must NOT replace current rows
    expect(screen.queryByText("STALE-REJECTION-MUST-NOT-SHOW")).toBeNull();
    expect(screen.getByTestId("grant-target-fleet#flt_c2b1310332")).toBeTruthy();
  });
});

// ── 24. S3 product change loads once ─────────────────────────────────────────

describe("S3 product change loads once", () => {
  it("switching product triggers exactly one listGrants call, not two", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock.mockResolvedValue(PAGE1);
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));

    expect(listGrantsMock).toHaveBeenCalledTimes(1);

    // Switch to the second product ("Vehicle Diagnostics (maintenance alerts)")
    await user.click(within(screen.getByTestId("product-select")).getByRole("button"));
    await user.click(await screen.findByRole("option", { name: /Vehicle Diagnostics/i }));

    // Wait for the product-change load to settle
    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(2));

    // Allow any extra async ticks that could fire a second load
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
    });

    // Must be exactly 2 (1 initial + 1 product change) — NOT 3
    expect(listGrantsMock).toHaveBeenCalledTimes(2);
  });
});

// ── Review g5 cycle 3 W1: re-picking the product already selected reloads ─────

describe("re-picking the selected product", () => {
  async function repickCurrentProduct(user: ReturnType<typeof userEvent.setup>) {
    const current = within(screen.getByTestId("product-select")).getByRole("button").textContent ?? "";
    await user.click(within(screen.getByTestId("product-select")).getByRole("button"));
    const opts = await screen.findAllByRole("option");
    await user.click(opts.find((o) => (o.textContent ?? "").startsWith(current.trim()))!);
  }

  it("reloads with the reset filters, so the rows shown match the filter shown", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock.mockResolvedValue(PAGE1);
    const user = userEvent.setup({ delay: null });
    renderGrants();
    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(1));
    await user.click(within(screen.getByTestId("state-filter")).getByRole("button"));
    await user.click(await screen.findByRole("option", { name: "Granted" }));
    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(2));
    expect(listGrantsMock.mock.calls[1][0]).toMatchObject({ state: "granted" });

    await repickCurrentProduct(user);

    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(3));
    expect((listGrantsMock.mock.calls[2][0] as { state?: string }).state).toBeUndefined();
    expect(within(screen.getByTestId("state-filter")).getByRole("button").textContent).toMatch(/All states/);
  });

  it("retries a failed first read", async () => {
    fetchProductsMock.mockResolvedValue(PRODUCTS_BODY);
    listGrantsMock.mockRejectedValueOnce(new Error("boom")).mockResolvedValue(PAGE1);
    const user = userEvent.setup({ delay: null });
    renderGrants();
    expect(await screen.findByText("boom")).toBeTruthy();

    await repickCurrentProduct(user);

    await waitFor(() => expect(listGrantsMock).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByText("boom")).toBeNull());
  });
});

// ── grantTargetText (dp1 display fixes; one Granted to column) ───────────────
describe("grantTargetText", () => {
  it("names the target from target_type, never from the key", () => {
    expect(grantTargetText("fleet", null)).toBe("Whole fleet");
    expect(grantTargetText("fleet", "MRDN0000001000003")).toBe("Whole fleet");
    expect(grantTargetText("vin", "MRDN0000001000003")).toBe("MRDN0000001000003");
    expect(grantTargetText("vin", null)).toBe("—");
    expect(grantTargetText("vin", "")).toBe("—");
    expect(grantTargetText("something_new", "X")).toBe("—");
    expect(grantTargetText(undefined, undefined)).toBe("—");
  });
});

describe("filters on the header band", () => {
  it("the filter labels sit in a Cloudscape Container that is the page's first visible block", async () => {
    setupDefaults();
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));
    const container = createWrapper(document.body).findContainer('[data-testid="grants-filters"]');
    expect(container, "the filters are not in a Cloudscape Container").not.toBeNull();
    const card = container!.getElement();
    for (const text of ["Product", "State", "Fleet"]) {
      const label = screen.getAllByText(text, { exact: true }).find((el) => el.tagName === "LABEL");
      expect(label, `no <label> reading "${text}"`).toBeTruthy();
      expect(card.contains(label!), `label "${text}" is outside the filters Container`).toBe(true);
    }
    const marker = screen.getByTestId("grants-settle-marker");
    const root = marker.parentElement!.parentElement!;
    const blocks = Array.from(root.children).filter((slot) => !slot.contains(marker) && slot.childElementCount > 0);
    expect(blocks[0].contains(card), "something renders above the filters Container").toBe(true);
  });
});

describe("table layout (Consent column on screen)", () => {
  it("one Granted to column instead of a kind column plus a VIN column, and cells wrap", async () => {
    setupDefaults();
    renderGrants();
    await waitFor(() => screen.getByTestId("grant-target-fleet#flt_c2b1310332"));
    const headers = screen.getAllByRole("columnheader").map((h) => h.textContent?.trim());
    expect(headers).toContain("Granted to");
    expect(headers).toContain("Consent");
    expect(headers).not.toContain("VIN");
    const table = screen.getByTestId("grants-table");
    expect(table.querySelector('[class*="awsui_body-cell-wrap_"]')).not.toBeNull();
  });
});
