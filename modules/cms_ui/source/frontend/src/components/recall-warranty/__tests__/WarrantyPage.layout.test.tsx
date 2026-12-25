// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Recalls & Coverage: the tab strip sits in a white Container and the Container is the first thing
// the page renders (issue 2026-10-13-recalls-coverage-tabs-overlap-page-header). The app shell
// pulls a page's first box 25 px up over the dark page header on purpose, as KPI cards do on
// Overview, Costs and Lifecycle; bare tab labels in that band were hard to read. jsdom can't
// measure the overlap (headless Chrome did, see the issue's summary); these tests pin the
// structure that produces it.

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../fleet-intelligence/action-queue/ActionQueuePanel", () => ({
  default: () => <div data-testid="recall-queue">recall queue</div>,
}));
vi.mock("../RecallsTab", () => ({
  default: () => <div data-testid="recalls-tab">recalls</div>,
}));
vi.mock("../WarrantyTab", () => ({
  default: () => <div data-testid="warranty-tab">warranty</div>,
}));

import { authFetch } from "../../../utils/authFetch";
import WarrantyPage from "../WarrantyPage";

const mockFetch = authFetch as unknown as ReturnType<typeof vi.fn>;
const CONTAINER = '[data-testid="recalls-coverage-tabs-container"]';

function renderPage(url = "/warranty") {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <Routes>
        <Route path="/warranty" element={<WarrantyPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  mockFetch.mockReset();
  mockFetch.mockResolvedValue({ ok: true, json: async () => ({ claims: [], summary: null }) });
});

describe("Recalls & Coverage layout", () => {
  it.each([
    ["/warranty", "recalls-tab"],
    ["/warranty?tab=warranty", "warranty-tab"],
    ["/warranty?tab=recommendations", "recall-queue"],
  ])(
    "%s: the tab strip and the open tab's content are inside the Container",
    async (url, contentId) => {
      renderPage(url);
      const tablist = await screen.findByRole("tablist");
      const box = tablist.closest(CONTAINER);
      expect(box).not.toBeNull();
      // It is a Cloudscape Container (the white card), not any element carrying the test id.
      expect(createWrapper(document.body).findContainer()!.getElement()).toBe(box);
      // The open tab's content is in it too, so the card isn't only a frame around the labels.
      expect(box!.contains(await screen.findByTestId(contentId))).toBe(true);
    },
  );

  it("the Container is the first thing the page renders (it takes the header overlap band)", async () => {
    const { container: root } = renderPage();
    await screen.findByRole("tablist");
    // Follow first children from the page root; the Container must be on that chain, with no
    // earlier sibling (a note, an alert, bare text) ahead of it.
    let el: Element | null = root.firstElementChild;
    while (el && !el.matches(CONTAINER)) {
      el = el.firstElementChild;
    }
    expect(el).not.toBeNull();
    expect(createWrapper(root).findContainer()!.getElement()).toBe(el);
    expect(el!.textContent).not.toBe("");
    const before = root.textContent!.split(el!.textContent!)[0];
    expect(before.trim()).toBe("");
  });

  it("the three tabs are still there", async () => {
    renderPage();
    await waitFor(() => expect(screen.getAllByRole("tab")).toHaveLength(3));
    expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual(["Recalls", "Warranty", "Recommendations"]);
  });
});
