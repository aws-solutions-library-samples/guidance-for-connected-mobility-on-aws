// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { useEffect, useState } from "react";
import {
  normalizeResult,
  SOURCE_FAILED_REASON,
  unavailable,
  type TileSource,
  type TileState,
} from "./tileContract";

/** Fleet scope the page derives from the ambient fleet filter. */
export type OverviewScope =
  | { kind: "fleets"; fleetId?: string }
  /** A scoped user who holds no fleets: no source is called. */
  | { kind: "no-fleets" };

export const NO_FLEETS_REASON = "No fleets are assigned to your account.";

/**
 * Runs one tile source for the current fleet scope. The tile starts in
 * "loading", then shows the source's result. A run superseded by a scope change
 * is aborted and its result ignored.
 *
 * When reloadKey changes alone (scope and source unchanged) the current data
 * stays visible while the re-run is in flight; scope/source changes still
 * reset to "loading" immediately.
 */
export function useTileSource<T>(source: TileSource<T>, scope: OverviewScope, reloadKey = 0): TileState<T> {
  const scopeKey = scope.kind === "no-fleets" ? "no-fleets" : `fleets:${scope.fleetId ?? "*"}`;
  // State is keyed by scope and source, so the render right after a fleet
  // change shows "loading" rather than the previous fleet's numbers.
  const [held, setHeld] = useState<{ key: string; source: TileSource<T>; state: TileState<T> }>({
    key: scopeKey,
    source,
    state: { state: "loading" },
  });

  useEffect(() => {
    if (scope.kind === "no-fleets") {
      setHeld({ key: scopeKey, source, state: unavailable(NO_FLEETS_REASON) });
      return;
    }
    const controller = new AbortController();
    // Reset to loading on scope/source changes; keep current data for reloadKey-only re-runs.
    setHeld((prev) => ({
      key: scopeKey,
      source,
      state: prev.key !== scopeKey || prev.source !== source ? { state: "loading" } : prev.state,
    }));
    let result: Promise<unknown>;
    try {
      result = source({ fleetId: scope.fleetId, signal: controller.signal });
    } catch {
      result = Promise.reject(new Error("source threw"));
    }
    Promise.resolve(result)
      .then((r) => normalizeResult<T>(r))
      .catch(() => unavailable(SOURCE_FAILED_REASON))
      .then((next) => {
        if (!controller.signal.aborted) setHeld({ key: scopeKey, source, state: next });
      });
    return () => controller.abort();
    // scopeKey captures every field of scope that matters; reloadKey triggers re-runs.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [source, scopeKey, reloadKey]);

  if (held.key !== scopeKey || held.source !== source) {
    return scope.kind === "no-fleets" ? unavailable(NO_FLEETS_REASON) : { state: "loading" };
  }
  return held.state;
}
