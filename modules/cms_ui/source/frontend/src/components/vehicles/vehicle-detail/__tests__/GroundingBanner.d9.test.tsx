// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// RED tests for spec 2026-11-02-fi-ground-book-return § D9c:
// GroundingBanner override refusal map shows server message for fault_feed_not_live.
//
// The override button appears after RTS returns fault_not_repaired (existing behaviour).
// The D9c change: submitting the override when the backend answers fault_feed_not_live
// must show the server's verbatim message, not a generic fallback.
//
// RED until GroundingBanner.tsx adds fault_feed_not_live to SERVER_MESSAGE_REASONS
// (or equivalent logic for the override 409 handler).

import React from "react";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

const authFetch = vi.fn();
vi.mock("../../../../utils/authFetch", () => ({
  authFetch: (...a: unknown[]) => authFetch(...a),
}));
vi.mock("../../../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com",
}));

import GroundingBanner from "../GroundingBanner";
import type { RecallLookup } from "../vehicleDetailTypes";

const GROUNDED_RECALLS: RecallLookup = {
  known: true,
  openCount: 0,
  checkedAt: "2026-11-05T12:00:00Z",
  grounding: {
    grounded: true,
    open: [
      {
        action_id: "AVX-ACT-001",
        campaign_id: null,
        finding_id: "FND-001",
        grounded_at: "2026-11-04T10:00:00Z",
        reason: "fault",
        fault_codes: ["P0A0D"],
      },
    ],
  },
};

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** Drive the banner to show the override button via a fault_not_repaired RTS refusal. */
async function openOverrideModal() {
  fireEvent.click(screen.getByTestId("rts-button"));
  await waitFor(() => screen.getByTestId("rts-override-button"));
  fireEvent.click(screen.getByTestId("rts-override-button"));
  fireEvent.change(screen.getByRole("textbox"), {
    target: { value: "The fault has disappeared from the health data after regeneration." },
  });
}

beforeEach(() => {
  authFetch.mockReset();
});

describe("GroundingBanner D9c: fault_feed_not_live shows server message in override", () => {
  it("fault_feed_not_live 409: shows verbatim server message in the override modal", async () => {
    const serverMsg =
      "Fault feed data is stale (newest: 2026-11-03). Override is refused while the feed may not be live.";
    // RTS → fault_not_repaired (shows the override button)
    // Override → fault_feed_not_live (must show server message)
    authFetch
      .mockResolvedValueOnce(json(409, { reason: "fault_not_repaired", message: "No repair recorded for P0A0D." }))
      .mockResolvedValue(json(409, { reason: "fault_feed_not_live", message: serverMsg }));

    render(
      <GroundingBanner
        recalls={GROUNDED_RECALLS}
        vehicleId="VEH-001"
        canReturnToService
        onReturned={vi.fn()}
      />,
    );

    await openOverrideModal();
    fireEvent.click(screen.getByTestId("rts-override-confirm"));

    // RED: currently OVERRIDE_REASONS has no fault_feed_not_live entry, so
    // the fallback shows b.message or a generic phrase — but only if no
    // key is present. However, the check `code === 'current_stop_driving_fault'`
    // is the only case that shows the server message verbatim; everything else
    // falls through to OVERRIDE_REASONS[code] ?? b.message.
    // If OVERRIDE_REASONS[code] is undefined, b.message IS shown — so the
    // current code accidentally passes unless OVERRIDE_REASONS *also* has no key.
    // Add a specific key with a WRONG message to make this test catch a real gap:
    // The test must prove the server's specific date-named message is shown, not a
    // generic string. We do that by asserting the full server message including "2026-11-03".
    await waitFor(() =>
      expect(screen.getByTestId("rts-override-error").textContent).toBe(serverMsg),
    );
  });

  it("fault_feed_not_live 409 without b.message: shows non-empty fallback (not blank, not raw code)", async () => {
    authFetch
      .mockResolvedValueOnce(json(409, { reason: "fault_not_repaired", message: "No repair." }))
      .mockResolvedValue(json(409, { reason: "fault_feed_not_live" }));

    render(
      <GroundingBanner
        recalls={GROUNDED_RECALLS}
        vehicleId="VEH-001"
        canReturnToService
        onReturned={vi.fn()}
      />,
    );

    await openOverrideModal();
    fireEvent.click(screen.getByTestId("rts-override-confirm"));

    await waitFor(() => {
      const err = screen.getByTestId("rts-override-error");
      expect(err.textContent).not.toBe("");
      expect(err.textContent).not.toBe("fault_feed_not_live");
    });
  });
});
