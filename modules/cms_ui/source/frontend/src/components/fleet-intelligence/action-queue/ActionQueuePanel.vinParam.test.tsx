// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// RED test — spec 2026-10-30-fi-queue-tile-approve, T1.2 item 7.
// ActionQueuePanel must read an initial VIN from ?vin= in window.location.search
// and pass it as `vin` on the very first paged fetch (no unfiltered page 1).
//
// The panel is rendered without a Router (uses window.location.search directly;
// no react-router hook — interfaces.md "ActionQueuePanel.tsx" note).
//
// Failure reasons (today):
//   vinQuery is initialised with useState("") so the input starts empty.
//   The first fetchQueue call has vin: undefined, not "VIN-DEEP".

import React from "react";
import { render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

vi.mock("./actionQueueApi", () => ({
  fetchQueue: vi.fn(),
  approveItem: vi.fn(),
  declineItem: vi.fn(),
  NO_REASON: "AVX did not record a reason.",
  STALLED_REASON:
    "AVX recorded this approval, but the system it was sent to never reported back.",
  QueueApiError: class QueueApiError extends Error {
    constructor(
      readonly status: number,
      readonly code: string,
      readonly body: Record<string, unknown> = {},
    ) {
      super(code);
    }
  },
}));
vi.mock("../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({ selectedFleetId: "FLEET-A" })),
}));
vi.mock("../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({
    isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
  })),
}));
vi.mock("../../tco/AutoApprovalRules", () => ({
  default: () => <div data-testid="rules-stub" />,
}));

import { fetchQueue } from "./actionQueueApi";
import ActionQueuePanel from "./ActionQueuePanel";
import type { QueueResponse } from "./actionQueueApi";

const mockFetchQueue = fetchQueue as Mock;

function makeEmptyPageResponse(): QueueResponse {
  return {
    queueState: "data",
    view: "page",
    checkedAt: "2026-10-30T10:00:00Z",
    asOf: "2026-10-30T09:52:00Z",
    fleetsChecked: 1,
    items: [],
    itemsTotal: 0,
    nextCursor: null,
    groups: [],
    summary: {
      total: 0, awaitingDecision: 0, informational: 0,
      byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: null,
    },
    activity: [],
    activityTotal: 0,
    agents: [],
    neverRan: [],
  };
}

describe("item 7: initial VIN from ?vin= query parameter", () => {
  beforeEach(() => {
    mockFetchQueue.mockReset();
    mockFetchQueue.mockResolvedValue(makeEmptyPageResponse());
  });

  afterEach(() => {
    // Restore location so other test files are not affected.
    window.history.pushState("", "", "/");
  });

  it("VIN input starts with the ?vin= value and the first fetch carries it", async () => {
    window.history.pushState("", "", "?vin=VIN-DEEP");

    render(<ActionQueuePanel features={["fleet-health"]} />);

    // Red: vinQuery = useState("") → input is empty today.
    // After T2.3: useState(() => new URLSearchParams(window.location.search).get("vin") ?? "")
    //             initialises vinQuery and vinDebounced to "VIN-DEEP".
    const vinWrapper = createWrapper(document.body)
      .findInput('[data-testid="queue-vin-filter"]');
    expect(vinWrapper, "queue-vin-filter input must be present").not.toBeNull();
    const nativeInput = vinWrapper!.getElement().querySelector("input") as HTMLInputElement;
    expect(nativeInput.value, "VIN input must start with the ?vin= value").toBe("VIN-DEEP");

    // The FIRST paged fetchQueue call must already carry vin: "VIN-DEEP".
    // (No unfiltered page 1 — interfaces.md "the first paged request already carries it".)
    await waitFor(() => expect(mockFetchQueue).toHaveBeenCalledTimes(1));
    const firstArgs = mockFetchQueue.mock.calls[0]?.[0] as Record<string, unknown>;
    expect(firstArgs?.vin, "first fetchQueue call must carry vin from ?vin=").toBe("VIN-DEEP");
  });
});
