// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * tableI18n.ts — Accessibility and counter-text helpers for Cloudscape tables.
 *
 * Spec: .kiro/specs/2026-09-04-cms-connected-services-portal-v2/tasks.md T3.1 AC4
 * Reference: docs/tech.md § (g) — TextFilter, Pagination, CollectionPreferences
 *   verified against @cloudscape-design/components@3.0.1354
 *
 * Centralises the four i18n string helpers so every table uses consistent
 * English text and the same aria-live narration pattern.
 *
 * Zero-import constraint (T2.5): no *.fixture.ts, no API client, no fetch/XHR.
 */

import type { TableProps } from "@cloudscape-design/components/table";

// ── getTextFilterCounterText ──────────────────────────────────────────────────

/**
 * Returns the counter text for a TextFilter component.
 *
 * Pass this as `countText` on `<TextFilter>`.
 *
 * English conventions:
 *   count === 1  → "1 match out of N"
 *   count !== 1  → "N matches out of M"
 *
 * @param count       Items matching the current filter.
 * @param totalCount  Total items before filtering.
 */
export function getTextFilterCounterText(count: number, totalCount: number): string {
  const matchWord = count === 1 ? "match" : "matches";
  return `${count} ${matchWord} out of ${totalCount}`;
}

// ── getHeaderCounterText ──────────────────────────────────────────────────────

/**
 * Returns the counter text for a Table header.
 *
 * Pass this as `counter` on `<Header>`.
 *
 * - Filter active (filteredItemsCount defined): "(3/25)"
 * - No filter (filteredItemsCount undefined): "(25)"
 *
 * @param filteredItemsCount  From useCollection; undefined when no filter active.
 * @param totalCount          Total unfiltered item count.
 */
export function getHeaderCounterText(
  filteredItemsCount: number | undefined,
  totalCount: number,
): string {
  if (filteredItemsCount !== undefined) {
    return `(${filteredItemsCount}/${totalCount})`;
  }
  return `(${totalCount})`;
}

// ── Server-paged tables ───────────────────────────────────────────────────────
//
// For tables whose rows are paged and filtered by the API (the Vehicles list), so only the
// API's `total` is known. Same text as CMS's Vehicles table
// (issues/2026-10-28-vehicle-tables-match-across-portals/).

/**
 * Count text for a server-filtered TextFilter: every match, not the rows on the page.
 *   1 → "1 match";  N → "N matches"
 */
export function getServerTextFilterCounterText(count: number): string {
  return `${count} ${count === 1 ? "match" : "matches"}`;
}

/**
 * Header counter for a server-paged table.
 *   rows on the page → "(26-50 of 60 total)";  nothing → "(0)"
 *
 * @param firstIndex  1-based position of the page's first row in the whole result.
 * @param rowCount    Rows on the current page.
 * @param total       The API's total for the current filter.
 */
export function getServerHeaderCounterText(
  firstIndex: number,
  rowCount: number,
  total: number,
): string {
  if (total <= 0 || rowCount <= 0) {
    return `(${Math.max(total, 0)})`;
  }
  return `(${firstIndex}-${firstIndex + rowCount - 1} of ${total} total)`;
}

// ── renderAriaLive ────────────────────────────────────────────────────────────

/**
 * Produces an aria-live announcement string when the table contents change.
 *
 * @param filteredItemsCount  Current filtered count; undefined when no filter.
 * @param totalCount          Total items before filtering.
 */
export function renderAriaLive(
  filteredItemsCount: number | undefined,
  totalCount: number,
): string {
  if (filteredItemsCount !== undefined) {
    return `Displaying ${filteredItemsCount} out of ${totalCount} items`;
  }
  return `Displaying ${totalCount} items`;
}

// ── createTableSortLabelFn ────────────────────────────────────────────────────

/**
 * Creates a sort-label function for a specific column.
 *
 * Pass the returned function to `ariaLabel` on a ColumnDefinition so screen
 * readers announce the sort direction for each column.
 *
 * Source: docs/tech.md § (g) — TableProps.LabelData shape verified against
 * node_modules/@cloudscape-design/components/table/interfaces.d.ts
 *
 * @param column  The column definition whose sort label is needed.
 * @returns A function `(state: TableProps.LabelData) => string`.
 */
export function createTableSortLabelFn<T>(
  column: TableProps.ColumnDefinition<T>,
): (state: TableProps.LabelData) => string {
  return (state: TableProps.LabelData): string => {
    const header = typeof column.header === "string" ? column.header : "Column";
    if (!state.sorted) {
      return `${header}, not sorted`;
    }
    if (state.descending) {
      return `${header}, sorted descending`;
    }
    return `${header}, sorted ascending`;
  };
}
