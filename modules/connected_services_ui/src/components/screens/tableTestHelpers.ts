// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Shared test helpers for Cloudscape Table fit rules.
 * Provides getTableFit() used by every "≤ 7 columns / wrapLines" test
 * in the fleet-health diagnostics and software screen suites.
 */

import { screen } from "@testing-library/react";
import wrapper from "@cloudscape-design/components/test-utils/dom";

export interface TableFitResult {
  /** Number of rendered leaf column headers (via findColumnHeaders()). */
  columnCount: number;
  /** Whether the table has wrapLines applied (header cells carry the wrap CSS class). */
  wrapLines: boolean;
}

/**
 * Waits for the Cloudscape Table with the given data-testid to appear, then
 * returns the rendered column-header count and whether wrapLines is applied.
 *
 * @param tableTestId – the data-testid placed on the <Table> component
 */
export async function getTableFit(tableTestId: string): Promise<TableFitResult> {
  await screen.findByTestId(tableTestId);
  const tableWrapper = wrapper(document.body).findTable(`[data-testid="${tableTestId}"]`);
  if (!tableWrapper) {
    throw new Error(`Cloudscape TableWrapper not found for data-testid="${tableTestId}"`);
  }
  const columnCount = tableWrapper.findColumnHeaders().length;
  // wrapLines adds the "header-cell-text-wrap" CSS-module class to each header cell's text div.
  const wrapLines = !!tableWrapper.getElement().querySelector('[class*="header-cell-text-wrap"]');
  return { columnCount, wrapLines };
}
