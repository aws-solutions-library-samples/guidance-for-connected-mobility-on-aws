// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * RolloutMonitorView tests — the fault rate delta reads in one unit everywhere.
 *
 * Until 2026-11-04 the Fault Rate Delta table printed the stored fraction with a
 * "pp" suffix ("+0.06 pp") while the Widen / Halt card below converted it to
 * percentage points ("+6.0 pp"): the same number, 100x apart, on one screen
 * (seen on camera in field video E). Both now go through formatFaultRateDeltaPp.
 *
 * The fixture's last series point and its campaign-level delta are the same
 * measurement, so the table's last row and the card must show the same text.
 *
 * The halt threshold on the same card read "5% above baseline fault rate" (and
 * "+5%" in the alert and guidance) beside a delta of "+6.0 pp" until 2026-11-04
 * (field video E again). The threshold now goes through the same helper.
 */

import { cleanup, render, screen } from "@testing-library/react";
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import RolloutMonitorView, {
  formatFaultRateDeltaPp,
  ROLLOUT_HALT_THRESHOLD_PCT,
} from "../RolloutMonitorView";
import { SOFTWARE_CAMPAIGNS_ROLLOUT_RECORD } from "../softwareCampaigns.fixture";

const record = SOFTWARE_CAMPAIGNS_ROLLOUT_RECORD;
const lastIndex = record.faultRateDeltaSeries.length - 1;
const original = {
  lastPoint: record.faultRateDeltaSeries[lastIndex].faultRateDelta,
  current: record.currentFaultRateDelta,
};

/** Set the latest measurement (last series point and the card's value) to `delta`. */
function setLatestDelta(delta: number): void {
  record.faultRateDeltaSeries[lastIndex].faultRateDelta = { value: delta, provenance: "simulated" };
  record.currentFaultRateDelta = { value: delta, provenance: "simulated" };
}

function renderMonitor() {
  return render(
    <MemoryRouter initialEntries={["/software/rollout"]}>
      <RolloutMonitorView />
    </MemoryRouter>,
  );
}

function tableCells(): string[] {
  return screen.getAllByTestId("cs-rollout-fault-delta-cell").map((el) => (el.textContent ?? "").trim());
}

function cardValue(): string {
  return (screen.getByTestId("cs-rollout-current-delta-value").textContent ?? "").trim();
}

afterEach(() => {
  cleanup();
  record.faultRateDeltaSeries[lastIndex].faultRateDelta = original.lastPoint;
  record.currentFaultRateDelta = original.current;
});

describe("formatFaultRateDeltaPp", () => {
  it("converts the stored fraction to percentage points with one decimal and a sign", () => {
    expect(formatFaultRateDeltaPp(0.06)).toBe("+6.0 pp");
    expect(formatFaultRateDeltaPp(-0.06)).toBe("-6.0 pp");
    expect(formatFaultRateDeltaPp(0.012)).toBe("+1.2 pp");
    expect(formatFaultRateDeltaPp(-0.05)).toBe("-5.0 pp");
  });

  it("a delta that rounds to zero has no sign", () => {
    expect(formatFaultRateDeltaPp(0)).toBe("0.0 pp");
    expect(formatFaultRateDeltaPp(0.0004)).toBe("0.0 pp");
    expect(formatFaultRateDeltaPp(-0.0004)).toBe("0.0 pp");
  });
});

describe("table cell colour follows the shown value", () => {
  it("+6.0 pp is red; a delta that rounds to 0.0 pp is not", () => {
    setLatestDelta(0.06);
    renderMonitor();
    const red = screen.getAllByTestId("cs-rollout-fault-delta-cell")[lastIndex];
    expect(red.textContent).toBe("+6.0 pp");
    expect(red.outerHTML).toMatch(/color-text-status-error/);
    cleanup();
    setLatestDelta(0.0004);
    renderMonitor();
    const zero = screen.getAllByTestId("cs-rollout-fault-delta-cell")[lastIndex];
    expect(zero.textContent).toBe("0.0 pp");
    expect(zero.outerHTML).not.toMatch(/color-text-status-error/);
    expect(zero.outerHTML).toMatch(/color-text-status-success/);
  });
});

describe("table and card show the latest delta the same way", () => {
  describe("above the halt threshold (the halt-card data video E records)", () => {
    beforeEach(() => setLatestDelta(0.06));

    it("the table's last row and the card both read +6.0 pp", () => {
      renderMonitor();
      const cells = tableCells();
      expect(cells).toHaveLength(record.faultRateDeltaSeries.length);
      expect(cells[lastIndex]).toBe("+6.0 pp");
      expect(cardValue()).toBe("+6.0 pp");
      expect(cells[lastIndex]).toBe(cardValue());
      expect(screen.getByTestId("cs-rollout-halt-alert")).toBeTruthy();
    });
  });

  describe("the shipped fixture (an improvement)", () => {
    it("the table's last row and the card both read -6.0 pp, and every row is in pp", () => {
      renderMonitor();
      const cells = tableCells();
      expect(cells[lastIndex]).toBe("-6.0 pp");
      expect(cardValue()).toBe("-6.0 pp");
      expect(cells).toEqual(
        record.faultRateDeltaSeries.map((p) => formatFaultRateDeltaPp(p.faultRateDelta.value ?? 0)),
      );
      // The first point is stored as 0.01: one percentage point, not 0.01 of one.
      expect(cells[0]).toBe("+1.0 pp");
      expect(screen.getByTestId("cs-rollout-widen-alert")).toBeTruthy();
    });
  });
});

/** Text of one element, whitespace collapsed. */
function textOf(testId: string): string {
  return (screen.getByTestId(testId).textContent ?? "").replace(/\s+/g, " ").trim();
}

/** The threshold as the helper writes it: the constant is in points, the helper takes a fraction. */
const THRESHOLD_TEXT = formatFaultRateDeltaPp(ROLLOUT_HALT_THRESHOLD_PCT / 100);

describe("the halt threshold reads in points, like the delta beside it", () => {
  it("the shipped threshold is written +5.0 pp", () => {
    expect(THRESHOLD_TEXT).toBe("+5.0 pp");
  });

  describe("above the halt threshold (the halt-card data video E records)", () => {
    beforeEach(() => setLatestDelta(0.06));

    it("the threshold row, the halt alert and the guidance all state it through the helper", () => {
      renderMonitor();
      expect(textOf("cs-rollout-halt-threshold-value")).toBe(
        `${THRESHOLD_TEXT} above baseline fault rate`,
      );
      expect(textOf("cs-rollout-halt-alert")).toContain(
        `Fault rate delta exceeds the ${THRESHOLD_TEXT} halt threshold.`,
      );
      expect(textOf("cs-rollout-halt-guidance")).toBe(
        `Halt if fault rate delta exceeds ${THRESHOLD_TEXT} above baseline in any 2-hour window.`,
      );
      expect(cardValue()).toBe("+6.0 pp");
    });

    it("the card carries no percent sign", () => {
      renderMonitor();
      expect(textOf("cs-rollout-recommendation-container")).not.toMatch(/%/);
    });
  });

  describe("the shipped fixture (an improvement)", () => {
    it("the threshold row and the guidance carry no percent sign", () => {
      renderMonitor();
      expect(textOf("cs-rollout-halt-threshold-value")).toBe(
        `${THRESHOLD_TEXT} above baseline fault rate`,
      );
      expect(textOf("cs-rollout-halt-threshold-value")).not.toMatch(/%/);
      expect(textOf("cs-rollout-halt-guidance")).not.toMatch(/%/);
      expect(screen.getByTestId("cs-rollout-widen-alert")).toBeTruthy();
    });
  });
});
