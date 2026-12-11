// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// useTileSource: no render ever shows one fleet's numbers under another fleet.

import { renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { TileSource, TileState } from "../tileContract";
import { useTileSource, type OverviewScope } from "../useTileSource";

type Data = { fleet: string };
const AS_OF = "2026-10-01T02:00:00Z";

describe("useTileSource", () => {
  it("never renders the previous fleet's data after the fleet changes", async () => {
    const source: TileSource<Data> = vi.fn(async ({ fleetId }) => ({
      state: "data" as const,
      as_of: AS_OF,
      data: { fleet: fleetId ?? "all" },
    }));
    const seen: Array<{ scope: OverviewScope; state: TileState<Data> }> = [];
    const { rerender } = renderHook(
      ({ scope }: { scope: OverviewScope }) => {
        const state = useTileSource(source, scope);
        seen.push({ scope, state });
        return state;
      },
      { initialProps: { scope: { kind: "fleets" } as OverviewScope } },
    );
    await waitFor(() => expect(seen[seen.length - 1].state.state).toBe("data"));

    rerender({ scope: { kind: "fleets", fleetId: "demo-field-service" } });
    await waitFor(() => {
      const last = seen[seen.length - 1].state;
      expect(last.state === "data" && last.data.fleet).toBe("demo-field-service");
    });

    for (const { scope, state } of seen) {
      if (state.state !== "data") continue;
      const expected = scope.kind === "fleets" ? scope.fleetId ?? "all" : "none";
      expect(state.data.fleet).toBe(expected);
    }
  });
});
