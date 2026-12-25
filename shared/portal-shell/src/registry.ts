// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Screen registry types, from the CS portal's `screenRegistry.ts` (types only). Each portal
 * keeps its own registry entries and section names; `S` is the portal's section union.
 */

/** `placeholder` screens render in the nav and as a route, with a placeholder body. */
export type ScreenAvailability = "active" | "placeholder";

/** Metadata only: no runtime code reads it. */
export type ScreenDataSource = "fixture" | "live";

export interface ScreenEntry<S extends string = string> {
  id: string;
  label: string;
  path: string;
  section: S;
  /** Unique string that appears in this screen's rendered body only. */
  settleMarker: string;
  availability: ScreenAvailability;
  dataSource: ScreenDataSource;
}

export interface NavSection<S extends string = string> {
  section: S;
  label: string;
  entries: ScreenEntry<S>[];
}
