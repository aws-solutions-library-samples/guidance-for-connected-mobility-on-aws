// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// T1.2 item 5 (reload): reloadKey change re-runs the source; old data persists
// while pending; new data replaces it; failed re-run shows unavailable;
// scope change still shows loading (existing behavior preserved).
// Spec: .kiro/specs/2026-10-30-fi-queue-tile-approve; useTileSource interface.md.
// Red: useTileSource ignores a third argument; re-run tests fail because the
//      source is called only once.

import { renderHook, act, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { TileResult, TileSource, TileState } from "../tileContract";
import { useTileSource, type OverviewScope } from "../useTileSource";

type Data = { version: number };
const AS_OF = "2026-10-30T00:00:00Z";

const dataResult = (version: number) =>
  ({ state: "data" as const, as_of: AS_OF, data: { version } });

// ─── reloadKey re-run ─────────────────────────────────────────────────────────

describe("useTileSource reloadKey", () => {
  it("re-runs the source when reloadKey changes", async () => {
    const source: TileSource<Data> = vi.fn(async () => dataResult(1));
    const scope: OverviewScope = { kind: "fleets" };

    const { rerender } = renderHook(
      ({ rk }: { rk: number }) =>
        // Third arg: vitest transpiles TS, so the extra arg is ignored at JS level.
        // Red: useTileSource ignores rk; source called only once.
        (useTileSource as (s: TileSource<Data>, sc: OverviewScope, rk?: number) => TileState<Data>)(source, scope, rk),
      { initialProps: { rk: 0 } },
    );
    await waitFor(() => expect(vi.mocked(source)).toHaveBeenCalledTimes(1));

    rerender({ rk: 1 });

    // Red: source is never called again because reloadKey is ignored.
    await waitFor(() => expect(vi.mocked(source)).toHaveBeenCalledTimes(2));
  });

  it("new data from the re-run replaces the old data", async () => {
    // First call returns version 1; second call returns version 2.
    let call = 0;
    const source: TileSource<Data> = vi.fn(async () => {
      call++;
      return dataResult(call);
    });
    const scope: OverviewScope = { kind: "fleets" };
    const hook = renderHook(
      ({ rk }: { rk: number }) =>
        (useTileSource as (s: TileSource<Data>, sc: OverviewScope, rk?: number) => TileState<Data>)(source, scope, rk),
      { initialProps: { rk: 0 } },
    );
    await waitFor(() => {
      const s = hook.result.current;
      expect(s.state === "data" && s.data.version).toBe(1);
    });

    hook.rerender({ rk: 1 });

    // Red: reload never triggered; version stays 1, never reaches 2.
    await waitFor(() => {
      const s = hook.result.current;
      expect(s.state === "data" && s.data.version).toBe(2);
    });
  });

  it("keeps the old data on screen while the re-run is pending (no loading flash)", async () => {
    let release!: () => void;
    let call = 0;
    const source: TileSource<Data> = vi.fn(() => {
      call++;
      if (call === 1) return Promise.resolve(dataResult(1));
      return new Promise<TileResult<Data>>((r) => { release = () => r(dataResult(2)); });
    });
    const scope: OverviewScope = { kind: "fleets" };
    const seen: string[] = [];
    const hook = renderHook(
      ({ rk }: { rk: number }) => {
        const s = (useTileSource as (s: TileSource<Data>, sc: OverviewScope, rk?: number) => TileState<Data>)(source, scope, rk);
        seen.push(s.state === "data" ? `data:${s.data.version}` : s.state);
        return s;
      },
      { initialProps: { rk: 0 } },
    );
    await waitFor(() => expect(hook.result.current.state).toBe("data"));
    seen.length = 0;
    hook.rerender({ rk: 1 });
    // Red: the hook ignores rk, so the source is never called a second time.
    await waitFor(() => expect(vi.mocked(source)).toHaveBeenCalledTimes(2));
    await new Promise<void>((r) => setTimeout(r, 10));
    expect(hook.result.current.state === "data" && hook.result.current.data.version).toBe(1);
    act(() => release());
    await waitFor(() => {
      const s = hook.result.current;
      expect(s.state === "data" && s.data.version).toBe(2);
    });
    expect(seen.filter((x) => x === "loading"), `states seen: ${seen.join(",")}`).toEqual([]);
  });

  it("shows unavailable when the re-run fails", async () => {
    let callCount = 0;
    const source: TileSource<Data> = vi.fn(async () => {
      callCount++;
      if (callCount === 1) return dataResult(1);
      throw new Error("re-run failed");
    });
    const scope: OverviewScope = { kind: "fleets" };
    const hook = renderHook(
      ({ rk }: { rk: number }) =>
        (useTileSource as (s: TileSource<Data>, sc: OverviewScope, rk?: number) => TileState<Data>)(source, scope, rk),
      { initialProps: { rk: 0 } },
    );
    await waitFor(() => expect(hook.result.current.state).toBe("data"));

    hook.rerender({ rk: 1 });

    // Red: source is never called again; state never becomes "unavailable".
    await waitFor(() => expect(hook.result.current.state).toBe("unavailable"));
  });

  it("scope change still shows loading (existing behavior preserved)", async () => {
    let resolve!: () => void;
    const source: TileSource<Data> = vi.fn(
      () => new Promise<TileResult<Data>>((r) => { resolve = () => r(dataResult(99)); }),
    );
    const hook = renderHook(
      ({ scope }: { scope: OverviewScope }) => useTileSource(source, scope),
      { initialProps: { scope: { kind: "fleets" } as OverviewScope } },
    );

    hook.rerender({ scope: { kind: "fleets", fleetId: "new-fleet" } });
    await new Promise<void>((r) => setTimeout(r, 0));

    // Scope change → "loading" while awaiting — this behavior is already implemented.
    expect(hook.result.current.state).toBe("loading");
    resolve();
    await waitFor(() => expect(hook.result.current.state).toBe("data"));
  });
});
