// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Filter labels must not sit bare on the dark page-header band.
 *
 * Issue 2026-11-10-cs-fault-patterns-filter-labels-contrast. The shell pulls every
 * screen's body up into the bottom of the dark `.cs-header` band (PageHeader.css,
 * `.cs-header + .cs-page-body { top: -46px }`), so the first block a screen shows sits
 * partly on dark. Fault Patterns and Digital Thread rendered their filter FormFields as
 * a bare row there: Cloudscape's dark label text on the dark band, unreadable in the
 * o1 captures.
 *
 * jsdom does no layout, so this pins the structure that keeps the labels readable:
 *   1. every filter label is inside a Cloudscape Container (a white card), and
 *   2. that Container is the first visible block of the screen, in every state
 *      (loading, unavailable, error, ok), so no loading line or alert sits on the
 *      band above it and pushes the filters below the card.
 */

import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../api/populationClient", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../../api/populationClient")>();
  return { ...actual, getPatterns: vi.fn(), getThreads: vi.fn() };
});

import { getPatterns, getThreads } from "../../../../api/populationClient";
import CONTRACT from "../../../../api/__fixtures__/population-contract.json";
import DigitalThreadView from "../DigitalThreadView";
import FaultPatternsView from "../FaultPatternsView";

const mockGetPatterns = vi.mocked(getPatterns);
const mockGetThreads = vi.mocked(getThreads);

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

type Kind = "loading" | "unavailable" | "error" | "ok";

interface ScreenCase {
  name: string;
  path: string;
  element: React.ReactElement;
  markerTestId: string;
  filtersTestId: string;
  labels: string[];
  /** test id that shows the state has settled (absent for loading) */
  settled: Record<Exclude<Kind, "loading">, string>;
  arrange: (kind: Kind) => void;
}

const CASES: ScreenCase[] = [
  {
    name: "Fault Patterns",
    path: "/diagnostics/fault-patterns",
    element: <FaultPatternsView />,
    markerTestId: "fault-patterns-settle-marker",
    filtersTestId: "fault-patterns-filters",
    labels: ["Model", "Model year", "Plant", "Supplier", "Code family"],
    settled: {
      unavailable: "fault-patterns-unavailable",
      error: "fault-patterns-error",
      ok: "fault-patterns-table",
    },
    arrange: (kind) => {
      if (kind === "loading") mockGetPatterns.mockReturnValue(new Promise(() => undefined));
      if (kind === "unavailable")
        mockGetPatterns.mockResolvedValue({ kind: "unavailable", reason: "not_computed", lastComputedAt: null });
      if (kind === "error") mockGetPatterns.mockResolvedValue({ kind: "error", status: 500, message: "boom" });
      if (kind === "ok") mockGetPatterns.mockResolvedValue({ kind: "ok", body: CONTRACT.patterns_ok.body as never });
    },
  },
  {
    name: "Digital Thread",
    path: "/diagnostics/digital-thread",
    element: <DigitalThreadView />,
    markerTestId: "digital-thread-settle-marker",
    filtersTestId: "digital-thread-filters",
    labels: ["Status"],
    settled: {
      unavailable: "digital-thread-unavailable",
      error: "digital-thread-error",
      ok: "digital-thread-table",
    },
    arrange: (kind) => {
      if (kind === "loading") mockGetThreads.mockReturnValue(new Promise(() => undefined));
      if (kind === "unavailable")
        mockGetThreads.mockResolvedValue({ kind: "unavailable", reason: "not_computed", lastComputedAt: null });
      if (kind === "error") mockGetThreads.mockResolvedValue({ kind: "error", status: 500, message: "boom" });
      if (kind === "ok") mockGetThreads.mockResolvedValue({ kind: "ok", body: CONTRACT.threads_ok.body as never });
    },
  },
];

/** The screen root's child slots that render something visible (the settle marker's slot is skipped). */
function visibleBlocks(marker: HTMLElement): Element[] {
  // SpaceBetween wraps each child in its own div; the marker's wrapper's parent is the root.
  const root = marker.parentElement!.parentElement!;
  return Array.from(root.children).filter((slot) => !slot.contains(marker) && slot.childElementCount > 0);
}

/** A FormField's label element, found by its exact text. */
function labelElement(text: string): HTMLElement {
  const label = screen.getAllByText(text, { exact: true }).find((el) => el.tagName === "LABEL");
  expect(label, `no <label> reading "${text}"`).toBeTruthy();
  return label!;
}

describe.each(CASES)("$name filters sit in a Container, first on the page", (c) => {
  it.each<Kind>(["loading", "unavailable", "error", "ok"])("in the %s state", async (kind) => {
    c.arrange(kind);
    render(
      <MemoryRouter initialEntries={[c.path]}>
        <Routes>
          <Route path={c.path} element={c.element} />
        </Routes>
      </MemoryRouter>,
    );
    if (kind !== "loading") await screen.findByTestId(c.settled[kind]);

    const container = createWrapper(document.body).findContainer(`[data-testid="${c.filtersTestId}"]`);
    expect(container, "the filters are not in a Cloudscape Container").not.toBeNull();
    const card = container!.getElement();

    for (const text of c.labels) {
      expect(card.contains(labelElement(text)), `label "${text}" is outside the filters Container`).toBe(true);
    }

    const blocks = visibleBlocks(screen.getByTestId(c.markerTestId));
    expect(blocks.length).toBeGreaterThan(0);
    await waitFor(() => {
      expect(blocks[0].contains(card), "something renders above the filters Container, on the header band").toBe(true);
    });
  });
});
