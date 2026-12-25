// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// The Fleet Intelligence overview's tile sources: the only place a tile gets
// its data. Phase 2 wires a tile by replacing its entry in OVERVIEW_SOURCES
// with a real reader (for example, the Fleet Intelligence API's `computedAt`
// becomes `as_of`). Nothing else on the page changes.
//
// Phase 2 (2026-10-02): Cost and Lifecycle read the Fleet Intelligence API
// (fiApiSources.ts). Phase 2 (2026-10-02, fi-action-queue-stage-a Group 5):
// Action Queue and Activity read CMS fi_action_queue.py via GET /actions.
// Phase 2 (2026-10-05, fi-rw-c-g6): Recalls reads GET /recalls + GET /actions;
// Warranty reads GET /warranty/summary + GET /actions.
// Phase 2 (fi-rebalancing-stage-e Group 7): Utilization reads GET /utilization,
// GET /gaps and GET /actions per rental fleet (issues/2026-10-21-fi-util-tile-all-fleets/ for
// "All my fleets"). In a local dev
// server started with VITE_FI_OVERVIEW_SAMPLE_DATA=true every tile, wired or
// not, returns sample data for the guide screenshot.

import { unavailable, type TileSource } from "./tileContract";
import type { OverviewTileData, TileId } from "./overviewTypes";
import { readActionQueue, readActivity, readCost, readLifecycle, readRecalls, readUtilization, readWarranty } from "./fiApiSources";

type SampleModule = typeof import("./sampleData");

export const NOT_CONNECTED_REASON = "Not connected to a data source yet.";

/**
 * The single sample-data gate. Both conditions are inlined at the import so a
 * production build (`yarn build`, which every deploy runs) folds DEV to false
 * and drops the branch and the sample chunk, even if the flag leaked into a
 * .env file. Do not move this condition into a helper or a constant: a call
 * cannot be folded, and the sample module would ship.
 */
async function loadSample(): Promise<SampleModule | null> {
  if (import.meta.env.DEV && import.meta.env.VITE_FI_OVERVIEW_SAMPLE_DATA === "true") {
    return import("./sampleData");
  }
  return null;
}

function unwiredSource<K extends TileId>(tile: K): TileSource<OverviewTileData[K]> {
  return async () => {
    const sample = await loadSample();
    return sample ? sample.sampleResult(tile) : unavailable(NOT_CONNECTED_REASON);
  };
}

/** A tile with a real source. Sample data still wins in a flagged dev server (the same gate). */
function wiredSource<K extends TileId>(tile: K, read: TileSource<OverviewTileData[K]>): TileSource<OverviewTileData[K]> {
  return async (ctx) => {
    const sample = await loadSample();
    return sample ? sample.sampleResult(tile) : read(ctx);
  };
}

export type OverviewSources = { [K in TileId]: TileSource<OverviewTileData[K]> };

export const OVERVIEW_SOURCES: OverviewSources = {
  actionQueue: wiredSource("actionQueue", readActionQueue),
  recalls: wiredSource("recalls", readRecalls),
  cost: wiredSource("cost", readCost),
  utilization: wiredSource("utilization", readUtilization),
  warranty: wiredSource("warranty", readWarranty),
  lifecycle: wiredSource("lifecycle", readLifecycle),
  activity: wiredSource("activity", readActivity),
};
