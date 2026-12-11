// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

export const getHeaderCounterText = (
  items: ReadonlyArray<unknown>,
  selectedItems: ReadonlyArray<unknown> | undefined,
) => {
  return selectedItems && selectedItems?.length > 0
    ? `(${selectedItems.length}/${items.length})`
    : `(${items.length})`;
};

export const getHeaderCounterServerSideText = (
  totalCount: number,
  selectedCount: number | undefined,
) => {
  return selectedCount && selectedCount > 0
    ? `(${selectedCount}/${totalCount}+)`
    : `(${totalCount}+)`;
};

/**
 * Header counter for a server-paged table: "(26-50 of 60 total)"; "(0)" when nothing
 * matches. The CS portal's Vehicles list uses the same text
 * (issues/2026-10-28-vehicle-tables-match-across-portals/).
 *
 * @param firstIndex 1-based position of the page's first row in the whole result.
 * @param rowCount   Rows on the current page.
 * @param total      The API's total for the current filter.
 */
export const getHeaderCounterRangeText = (
  firstIndex: number,
  rowCount: number,
  total: number,
) => {
  if (total <= 0 || rowCount <= 0) {
    return `(${Math.max(total, 0)})`;
  }
  return `(${firstIndex}-${firstIndex + rowCount - 1} of ${total} total)`;
};
